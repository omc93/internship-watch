#!/usr/bin/env python3
"""Internship watcher.

Checks each company's own job system for internship postings, compares them
with what it has already seen, and sends new ones to your phone via ntfy.

Usage:
  python watch.py              normal run (sends alerts for new postings)
  python watch.py --test       send one test notification and exit
  python watch.py --only NAME  check only companies whose name contains NAME

Environment:
  NTFY_TOPIC   your private ntfy topic name (required for alerts)
  NTFY_SERVER  defaults to https://ntfy.sh
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import triage
from companies import COMPANIES

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(ROOT, "state")
SEEN_FILE = os.path.join(STATE_DIR, "seen.json")
RESOLVED_FILE = os.path.join(STATE_DIR, "resolved.json")
STATUS_FILE = os.path.join(ROOT, "STATUS.md")
ROWS_FILE = os.path.join(STATE_DIR, "status_rows.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
TIMEOUT = 25
# Which newly discovered postings become phone alerts:
#   today             employer-reported date is today (America/Chicago)
#   last_48_hours     employer-reported date is within 48 hours (date-only: today or yesterday)
#   newly_discovered  anything not seen before, whatever its date
# Postings with no usable date, unknown country, or an uncertain fit go to a
# separate review digest instead of being passed off as recent.
ALERT_MODE = os.environ.get("ALERT_MODE") or "today"
# Optional private list of requisition IDs you already handled (GitHub secret
# HANDLED_IDS, separated by commas or new lines). Never commit this to the repo.
HANDLED = {x.strip() for x in re.split(r"[,\n]", os.environ.get("HANDLED_IDS", "")) if x.strip()}
MAX_ENRICH_PER_RUN = 40
ALERTS_FILE = os.path.join(ROOT, "ALERTS.md")
REVIEW_FILE = os.path.join(ROOT, "REVIEW.md")
AUDIT_FILE = os.path.join(STATE_DIR, "alerts.jsonl")
MAX_ALERTS_PER_RUN = 20
NOTIFY_STATE_FILE = os.path.join(STATE_DIR, "notify.json")
# Companies whose drops must not be missed: urgent phone alert (breaks through Focus /
# Do Not Disturb when the ntfy app is allowed to), plus a GitHub issue that @mentions you
# (GitHub email + GitHub mobile push), plus email if ALERT_EMAIL is set.
# The list below is always on; the repository variable TOP_COMPANIES adds more names.
ALWAYS_TOP = """Firefly Aerospace, Lanteris Space Systems, Verkada, Redwood Materials, Agility Robotics,
Nextpower (formerly Nextracker), Charge Robotics, Nuro, Figure, Apptronik, Antora Energy, Pyka,
Sunday Robotics, 1X, Lucid Motors, Walt Disney Imagineering, Boeing, Archer Aviation, Persona AI,
Contoro Robotics, Physical Intelligence, Skyways, Terran Orbital, Span, Dusty Robotics, ALSO,
Turion Space, AST SpaceMobile, Onto Innovation, Astroscale US, RoboForce, AMP Robotics,
Waymo, Samara Aerospace, Antares, Deft AI, Valar Atomics, Umbra, Amca, Kodiak Robotics, Slate Auto, Astro Mechanica"""
TOP_COMPANIES = {c.strip() for c in (ALWAYS_TOP + "," + (os.environ.get("TOP_COMPANIES") or "")).split(",")
                 if c.strip()}
ALERT_EMAIL = (os.environ.get("ALERT_EMAIL") or "").strip()
REVIEW_DIGEST_HOURS = 6      # the low-priority review list is batched, so real alerts stand out
REDISCOVER_HOURS = 24
# Bump when search logic changes, so companies re-record silently instead of
# alerting on postings that were there all along.
SEARCH_VERSION = 3
# Per job system: bumping one re-records only that system's companies (silently).
KIND_VERSION = {"successfactors": 2, "taleo": 2}

INTERN_RE = re.compile(r"\b(intern|interns|internship|internships|co-?op|coop)\b", re.I)
EXCLUDE_RE = re.compile(r"\b(high school|internal|international|skillbridge)\b|"
                        r"\([mfwdx]/[mfwdx]/[mfwdx]\)|praktik|werkstudent|stagiaire", re.I)
# Locations clearly outside the US. Postings with no location, or a US/remote
# location, are kept.
NON_US = re.compile(
    r"\b(india|china|germany|deutschland|france|uk|united kingdom|england|"
    r"scotland|ireland|mexico|méxico|brazil|brasil|canada|ontario|quebec|"
    r"québec|british columbia|alberta|japan|korea|singapore|malaysia|"
    r"philippines|vietnam|thailand|indonesia|taiwan|australia|new zealand|"
    r"poland|czech|hungary|romania|slovakia|italy|italia|spain|españa|"
    r"portugal|netherlands|belgium|switzerland|austria|sweden|norway|"
    r"denmark|finland|israel|turkey|türkiye|saudi|uae|dubai|qatar|egypt|"
    r"morocco|south africa|argentina|chile|colombia|peru|costa rica|"
    r"bangalore|bengaluru|hyderabad|pune|chennai|shanghai|suzhou|beijing|"
    r"shenzhen|munich|münchen|berlin|stuttgart|toulouse|paris|hamburg|"
    r"bremen|madrid|getafe|montreal|montréal|toronto|mississauga|"
    r"querétaro|queretaro|monterrey|chihuahua|juarez|juárez|tijuana|"
    r"guadalajara|krakow|kraków|wroclaw|wrocław|rzeszow|rzeszów|"
    r"budapest|bucharest|bratislava|prague|brno|eindhoven|veldhoven)\b",
    re.I)

# Only engineering internships trigger alerts. A title must match ENG_RE and
# must not match NONENG_RE. Edit these lists to widen or narrow alerts.
ENG_RE = re.compile(
    r"engineer|engineering|\beng\b|mechanical|aerospace|aeronautic|astronaut|propulsion|structur|"
    r"manufactur|thermal|fluid|material|composite|additive|weld|machin|tooling|stress|dynamics|"
    r"aerodynamic|avionic|\bgnc\b|guidance|controls?\b|mechatronic|robotic|hardware|electrical|"
    r"electronics|\brf\b|systems|integration|\btest|validation|reliability|quality|industrial|"
    r"process|product development|r&d|research and development|design|\bcad\b|powertrain|battery|"
    r"vehicle|chassis|engine|spacecraft|satellite|rocket|launch|aircraft|flight|ground support|\bgse\b|"
    r"mission|payload|analysis|technical|maintenance|facilities|mining|hydraulic|calibration|"
    r"continuous improvement|lean|automation|\bm&p\b|metallurg|nuclear|energy|power",
    re.I)
NONENG_RE = re.compile(
    r"software|\bit\b|information technology|information systems|\bdata\b|analytics|cyber|security|"
    r"machine learning|\bml\b|\bai\b|artificial intelligence|computer science|developer|devops|web|"
    r"cloud|finance|financial|accounting|\bhr\b|human resource|people|(?<!emerging )talent|recruit|marketing|sales|"
    r"supply chain|procurement|purchasing|sourcing|logistics|legal|law|communications|public relations|"
    r"business|strategy|brand|interior design|graphic|\bux\b|\bui\b|user experience|product manage|"
    r"program manage|project manage|government relations|policy|customer experience|events|"
    r"executive|administrative|office|audit|tax|treasury|investor|real estate|ehs|health|safety|"
    r"environmental, health|mba|phd|doctor|firmware|embedded",
    re.I)
def is_engineering(t):
    return bool(ENG_RE.search(t)) and not NONENG_RE.search(t)


# ---------------------------------------------------------------- HTTP

def http(url, data=None, headers=None, method=None, as_json=True):
    h = {"User-Agent": UA, "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
         "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode() if not isinstance(data, bytes) else data
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    last = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                raw = r.read()
                text = raw.decode(r.headers.get_content_charset() or "utf-8", "replace")
                if as_json:
                    return json.loads(text)
                return text, r.geturl()
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404, 410, 422, 429):
                raise
            last = e
        except Exception as e:  # timeouts, resets
            last = e
        time.sleep(2)
    raise last


def clean(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def posting(pid, title, url, location="", posted="", **extra):
    """One job posting.

    id       stable requisition identity within (employer, job system)
    posted   employer-reported posting date, raw. Never an "updated" value.
    extra    optional: updated, country, aliases, detail, date_source
    """
    p = {"id": str(pid), "title": clean(title), "url": url,
         "location": clean(location), "posted": clean(str(posted or ""))}
    p.update({k: v for k, v in extra.items() if v})
    return p


# ---------------------------------------------------------------- job systems

import threading
_WD_LOCKS = {}
_WD_GUARD = threading.Lock()


class WorkdayBlocked(Exception):
    """Workday is rate-limiting this machine (HTTP 429). Not a fault of any one company."""


_WD = {"blocked": False, "requests": 0, "limited": 0, "deadline": None}
WD_GAP_SECONDS = 0.4          # pause after every Workday request, per Workday data centre
WD_FULL_SCAN_EVERY_HOURS = 24  # full keyword scan per company; other passes read only the newest jobs
WD_RECENT_PAGES = 8            # newest 160 jobs per pass; the daily keyword scan covers the rest
WD_TIME_BUDGET = 25 * 60       # stop retrying Workday after this many seconds in one run


def _workday_call(url, payload=None):
    """One request to a Workday site: one at a time per data centre, paced, with back-off.

    Workday sits behind a shared rate limit: from GitHub's machines roughly every other
    request is refused with 429 no matter how little this checker asks, and the same
    request succeeds a few seconds later. So a refused request is retried with growing
    pauses. A company that is still refused after that is marked "blocked" for this
    run (not broken), and after WD_TIME_BUDGET the rest of the run skips Workday.
    """
    import random
    if _WD["deadline"] is None:
        _WD["deadline"] = time.time() + WD_TIME_BUDGET
    host = urllib.parse.urlparse(url).netloc.split(".", 1)[-1]        # e.g. wd5.myworkdayjobs.com
    with _WD_GUARD:
        lock = _WD_LOCKS.setdefault(host, threading.Semaphore(1))
    maintenance = False
    for wait in (0, 4, 9, 18, 30, 45):
        # A machine whose address Workday refuses almost always will not recover within
        # this run; stop early and leave those companies to the fresh-machine retry pass.
        if _WD["requests"] >= 40 and _WD["limited"] > 0.85 * _WD["requests"]:
            _WD["blocked"] = True
        if _WD["blocked"] or time.time() > _WD["deadline"]:
            _WD["blocked"] = True
            raise WorkdayBlocked()
        time.sleep(wait + (random.uniform(0, wait / 3) if wait else 0))
        with lock:
            try:
                _WD["requests"] += 1
                result = http(url, payload)
                time.sleep(WD_GAP_SECONDS)
                return result
            except json.JSONDecodeError:
                maintenance = True                         # maintenance page: retry, then give up
            except urllib.error.HTTPError as e:
                if e.code != 429:
                    raise
                _WD["limited"] += 1
    if maintenance:
        raise ValueError("Workday did not return job data (busy or in maintenance)")
    raise WorkdayBlocked()


def _workday_age(posted_on):
    """Days since posting from Workday's "Posted 3 Days Ago" text, or None."""
    t = (posted_on or "").lower()
    if "today" in t:
        return 0
    if "yesterday" in t:
        return 1
    m = re.search(r"(\d+)\+?\s*days?", t)
    return int(m.group(1)) if m else None


def _workday_full_scan_due(tenant):
    """Spread each company's daily full scan over the day."""
    import zlib
    if os.environ.get("WD_FULL_SCAN"):
        return True
    return (zlib.crc32(tenant.encode()) + int(time.time() // 3600)) % WD_FULL_SCAN_EVERY_HOURS == 0


def fetch_workday(url):
    """Workday lists jobs newest first when no search word is given, so most passes
    read only the newest pages (a few requests). Once a day each company also gets
    a full keyword scan, which keeps the record of open internships complete."""
    p = urllib.parse.urlparse(url)
    segs = [s for s in p.path.split("/") if s and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", s)]
    if "myworkdaysite.com" in p.netloc:          # wdN.myworkdaysite.com/recruiting/TENANT/SITE
        tenant, site = segs[1], segs[2]
        api = f"https://{p.netloc}/wday/cxs/{tenant}/{site}/jobs"
        link_base = f"https://{p.netloc}/recruiting/{tenant}/{site}"
    else:
        tenant, site = p.netloc.split(".")[0], segs[0]
        api = f"https://{p.netloc}/wday/cxs/{tenant}/{site}/jobs"
        link_base = f"https://{p.netloc}/{site}"
    out = {}

    def add(jobs):
        for j in jobs:
            path = j.get("externalPath", "")
            # The requisition number is stable; the path changes when a title is edited.
            req = next((b for b in (j.get("bulletFields") or [])
                        if re.fullmatch(r"[A-Za-z]{0,8}[-_]?\d[\d_-]{2,}", str(b).strip())), None)
            out[path] = posting(req or path, j.get("title", ""), f"{link_base}{path}",
                                j.get("locationsText", ""), j.get("postedOn", ""),
                                aliases=[path], detail=api[:-len("/jobs")] + path)

    def pages(text, max_pages, stop_when_old):
        offset, total = 0, None
        while offset < max_pages * 20:
            try:
                d = _workday_call(api, {"appliedFacets": {}, "limit": 20, "offset": offset,
                                        "searchText": text})
            except (ValueError, WorkdayBlocked):
                if not out:
                    raise                  # nothing at all: report the company as failing / blocked
                return                     # keep what was read (newest first); the rest comes next run
            if total is None:
                total = d.get("total", 0)
            jobs = d.get("jobPostings", [])
            add(jobs)
            offset += 20
            ages = [_workday_age(j.get("postedOn")) for j in jobs]
            if not jobs or offset >= total:
                return
            if stop_when_old and all(a is not None and a >= 2 for a in ages):
                return                     # everything from here on is older than the alert window

    pages("", WD_RECENT_PAGES, True)                       # newest jobs, every pass
    if _workday_full_scan_due(tenant):
        for text in ("intern", "internship", "co-op"):
            pages(text, 20, False)
    # If a "requisition number" is shared by several postings it is not an identity
    # (some sites put other values in that field): fall back to the path for those.
    counts = {}
    for q in out.values():
        counts[q["id"]] = counts.get(q["id"], 0) + 1
    for path, q in out.items():
        if counts[q["id"]] > 1:
            q["id"] = path
    return list(out.values())


def fetch_greenhouse(slug):
    d = http(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    # first_published is the only publication date. updated_at is kept separately and
    # is never used as a posted date.
    return [posting(j["id"], j["title"], j["absolute_url"],
                    (j.get("location") or {}).get("name", ""),
                    j.get("first_published", ""), updated=j.get("updated_at", ""),
                    date_source="first_published" if j.get("first_published") else "",
                    detail=f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{j['id']}")
            for j in d.get("jobs", [])]


def fetch_lever(slug):
    d = http(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    return [posting(j["id"], j["text"], j["hostedUrl"],
                    (j.get("categories") or {}).get("location", ""), j.get("createdAt", ""),
                    country=j.get("country", ""))
            for j in d]


def fetch_ashby(slug):
    d = http(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    return [posting(j["id"], j["title"], j.get("jobUrl", ""), j.get("location", ""),
                    j.get("publishedAt", ""))
            for j in d.get("jobs", [])]


def fetch_smartrecruiters(cid):
    out = []
    for q in ("intern", "internship", "co-op"):
        d = http(f"https://api.smartrecruiters.com/v1/companies/{cid}/postings?"
                 f"q={urllib.parse.quote(q)}&limit=100&country=us")
        for j in d.get("content", []):
            loc = j.get("location") or {}
            out.append(posting(j["id"], j["name"],
                               f"https://jobs.smartrecruiters.com/{cid}/{j['id']}",
                               ", ".join(x for x in (loc.get("city"), loc.get("region"),
                                                     loc.get("country")) if x),
                               j.get("releasedDate", ""), country=loc.get("country", "")))
    return out


def fetch_oracle(url):
    p = urllib.parse.urlparse(url)
    site = re.search(r"/sites/([^/?#]+)", p.path).group(1)
    out = []
    for kw in ("intern", "internship", "co-op"):
        q = (f"https://{p.netloc}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?"
             f"onlyData=true&expand=requisitionList.secondaryLocations&"
             f"finder=findReqs;siteNumber={site},keyword={urllib.parse.quote(kw)},"
             f"limit=200,sortBy=POSTING_DATES_DESC")
        d = http(q)
        for item in d.get("items", []):
            for j in item.get("requisitionList", []):
                out.append(posting(j["Id"], j.get("Title", ""),
                                   f"https://{p.netloc}/hcmUI/CandidateExperience/en/sites/{site}/job/{j['Id']}",
                                   j.get("PrimaryLocation", ""), j.get("PostedDate", "")))
    return out


def _phenom_jobs(page):
    i = page.find('"eagerLoadRefineSearch"')
    if i < 0:
        return None
    j = page.find("{", i)
    obj, _ = json.JSONDecoder().raw_decode(page[j:])
    return (obj.get("data") or {}).get("jobs", [])


def fetch_phenom(base):
    base = base.rstrip("/")
    out = {}
    for kw in ("intern", "internship", "co-op"):
        start, total = 0, None
        while start < 600:
            url = f"{base}/search-results?keywords={kw}&from={start}&s=1"
            try:
                page, _ = http(url, as_json=False)
            except urllib.error.HTTPError as e:
                if e.code != 429:
                    raise
                time.sleep(20)                         # rate-limited: one patient retry
                page, _ = http(url, as_json=False)
            time.sleep(0.5)
            i = page.find('"eagerLoadRefineSearch"')
            if i < 0:
                if start == 0 and kw == "intern":
                    raise ValueError("no Phenom job data on page")
                break
            obj, _ = json.JSONDecoder().raw_decode(page[page.find("{", i):])
            if total is None:
                total = obj.get("totalHits") or obj.get("hits") or 0
            data = obj.get("data") or {}
            if not total:
                total = data.get("totalHits") or 0
            jobs = data.get("jobs", [])
            before = len(out)
            for j in jobs:
                jid = j.get("jobId") or j.get("reqId") or j.get("jobSeqNo")
                loc = j.get("cityStateCountry") or j.get("location") or ""
                out[jid] = posting(jid, j.get("title", ""), f"{base}/job/{jid}", loc,
                                   j.get("postedDate", ""), country=j.get("country", ""))
            start += len(jobs)
            # stop at the end of results; if the total is unknown, stop when a page adds nothing new
            if not jobs or (total and start >= total) or (not total and len(out) == before):
                break
    return list(out.values())

LINK_RE = re.compile(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.I | re.S)


def links_from(page, base_url, pattern):
    out = {}
    pat = re.compile(pattern)
    for href, text in LINK_RE.findall(page):
        href = html.unescape(href)
        if not pat.search(href):
            continue
        full = urllib.parse.urljoin(base_url, href)
        # Job cards often wrap a heading plus category and location: the heading is the title.
        heading = re.search(r"<h[1-6][^>]*>(.*?)</h[1-6]>", text, re.S | re.I)
        title = clean(heading.group(1) if heading else text)
        if not title or len(title) > 200:
            continue
        out[full] = posting(full, title, full)
    return list(out.values())


def fetch_radancy(base):
    """Radancy / TalentBrew career sites (careers.example.com/search-jobs/KEYWORD)."""
    base = base.rstrip("/")
    out = {}
    for kw in ("intern", "internship", "co-op"):
        for pg in (1, 2, 3, 4):
            try:
                page, final = http(f"{base}/search-jobs/{kw}?p={pg}", as_json=False)
            except Exception:
                break
            found = links_from(page, final, r"/job/")
            for p in found:
                out[p["id"]] = p
            if len(found) < 10:
                break
    if not out:
        raise ValueError("no job links found")
    return list(out.values())


def fetch_html(url, pattern=r"/job"):
    page, final = http(url, as_json=False)
    found = links_from(page, final, pattern)
    if not found:
        raise ValueError("no job links found")
    return found


def fetch_amazon(query, must="robotics"):
    url = ("https://www.amazon.jobs/en/search.json?result_limit=100&sort=recent"
           f"&normalized_country_code%5B%5D=USA&base_query={urllib.parse.quote(query)}")
    d = http(url)
    out = []
    for j in d.get("jobs", []):
        if must.lower() not in json.dumps(j).lower():
            continue
        out.append(posting(j.get("id_icims") or j.get("id"), j.get("title", ""),
                           "https://www.amazon.jobs" + j.get("job_path", ""),
                           j.get("normalized_location") or j.get("location", ""),
                           j.get("posted_date", "")))
    return out


def fetch_successfactors(base):
    """SAP SuccessFactors career sites (jobs.example.com/job/Title/12345/)."""
    base = base.rstrip("/")
    out = {}
    for kw in ("intern", "internship", "co-op"):
        # Newer "Career Site Builder" sites load results from this JSON service.
        try:
            for page_no in range(0, 25):     # read the whole list, not just the newest few
                d = http(f"{base}/services/recruiting/v1/jobs",
                         {"locale": "en_US", "pageNumber": page_no, "sortBy": "date",
                          "keywords": kw, "location": "", "facetFilters": {}, "brand": "",
                          "skills": [], "categoryId": 0, "alertId": "", "rcmCandidateId": ""})
                items = d.get("jobSearchResult", [])
                for it in items:
                    j = it.get("response", it)
                    jid = j.get("id")
                    loc = j.get("jobLocationShort") or j.get("jobLocationState") or ""
                    if isinstance(loc, list):
                        loc = "; ".join(map(str, loc))
                    out[str(jid)] = posting(jid, j.get("unifiedStandardTitle") or j.get("title", ""),
                                            f"{base}/job/{j.get('urlTitle', 'job')}/{jid}/", loc,
                                            j.get("unifiedStandardStart", ""))
                if len(items) < 10:
                    break
        except Exception:
            pass
        if out:
            continue
        # Classic sites render results as HTML.
        for start in range(0, 250, 25):
            page, final = http(f"{base}/search/?q={kw}&sortColumn=referencedate&sortDirection=desc"
                               f"&startrow={start}", as_json=False)
            found = links_from(page, final, r"/job/[^/]+/\d+(?:-[a-z]{2}_[A-Z]{2})?/?$")
            for p in found:
                m = re.search(r"/(\d+)(?:-[a-z]{2}_[A-Z]{2})?/?$", p["url"])
                if m:
                    p["id"] = m.group(1)
                out[p["id"]] = p
            if len(found) < 20:
                break
    if not out:
        raise ValueError("no SuccessFactors results")
    return list(out.values())


def fetch_jibe(base):
    """Jibe-powered career sites (careers.example.com/api/jobs)."""
    base = base.rstrip("/")
    out = {}
    for kw in ("intern", "internship", "co-op"):
        for page_no in range(1, 30):
            d = http(f"{base}/api/jobs?keywords={urllib.parse.quote(kw)}&page={page_no}&limit=100")
            items = d.get("jobs", [])
            for item in items:
                j = item.get("data", item)
                jid = j.get("req_id") or j.get("slug")
                loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
                out[str(jid)] = posting(jid, j.get("title", ""), f"{base}/jobs/{j.get('slug', jid)}",
                                        loc, j.get("posted_date", ""), country=j.get("country", ""))
            total = d.get("totalCount") or d.get("count") or 0
            if not items or len(out) >= total or len(items) < 10:
                break
    return list(out.values())

# Jibe has dropped every connection from GitHub's servers since Dec 17, 2026. When one of
# these sites cannot be read, its roles come from the public Simplify list instead. The job
# numbers in the list's links are Jibe's own, so known roles stay known when the source
# changes. The real site is still tried first on every check.
PUBLIC_LIST_URL = ("https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/"
                   "dev/.github/scripts/listings.json")
PUBLIC_LIST_NAMES = {
    "AMD": "AMD", "Rivian": "Rivian", "Viasat": "ViaSat", "Spirit AeroSystems": "Spirit AeroSystems",
    "Schneider Electric": "Schneider Electric", "Navistar (International)": "International",
    "Panasonic Energy of North America": "Panasonic Holdings",
    "Johns Hopkins APL": "Johns Hopkins Applied Physics Laboratory",
    "General Dynamics Mission Systems": "General Dynamics Mission Systems",
}
_PUBLIC_LIST = {"rows": None}
_PUBLIC_LIST_LOCK = threading.Lock()


def public_list_jobs(name):
    """Open roles at one company from the public list. Dates are when the list added them."""
    with _PUBLIC_LIST_LOCK:          # one download per run
        if _PUBLIC_LIST["rows"] is None:
            _PUBLIC_LIST["rows"] = http(PUBLIC_LIST_URL)
    out = []
    for x in _PUBLIC_LIST["rows"]:
        if x.get("company_name") != PUBLIC_LIST_NAMES[name] or not x.get("active"):
            continue
        m = re.search(r"/jobs/(\d+)", x.get("url", ""))
        if not m:
            continue
        added = x.get("date_posted")
        day = datetime.fromtimestamp(added, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if added else ""
        out.append(posting(m.group(1), x.get("title", ""), x["url"],
                           "; ".join(x.get("locations") or []), day, date_source="public_list"))
    return out


def fetch_eightfold(host, domain):
    host = host.rstrip("/")
    out = {}
    for kw in ("intern", "internship", "co-op"):
        q = urllib.parse.quote(kw)
        try:
            d = http(f"{host}/api/apply/v2/jobs?domain={domain}&query={q}&start=0&num=100&sort_by=timestamp")
            positions = d.get("positions", [])
        except urllib.error.HTTPError:
            positions, start = [], 0
            while start < 300:
                d = http(f"{host}/api/pcsx/search?domain={domain}&query={q}&location=&start={start}"
                         f"&sort_by=timestamp", headers={"Referer": f"{host}/careers"})
                data = d.get("data") or d
                batch = data.get("positions", [])
                positions += batch
                start += len(batch)
                if not batch or start >= (data.get("count") or 0):
                    break
        for j in positions:
            loc = j.get("location") or "; ".join(j.get("locations") or [])
            url = j.get("canonicalPositionUrl") or j.get("positionUrl") or f"/careers/job/{j['id']}"
            out[str(j["id"])] = posting(j["id"], j.get("name", ""), urllib.parse.urljoin(host + "/", url),
                                        loc, j.get("t_create") or j.get("postedTs") or "")
    return list(out.values())


def fetch_taleo(host, section):
    """Oracle Taleo career sections (host.taleo.net/careersection/SECTION)."""
    host = host.rstrip("/")
    page, _ = http(f"{host}/careersection/{section}/jobsearch.ftl?lang=en", as_json=False)
    m = re.search(r"portal[=:\"' ]+(\d{6,})", page)
    if not m:
        raise ValueError("Taleo portal number not found")
    out = {}
    for kw in ("intern", "co-op"):
        for page_no in range(1, 11):
            body = {"multilineEnabled": False,
                    "sortingSelection": {"sortBySelectionParam": "3", "ascendingSortingOrder": "false"},
                    "fieldData": {"fields": {"KEYWORD": kw, "LOCATION": ""}, "valid": True},
                    "filterSelectionParam": {"searchFilterSelections": []},
                    "advancedSearchFiltersSelectionParam": {"searchFilterSelections": []},
                    "pageNo": page_no}
            d = http(f"{host}/careersection/rest/jobboard/searchjobs?lang=en&portal={m.group(1)}", body,
                     headers={"tz": "GMT-06:00", "tzname": "America/Chicago"})
            reqs = d.get("requisitionList", [])
            for r in reqs:
                cols = r.get("column", [])
                title = cols[0] if cols else ""
                loc = cols[1] if len(cols) > 1 else ""
                if isinstance(loc, str) and loc.startswith("["):
                    try:
                        loc = "; ".join(json.loads(loc))
                    except Exception:
                        pass
                cid = r.get("contestNo") or r.get("jobId")
                out[str(cid)] = posting(cid, title,
                                        f"{host}/careersection/{section}/jobdetail.ftl?job={cid}&lang=en",
                                        loc, cols[2] if len(cols) > 2 else "")
            if len(reqs) < 25:
                break
    return list(out.values())


def fetch_sfxml(host, company):
    """SuccessFactors XML job feed (careerN.successfactors.com/career?company=X&resultType=XML)."""
    host = host.rstrip("/")
    page, _ = http(f"{host}/career?company={company}&career_ns=job_listing_summary&resultType=XML",
                   as_json=False)
    out = []
    for block in re.findall(r"<Job>(.*?)</Job>", page, re.S):
        f = {k.lower(): re.sub(r"^<!\[CDATA\[|\]\]>$", "", v.strip())
             for k, v in re.findall(r"<([\w-]+)>(.*?)</\1>", block, re.S)}
        title = f.get("jobtitle") or f.get("title", "")
        jid = next((v for k, v in f.items() if "reqid" in k.replace("-", "")), "") or title
        loc = next((v for k, v in f.items() if "location" in k and len(v) < 120), "")
        date = next((v for k, v in f.items() if "date" in k and len(v) < 40), "")
        out.append(posting(jid, title,
                           f"{host}/career?company={company}&career_job_req_id={jid}&career_ns=job_listing",
                           loc, date))
    if not out:
        raise ValueError("no jobs in XML feed")
    return out


def fetch_cws(base):
    """Career sites built on the "CWS" WordPress plugin (/job-search-results/, /job/ID/slug/)."""
    base = base.rstrip("/")
    page, _ = http(f"{base}/job-search-results/", as_json=False)
    m = re.search(r"companies(?:/|%2F|\\/)([0-9a-f-]{36})", page)
    if not m:
        near = [page[max(0, i.start() - 80):i.start() + 160] for i in re.finditer(r"m-cloud\.io", page)][:2]
        raise ValueError(f"CWS company id not found; near={near}")
    out = {}
    for kw in ("intern", "internship", "co-op"):
        for offset in (0, 100, 200):
            text, _ = http("https://jobsapi-google.m-cloud.io/api/job/search?pageSize=100"
                           f"&offset={offset}&companyName=companies%2F{m.group(1)}&query={kw}"
                           "&orderBy=posting_publish_time%20desc", as_json=False,
                           headers={"Referer": base + "/", "Origin": base})
            text = text.strip()
            if not text.startswith("{"):
                text = text[text.find("{"):text.rfind("}") + 1]
            d = json.loads(text)
            items = d.get("searchResults") or d.get("queryResult") or []
            if not items and offset == 0 and kw == "intern" and "searchResults" not in d:
                raise ValueError(f"unexpected CWS response keys: {list(d)[:8]}")
            for item in items:
                j = item.get("job", item)
                loc = ", ".join(x for x in (j.get("primary_city"), j.get("primary_state"),
                                            j.get("primary_country")) if x)
                slug = re.sub(r"[^a-z0-9]+", "-", j.get("title", "").lower()).strip("-")
                out[str(j["id"])] = posting(j["id"], j.get("title", ""), f"{base}/job/{j['id']}/{slug}/",
                                            loc, j.get("open_date", ""),
                                            country=j.get("primary_country", ""))
            if len(items) < 100:
                break
    return list(out.values())

def fetch_ukg(board):
    """UKG / UltiPro job boards (recruiting.ultipro.com/CODE/JobBoard/UUID)."""
    board = board.rstrip("/").split("?")[0]
    out = {}
    for kw in ("intern", "co-op"):
        d = http(f"{board}/JobBoardView/LoadSearchResults",
                 {"opportunitySearch": {"Top": 100, "Skip": 0, "QueryString": kw,
                                        "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate",
                                                     "Ascending": False}], "Filters": []}})
        for j in d.get("opportunities", []):
            locs = j.get("Locations") or []
            addr = (locs[0].get("Address") or {}) if locs else {}
            loc = ", ".join(x for x in (addr.get("City"), (addr.get("State") or {}).get("Code")) if x)
            out[j["Id"]] = posting(j["Id"], j.get("Title", ""),
                                   f"{board}/OpportunityDetail?opportunityId={j['Id']}", loc,
                                   j.get("PostedDate", ""), country=(addr.get("Country") or {}).get("Code", ""))
    return list(out.values())


def fetch_bamboohr(sub):
    d = http(f"https://{sub}.bamboohr.com/careers/list")
    out = []
    for j in d.get("result", []):
        loc = j.get("location") or {}
        out.append(posting(j["id"], j.get("jobOpeningName", ""),
                           f"https://{sub}.bamboohr.com/careers/{j['id']}",
                           ", ".join(x for x in (loc.get("city"), loc.get("state")) if x)))
    return out


def fetch_rippling(slug):
    d = http(f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs")
    items = d if isinstance(d, list) else d.get("items") or d.get("jobs") or []
    out = []
    for j in items:
        loc = j.get("workLocation") or {}
        out.append(posting(j.get("uuid") or j.get("id"), j.get("name", ""),
                           j.get("url") or f"https://ats.rippling.com/{slug}/jobs/{j.get('uuid')}",
                           loc.get("label", "") if isinstance(loc, dict) else str(loc)))
    return out


def fetch_workable(slug):
    d = http(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    return [posting(j.get("shortcode"), j.get("title", ""),
                    j.get("url") or f"https://apply.workable.com/{slug}/j/{j.get('shortcode')}/",
                    ", ".join(x for x in (j.get("city"), j.get("state")) if x),
                    j.get("published_on", ""), country=j.get("country", ""))
            for j in d.get("jobs", [])]


def fetch_pinpoint(sub):
    """Pinpoint career sites (SUB.pinpointhq.com). The list has no date; the job page does."""
    d = http(f"https://{sub}.pinpointhq.com/en/postings.json")
    out = []
    for j in d.get("data", []):
        loc = j.get("location") or {}
        place = [(loc.get("city") or loc.get("name") or "").strip(), (loc.get("province") or "").strip()]
        out.append(posting(j["id"], j.get("title", ""), j.get("url", ""), ", ".join(x for x in place if x)))
    return out


def fetch_breezy(sub):
    d = http(f"https://{sub}.breezy.hr/json")
    out = []
    for j in d:
        loc = j.get("location") or {}
        out.append(posting(j.get("id"), j.get("name", ""), j.get("url", ""), loc.get("name", ""),
                           j.get("published_date", ""), country=(loc.get("country") or {}).get("id", "")))
    return out


FETCHERS = {
    "workday": fetch_workday, "greenhouse": fetch_greenhouse, "lever": fetch_lever,
    "ashby": fetch_ashby, "smartrecruiters": fetch_smartrecruiters, "oracle": fetch_oracle,
    "phenom": fetch_phenom, "radancy": fetch_radancy, "html": fetch_html,
    "amazon": fetch_amazon, "successfactors": fetch_successfactors, "jibe": fetch_jibe,
    "eightfold": fetch_eightfold, "taleo": fetch_taleo, "sfxml": fetch_sfxml,
    "cws": fetch_cws, "ukg": fetch_ukg, "bamboohr": fetch_bamboohr, "rippling": fetch_rippling,
    "workable": fetch_workable, "breezy": fetch_breezy, "pinpoint": fetch_pinpoint,
}


def run_ats(ats):
    kind, *args = ats
    return FETCHERS[kind](*args)


# ---------------------------------------------------------------- discovery

PATTERNS = [
    ("workday", re.compile(r"https?://([a-z0-9-]+\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?"
                           r"(?!wday\b)([A-Za-z0-9_-]+)")),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?"
                              r"([A-Za-z0-9_-]+)")),
    ("lever", re.compile(r"jobs\.lever\.co/([A-Za-z0-9_-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)")),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)")),
    ("oracle", re.compile(r"https?://([a-z0-9.-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/"
                          r"[a-zA-Z-]+/sites/([A-Za-z0-9_]+)")),
]
SKIP_SLUGS = {"embed", "js", "v1", "jobs", "job", "api", "careers", "search"}


def candidates_from(page):
    found = []
    for kind, rx in PATTERNS:
        for m in rx.finditer(page):
            if kind == "workday":
                found.append(("workday", f"https://{m.group(1)}/{m.group(2)}"))
            elif kind == "oracle":
                found.append(("oracle", f"https://{m.group(1)}/hcmUI/CandidateExperience/en/sites/{m.group(2)}"))
            elif m.group(1).lower() not in SKIP_SLUGS:
                found.append((kind, urllib.parse.unquote(m.group(1))))
    if "phenompeople" in page or "phApp.ddo" in page:
        found.append(("phenom?", ""))
    low = page.lower()
    if "talentbrew" in low:
        found.append(("radancy?", ""))
    if "rmkcdn.successfactors" in low or "jobs2web" in low or "sapsf.com" in low or "sapsf.eu" in low \
            or "successfactors.eu" in low or "career5.successfactors" in low:
        found.append(("successfactors?", ""))
    if "jibecdn" in low:
        found.append(("jibe?", ""))
    for m in re.finditer(r"https?://([a-z0-9-]+\.taleo\.net)/careersection/([a-z0-9_]+)/", page, re.I):
        found.append(("taleo", f"https://{m.group(1)}|{m.group(2)}"))
    for m in re.finditer(r"https?://(wd\d+)\.myworkdaysite\.com/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/([a-z0-9_-]+)/([A-Za-z0-9_-]+)", page):
        found.append(("workday", f"https://{m.group(1)}.myworkdaysite.com/recruiting/{m.group(2)}/{m.group(3)}"))
    for m in re.finditer(r"https?://(recruiting\d*\.ultipro\.com|[a-z0-9.-]+\.ukg\.net)/([A-Za-z0-9]+)/JobBoard/"
                         r"([0-9a-f-]{36})", page):
        found.append(("ukg", f"https://{m.group(1)}/{m.group(2)}/JobBoard/{m.group(3)}"))
    for m in re.finditer(r"https?://([a-z0-9-]+)\.bamboohr\.com", page):
        if m.group(1) not in ("www", "resources", "app", "cdn"):
            found.append(("bamboohr", m.group(1)))
    for m in re.finditer(r"(?:ats/v1/board|ats\.rippling\.com)/([a-z0-9-]+)/jobs", page):
        found.append(("rippling", m.group(1)))
    for m in re.finditer(r"https?://([a-z0-9-]+)\.breezy\.hr", page):
        if m.group(1) not in ("www", "app", "assets"):
            found.append(("breezy", m.group(1)))
    for m in re.finditer(r"apply\.workable\.com/([a-z0-9-]+)", page):
        if m.group(1) not in ("api", "assets"):
            found.append(("workable", m.group(1)))
    seen, out = set(), []
    for c in found:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def slug_guesses(name, careers=""):
    base = re.sub(r"\(.*?\)", "", name).lower().replace("&", "and")
    words = re.findall(r"[a-z0-9]+", base)
    g = ["".join(words), "-".join(words)]
    host = urllib.parse.urlparse(careers).netloc.lower().split(".")
    host = [h for h in host if h not in ("www", "careers", "jobs", "com", "co", "io", "ai", "aero",
                                         "space", "tech", "xyz", "us", "energy", "bot")]
    if host and len(host[0]) > 3:
        g.append(host[0])
    return list(dict.fromkeys(x for x in g if x))


def try_candidate(c, careers_url):
    kind, arg = c
    if kind == "phenom?":
        m = re.match(r"(https?://[^/]+/[a-z]+/[a-z]{2})(?=/|$|\?)", careers_url)
        base = m.group(1) if m else careers_url.rstrip("/")
        c = ("phenom", base)
    elif kind in ("radancy?", "successfactors?", "jibe?"):
        p = urllib.parse.urlparse(careers_url)
        c = (kind[:-1], f"{p.scheme}://{p.netloc}")
    elif kind == "taleo":
        host, section = arg.split("|")
        c = ("taleo", host, section)
    jobs = run_ats(c)
    return c, jobs


def discover(company):
    """Return (ats, jobs, note) or raise."""
    name, url = company["name"], company["careers"]
    tried = []
    pages = []
    try:
        page, final = http(url, as_json=False)
        pages.append((page, final))
        # one hop: follow links that look like job search pages
        hops = []
        for href, text in LINK_RE.findall(page):
            t = (href + " " + clean(text)).lower()
            if any(k in t for k in ("search-jobs", "job-search", "jobs", "openings",
                                    "positions", "opportunities", "apply", "join")):
                full = urllib.parse.urljoin(final, html.unescape(href))
                if full.startswith("http") and full not in hops and full != final:
                    hops.append(full)
        for h in hops[:6]:
            try:
                pages.append(http(h, as_json=False))
            except Exception:
                pass
    except Exception as e:
        tried.append(f"careers page: {type(e).__name__}")

    cands = []
    for page, final in pages:
        for c in candidates_from(page):
            if c[0].endswith("?"):
                c = (c[0], final)
            if c not in cands:
                cands.append(c)
    for c in cands:
        try:
            ats, jobs = try_candidate(c, c[1] if c[0].endswith("?") else url)
            if jobs or ats[0] in ("greenhouse", "lever", "ashby", "workday", "oracle", "taleo", "ukg",
                                  "bamboohr", "rippling", "breezy", "workable"):
                return ats, jobs, "found on careers page"
        except Exception as e:
            tried.append(f"{c[0]}:{c[1]} {type(e).__name__}")

    # Startups mostly use Greenhouse / Lever / Ashby with a slug like their name.
    for slug in slug_guesses(name, url):
        for kind in ("greenhouse", "ashby", "lever"):
            try:
                jobs = run_ats((kind, slug))
                if jobs:
                    return (kind, slug), jobs, "guessed from company name - verify"
            except Exception:
                pass
    raise LookupError("; ".join(tried[:4]) or "no job system found on careers page")


# ---------------------------------------------------------------- main logic

def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, ensure_ascii=False)
        f.write("\n")


def terms(title):
    """Season/year terms named in a title, e.g. {"summer 2027"}."""
    return set(re.findall(r"(spring|summer|fall|autumn|winter)\s*(?:/\s*\w+\s*)?(20\d{2})", title.lower()))


def is_internship(p):
    t = p["title"]
    if not INTERN_RE.search(t) or EXCLUDE_RE.search(t):
        return False
    if p["location"] and NON_US.search(p["location"]) and not re.search(
            r"\b(united states|usa|us|remote)\b", p["location"], re.I):
        return False
    if NON_US.search(t):
        return False
    return True

# Job systems where the list is scraped from HTML or links are built by hand, so the
# job page itself has to be checked before a posting is trusted.
SCRAPED_KINDS = ("successfactors", "html", "radancy", "sfxml")


def _page_text(page):
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S | re.I)
    return clean(text)


def _from_page(p, page):
    """Fill date / location / country / canonical link from a job-detail page."""
    if not p.get("posted"):
        m = (re.search(r'"datePosted"\s*:\s*"([^"]+)"', page)
             or re.search(r'itemprop="datePosted"[^>]*content="([^"]+)"', page)
             or re.search(r'itemprop="datePosted"[^>]*>\s*([^<]{4,40})<', page))
        if m:
            p["posted"] = clean(m.group(1))
    micro = {k: clean(v) for k, v in re.findall(
        r'itemprop="(addressLocality|addressRegion|addressCountry)"\s+content="([^"]*)"', page)}
    if micro.get("addressCountry") and not p.get("country"):
        p["country"] = micro["addressCountry"]
    if not p.get("location") and (micro.get("addressLocality") or micro.get("addressRegion")):
        p["location"] = ", ".join(x for x in (micro.get("addressLocality"), micro.get("addressRegion")) if x)
    if not p.get("country"):
        m = re.search(r'"addressCountry"\s*:\s*(?:\{[^}]*?"name"\s*:\s*)?"([^"]+)"', page)
        if m:
            p["country"] = clean(m.group(1))
    if not p.get("location"):
        city = re.search(r'"addressLocality"\s*:\s*"([^"]+)"', page)
        region = re.search(r'"addressRegion"\s*:\s*"([^"]+)"', page)
        geo = (re.search(r'class="jobGeoLocation"[^>]*>\s*([^<]{3,80})<', page)
               or re.search(r'itemprop="(?:jobLocation|streetAddress)"[^>]*content="([^"]{3,80})"', page))
        if city or region:
            p["location"] = ", ".join(clean(x.group(1)) for x in (city, region) if x)
        elif geo:
            p["location"] = clean(geo.group(1))
    m = re.search(r'<link[^>]+rel="canonical"[^>]+href="([^"]+)"', page)
    if m and "/job" in m.group(1):
        p["url"] = urllib.parse.urljoin(p["url"], html.unescape(m.group(1)))


def enrich(kind, p):
    """Open the official job-detail record for one new posting.

    Adds: status ("open" / "closed" / "unverified"), flags, and any date,
    location, country or requisition number the list view did not give.
    HTTP 200 alone is not treated as proof that a job is open.
    """
    p = dict(p)
    p["status"] = "unverified"
    text = ""
    try:
        if kind == "workday" and p.get("detail"):
            info = _workday_call(p["detail"]).get("jobPostingInfo") or {}
            text = clean(info.get("jobDescription", ""))
            if info.get("jobReqId"):
                p["req"] = info["jobReqId"]
            if info.get("startDate"):
                p["posted"] = info["startDate"]
            if (info.get("country") or {}).get("descriptor"):
                p["country"] = info["country"]["descriptor"]
            if info.get("location"):
                p["location"] = "; ".join([info["location"]] + list(info.get("additionalLocations") or []))
            if info.get("title"):
                p["status"] = "open"
        elif kind == "greenhouse" and p.get("detail"):
            d = http(p["detail"])
            text = clean(html.unescape(d.get("content", "")))
            if d.get("first_published"):
                p["posted"], p["date_source"] = d["first_published"], "first_published"
            if d.get("title"):
                p["status"] = "open"
        else:
            urls = [p["url"]]
            if kind == "successfactors":       # official localized links, tried only if the plain one fails
                base = p["url"].rstrip("/")
                urls += [f"{base}-{loc}/" for loc in ("en_US", "en_GB", "fr_CA", "fr_FR", "de_DE")]
            for i, u in enumerate(urls):
                try:
                    page, final = http(u, as_json=False)
                except urllib.error.HTTPError as e:
                    if e.code in (404, 410) and i == 0 and len(urls) == 1:
                        p["status"] = "closed"
                    continue
                status = triage.page_status(page, p["title"], p.get("req") or
                                            (p["id"] if re.fullmatch(r"[\w-]{3,20}", p["id"]) else ""))
                if status == "unverified" and kind not in SCRAPED_KINDS:
                    status = "listed"      # in the employer's live job feed; page itself is script-rendered
                if status == "open" or i == 0:
                    p["status"] = status
                if status == "open":
                    p["url"] = final
                    _from_page(p, page)
                    text = _page_text(page)
                    break
    except WorkdayBlocked:
        p["status"] = "listed"             # it was in the employer's live feed moments ago
    except urllib.error.HTTPError as e:
        p["status"] = "closed" if e.code in (404, 410) else "unverified"   # 403 = blocked, not closed
    except Exception:
        p["status"] = "unverified"
    if p["status"] == "unverified" and kind not in SCRAPED_KINDS and kind not in ("workday", "greenhouse"):
        p["status"] = "listed"
    p["flags"] = triage.requirement_flags(text) if text else []
    return p


_ATS_OWNER = {}     # job site -> the company it belongs to (set in main)
_GENERIC = {"www", "careers", "jobs", "group", "technologies", "systems", "aerospace", "motors",
            "corp", "company", "international", "industries", "robotics", "space"}


def _name_tokens(c):
    words = re.findall(r"[a-z0-9]+", re.sub(r"\(.*?\)", "", c["name"]).lower())
    host = urllib.parse.urlparse(c.get("careers", "")).netloc.lower().split(".")
    return {w for w in words + host if len(w) >= 4 and w not in _GENERIC}


def ats_owners(companies, resolved):
    """Which company each known job site belongs to: its configured company, or the one
    whose name appears in it. Used so discovery cannot hand one company another's jobs
    (e.g. a careers page that links to a parent's or a partner's job board)."""
    owner = {}
    for c in companies:
        a = c.get("ats")
        if a and a[0] != "none":
            owner[json.dumps(list(a))] = c["name"]
    for c in companies:
        a = resolved.get(c["name"], {}).get("ats")
        key = json.dumps(list(a)) if a else ""
        if a and a[0] != "none" and key not in owner and any(t in key.lower() for t in _name_tokens(c)):
            owner[key] = c["name"]
    return owner


def _foreign(name, ats):
    o = _ATS_OWNER.get(json.dumps(list(ats)))
    return o if o and o != name else None


def check(company, resolved):
    """Returns dict(status, ats, jobs, note)."""
    name = company["name"]
    ats = company.get("ats")
    if ats and ats[0] == "none":
        return {"status": "skipped", "note": ats[1], "jobs": []}
    cached = resolved.get(name, {}).get("ats")
    if cached and _foreign(name, cached):
        return {"status": "unresolved", "jobs": [], "drop_cache": True, "discovery_failed": True,
                "note": f"careers page led to {_foreign(name, cached)}'s job site, not {name}'s"}
    errors = []
    for source, cand in (("config", ats), ("cache", cached)):
        if not cand:
            continue
        cand = tuple(cand)
        try:
            return {"status": "ok", "ats": list(cand), "jobs": run_ats(cand), "note": source}
        except WorkdayBlocked:
            return {"status": "blocked", "ats": list(cand), "jobs": [],
                    "note": "Workday is rate-limiting this run; will retry next run"}
        except urllib.error.HTTPError as e:
            if e.code == 429:        # this site is rate-limiting this machine: not broken
                return {"status": "blocked", "ats": list(cand), "jobs": [],
                        "note": f"{cand[0]} is rate-limiting this run; will retry from a fresh machine"}
            errors.append(f"{cand[0]} failed (HTTPError: {str(e)[:80]})")
        except Exception as e:
            errors.append(f"{cand[0]} failed ({type(e).__name__}: {str(e)[:80]})")
    if errors and name in PUBLIC_LIST_NAMES:
        try:
            return {"status": "ok", "ats": list(ats or cached), "jobs": public_list_jobs(name),
                    "note": "its own site refuses this checker; read from the public Simplify list"}
        except Exception as e:
            errors.append(f"public list failed ({type(e).__name__}: {str(e)[:80]})")
    last = resolved.get(name, {}).get("last_discovery", 0)
    if not errors and time.time() - last < REDISCOVER_HOURS * 3600:
        return {"status": "unresolved", "note": resolved[name].get("note", ""), "jobs": []}
    try:
        found, jobs, note = discover(company)
        if _foreign(name, found):
            return {"status": "unresolved", "jobs": [], "discovery_failed": True,
                    "note": f"careers page led to {_foreign(name, found)}'s job site, not {name}'s"}
        return {"status": "ok", "ats": list(found), "jobs": jobs, "note": note,
                "discovered": True}
    except Exception as e:
        errors.append(str(e)[:200])
        return {"status": "error", "note": " | ".join(errors), "jobs": [],
                "discovery_failed": True}


def remember_date(rec, posted, now_dt, today):
    """Keep the earliest real employer date per requisition (posted_first), and note when
    the employer moves it forward (redated_seen). Relative dates ("30+ days ago") drift
    every day, so they are not used here."""
    d = triage.parse_posted(posted, now_dt)
    if not d["day"] or d["precision"] == "relative":
        return
    day, first = d["day"].isoformat(), rec.get("posted_first")
    if not first or day < first:
        rec["posted_first"] = day
    elif day > first:
        rec["redated_seen"] = today


def older_evidence(kind, p, ids, present, now_dt):
    """Signs that a posting this checker has never seen is really an older role whose
    date was refreshed. Any hit sends it to review instead of a phone alert."""
    out = []
    pid = str(p["id"])
    cutoff = (now_dt - timedelta(days=2)).strftime("%Y-%m-%d %H:%M UTC")
    if kind == "successfactors" and pid.isdigit():
        # SuccessFactors hands out these job ids in posting order, so an id lower than
        # roles recorded days ago belongs to an older posting with a refreshed date.
        newer = [k for k, v in ids.items() if k != pid and k.isdigit() and len(k) == len(pid)
                 and int(k) > int(pid) and v.get("first_seen", "~") <= cutoff]
        if len(newer) >= 2:
            first = min(ids[k]["first_seen"][:10] for k in newer)
            out.append(f"job ID is older than {len(newer)} postings recorded here since {first}; "
                       "likely an older role with a refreshed date")

    def norm(t):
        return re.sub(r"\W+", " ", (t or "").lower()).strip()
    for k, v in ids.items():
        if k == pid or k in present or v.get("first_seen", "~") > cutoff:
            continue
        if norm(v.get("title")) != norm(p["title"]):
            continue
        if v.get("loc") and p.get("location"):
            if norm(v["loc"]) != norm(p["location"]):
                continue
        elif len(norm(p["title"]).split()) < 4:      # too generic to match on title alone
            continue
        out.append(f"same title as a posting first seen {v['first_seen'][:10]} that has since "
                   "come down; likely reposted")
        break
    return out


def notify(title, message, click=None, tags="briefcase", priority="default", email=False):
    """Send one push via ntfy. Retries once; returns True if the server accepted it."""
    topic = (os.environ.get("NTFY_TOPIC") or "").strip().strip("/")
    if not topic:
        print(f"[no NTFY_TOPIC] {title}: {message}")
        return False
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    topic = topic.rsplit("/", 1)[-1]   # accept "ntfy.sh/name" or a full URL too
    headers = {"Title": title.encode("utf-8").decode("latin-1", "replace"),
               "Tags": tags, "Priority": priority, "Content-Type": "text/plain; charset=utf-8"}
    if click:
        headers["Click"] = click
    if email and ALERT_EMAIL:
        headers["Email"] = ALERT_EMAIL
    for attempt in (1, 2):
        req = urllib.request.Request(f"{server}/{topic}", data=message.encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            urllib.request.urlopen(req, timeout=TIMEOUT).read()
            return True
        except Exception as e:
            print(f"notify failed (attempt {attempt}): {e}")
            time.sleep(5)
    return False


def open_issue(title, body):
    """Second delivery channel for top-company drops: a GitHub issue that @mentions the
    repository owner, so GitHub emails them and pushes to the GitHub mobile app."""
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print(f"[no GitHub token] issue: {title}")
        return False
    owner = os.environ.get("ALERT_GITHUB_USER") or os.environ.get("GITHUB_REPOSITORY_OWNER", "")
    data = json.dumps({"title": title[:250], "body": (f"@{owner}\n\n" if owner else "") + body}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/issues", data=data, method="POST",
                                 headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/vnd.github+json",
                                          "Content-Type": "application/json", "User-Agent": "internship-watch"})
    try:
        urllib.request.urlopen(req, timeout=TIMEOUT).read()
        return True
    except Exception as e:
        print(f"issue failed: {e}")
        return False


def main():
    args = sys.argv[1:]
    if "--test" in args:
        ok = notify("TEST: urgent internship alert",
                    "This is how a top-company drop (e.g. Firefly) arrives: urgent priority. "
                    "If this popped up on your lock screen without opening the ntfy app, phone delivery works.",
                    tags="rotating_light,rocket", priority="urgent", email=True)
        issue = open_issue("TEST: urgent internship alert (close me)",
                           "Delivery test. A real top-company drop opens an issue like this, which GitHub "
                           "emails to you and pushes to the GitHub mobile app.")
        print(f"push {'sent' if ok else 'FAILED'}; email {'requested' if ALERT_EMAIL else 'not set up'}; "
              f"issue {'opened' if issue else 'FAILED'}")
        return
    only = args[args.index("--only") + 1].lower() if "--only" in args else None

    os.makedirs(STATE_DIR, exist_ok=True)
    seen = load(SEEN_FILE, {})
    resolved = load(RESOLVED_FILE, {})
    companies = [c for c in COMPANIES if not only or only in c["name"].lower()]
    # --retry-blocked: a second pass, on a fresh machine (new network address), over only
    # the companies Workday refused on the previous pass.
    retry = "--retry-blocked" in args
    if retry:
        companies = [c for c in companies if resolved.get(c["name"], {}).get("status") == "blocked"]
        print(f"Retrying {len(companies)} companies Workday refused last pass.")
        if not companies:
            open(os.path.join(ROOT, ".blocked_count"), "w").write("0")
            return
    # Companies that have gone longest without a successful read go first, so when Workday's
    # rate limit cuts a run short it is not always the same companies that miss out.
    companies.sort(key=lambda c: resolved.get(c["name"], {}).get("last_ok", 0))
    _ATS_OWNER.update(ats_owners(COMPANIES, resolved))

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda c: (c, check(c, resolved)), companies))

    now_dt = datetime.now(timezone.utc)
    now = now_dt.strftime("%Y-%m-%d %H:%M UTC")
    today = now_dt.strftime("%Y-%m-%d")
    candidates, rows = [], []
    for company, r in results:
        name = company["name"]
        entry = resolved.setdefault(name, {})
        if r.get("ats"):
            entry["ats"] = r["ats"]
        if r.get("drop_cache"):
            entry.pop("ats", None)
        if r.get("discovered") or r.get("discovery_failed"):
            entry["last_discovery"] = time.time()
        entry["note"] = r.get("note", "")
        entry["status"] = r["status"]
        prev_ok = entry.get("last_ok")
        if r["status"] == "ok":
            entry["fails"] = 0
            entry["last_ok"] = int(time.time())
        elif r["status"] != "blocked":         # a rate-limited run says nothing about the company
            entry["fails"] = entry.get("fails", 0) + 1

        interns = list({p["id"]: p for p in r["jobs"] if is_internship(p)}.values())
        state = seen.setdefault(name, {"seeded": False, "ids": {}})
        if r["status"] == "ok":
            kind = (r.get("ats") or [""])[0]
            fp = [SEARCH_VERSION] + list(r.get("ats") or []) + \
                ([f"v{KIND_VERSION[kind]}"] if kind in KIND_VERSION else [])
            if state.get("fp") != fp:
                state["fp"] = fp     # new job system or search logic: record silently
                state["seeded"] = False
            ids = state["ids"]
            reseeding = not state["seeded"] and bool(ids)
            present = {p["id"] for p in interns} | {a for p in interns for a in p.get("aliases", [])}
            prev_day = datetime.fromtimestamp(prev_ok, timezone.utc).strftime("%Y-%m-%d") if prev_ok else ""
            # A requisition is known by its stable id or by any earlier alias (e.g. an old URL path).
            alias_of = {a: k for k, v in ids.items() for a in v.get("aliases", [])}
            for p in interns:
                keys = [p["id"]] + list(p.get("aliases", []))
                old_key = next((k for k in keys if k in ids), None) or \
                    next((alias_of[k] for k in keys if k in alias_of), None)
                is_new = old_key is None
                rec = ids.pop(old_key) if old_key and old_key != p["id"] else ids.get(p["id"], {})
                rec.setdefault("first_seen", now)          # discovery time; preserved across runs
                if rec.get("title") and rec["title"] != p["title"]:
                    rec["updated_seen"] = today           # same requisition, edited: not a new role
                    # ...unless the term changed (e.g. Spring 2027 -> Summer 2027): that is news,
                    # if the old title was there on the previous read (so the change is fresh)
                    # and the new term is not in the past.
                    new_t = terms(p["title"])
                    if new_t and terms(rec["title"]) and state["seeded"] \
                            and new_t != terms(rec["title"]) \
                            and max(int(y) for _, y in new_t) >= now_dt.year:
                        candidates.append((name, kind, dict(
                            p, retitled_from=rec["title"],
                            retitle_confirmed=bool(prev_day) and rec.get("last_seen", "") >= prev_day)))
                rec["title"] = p["title"]
                rec["last_seen"] = today
                if p.get("location"):
                    rec["loc"] = p["location"]
                if p["posted"]:
                    rec["posted_raw"] = p["posted"]      # latest employer date
                    remember_date(rec, p["posted"], now_dt, today)
                if p.get("updated"):
                    rec["updated_raw"] = p["updated"]
                aliases = sorted(set(rec.get("aliases", [])) | set(keys) - {p["id"]})
                if aliases:
                    rec["aliases"] = aliases
                ids[p["id"]] = rec
                if is_new and (state["seeded"] or reseeding):
                    if prev_ok:
                        p = dict(p, since=datetime.fromtimestamp(prev_ok, timezone.utc))
                    if reseeding:
                        p = dict(p, reseed=True)
                    evidence = older_evidence(kind, p, ids, present, now_dt)
                    if evidence:
                        p = dict(p, older_evidence=evidence)
                    candidates.append((name, kind, p))
            state["seeded"] = True       # first successful check records silently
        rows.append((company["group"], name, r["status"],
                     (r.get("ats") or [""])[0], len(r["jobs"]),
                     sum(1 for p in interns if is_engineering(p["title"])), r.get("note", "")))

    # Cheap filters first, then open the official job page for what is left.
    def mode_for(p):      # a re-termed requisition is news whatever its original posting date
        return "newly_discovered" if p.get("retitled_from") else ALERT_MODE

    todo, audit = [], []
    for name, kind, p in candidates:
        bucket, reasons = triage.classify(p, mode_for(p), now_dt, HANDLED)
        if bucket == "skip":
            audit.append((name, kind, p, bucket, reasons))
        else:
            todo.append((name, kind, p))
    with ThreadPoolExecutor(max_workers=8) as pool:
        enriched = list(pool.map(lambda t: enrich(t[1], t[2]), todo[:MAX_ENRICH_PER_RUN]))
    alerts, review = [], []
    for i, (name, kind, p) in enumerate(todo):
        if i < len(enriched):
            p = enriched[i]
            bucket, reasons = triage.classify(p, mode_for(p), now_dt, HANDLED)
        else:
            bucket, reasons = "review", ["not verified this run (too many new postings)"]
        audit.append((name, kind, p, bucket, reasons))
        rec = seen.get(name, {}).get("ids", {}).get(p["id"])
        if rec is not None and p.get("posted"):      # date read from the job page itself
            remember_date(rec, p["posted"], now_dt, today)
        if bucket == "alert":
            alerts.append((name, p))
        elif bucket == "review":
            review.append((name, p, reasons))

    local_now = now_dt.astimezone(triage.LOCAL_TZ).strftime("%b %d %I:%M %p CT")

    def summary_line(p):
        label, why = triage.relevance(p["title"])
        where = triage.country_of(p.get("location", ""), p.get("country", ""))
        return (f"{label} ({why}) | {p.get('location') or 'location unstated'} [{where}] | "
                f"{triage.describe_date(p.get('posted'), p.get('date_source', ''), now_dt)} | "
                f"found {local_now} | ID {p.get('req') or p['id'][:40]} | {p.get('status', 'unverified')}")

    # Top companies first, and loudly: one urgent summary per company (phone, email if set,
    # GitHub issue), then the individual roles.
    rank = {"strong fit": 0, "fit": 1}
    for top in sorted({n for n, _ in alerts if n in TOP_COMPANIES}):
        roles = sorted([p for n, p in alerts if n == top],
                       key=lambda p: rank.get(triage.relevance(p["title"])[0], 2))
        listing = "\n".join(f"- {p['title']} ({p.get('location') or 'location unstated'}) {p['url']}"
                            for p in roles)
        head = f"{top.upper()}: {len(roles)} new internship{'s' if len(roles) > 1 else ''} up now - apply today"
        ok = notify(head, listing, click=roles[0]["url"], tags="rotating_light,rocket", priority="urgent",
                    email=True)
        issue = open_issue(head, f"Found {local_now}.\n\n{listing}\n\n"
                                 "Close this issue once you've applied or decided to skip.")
        print(f"TOP  {head} (push {'sent' if ok else 'FAILED'}, issue {'opened' if issue else 'FAILED'})")

    for name, p in alerts[:MAX_ALERTS_PER_RUN]:
        flags = [f for f in p.get("flags", []) if "unstated" not in f]
        body = summary_line(p).replace(" | ", "\n") + ("\nNote: " + "; ".join(flags) if flags else "")
        if p.get("retitled_from"):
            body = f"Same posting, new term. Was: {p['retitled_from']}\n" + body
        ok = notify(f"{name}: {p['title']}", body, click=p["url"], priority="high")
        print(f"NEW  {name}: {p['title']}  {p['url']}" + ("" if ok else "  (push FAILED)"))
    if len(alerts) > MAX_ALERTS_PER_RUN:
        rest = alerts[MAX_ALERTS_PER_RUN:]
        names = sorted({n for n, _ in rest})
        notify(f"+{len(rest)} more new internships",
               "Also new at: " + ", ".join(names) + ". See ALERTS.md in your repo.",
               tags="briefcase", priority="high")

    # The review list is batched into one quiet digest every few hours.
    nstate = load(NOTIFY_STATE_FILE, {"pending_review": [], "last_review_digest": 0})
    for n, p, why in review:
        print(f"REVIEW  {n}: {p['title']}  [{'; '.join(why)}]  {p['url']}")
        nstate["pending_review"].append(f"{n}: {p['title']} ({'; '.join(why)})")
    nstate["pending_review"] = nstate["pending_review"][-60:]
    pending = nstate["pending_review"]
    if pending and time.time() - nstate.get("last_review_digest", 0) >= REVIEW_DIGEST_HOURS * 3600:
        more = f"\n+{len(pending) - 15} more in REVIEW.md" if len(pending) > 15 else ""
        if notify(f"To review: {len(pending)} posting(s) from the last few hours",
                  "Found, but not confirmed as same-day or as a clear fit:\n" + "\n".join(pending[:15]) + more,
                  tags="mag", priority="low"):
            nstate.update(pending_review=[], last_review_digest=time.time())
    save(NOTIFY_STATE_FILE, nstate)

    # One summary (never one alert per company) when companies that used to work have
    # failed 24 checks in a row, i.e. for roughly a day.
    broken = [c["name"] for c, r in results
              if resolved[c["name"]].get("fails") == 24 and seen.get(c["name"], {}).get("seeded")]
    if broken:
        notify(f"{len(broken)} company check(s) failing for about a day",
               ", ".join(broken[:12]) + (f" and {len(broken) - 12} more" if len(broken) > 12 else "")
               + ". Details are in STATUS.md. Ask Claude to look at it.", tags="warning", priority="min")
    # If Workday refused a large share of companies, ask the workflow for an early re-run.
    wd_total = sum(1 for _, r in results if (r.get("ats") or [""])[0] == "workday")
    # "blocked" below means rate-limited on this machine, by Workday or another site
    wd_blocked = sum(1 for _, r in results if r["status"] == "blocked")
    blocked_file = os.path.join(ROOT, ".workday_blocked")
    if wd_total and wd_blocked > 0.3 * wd_total:
        open(blocked_file, "w").write(now)
    elif os.path.exists(blocked_file):
        os.remove(blocked_file)
    print(f"Workday: {_WD['requests']} requests, {_WD['limited']} refused (429), "
          f"{wd_blocked} of {wd_total} companies left for the next run.")

    def prepend(path, header, lines):
        try:
            prev = open(path).read().split("\n", 2)[2] if os.path.exists(path) else ""
        except IndexError:
            prev = ""
        with open(path, "w") as f:
            f.write(header + "\n\n" + "\n".join(lines + prev.splitlines()[:400]) + "\n")

    if alerts:   # running list of alerts, newest first
        prepend(ALERTS_FILE, "# Recent internship alerts",
                [f"- {now} · **{n}** · [{p['title']}]({p['url']}) · {summary_line(p)}" for n, p in alerts])
    if review:   # found, but date / country / fit could not be confirmed
        prepend(REVIEW_FILE, "# Newly found postings to review",
                [f"- {now} · **{n}** · [{p['title']}]({p['url']}) · {summary_line(p)} · "
                 f"review because: {'; '.join(why)}" for n, p, why in review])
    if audit:    # machine-readable record of every decision
        with open(AUDIT_FILE, "a") as f:
            for name, kind, p, bucket, reasons in audit:
                d = triage.parse_posted(p.get("posted"), now_dt)
                label, why = triage.relevance(p["title"])
                f.write(json.dumps({
                    "discovered_utc": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "discovered_local": now_dt.astimezone(triage.LOCAL_TZ).strftime("%Y-%m-%d %H:%M %Z"),
                    "company": name, "job_system": kind, "id": p["id"], "requisition": p.get("req", ""),
                    "aliases": p.get("aliases", []), "title": p["title"], "url": p["url"],
                    "location": p.get("location", ""), "country_field": p.get("country", ""),
                    "country": triage.country_of(p.get("location", ""), p.get("country", "")),
                    "posted_raw": p.get("posted", ""),
                    "posted_day_local": d["day"].isoformat() if d["day"] else None,
                    "posted_at_utc": d["when"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if d["when"] else None,
                    "date_precision": d["precision"],
                    "date_source": p.get("date_source") or ("employer-reported" if d["day"] else "none"),
                    "updated_raw": p.get("updated", ""),
                    "relevance": label, "relevance_reason": why, "status": p.get("status", "not checked"),
                    "flags": p.get("flags", []), "mode": ALERT_MODE, "decision": bucket,
                    "decision_reasons": reasons}, ensure_ascii=False) + "\n")
    save(SEEN_FILE, seen)
    save(RESOLVED_FILE, resolved)
    open(os.path.join(ROOT, ".blocked_count"), "w").write(str(wd_blocked))
    if retry or only:        # partial pass: keep the other companies' rows from the last full pass
        fresh = {r[1]: r for r in rows}
        rows = [tuple(fresh.get(r[1], r)) for r in load(ROWS_FILE, [])] or rows
    save(ROWS_FILE, rows)
    write_status(rows, alerts, now)
    ok = sum(1 for r in rows if r[2] == "ok")
    print(f"\n{ok}/{len(rows)} companies checked OK, {len(alerts)} alert(s), {len(review)} to review, "
          f"{len(audit) - len(alerts) - len(review)} new but skipped. Mode: {ALERT_MODE}.")


def write_status(rows, alerts, now):
    waiting = sum(1 for r in rows if r[2] == "blocked")
    lines = ["# Internship watch status\n",
             f"Working: {sum(1 for r in rows if r[2] == 'ok')} of {len(rows)} companies"
             + (f" ({waiting} more waiting out a rate limit)" if waiting else "") + "\n"]
    if alerts:
        lines.append("\n## New this run\n")
        for name, p in alerts:
            lines.append(f"- **{name}**: [{p['title']}]({p['url']}) {p['location']}")
    group = None
    for g, name, status, kind, total, interns, note in rows:
        if g != group:
            group = g
            lines += [f"\n## {g}\n", "| Company | Status | System | Open engineering internships | Note |",
                      "|---|---|---|---|---|"]
        icon = {"ok": "✅", "skipped": "⏭️", "blocked": "⏳"}.get(status, "❌")
        lines.append(f"| {name} | {icon} {status} | {kind} | {interns if status == 'ok' else ''} "
                     f"| {note.replace('|', '/')[:120]} |")
    with open(STATUS_FILE, "w") as f:
        f.write("\n".join(lines) + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
