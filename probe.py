"""Step 0 probe: does Instagram accept a GitHub-hosted video_url?

For each URL given: follow redirects (record chain, final content-type, size), then create a
REELS container with video_url and poll status_code for up to 5 min.
NEVER publishes: this file has no publish call at all. Unpublished containers expire on their own.
Stdlib only. Token comes from env IG_TOKEN (GitHub secret) and is never printed.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_VERSION = os.environ.get("IG_API_VERSION", "v25.0")
TOKEN = (os.environ.get("IG_TOKEN") or "").strip()
POLL_S = 20          # 15 polls per URL max; shared 200 calls/h budget with ig-collector
POLL_MAX_S = 300


def scrub(text):
    text = str(text)
    if TOKEN:
        text = text.replace(TOKEN, "***")
    return re.sub(r"access_token=[^&\s\"']+", "access_token=***", text)


class _Chain(urllib.request.HTTPRedirectHandler):
    def __init__(self):
        self.hops = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops.append(f"{code} -> {urllib.parse.urlsplit(newurl).netloc}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def inspect_url(url):
    """Redirect chain + final headers, as Meta's fetcher would roughly see them (range request, 1 byte)."""
    chain = _Chain()
    opener = urllib.request.build_opener(chain)
    req = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": "reel-queue-probe"})
    try:
        with opener.open(req, timeout=30) as r:
            size = r.headers.get("Content-Range", "").split("/")[-1] or r.headers.get("Content-Length", "")
            return {"status": r.status, "final_host": urllib.parse.urlsplit(r.url).netloc,
                    "content_type": r.headers.get("Content-Type", ""), "size": size,
                    "accept_ranges": r.headers.get("Accept-Ranges", ""), "redirects": chain.hops}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "error": str(e), "redirects": chain.hops}
    except Exception as e:  # noqa: BLE001
        return {"status": None, "error": str(e), "redirects": chain.hops}


def graph(base, path, method="GET", **params):
    params["access_token"] = TOKEN
    data = urllib.parse.urlencode(params).encode()
    if method == "GET":
        req = urllib.request.Request(f"{base}/{path}?{data.decode()}")
    else:
        req = urllib.request.Request(f"{base}/{path}", data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise RuntimeError(scrub(f"HTTP {e.code}: {body[:500]}")) from None


def resolve_account():
    """(api base, ig user id). IG-login tokens start with 'IG', Facebook-login tokens do not."""
    if TOKEN.startswith("IG"):
        base = f"https://graph.instagram.com/{API_VERSION}"
        uid = os.environ.get("IG_USER_ID") or graph(base, "me", fields="user_id").get("user_id")
    else:
        base = f"https://graph.facebook.com/{API_VERSION}"
        uid = os.environ.get("IG_USER_ID")
        if not uid:
            pages = graph(base, "me/accounts", fields="instagram_business_account").get("data", [])
            uid = next((p["instagram_business_account"]["id"] for p in pages
                        if p.get("instagram_business_account")), None)
    if not uid:
        raise RuntimeError("Instagram user id not found (set repo variable IG_USER_ID).")
    return base, str(uid)


def probe_container(base, uid, url):
    t0 = time.time()
    try:
        cid = graph(base, f"{uid}/media", method="POST", media_type="REELS", video_url=url,
                    share_to_feed="false", caption="probe, not published")["id"]
    except Exception as e:  # noqa: BLE001
        return {"container": None, "final_status": "CREATE_FAILED", "detail": scrub(e), "seconds": 0}
    last, detail = "", ""
    while time.time() - t0 < POLL_MAX_S:
        time.sleep(POLL_S)
        try:
            st = graph(base, cid, fields="status_code,status")
        except Exception as e:  # noqa: BLE001
            last, detail = "POLL_FAILED", scrub(e)
            continue
        last, detail = st.get("status_code", ""), st.get("status", "")
        if last in ("FINISHED", "ERROR", "EXPIRED"):
            break
    return {"container": cid, "final_status": last or "TIMEOUT", "detail": scrub(detail),
            "seconds": round(time.time() - t0)}


def main():
    urls = [(n, u.strip()) for n, u in (("release", os.environ.get("URL_RELEASE", "")),
                                         ("raw", os.environ.get("URL_RAW", "")),
                                         ("pages", os.environ.get("URL_PAGES", ""))) if u.strip()]
    if not TOKEN:
        sys.exit("IG_TOKEN secret is missing.")
    if not urls:
        sys.exit("No URL given.")
    base, uid = resolve_account()
    results = []
    for name, url in urls:
        r = {"variant": name, "url": url, "http": inspect_url(url)}
        r.update(probe_container(base, uid, url))
        results.append(r)
        print(scrub(json.dumps(r, ensure_ascii=False)))
    lines = ["## video_url probe (nothing published)", "",
             "| variant | final host | content-type | size | redirects | IG status | s | detail |",
             "|---|---|---|---|---|---|---|---|"]
    for r in results:
        h = r["http"]
        lines.append(f"| {r['variant']} | {h.get('final_host', '')} | {h.get('content_type', '')} | "
                     f"{h.get('size', '')} | {'; '.join(h.get('redirects', []))} | {r['final_status']} | "
                     f"{r['seconds']} | {str(r['detail'])[:200]} |")
    summary = scrub("\n".join(lines) + "\n")
    out = os.environ.get("GITHUB_STEP_SUMMARY")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(summary)
    with open("probe_result.json", "w", encoding="utf-8") as f:
        f.write(scrub(json.dumps(results, ensure_ascii=False, indent=1)))
    if not any(r["final_status"] == "FINISHED" for r in results):
        sys.exit("No variant reached FINISHED.")


if __name__ == "__main__":
    main()
