"""reel-queue: post queued Instagram Reels at their slot from GitHub Actions (laptop may be off). Task 16.

Queue: one JSON file per reel, queue/<tag>.json, written by the reel-kit HQ ("Planen").
States: queued -> processing (container id committed and pushed BEFORE media_publish) -> published | error | missed.
Stdlib only. IG token from env IG_TOKEN (repo secret), never printed (scrub). GITHUB_TOKEN only for release assets.

  python run_queue.py publish            due entries (hourly cron at :05)
  python run_queue.py publish --dry-run  create + poll the container, never media_publish, never writes the queue
  python run_queue.py cleanup            delete release assets older than 48 h (except a queued, still future slot)
Env for --only / --dry-run from workflow_dispatch: ONLY (tag), DRY_RUN ("true").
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

API_VERSION = os.environ.get("IG_API_VERSION", "v25.0")
TOKEN = (os.environ.get("IG_TOKEN") or "").strip()
QUEUE = Path(os.environ.get("QUEUE_DIR", "queue"))
AHEAD_S = 65 * 60          # hourly cron at :05: a run takes every slot up to the next run (+5 min for late starts)
LATE_S = 30 * 60           # Task 16: no run by slot + 30 min -> nothing posts (HQ lists it as missed)
POLL_S = 20
POLL_N = 30                # 10 min
MAX_CALLS = 90             # per run; 200 calls/h are shared with ig-collector
ASSET_MAX_AGE_S = 48 * 3600


def scrub(text):
    text = str(text)
    for t in (TOKEN, os.environ.get("GITHUB_TOKEN", "")):
        if t:
            text = text.replace(t, "***")
    return re.sub(r"access_token=[^&\s\"']+", "access_token=***", text)


def log(msg):
    print(scrub(msg), flush=True)


def slot_ts(entry):
    """Slot as epoch seconds. The HQ writes it with an explicit Berlin offset, e.g. 2026-12-20T18:30:00+01:00."""
    try:
        dt = datetime.fromisoformat(str(entry.get("slot") or ""))
    except ValueError:
        return None
    return dt.timestamp() if dt.tzinfo else None


def classify(entry, now):
    """'due' | 'resume' | 'missed' | 'skip'."""
    st = entry.get("state")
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
        self.base, self.uid = "", ""

    def _req(self, path, method="GET", **params):
        self.calls += 1
        if self.calls > MAX_CALLS:
            raise RuntimeError(f"API-Budget dieses Laufs erschöpft ({MAX_CALLS} Aufrufe)")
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
            raise RuntimeError(scrub(f"HTTP {e.code}: {e.read().decode(errors='replace')[:400]}")) from None

    def get(self, path, **params):
        return self._req(path, **params)

    def post(self, path, **params):
        return self._req(path, method="POST", **params)

    def connect(self):
        """IG-login tokens start with 'IG' (graph.instagram.com), Facebook-login tokens do not."""
        if self.tok.startswith("IG"):
            self.base = f"https://graph.instagram.com/{API_VERSION}"
            self.uid = os.environ.get("IG_USER_ID") or self.get("me", fields="user_id").get("user_id")
        else:
            self.base = f"https://graph.facebook.com/{API_VERSION}"
            self.uid = os.environ.get("IG_USER_ID")
            if not self.uid:
                pages = self.get("me/accounts", fields="instagram_business_account").get("data", [])
                self.uid = next((p["instagram_business_account"]["id"] for p in pages
                                 if p.get("instagram_business_account")), None)
        if not self.uid:
            raise RuntimeError("Instagram user id not found (set repo variable IG_USER_ID).")
        self.uid = str(self.uid)
        return self


# ---------- GitHub (release assets) ----------
def gh(method, path):
    repo, tok = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", "")
    if not (repo and tok):
        raise RuntimeError("GITHUB_REPOSITORY / GITHUB_TOKEN missing")
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/{path}", method=method,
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


def delete_release(tag):
    """Release + tag, each only if it exists (DELETE on a missing ref answers 422, not 404)."""
    q = urllib.parse.quote(tag)
    rel = gh("GET", f"releases/tags/{q}")
    if rel:
        gh("DELETE", f"releases/{rel['id']}")
    if gh("GET", f"git/ref/tags/{q}"):
        gh("DELETE", f"git/refs/tags/{q}")


# ---------- queue files + git ----------
def load_entries():
    out = []
    for f in sorted(QUEUE.glob("*.json")):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except ValueError:
            log(f"{f.name}: unreadable, skipped")
    return out


def _git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def git_save(entry, msg):
    """Write the entry and push it. Must succeed before media_publish (double-publish guard)."""
    f = QUEUE / f"{entry['tag']}.json"
    entry["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    f.write_text(json.dumps(entry, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    _git("add", str(f))
    _git("commit", "-q", "-m", msg)
    for _ in range(4):
        if _git("push", "-q").returncode == 0:
            return
        r = _git("pull", "--rebase", "-q")
        if r.returncode != 0:
            _git("rebase", "--abort")
            raise RuntimeError(scrub("git pull --rebase failed: " + (r.stderr or "")[-200:]))
    raise RuntimeError("git push failed 4 times")


def reload_entry(tag):
    """Fresh copy from the remote (the HQ may have cancelled or changed it while we slept)."""
    _git("pull", "--rebase", "-q")
    f = QUEUE / f"{tag}.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


# ---------- one entry ----------
def _norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def find_recent(api, entry):
    """Media with the same caption posted since the entry was queued (local path or an earlier run)."""
    since = entry.get("queued_at") or ""
    res = api.get(f"{api.uid}/media", fields="id,caption,permalink,timestamp", limit="20")
    for m in res.get("data") or []:
        ts = str(m.get("timestamp") or "")
        if _norm(m.get("caption")) == _norm(entry.get("caption")) and (not since or _iso_ts(ts) >= _iso_ts(since) - 60):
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


def wait_container(api, cid, sleep):
    sc, detail = "", ""
    for i in range(POLL_N):
        st = api.get(cid, fields="status_code,status")
        sc, detail = str(st.get("status_code") or "").upper(), str(st.get("status") or "")
        if sc in ("FINISHED", "PUBLISHED", "ERROR", "EXPIRED"):
            break
        if i + 1 < POLL_N:
            sleep(POLL_S)
    return sc or "IN_PROGRESS", detail


def finish(entry, media, save, dry):
    entry.update(state="published", media_id=str(media.get("id") or ""), permalink=str(media.get("permalink") or ""),
                 published_at=str(media.get("timestamp") or ""), error="")
    if dry:
        return entry
    save(entry, f"published {entry['tag']}")
    try:
        delete_release(entry["tag"])
    except Exception as e:  # noqa: BLE001  the 48 h cleanup catches it
        log(f"{entry['tag']}: release not deleted ({e})")
    return entry


def process(entry, api, save, now=time.time, sleep=time.sleep, dry=False, reload=None):
    tag = entry["tag"]
    if entry.get("state") == "queued":
        wait = (slot_ts(entry) or 0) - now()
        if wait > 0 and not dry:
            log(f"{tag}: sleep {int(wait)} s until the slot")
            sleep(wait)
        if reload and not dry:
            fresh = reload(tag)
            if not fresh or fresh.get("state") != "queued" or (slot_ts(fresh) or 0) - now() > 120:
                log(f"{tag}: cancelled or moved meanwhile, skipped")
                return fresh
            entry = fresh
        params = {"media_type": "REELS", "video_url": entry["video_url"], "caption": entry.get("caption") or "",
                  "share_to_feed": "true" if entry.get("share_to_feed", True) else "false"}
        if entry.get("collaborators"):
            params["collaborators"] = ",".join(entry["collaborators"][:3])
        if entry.get("thumb_offset") not in (None, ""):
            params["thumb_offset"] = str(max(0, int(entry["thumb_offset"])))
        cid = str(api.post(f"{api.uid}/media", **params).get("id") or "")
        if not cid:
            raise RuntimeError("Instagram returned no container id")
        entry.update(state="processing", container_id=cid)
        if not dry:
            save(entry, f"processing {tag}")
        log(f"{tag}: container {cid}")
    cid = entry["container_id"]
    sc, detail = wait_container(api, cid, sleep)
    log(f"{tag}: container {cid} {sc}")
    if sc == "PUBLISHED":
        hit = find_recent(api, entry)
        if not hit:
            raise RuntimeError(f"Container {cid} is PUBLISHED, but the post is not among the recent media")
        return finish(entry, hit, save, dry)
    if sc != "FINISHED":
        raise RuntimeError(f"Container {cid}: {sc} {detail[:200]}")
    hit = find_recent(api, entry)
    if hit:
        log(f"{tag}: same caption already posted ({hit.get('id')}), no second post")
        return finish(entry, hit, save, dry)
    if dry:
        log(f"{tag}: DRY RUN, container FINISHED, media_publish skipped")
        return entry
    mid = str(api.post(f"{api.uid}/media_publish", creation_id=cid).get("id") or "")
    if not mid:
        raise RuntimeError("media_publish returned no media id")
    info = {"id": mid}
    try:
        info.update(api.get(mid, fields="permalink,timestamp"))
    except Exception as e:  # noqa: BLE001  posted anyway; the HQ fills the link from its insights
        log(f"{tag}: permalink not read ({e})")
    return finish(entry, info, save, dry)


def run_publish(dry=False, only="", api=None, save=git_save, now=time.time, sleep=time.sleep, reload=reload_entry):
    entries = load_entries()
    t = now()
    work, failed = [], []
    for e in entries:
        if only:
            if e.get("tag") == only and e.get("state") in ("queued", "processing"):
                work.append(e)
            continue
        c = classify(e, t)
        if c == "missed":
            e.update(state="missed", error="Kein Lauf bis Slot + 30 min, nichts gepostet")
            if not dry:
                save(e, f"missed {e['tag']}")
            log(f"{e['tag']}: missed")
        elif c in ("due", "resume"):
            work.append(e)
    if not work:
        log("nothing due")
        return 0
    if not TOKEN and api is None:
        raise SystemExit("IG_TOKEN secret is missing.")
    api = api or Graph().connect()
    for e in sorted(work, key=lambda x: slot_ts(x) or 0):
        try:
            process(e, api, save, now=now, sleep=sleep, dry=dry, reload=None if only else reload)
        except Exception as ex:  # noqa: BLE001
            msg = scrub(ex)[:400]
            log(f"{e['tag']}: ERROR {msg}")
            failed.append(e["tag"])
            if not dry:
                e.update(state="error", error=msg)
                try:
                    save(e, f"error {e['tag']}")
                except Exception as ex2:  # noqa: BLE001
                    log(f"{e['tag']}: error state not saved ({scrub(ex2)})")
    log(f"API calls this run: {api.calls if hasattr(api, 'calls') else '?'}")
    if failed:
        raise SystemExit("failed: " + ", ".join(failed))
    return len(work)


def run_cleanup(now=time.time):
    """Delete release assets older than 48 h, whatever the state, except a queued entry whose slot is still ahead."""
    keep = {e.get("tag") for e in load_entries()
            if e.get("state") == "queued" and (slot_ts(e) or 0) > now()}
    n = 0
    for rel in gh("GET", "releases?per_page=100") or []:
        tag = rel.get("tag_name", "")
        if tag in keep:
            continue
        assets = rel.get("assets") or []
        old = [a for a in assets if now() - _iso_ts(a.get("created_at")) > ASSET_MAX_AGE_S]
        for a in old:
            gh("DELETE", f"releases/assets/{a['id']}")
            n += 1
        if len(old) == len(assets) and now() - _iso_ts(rel.get("created_at")) > ASSET_MAX_AGE_S:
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
    run_publish(dry=dry, only=only)


if __name__ == "__main__":
    main()
