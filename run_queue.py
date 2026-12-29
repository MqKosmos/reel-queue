"""reel-queue: post queued Instagram Reels at their slot from GitHub Actions (laptop may be off). Task 16.

Queue: one JSON file per reel, queue/<tag>.json, written by the reel-kit HQ ("Planen").
States: queued -> processing (container id committed and pushed BEFORE media_publish) -> published | error | missed.
Stdlib only. IG token from env IG_TOKEN (repo secret), never printed (scrub). GITHUB_TOKEN only for release assets.

  python run_queue.py publish            stay awake until every slot of the next 12 h is posted. Started by the HQ's
                                         commit to queue/ and by the cron (GitHub starts that one hours late);
                                         after 5 h it starts its own successor (a job may run 6 h at most)
  python run_queue.py publish --dry-run  create + poll the container, never media_publish, never writes the queue
  python run_queue.py cleanup            delete release assets older than 48 h (except a queued, still future slot)
Env for --only / --dry-run from workflow_dispatch: ONLY (tag, dry run only), DRY_RUN ("true").
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_VERSION = os.environ.get("IG_API_VERSION") or "v25.0"          # only for entries that name none
TOKEN = (os.environ.get("IG_TOKEN") or "").strip()
QUEUE = Path(os.environ.get("QUEUE_DIR", "queue"))
STATUS = "status.json"     # beside the queue folder: what this run knows and the HQ has to show before a slot is missed
CALM_S = 600               # it is not written while a slot is this near: no post waits for it
GIT_S = 120                # a git call that hangs has failed
STATUS_S = 3 * 3600        # a run writes it again after this time even if nothing changed: the HQ sees that runs still start
MARK = "reel-kit Warteschlange"      # in the text of every release the HQ makes (ghqueue.RELEASE_BODY); without it nothing is deleted
SAME_S = 2.0               # two videos whose lengths differ by more are two Reels
AHEAD_S = 65 * 60          # dry run: slots this far ahead count as due
CHAIN_S = 12 * 3600        # a real run waits for slots this far ahead (cron gaps seen 17.-20.12.2026: up to 7.3 h)
WATCH_S = 5 * 3600         # then a successor takes over: GitHub ends a job after 6 h
STEP_S = 300               # queue re-read this often while waiting (new, moved and cancelled reels)
LATE_S = 30 * 60           # Task 16: no run by slot + 30 min -> nothing posts (HQ lists it as missed)
POLL_S = 20
POLL_N = 30                # 10 min
MAX_CALLS = 90             # per reel; 200 calls/h are shared with ig-collector
ASSET_MAX_AGE_S = 48 * 3600
CONTAINER_S = 24 * 3600    # Instagram forgets a container after 24 h [research/R01]
RETRY_S = 120              # network trouble: the entry stays as it is on GitHub and gets another try
TRIES = 12


class Broken(RuntimeError):
    """Certain that nothing was posted and that another try does not help: state error."""


class Rejected(RuntimeError):
    """Instagram refused it (4xx), and not just for now (rate limit, transient)."""


class Expired(Rejected):
    """The token itself is refused (code 190)."""


class Unclear(RuntimeError):
    """Asked to post earlier, no answer, and now it does not go on: another try does not help, but the post may be out.
    The entry stays "processing", the HQ asks the user 90 min after the slot."""


# status.json is public: it holds these keys, times and queue tags, never a text, an account or an address. ghqueue.STOPPED has the same
STOPPED = {"token": "Instagram-Token auf GitHub ist abgelaufen oder ungültig (Secret IG_TOKEN)", "notoken": "Auf GitHub fehlt der Instagram-Token (Secret IG_TOKEN)",
           "account": "GitHub ist mit einem anderen Instagram-Konto angemeldet (Token oder IG_USER_ID im Repo prüfen)"}


class Moved(RuntimeError):
    """The HQ changed or cancelled this entry meanwhile: read it again, write nothing over it."""


def scrub(text):
    text = str(text)
    for t in (TOKEN, os.environ.get("GITHUB_TOKEN", "")):
        if t:
            text = text.replace(t, "***")
    return re.sub(r"access_token=[^&\s\"']+", "access_token=***", text)


def log(msg):
    print(scrub(msg), flush=True)


def slot_ts(entry):
    """Slot as epoch seconds. The HQ writes it with the offset of its PC, e.g. 2026-12-20T18:30:00+01:00."""
    try:
        dt = datetime.fromisoformat(str(entry.get("slot") or ""))
    except ValueError:
        return None
    return dt.timestamp() if dt.tzinfo else None


def classify(entry, now):
    """'due' | 'resume' | 'missed' | 'look' | 'skip'."""
    st = entry.get("state")
    if st == "processing" and entry.get("unclear"):        # given up, the user decides in the HQ. look() asks once per run
        return "look" if entry.get("container_id") and now - (slot_ts(entry) or 0) < CONTAINER_S else "skip"
    if st == "processing" and entry.get("container_id"):
        return "resume"
    sts = slot_ts(entry)
    if st != "queued" or sts is None:
        return "skip"
    d = sts - now
    if d < -LATE_S:
        return "missed"
    return "due" if d <= AHEAD_S else "skip"


# ---------- Instagram Graph ----------
class Graph:
    def __init__(self, token=TOKEN):
        self.tok = token
        self.calls = 0
        self.base, self.uid, self.name = "", "", ""

    def _req(self, path, method="GET", **params):
        self.calls += 1
        if self.calls > MAX_CALLS:
            raise RuntimeError(f"API-Budget dieses Reels erschöpft ({MAX_CALLS} Aufrufe)")
        params["access_token"] = self.tok
        data = urllib.parse.urlencode(params)
        if method == "GET":
            req = urllib.request.Request(f"{self.base}/{path}?{data}")
        else:
            req = urllib.request.Request(f"{self.base}/{path}", data=data.encode(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            try:
                err = json.loads(text).get("error") or {}
            except (ValueError, AttributeError):
                err = {}
            later = e.code >= 500 or e.code == 429 or err.get("is_transient") or err.get("code") in (4, 17, 32, 613)
            raise (RuntimeError if later else Expired if err.get("code") == 190 else Rejected)(f"HTTP {e.code}: {scrub(text)[:400]}") from None      # cut after the token is out: half of it would not be found

    def get(self, path, **params):
        return self._req(path, **params)

    def post(self, path, **params):
        return self._req(path, method="POST", **params)

    def connect(self, want="", version=""):
        """IG-login tokens start with 'IG' (graph.instagram.com), Facebook-login tokens do not.
        want / version: account and API version of the entry. With several accounts and none named, nothing is guessed."""
        v = os.environ.get("IG_API_VERSION") or (version if re.fullmatch(r"v\d+\.\d+", str(version)) else API_VERSION)
        self.uid = os.environ.get("IG_USER_ID")
        if self.tok.startswith("IG"):
            self.base = f"https://graph.instagram.com/{v}"
            self.uid = self.uid or self.get("me", fields="user_id").get("user_id")
        else:
            self.base = f"https://graph.facebook.com/{v}"
            if not self.uid:
                pages = self.get("me/accounts", fields="instagram_business_account", limit="50").get("data", [])
                ids = [str(p["instagram_business_account"]["id"]) for p in pages if p.get("instagram_business_account")]
                if len(set(ids)) > 1 and not want:
                    raise Broken("Token sieht mehrere Instagram-Konten, der Eintrag nennt keins. Repo-Variable IG_USER_ID setzen. Nichts gepostet")
                self.uid = want if want in ids else next(iter(ids), None)
        if not self.uid:
            raise Broken("Instagram user id not found (set repo variable IG_USER_ID).")
        self.uid = str(self.uid)
        return self


def login(entry):
    """Connected for this entry, with the account's name in the log (dry run too)."""
    api = Graph().connect(str(entry.get("ig_user_id") or ""), str(entry.get("api_version") or ""))
    try:
        api.name = str(api.get(api.uid, fields="username").get("username") or "")
        name = "@" + (api.name or "?")
    except Exception as ex:  # noqa: BLE001  only for the log
        name = f"name not read ({ex})"
    log(f"{entry['tag']}: Instagram account {name}, id {api.uid}")
    return api


def right_account(entry, api):
    """The HQ planned this for one account (RV07-04): any other one gets nothing. The HQ knows the id of the Facebook login. An Instagram
    login may number the same account differently [not checked], so there the same name counts too (names are unique)."""
    want = str(entry.get("ig_user_id") or "")
    if want and want != str(api.uid) and not (str(api.tok).startswith("IG") and api.name and api.name == entry.get("ig_username")):
        raise (Unclear if entry.get("publish_sent") else Broken)(
            f"Falsches Instagram-Konto: geplant für {want}, GitHub ist angemeldet als {api.uid}. Token oder IG_USER_ID im Repo prüfen")


# ---------- GitHub (release assets, successor run) ----------
def gh(method, path, body=None):
    repo, tok = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", "")
    if not (repo and tok):
        raise RuntimeError("GITHUB_REPOSITORY / GITHUB_TOKEN missing")
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "reel-queue"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read().decode()
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise RuntimeError(scrub(f"GitHub {method} {path}: HTTP {e.code}")) from None


def start_successor():
    """Start this workflow again (GITHUB_TOKEN may do that for workflow_dispatch). dry_run defaults to true there."""
    ref = os.environ.get("GITHUB_REF_NAME") or "main"
    if gh("POST", "actions/workflows/publish.yml/dispatches", {"ref": ref, "inputs": {"dry_run": "false"}}) is None:
        raise RuntimeError("publish.yml not found")


def ours(rel):
    """Did the HQ put this release here? The repo may hold others (RV07-13)."""
    return str(rel.get("tag_name") or "").startswith("q-") and MARK in str(rel.get("body") or "")


def delete_release(tag):
    """Release + tag, each only if it exists (DELETE on a missing ref answers 422, not 404), and only one of the queue."""
    q = urllib.parse.quote(tag)
    rel = gh("GET", f"releases/tags/{q}")
    if not tag.startswith("q-") or rel and not ours(rel):
        log(f"{tag}: not a release of the queue, left alone")
        return
    if rel:
        gh("DELETE", f"releases/{rel['id']}")
    if gh("GET", f"git/ref/tags/{q}"):
        gh("DELETE", f"git/refs/tags/{q}")


# ---------- queue files + git ----------
def load_entries():
    out = []
    for f in sorted(QUEUE.glob("*.json")):
        try:
            e = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            e = None
        if isinstance(e, dict) and e.get("tag") == f.stem:
            out.append(e)
        else:                                  # one broken file must not end the run for the others
            log(f"{f.name}: unreadable, skipped")
    return out


def _git(*args):
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=GIT_S)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 1, "", "timeout")


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_save(entry, msg):
    """Write the entry and push it. Must succeed before media_publish (double-publish guard)."""
    entry["updated_at"] = _iso(time.time())
    _push(QUEUE / f"{entry['tag']}.json", entry, msg)


def _push(f, data, msg, tries=4):
    """On failure the checkout goes back to the remote state: no unpushed commit may travel with a later push."""
    f.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    try:
        if _git("add", str(f)).returncode or _git("commit", "-q", "-m", msg).returncode:
            raise RuntimeError("git commit failed")
        for i in range(tries):
            if _git("push", "-q").returncode == 0:
                return
            if _git("fetch", "-q").returncode == 0 and _git("rebase", "-q", "@{u}").returncode != 0:
                _git("rebase", "--abort")
                raise Moved(f"{f.stem}: changed on GitHub meanwhile")
            time.sleep(5 * (i + 1))
        raise RuntimeError(f"git push failed {tries} times")
    except Exception:
        _git("reset", "-q", "--hard", "@{u}")
        raise


def pull():
    for i in range(3):
        if _git("fetch", "-q").returncode == 0 and _git("reset", "-q", "--hard", "@{u}").returncode == 0:
            return True
        time.sleep(5 * (i + 1))
    return False


def reload_entry(tag):
    """Fresh copy from the remote (the HQ may have cancelled or changed it while we slept). No copy, no post."""
    if not pull():
        raise RuntimeError("Warteschlange vor dem Posten nicht lesbar, nichts gepostet")
    return next((e for e in load_entries() if e["tag"] == tag), None)


def read_status():
    try:
        st = json.loads((QUEUE.parent / STATUS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return st if isinstance(st, dict) and isinstance(st.get("seen", {}), dict) else {}


def save_status(kind=None, expires=None, push=_push, now=time.time):
    """status.json for the HQ: which entries a run has read, and what will stop them all. kind: a key of STOPPED |
    "" = all right | None = not known now, what was found last stays. -> False: not written, the caller tries again later.
    Trouble in here never stops a post, and none waits for it: near a slot only what stops every post is written."""
    try:
        old, t, entries = read_status(), now(), load_entries()
        if not kind and any(classify(e, t) in ("due", "resume") and -LATE_S <= (slot_ts(e) or 0) - t < CALM_S for e in entries):
            return False
        new = dict(old, seen={e["tag"]: e.get("queued_at") for e in entries if e.get("state") == "queued"})
        if kind is not None:
            new.update(kind=kind, since="" if not kind else old.get("since") if kind == old.get("kind") else _iso(t))
        if expires is not None:
            new["token_expires"] = expires
        if new == old and 0 <= t - _iso_ts(old.get("at")) < STATUS_S:
            return True
        push(QUEUE.parent / STATUS, dict(new, at=_iso(t)), "status", tries=2)
        return True
    except Exception as ex:  # noqa: BLE001
        log(f"status not saved ({ex})")
        return False


# ---------- one entry ----------
def _norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def mp4_seconds(fh, until):
    """Length from the header of an mp4 stream, None when it does not say."""
    while True:
        h = fh.read(8)
        if len(h) < 8:
            return None
        size, kind = int.from_bytes(h[:4], "big") - 8, h[4:8]
        if size == -7:                                     # 64 bit size follows
            size = int.from_bytes(fh.read(8), "big") - 16
        if size < 0:
            return None
        if kind == b"moov":
            m = fh.read(min(size, 50 << 20))
            i = m.find(b"mvhd")
            at, n = (i + 24, 8) if i >= 0 and m[i + 4:i + 5] == b"\1" else (i + 16, 4)
            if i < 0 or len(m) < at + 4 + n:
                return None
            scale, dur = int.from_bytes(m[at:at + 4], "big"), int.from_bytes(m[at + 4:at + 4 + n], "big")
            return dur / scale if scale and 0 < dur < 256 ** n - 1 else None
        while size > 0:
            got = len(fh.read(min(size, 1 << 20)))
            if not got or time.time() > until:
                return None
            size -= got


_LENGTH = {}


def video_seconds(key, url):
    if key not in _LENGTH:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "reel-queue"}), timeout=30) as r:
                got = mp4_seconds(r, time.time() + 90)
        except Exception as ex:  # noqa: BLE001
            log(f"length of a video not read ({type(ex).__name__})")
            got = None
        if not got:
            return None
        _LENGTH[key] = got
    return _LENGTH[key]


def other_reel(entry, media):
    """Same text, but certainly another video (RV07-10)? Only a clearly different length says so. Not to be told = no: then nothing is posted."""
    if not (media.get("media_url") and entry.get("video_url")):
        return False
    a = video_seconds((entry.get("tag"), entry.get("queued_at")), entry["video_url"])
    b = a and video_seconds(media.get("id"), media["media_url"])
    return bool(a and b) and abs(a - b) > SAME_S


def find_recent(api, entry):
    """Media with the same caption posted since the entry was queued (local path or an earlier run), without other Reels."""
    since = entry.get("queued_at") or ""
    taken = {e.get("media_id") for e in load_entries() if e.get("tag") != entry.get("tag")}   # another reel, same text
    res = api.get(f"{api.uid}/media", fields="id,caption,permalink,timestamp,media_url", limit="20")
    for m in res.get("data") or []:
        ts = str(m.get("timestamp") or "")
        if str(m.get("id")) not in taken and _norm(m.get("caption")) == _norm(entry.get("caption")) and (not since or _iso_ts(ts) >= _iso_ts(since) - 60) \
                and not other_reel(entry, m):
            return m
    return None


def _iso_ts(s):
    s = str(s or "").replace("Z", "+00:00")
    if re.search(r"[+-]\d{4}$", s):
        s = s[:-2] + ":" + s[-2:]
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return 0.0
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def wait_container(api, cid, sleep, polls=POLL_N):
    sc, detail = "", ""
    for i in range(polls):
        st = api.get(cid, fields="status_code,status")
        sc, detail = str(st.get("status_code") or "").upper(), str(st.get("status") or "")
        if sc in ("FINISHED", "PUBLISHED", "ERROR", "EXPIRED"):
            break
        if i + 1 < polls:
            sleep(POLL_S)
    return sc or "IN_PROGRESS", detail


def finish(entry, media, save, dry):
    entry.update(state="published", media_id=str(media.get("id") or ""), permalink=str(media.get("permalink") or ""),
                 published_at=str(media.get("timestamp") or ""), error="")
    entry.pop("unclear", None)
    if dry:
        return entry
    save(entry, f"published {entry['tag']}")
    try:
        delete_release(entry["tag"])
    except Exception as e:  # noqa: BLE001  the 48 h cleanup catches it
        log(f"{entry['tag']}: release not deleted ({e})")
    return entry


def process(entry, api, save, now=time.time, sleep=time.sleep, dry=False, reload=None):
    """Post one entry. Broken = nothing was posted, give up. Moved = read again. Any other exception: unclear or
    network trouble, the caller leaves the entry on GitHub as it is and tries again (a container that got through
    is found as PUBLISHED then)."""
    tag = entry["tag"]
    if entry.get("state") == "queued":
        wait = (slot_ts(entry) or 0) - now()
        if wait > 0 and not dry:
            log(f"{tag}: sleep {int(wait)} s until the slot")
            sleep(wait)
        if reload and not dry:
            fresh = reload(tag)
            if not fresh or fresh.get("state") != "queued" or (slot_ts(fresh) or 0) - now() > 120:
                raise Moved(f"{tag}: cancelled or moved meanwhile")
            entry.clear()                    # same object: the caller sees what was really used
            entry.update(fresh)
        right_account(entry, api)
        params = {"media_type": "REELS", "video_url": entry["video_url"], "caption": entry.get("caption") or "",
                  "share_to_feed": "true" if entry.get("share_to_feed", True) else "false"}
        if entry.get("collaborators"):
            params["collaborators"] = ",".join(entry["collaborators"][:3])
        if entry.get("thumb_offset") not in (None, ""):
            params["thumb_offset"] = str(max(0, int(entry["thumb_offset"])))
        try:
            cid = str(api.post(f"{api.uid}/media", **params).get("id") or "")
        except Rejected as ex:
            raise Broken(str(ex)) from ex
        if not cid:
            raise Broken("Instagram returned no container id")
        entry.update(state="processing", container_id=cid)
        if not dry:
            save(entry, f"processing {tag}")
        log(f"{tag}: container {cid}")
    right_account(entry, api)
    cid = entry["container_id"]
    asked = bool(entry.get("publish_sent"))    # an earlier try asked Instagram to post this container and got no answer: it may be
                                               # out, so nothing below may say "error, nothing posted" (the user would plan it again)
    late = now() > (slot_ts(entry) or 0) + LATE_S           # nothing goes out any more: one look, the others are waiting
    sc, detail = wait_container(api, cid, sleep, 1 if late else POLL_N)
    log(f"{tag}: container {cid} {sc}")
    if sc == "PUBLISHED":
        hit = find_recent(api, entry)
        if not hit:
            raise RuntimeError(f"Container {cid} is PUBLISHED, but the post is not among the recent media")
        return finish(entry, hit, save, dry)
    if sc != "FINISHED":
        raise (Unclear if asked else Broken)(f"Container {cid}: {sc} {detail[:200]}")
    hit = find_recent(api, entry)
    if hit and asked:
        return finish(entry, hit, save, dry)
    if hit:                                    # not from this container: another Reel, or this one posted from the PC
        raise Broken(f"Gleiche Beschreibung ist schon gepostet ({hit.get('permalink') or hit.get('id')}), bitte prüfen. Dieses Reel wurde nicht gepostet")
    if dry:
        log(f"{tag}: DRY RUN, container FINISHED, media_publish skipped")
        return entry
    fresh = reload(tag) if reload else entry
    if not fresh or fresh.get("container_id") != cid:
        raise Moved(f"{tag}: taken out of the queue meanwhile")
    if now() > (slot_ts(entry) or 0) + LATE_S:
        raise (Unclear if asked else Broken)("Zu spät (Slot + 30 min vorbei), unklar, ob gepostet" if asked else "Zu spät (Slot + 30 min vorbei), nichts gepostet")
    if not asked:                              # on GitHub before the call: a successor run knows it too. Not saved, no post
        entry["publish_sent"] = _iso(now())
        save(entry, f"publishing {tag}")
        if now() > (slot_ts(entry) or 0) + LATE_S:          # git hung in between
            entry.pop("publish_sent")
            raise Broken("Zu spät (Slot + 30 min vorbei), nichts gepostet")
    try:
        mid = str(api.post(f"{api.uid}/media_publish", creation_id=cid).get("id") or "")
    except Rejected as ex:
        if str(api.get(cid, fields="status_code").get("status_code") or "").upper() == "PUBLISHED":
            raise RuntimeError(f"refused, but container {cid} is PUBLISHED") from None
        raise (Unclear if asked else Broken)(str(ex)) from ex
    if not mid:
        raise RuntimeError("media_publish returned no media id")
    info = {"id": mid}
    try:
        info.update(api.get(mid, fields="permalink,timestamp"))
    except Exception as e:  # noqa: BLE001  posted anyway; the HQ fills the link from its insights
        log(f"{tag}: permalink not read ({e})")
    return finish(entry, info, save, dry)


def look(entry, api, save):
    """An entry given up as unclear: has it turned up on Instagram? One question per run, it never fails and never posts."""
    if str(api.get(entry["container_id"], fields="status_code").get("status_code") or "").upper() == "PUBLISHED":
        hit = find_recent(api, entry)
        if hit:
            finish(entry, hit, save, False)


def token_expiry(api):
    """ISO time at which the token ends, "" = never, or not asked (Instagram login: debug_token does not know it [research/R01]).
    None = no answer now, the date found last stays. The date is no secret."""
    if api.tok.startswith("IG"):
        return ""
    try:
        exp = int((api.get("debug_token", input_token=api.tok).get("data") or {}).get("expires_at") or 0)
    except Exception as ex:  # noqa: BLE001
        log(f"end of the token not read ({ex})")
        return None
    return _iso(exp) if exp else ""


def check_token(note=None):
    """Once at the start of a real run: with an expired token every planned reel would be missed. The run fails now
    (GitHub sends a mail) and the queue stays as it is. Any other trouble here is left to the tries at the slot.
    note: what is wrong goes to status.json too, so the HQ shows it days before the slot (RV07-07). -> what note() has to be told: (kind, expires)."""
    queued = [e for e in load_entries() if e.get("state") == "queued"]
    if not queued:
        return ()
    if not TOKEN:
        return ("notoken",)
    try:
        for e in {str(e.get("ig_user_id") or ""): e for e in queued}.values():      # one, unless planned for several accounts
            api = Graph().connect(str(e.get("ig_user_id") or ""), str(e.get("api_version") or ""))
            if not api.calls:                  # IG_USER_ID is set, nothing was asked yet
                api.get("me", fields="id")
            if note:
                if api.tok.startswith("IG"):
                    api.name = str(api.get(api.uid, fields="username").get("username") or "")
                right_account(e, api)
        if note:
            return ("", token_expiry(api))
    except Expired:
        if note:
            note("token")
        msg = "Instagram refuses IG_TOKEN (expired or invalid). Put a new token into the secret IG_TOKEN, then run this workflow again. Nothing was posted or changed."
        log(f"::error::{msg}")
        raise SystemExit(f"failed: {msg}") from None
    except Broken as ex:
        log(f"account: {ex}")
        return ("account",)
    except Exception as ex:  # noqa: BLE001
        log(f"token not checked ({ex})")
    return ()


def give_up(entry, ex, save):
    """Noted in the entry, so the next runs do not take it up and fail over it every time (RV07-14). Its state stays: the HQ asks the user."""
    entry["unclear"] = scrub(ex)[:300]
    try:
        save(entry, f"unclear {entry['tag']}")
    except Exception as ex2:  # noqa: BLE001
        log(f"{entry['tag']}: unclear not saved ({scrub(ex2)})")


def run_watch(api=None, save=git_save, now=time.time, sleep=time.sleep, reload=reload_entry, refresh=pull,
              successor=start_successor, note=None):
    """Real run: post every due entry, wait for the slots of the next CHAIN_S, hand over after WATCH_S. note: save_status."""
    before = read_status() if note else {}     # what the last run knew: the reason for a slot missed since
    say = check_token(note) if api is None else ()
    seen, looked = set(), set()
    end, done = now() + WATCH_S, 0
    failed, tries, hold, why = [], {}, {}, {}         # by (tag, queued_at): a reel planned again is a new one
    while True:
        if not refresh():
            log("queue not refreshed")
        t = now()
        work, ahead, asks, entries = [], [], [], load_entries()
        new = {(e.get("tag"), e.get("queued_at")) for e in entries if e.get("state") == "queued"} - seen
        if note and (new or say):              # also what is planned while this run waits: the HQ wants to know that it was read
            if note(*say):
                seen, say = seen | new, ()
            entries = load_entries()           # its push may have brought changes of the HQ
        for e in entries:
            key = (e.get("tag"), e.get("queued_at"))
            c, left = classify(e, t), (slot_ts(e) or 0) - t
            if key in failed and not (c == "missed" and key in why):
                if key in why:               # stay until the slot is missed, to note the real reason and not "no run"
                    ahead.append(max(0, left + LATE_S) + 1)
                continue
            if c == "missed":
                known = why.pop(key, "") or (
                    STOPPED.get(before.get("kind"), "") if e.get("queued_at") and (before.get("seen") or {}).get(e["tag"]) == e["queued_at"]
                    and _iso_ts(before.get("since")) <= (slot_ts(e) or 0) + LATE_S else "")
                e.update(state="missed", error=f"Nichts gepostet bis Slot + 30 min: {known}" if known else "Kein Lauf bis Slot + 30 min, nichts gepostet")
                log(f"{e['tag']}: missed")
                try:
                    save(e, f"missed {e['tag']}")
                except Moved:
                    pass
                except Exception as ex:  # noqa: BLE001
                    log(f"{e['tag']}: missed state not saved ({scrub(ex)})")
                    failed.append(key)
                    continue
                ahead = None                 # the save may have pulled in changes: read everything again
                break
            elif c == "look":
                if key not in looked:
                    asks.append((key, e))
            elif c in ("due", "resume") and hold.get(key, 0) > t:
                ahead.append(hold[key] - t)
            elif c == "resume" or (c == "due" and left <= STEP_S):
                work.append((slot_ts(e) or 0, key, e))
            elif e.get("state") == "queued" and 0 < left <= CHAIN_S:
                ahead.append(left)
        if ahead is None:
            continue
        if work:
            _, key, e = min(work, key=lambda x: (x[0] < t - LATE_S, x[0]))       # one that hangs since its slot goes last
            try:
                try:
                    if not TOKEN and api is None:
                        raise Broken("IG_TOKEN secret is missing.")
                    g = api or login(e)
                except Broken as ex:
                    if e.get("publish_sent"):       # asked in an earlier run: it may be out, so this is no "nothing posted"
                        raise Unclear(str(ex)) from None
                    raise
                process(e, g, save, now=now, sleep=sleep, reload=reload)
                done += 1
            except Moved as ex:
                log(ex)
            except Broken as ex:
                failed.append(key)
                log(f"{e['tag']}: ERROR {ex}")
                e.update(state="error", error=scrub(ex)[:400])
                try:
                    save(e, f"error {e['tag']}")
                except Exception as ex2:  # noqa: BLE001
                    log(f"{e['tag']}: error state not saved ({scrub(ex2)})")
                if note and isinstance(ex.__cause__, Expired):      # after the entry: its push must not hide a change of the HQ
                    note("token")
            except Unclear as ex:
                failed.append(key)
                log(f"{e['tag']}: unclear whether posted ({ex})")
                give_up(e, ex, save)
            except Exception as ex:  # noqa: BLE001  unclear: never write error here, the post may be out
                tries[key] = tries.get(key, 0) + 1
                hold[key] = now() + RETRY_S
                if e.get("state") == "queued":
                    why[key] = scrub(ex)[:300]
                log(f"{e['tag']}: try {tries[key]} of {TRIES} failed ({scrub(ex)[:400]})")
                end_of_slot = (slot_ts(e) or 0) + LATE_S
                if tries[key] >= TRIES and e.get("publish_sent") and now() <= end_of_slot:
                    hold[key] = end_of_slot + 1        # one last look then, in this run: the next one would fail over it again
                elif tries[key] >= TRIES:
                    failed.append(key)
                    if e.get("publish_sent"):
                        give_up(e, ex, save)
                if note and isinstance(ex, Expired):
                    note("token")
            continue
        if asks and (TOKEN or api):
            key, e = asks[0]
            looked.add(key)
            try:
                look(e, api or login(e), save)
            except Exception as ex:  # noqa: BLE001
                log(f"{e['tag']}: still unclear ({ex})")
            continue
        if not ahead:
            log(f"nothing left in the next {CHAIN_S // 3600} h, {done} handled")
            break
        if t >= end:
            log("handing over to a successor run")
            for i in range(3):
                try:
                    successor()
                    break
                except Exception as ex:  # noqa: BLE001
                    log(f"successor not started ({scrub(ex)})")
                    sleep(20 * (i + 1))
            else:
                failed.append(("Folgelauf", ""))
            break
        sleep(max(1, min(STEP_S, min(ahead), end - t)))
    if failed:
        raise SystemExit("failed: " + ", ".join(str(k[0]) for k in failed))
    return done


def run_dry(only="", api=None, save=git_save, now=time.time, sleep=time.sleep):
    """One pass, never posts, never writes. only = this tag, whatever its slot."""
    work = [e for e in load_entries() if (e.get("tag") == only and e.get("state") in ("queued", "processing") if only
                                          else classify(e, now()) in ("due", "resume"))]
    if not work:
        log("nothing due")
        return 0
    failed = []
    for e in work:
        try:
            process(e, api or login(e), save, now=now, sleep=sleep, dry=True)
        except Exception as ex:  # noqa: BLE001
            log(f"{e['tag']}: ERROR {scrub(ex)[:400]}")
            failed.append(e["tag"])
    if failed:
        raise SystemExit("failed: " + ", ".join(failed))
    return len(work)


def run_cleanup(now=time.time):
    """Delete release assets of the queue older than 48 h, whatever the state, except a queued entry that can still be posted."""
    keep = {e.get("tag") for e in load_entries()
            if e.get("state") == "queued" and (slot_ts(e) or 0) > now() - 2 * LATE_S}
    n = 0
    for rel in gh("GET", "releases?per_page=100") or []:
        tag = rel.get("tag_name", "")
        if tag in keep or not ours(rel):
            continue
        assets = rel.get("assets") or []
        old = [a for a in assets if now() - _iso_ts(a.get("created_at")) > ASSET_MAX_AGE_S]
        for a in old:
            gh("DELETE", f"releases/assets/{a['id']}")
            n += 1
        if len(old) == len(assets) and now() - _iso_ts(rel.get("published_at") or rel.get("created_at")) > ASSET_MAX_AGE_S:
            delete_release(tag)
    log(f"cleanup: {n} old assets deleted")
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["publish", "cleanup"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    if a.cmd == "cleanup":
        run_cleanup()
        return
    dry = a.dry_run or os.environ.get("DRY_RUN", "").lower() == "true"
    only = (a.only or os.environ.get("ONLY", "")).strip()
    if only and not re.fullmatch(r"[A-Za-z0-9._-]+", only):
        sys.exit("bad tag")
    if dry:
        run_dry(only=only)
    else:
        run_watch(note=save_status)


if __name__ == "__main__":
    main()
