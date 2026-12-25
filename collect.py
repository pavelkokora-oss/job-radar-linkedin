"""LinkedIn guest job search, run on GitHub Actions.

Reads config.json (searches + title filters), queries LinkedIn's public jobs-guest
endpoints at a low pace, fetches the description for postings whose title passes
the filter, and writes out/latest.json (+ a dated copy). Stdlib only.

Politeness: one request at a time, 3-5 s between requests. On HTTP 429 it backs off
a few times; if LinkedIn keeps refusing, the run stops and saves what it has.
No proxies, no rotating addresses, no login.
"""
import datetime as dt
import html
import json
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
CFG = json.loads((HERE / "config.json").read_text())
SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/"
UA = "Mozilla/5.0 (compatible; job-radar/1.0)"
INC = re.compile(CFG["title_include"], re.I)
EXC = re.compile(CFG["title_exclude"], re.I)
WT = {"onsite": "1", "remote": "2", "hybrid": "3"}
SPAIN = re.compile(r"spain|españa|barcelona|madrid|valencia|m[aá]laga|sevilla|bilbao", re.I)


class Refused(Exception):
    pass


def fetch(url):
    delay = 20
    for attempt in range(4):
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return ""
            if e.code == 429 or e.code >= 500:
                time.sleep(delay + random.random() * 5)
                delay *= 2
                continue
            raise
    raise Refused(url)


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse_cards(page):
    out = []
    for chunk in page.split('data-entity-urn="urn:li:jobPosting:')[1:]:
        m = re.match(r"(\d+)", chunk)
        if not m:
            continue
        jid = m.group(1)
        g = lambda pat: (re.search(pat, chunk, re.I | re.S) or [None, ""])[1]
        title = clean(g(r'class="base-search-card__title"[^>]*>(.*?)</h3>'))
        if not title:
            continue
        out.append({
            "id": jid, "title": title,
            "company": clean(g(r'class="base-search-card__subtitle"[^>]*>(.*?)</h4>')),
            "location": clean(g(r'class="job-search-card__location"[^>]*>(.*?)</span>')),
            "date": g(r'class="job-search-card__listdate[^"]*"[^>]*datetime="([^"]+)"'),
            "url": f"https://www.linkedin.com/jobs/view/{jid}",
        })
    return out


def detail(jid):
    page = fetch(DETAIL_URL + jid)
    m = re.search(r'class="show-more-less-html__markup[^"]*"[^>]*>(.*?)</div>', page, re.S)
    text = clean(m.group(1)) if m else ""
    crit = dict(re.findall(r'job-criteria__subheader[^>]*>\s*(.*?)\s*</h3>.*?job-criteria__text[^>]*>\s*(.*?)\s*</span>',
                           page, re.S))
    crit = {clean(k): clean(v) for k, v in crit.items()}
    # offsite "Apply" button: the company's own careers page, wrapped in a LinkedIn redirect
    m = re.search(r'id="applyUrl"[^>]*>\s*<!--"(.*?)"-->', page, re.S)
    if m:
        raw = html.unescape(m.group(1))
        q = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        crit["apply_url"] = q.get("url", [raw])[0]
    if not page or re.search(r"closed-job|No longer accepting applications", page):
        crit["closed"] = "yes"
    return text[:4000], crit


def pause():
    time.sleep(8 + random.random() * 4)


def main():
    """Each run takes the next slice of searches (round robin, state in out/state.json),
    so LinkedIn sees ~25 slow requests per run instead of a burst. Results are merged
    with the previous latest.json and kept for 3 days."""
    out = HERE / "out"
    out.mkdir(exist_ok=True)
    state_f, latest_f = out / "state.json", out / "latest.json"
    state = json.loads(state_f.read_text()) if state_f.exists() else {"next": 0}
    prev = json.loads(latest_f.read_text()).get("jobs", []) if latest_f.exists() else []
    now = dt.datetime.now(dt.timezone.utc)
    jobs = {j["id"]: j for j in prev
            if j.get("first_seen", now.isoformat()) >= (now - dt.timedelta(days=3)).isoformat()}

    searches = CFG["searches"]
    n = int(CFG.get("searches_per_run", 8))
    i0 = state["next"] % len(searches)
    batch = [searches[(i0 + k) % len(searches)] for k in range(min(n, len(searches)))]
    tpr = f"r{int(CFG.get('jobage_days', 1)) * 86400}"
    health, stopped, done = {}, "", 0
    try:
        for s in batch:
            name = f"{s['q']}@{s['l']}" + (f" [{s['remote']}]" if s.get("remote") else "")
            got = 0
            for page in range(int(s.get("pages", 1))):
                p = {"keywords": s["q"], "location": s["l"], "f_TPR": tpr, "start": str(page * 10)}
                if s.get("remote") in WT:
                    p["f_WT"] = WT[s["remote"]]
                cards = parse_cards(fetch(SEARCH_URL + "?" + urllib.parse.urlencode(p)))
                pause()
                for c in cards:
                    j = jobs.setdefault(c["id"], {**c, "first_seen": now.isoformat(timespec="seconds"), "searches": []})
                    if name not in j["searches"]:
                        j["searches"].append(name)
                    if s.get("remote") == "remote":
                        j["remote"] = True  # found by a remote-only search
                got += len(cards)
                if len(cards) < 10:
                    break
            health[name] = got
            done += 1
        wanted = [j for j in jobs.values()
                  if "description" not in j and INC.search(j["title"]) and not EXC.search(j["title"])]
        # describe Spanish and remote postings first, newest first
        wanted.sort(key=lambda j: j.get("date") or "", reverse=True)
        wanted.sort(key=lambda j: not (SPAIN.search(j.get("location") or "") or j.get("remote")))
        for j in wanted[: int(CFG.get("max_details", 15))]:
            j["description"], j["criteria"] = detail(j["id"])
            pause()
        # a few ids from details_queue.txt per scheduled run, at the same slow pace
        qf, dfile = HERE / "details_queue.txt", out / "details.json"
        queue = [l.strip() for l in qf.read_text().splitlines() if l.strip()] if qf.exists() else []
        dd = json.loads(dfile.read_text()) if dfile.exists() else {}
        took = 0
        for jid in queue[: int(CFG.get("queue_per_run", 5))]:
            if jid not in dd:
                text, crit = detail(jid)
                dd[jid] = {"description": text, "criteria": crit}
                pause()
            took += 1
        qf.write_text("".join(x + "\n" for x in queue[took:]))
        dfile.write_text(json.dumps(dd, ensure_ascii=False, indent=1))
    except Refused as e:
        stopped = f"LinkedIn kept refusing (429) at {e}; saved what was collected"
    state["next"] = (i0 + max(done, 1)) % len(searches)  # a refused search is retried next run

    res = {"generated_utc": now.isoformat(timespec="seconds"), "jobage_days": CFG.get("jobage_days"),
           "stopped": stopped, "searches_this_run": health, "next_search": state["next"],
           "jobs": sorted(jobs.values(), key=lambda j: j.get("date") or "", reverse=True)}
    body = json.dumps(res, ensure_ascii=False, indent=1)
    latest_f.write_text(body)
    state_f.write_text(json.dumps(state))
    (out / f"{now:%Y-%m-%d_%H%M}.json").write_text(body)
    for old in sorted(out.glob("20*.json"))[:-20]:  # keep the last 20 runs
        old.unlink()
    print(f"searches={done}/{len(batch)} jobs_total={len(jobs)} with_details={sum('description' in j for j in jobs.values())} stopped={bool(stopped)}")
    return 0



def details_mode():
    """Fetch descriptions for job ids listed in details_queue.txt (max N per run), merge
    them into out/details.json and remove them from the queue. Same slow pace."""
    qf, out = HERE / "details_queue.txt", HERE / "out" / "details.json"
    queue = [l.strip() for l in qf.read_text().splitlines() if l.strip()] if qf.exists() else []
    done = json.loads(out.read_text()) if out.exists() else {}
    n = int(CFG.get("details_per_run", 45))
    took = 0
    try:
        for jid in queue[:n]:
            if jid not in done:
                text, crit = detail(jid)
                done[jid] = {"description": text, "criteria": crit}
                pause()
            took += 1
    except Refused:
        pass
    qf.write_text("".join(x + "\n" for x in queue[took:]))
    out.write_text(json.dumps(done, ensure_ascii=False, indent=1))
    print(f"details fetched={took} left={len(queue) - took} total={len(done)}")
    return 0


if __name__ == "__main__":
    sys.exit(details_mode() if "--details" in sys.argv else main())
