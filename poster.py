"""
Cloud poster for GitHub Actions.
Reads schedule*.csv (columns: image, when, caption), and publishes every post that is due
to Instagram. Remembers what it already posted in state.json.
"""
import csv, glob, json, os, sys, time
import datetime as dt
from urllib.parse import quote
from zoneinfo import ZoneInfo
import requests

GRAPH = "https://graph.facebook.com/v21.0"
TZ = ZoneInfo(os.environ.get("POST_TZ", "Asia/Kolkata"))
LATE = int(os.environ.get("LATE_MINUTES", "10080"))     # never skip a post unless it is over 7 days late
GAP = int(os.environ.get("MIN_GAP_MINUTES", "90"))      # wait this long between catch-up posts
QUIET_START = int(os.environ.get("QUIET_START_HOUR", "0"))  # no late-night catch-up posts
QUIET_END = int(os.environ.get("QUIET_END_HOUR", "7"))
TOKEN = os.environ.get("IG_TOKEN", "").strip()
REPO = os.environ.get("GITHUB_REPOSITORY", "")
BRANCH = os.environ.get("BRANCH", "main")
FORCE = os.environ.get("FORCE_NOW", "").lower() in ("1", "true", "yes")
STATE = "state.json"


def api(method, path, **params):
    if method == "GET":
        r = requests.get(f"{GRAPH}/{path}", params=params, timeout=60)
    else:
        r = requests.post(f"{GRAPH}/{path}", data=params, timeout=60)
    try:
        j = r.json()
    except Exception:
        raise RuntimeError(f"Bad response: {r.text[:200]}")
    if r.status_code >= 400 or "error" in j:
        raise RuntimeError(j.get("error", {}).get("message", r.text[:200]))
    return j


def credentials():
    """Returns (instagram_id, username, token_to_use)."""
    try:
        j = api("GET", "me/accounts", fields="name,access_token,instagram_business_account{id,username}",
                access_token=TOKEN)
        for p in j.get("data", []):
            ig = p.get("instagram_business_account")
            if ig:
                return ig["id"], ig.get("username", ""), p.get("access_token", TOKEN)
    except Exception as e:
        print(f"(me/accounts did not work: {e}) trying as a Page token...")
    j = api("GET", "me", fields="instagram_business_account{id,username}", access_token=TOKEN)
    ig = j.get("instagram_business_account")
    if ig:
        return ig["id"], ig.get("username", ""), TOKEN
    raise RuntimeError("No Instagram account is linked to this token. Check the token and the Page link.")


def load_state():
    try:
        s = json.load(open(STATE, encoding="utf-8"))
    except Exception:
        s = {}
    for k in ("posted", "missed", "fail"):
        s.setdefault(k, {})
    return s


def save_state(s):
    json.dump(s, open(STATE, "w", encoding="utf-8"), indent=1, ensure_ascii=False)


def read_rows():
    rows = []
    for f in sorted(glob.glob("schedule*.csv")):
        with open(f, encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                r = {k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
                if not r.get("image") or not r.get("when"):
                    continue
                r["dt"] = dt.datetime.strptime(r["when"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
                r["key"] = f"{r['image']}|{r['when']}"
                rows.append(r)
    rows.sort(key=lambda r: r["dt"])
    return rows


def last_post_time(state):
    times = []
    for v in state["posted"].values():
        try:
            times.append(dt.datetime.strptime(v["at"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ))
        except Exception:
            pass
    return max(times) if times else None


def image_url(name):
    for path in (name, f"images/{name}"):
        if os.path.exists(path):
            return f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/{quote(path)}"
    raise RuntimeError(f"Image file {name} was not found in the repository.")


def publish(row, ig_id, token):
    url = image_url(row["image"])
    h = requests.head(url, timeout=30, allow_redirects=True)
    if h.status_code != 200:
        raise RuntimeError(f"Image link not reachable yet ({h.status_code}). Is the repository public? {url}")
    c = api("POST", f"{ig_id}/media", image_url=url, caption=row["caption"], access_token=token)
    cid = c["id"]
    for _ in range(25):
        st = api("GET", cid, fields="status_code", access_token=token).get("status_code")
        if st == "FINISHED":
            break
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram could not process the image ({st}).")
        time.sleep(3)
    return api("POST", f"{ig_id}/media_publish", creation_id=cid, access_token=token)["id"]


def main():
    if not TOKEN:
        print("ERROR: the IG_TOKEN secret is missing."); return 1
    state, rows = load_state(), read_rows()
    now = dt.datetime.now(TZ)
    print(f"Now (India time): {now:%Y-%m-%d %H:%M}   rows: {len(rows)}")

    todo = []
    for r in rows:
        k = r["key"]
        if k in state["posted"] or k in state["missed"]:
            continue
        if state["fail"].get(k, {}).get("n", 0) >= 3:
            continue
        if FORCE:
            todo.append(r); break           # test mode: only the next pending post, right now
        if r["dt"] > now:
            continue
        if (now - r["dt"]).total_seconds() > LATE * 60:
            state["missed"][k] = {"at": f"{now:%Y-%m-%d %H:%M}"}
            print(f"MISSED (too late): {k}")
            continue
        todo.append(r)
    save_state(state)

    if not todo:
        print("Nothing due right now."); return 0

    if not FORCE and QUIET_START <= now.hour < QUIET_END:
        print(f"{len(todo)} post(s) due, but it is quiet hours ({QUIET_START}:00-{QUIET_END}:00). Posting after {QUIET_END}:00.")
        return 0

    if not FORCE:
        # catch-up mode: at most one post per run, and keep a gap so late posts don't arrive in a burst
        last = last_post_time(state)
        if last and (now - last).total_seconds() < GAP * 60:
            print(f"{len(todo)} post(s) due, waiting for the {GAP}-minute gap since the last post.")
            return 0
        todo = todo[:1]

    ig_id, user, token = credentials()
    print(f"Connected to @{user}")
    errors = 0
    for r in todo:
        k = r["key"]
        try:
            mid = publish(r, ig_id, token)
            state["posted"][k] = {"media_id": mid, "at": f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M}"}
            state["fail"].pop(k, None)
            print(f"POSTED {k} -> {mid}")
        except Exception as e:
            errors += 1
            f = state["fail"].setdefault(k, {"n": 0})
            f["n"] += 1; f["msg"] = str(e)[:300]
            print(f"FAILED {k}: {e}")
        save_state(state)
        time.sleep(10)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
