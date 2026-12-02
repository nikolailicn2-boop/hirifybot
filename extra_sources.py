"""
More job sources besides Hirify, all through their public APIs / RSS feeds (no login, no keys):

  remoteok    https://remoteok.com/api                     (terms: link back + credit Remote OK)
  remotive    https://remotive.com/api/remote-jobs         (terms: credit + link back, max ~4 calls/day,
                                                             jobs are shown with a 24h delay)
  wwr         We Work Remotely category RSS feeds
  himalayas   https://himalayas.app/jobs/api               (cursor pagination)
  jobicy      https://jobicy.com/api/jobs                  (terms: credit + original URL; poll <= hourly)
  arbeitnow   https://www.arbeitnow.com/api/job-board-api  (free public API; data updates hourly)

Every alert opens and stores the job's own page on that board, which is the link-back the terms ask for.
New jobs go through the same rules as Hirify jobs (location, language, topic, real-posting text checks),
duplicates across boards are dropped by company + title, and resumes are queued the same way.
"""
from __future__ import annotations

import csv
import html
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from real_job import html_to_text, read_job

log = logging.getLogger("hirify")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) personal-job-alert"

DEFAULT_SOURCES = {  # minutes between fetches, respecting each board's stated limits
    "remoteok": {"enabled": True, "every_minutes": 30},
    "remotive": {"enabled": True, "every_minutes": 360},   # max ~4 calls/day
    "wwr": {"enabled": True, "every_minutes": 30},
    "himalayas": {"enabled": True, "every_minutes": 30},
    "jobicy": {"enabled": True, "every_minutes": 60},      # "no more than once per hour"
    "arbeitnow": {"enabled": True, "every_minutes": 60},
    "dou": {"enabled": True, "every_minutes": 30},         # official RSS
    "djinni": {"enabled": True, "every_minutes": 30},      # public RSS (not the logged-in dashboard)
    "remoteyeah": {"enabled": True, "every_minutes": 30},  # RSS linked from their site
    "jobgether": {"enabled": True, "every_minutes": 60},   # /astroapi/ai/jobs.json, allowed in robots.txt
}
REMOTIVE_TECH = {"software-development", "devops", "data", "artificial-intelligence", "qa", "product",
                 "project-management", "engineering", "information-technology"}
# always skipped (the role itself is not engineering)
EXCLUDE_TITLE = ["sales", "account executive", "account manager", "business development", "recruiter",
                 "recruiting", "counsel", "legal", "accountant", "customer success", "copywriter", "interpreter",
                 "intern", "internship", "unpaid", "trainer", "trainers", "student", "working student",
                 "learning & development", "people partner", "human resources"]
# skipped only when the title has no clear engineering word ("Software Engineer, Marketing Tech" stays)
SOFT_EXCLUDE_TITLE = ["marketing", "compliance", "finance", "designer", "design", "customer support",
                      "support specialist", "service desk", "help desk", "talent", "operations analyst"]
def user_title_excluded(title: str, cfg: dict) -> str | None:
    """Titles you never want, from "exclude_titles" in hirify_agent.json (applies to Hirify and all boards)."""
    t = (title or "").lower()
    return next((w for w in cfg.get("exclude_titles") or []
                 if re.search(r"(?<![\w])" + re.escape(w.lower()) + r"(?![\w])", t)), None)


def user_url_excluded(urls, company: str, cfg: dict) -> str | None:
    """Sites/companies you never want, from "exclude_domains" (e.g. "mercor" blocks work.mercor.com and Mercor)."""
    words = [w.lower() for w in cfg.get("exclude_domains") or []]
    hosts = [urllib.parse.urlparse(u).netloc.lower() for u in urls if u and str(u).startswith("http")]
    for w in words:
        if any(re.search(r"(?:^|\.)" + re.escape(w) + r"(?:\.|$)", h.split(":")[0]) for h in hosts) \
                or re.search(r"(?<![\w])" + re.escape(w) + r"(?![\w])", (company or "").lower()):
            return w
    return None


TECH_TITLE = re.compile(r"software|developer|programmer|engineering|data scien|machine learning|\bml\b|\bai\b|"
                        r"devops|\bsre\b|backend|back-end|frontend|front-end|full[- ]?stack|dynamics 365|"
                        r"salesforce developer|\bcrm\b|\berp\b|architect", re.I)
TITLE_GEO = re.compile(  # countries/regions outside Europe that boards put in the title
    r"\b(?:US|USA|U\.S\.|United States|Canada|Canadian|LATAM|Latin America|Mexico|Brazil|Argentina|Colombia|"
    r"Costa Rica|Chile|Peru|India|APAC|Asia|Philippines|Singapore|Japan|Australia|New Zealand|"
    r"South Africa|Nigeria|Kenya|Egypt|Israel|UAE|Dubai|Saudi|Pakistan|Vietnam|Indonesia|Malaysia|"
    r"China|Korea|Taiwan|NA|North America|AMER|Americas)\b")
WWR_FEEDS = ["remote-back-end-programming-jobs", "remote-front-end-programming-jobs",
             "remote-full-stack-programming-jobs", "remote-devops-sysadmin-jobs", "remote-product-jobs"]


# ------------------------------------------------------------------ http
def get(url: str, accept: str = "application/json") -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    for attempt in range(2):  # one retry: flaky DNS
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt:
                raise
            time.sleep(3)


def _list(v) -> list[str]:
    if isinstance(v, list):
        return [str(x) for x in v if str(x).strip()]
    return [x.strip() for x in re.split(r"[,;/|]", str(v or "")) if x.strip()]


def job(src, jid, title, company, url, apply_url="", locations=(), remote=True, tags=(), desc="",
        posted="", salary="") -> dict:
    jid = re.sub(r"[^\w.-]+", "_", str(jid).split("?")[0]).strip("_")[:80]  # safe as a Windows filename
    return {"source": src, "id": f"{src}-{jid}", "title": html.unescape(str(title or "")).strip(),
            "company": html.unescape(str(company or "")).strip(), "url": url, "apply_url": apply_url or url,
            "locations": list(locations), "remote": remote, "tags": [str(t) for t in tags if t],
            "description": html_to_text(desc or ""), "posted": str(posted or ""), "salary": salary}


# ------------------------------------------------------------------ fetchers
def fetch_remoteok() -> list[dict]:
    data = json.loads(get("https://remoteok.com/api"))
    out = []
    for j in data[1:]:  # [0] is the legal notice
        sal = f"{j.get('salary_min')}-{j.get('salary_max')} USD" if j.get("salary_max") else ""
        out.append(job("remoteok", j.get("id"), j.get("position"), j.get("company"), j.get("url"),
                       j.get("apply_url"), _list(j.get("location")), True, j.get("tags") or [],
                       j.get("description"), j.get("date"), sal))
    return out


def fetch_remotive() -> list[dict]:
    data = json.loads(get("https://remotive.com/api/remote-jobs"))
    out = []
    for j in data.get("jobs") or []:
        cat = re.sub(r"[^a-z]+", "-", str(j.get("category", "")).lower()).strip("-")
        if cat and cat not in REMOTIVE_TECH and not any(c in cat for c in ("software", "devops", "data", "qa")):
            continue
        out.append(job("remotive", j.get("id"), j.get("title"), j.get("company_name"), j.get("url"), j.get("url"),
                       _list(j.get("candidate_required_location")), True, (j.get("tags") or []) + [j.get("category")],
                       j.get("description"), j.get("publication_date"), j.get("salary") or ""))
    return out


def fetch_wwr() -> list[dict]:
    out, seen = [], set()
    for feed in WWR_FEEDS:
        xml = get(f"https://weworkremotely.com/categories/{feed}.rss", "application/rss+xml")
        for it in re.findall(r"<item>(.*?)</item>", xml, re.S):
            f = lambda tag: html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "",
                                                 (re.search(rf"<{tag}>(.*?)</{tag}>", it, re.S) or [None, ""])[1])).strip()
            link = f("link") or f("guid")
            if link in seen:
                continue
            seen.add(link)
            title = f("title")
            company, _, role = title.partition(": ")
            out.append(job("wwr", link.rstrip("/").rsplit("/", 1)[-1], role or title, company if role else "",
                           link, link, _list(f("region")), True, [f("category"), feed], f("description"), f("pubDate")))
    return out


def fetch_himalayas(pages: int = 5) -> list[dict]:
    out, cursor = [], None
    for _ in range(pages):
        url = "https://himalayas.app/jobs/api?limit=20" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
        data = json.loads(get(url))
        for j in data.get("jobs") or []:
            sal = f"{j.get('minSalary')}-{j.get('maxSalary')} {j.get('currency') or ''}".strip() if j.get("maxSalary") else ""
            out.append(job("himalayas", j.get("guid", "").rstrip("/").rsplit("/", 1)[-1] or j.get("title"),
                           j.get("title"), j.get("companyName"), j.get("guid"), j.get("applicationLink"),
                           j.get("locationRestrictions") or [], True,
                           (j.get("categories") or []) + (j.get("parentCategories") or []),
                           j.get("description") or j.get("excerpt"), j.get("pubDate"), sal))
        cursor = data.get("nextCursor")
        if not cursor:
            break
    return out


def fetch_jobicy() -> list[dict]:
    data = json.loads(get("https://jobicy.com/api/jobs?count=100&industry=engineering,data-science"))
    out = []
    for j in data.get("jobs") or []:
        sal = f"{j.get('salaryMin')}-{j.get('salaryMax')} {j.get('salaryCurrency') or ''}".strip() if j.get("salaryMax") else ""
        out.append(job("jobicy", j.get("id"), j.get("jobTitle"), j.get("companyName"), j.get("url"), j.get("url"),
                       _list(j.get("jobGeo")), True, _list(j.get("jobIndustry")) + [str(j.get("jobLevel") or "")],
                       j.get("jobDescription") or j.get("jobExcerpt"), j.get("pubDate"), sal))
    return out


def fetch_arbeitnow() -> list[dict]:
    data = json.loads(get("https://www.arbeitnow.com/api/job-board-api"))
    return [job("arbeitnow", j.get("slug"), j.get("title"), j.get("company_name"), j.get("url"), j.get("url"),
                [] if j.get("remote") else _list(j.get("location")), bool(j.get("remote")), j.get("tags") or [],
                j.get("description"), j.get("created_at"))
            for j in data.get("data") or []]


def _rss_items(xml: str) -> list[dict]:
    out = []
    for it in re.findall(r"<item>(.*?)</item>", xml, re.S):
        def f(tag):
            m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", it, re.S)
            return html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", m.group(1))).strip() if m else ""
        cats = [html.unescape(c).strip() for c in re.findall(r"<category>(.*?)</category>", it, re.S) if c.strip()]
        out.append({"title": f("title"), "link": f("link") or f("guid"), "description": f("description"),
                    "pubDate": f("pubDate"), "company": f("company"), "location": f("location"), "tags": f("tags"),
                    "categories": cats})
    return out


DOU_TECH_CATEGORIES = [".NET", "AI/ML", "Android", "Architect", "Big Data", "Blockchain", "C++", "Data Engineer",
                       "Data Science", "DBA", "DevOps", "Embedded", "Engineering Manager", "Erlang", "ERP/CRM",
                       "Flutter", "Front End", "Golang", "iOS/macOS", "Java", "Node.js", "PHP", "Product Manager",
                       "Project Manager", "Python", "QA", "React Native", "Ruby", "Rust", "Salesforce", "SAP",
                       "Scala", "Security", "SysAdmin"]


def fetch_dou(category: str = "") -> list[dict]:
    """jobs.dou.ua official RSS, remote vacancies (optionally one category; each feed = its 25 newest).
    Title: '<role> в <Company>, <salary>, <city>, за кордоном, віддалено'."""
    out = []
    url = "https://jobs.dou.ua/vacancies/feeds/?remote" + (f"&category={urllib.parse.quote(category)}" if category else "")
    for it in _rss_items(get(url, "application/rss+xml")):
        role, _, rest = it["title"].rpartition(" в ")
        parts = [p.strip() for p in rest.split(",")] if role else [it["title"]]
        company, places = (parts[0], parts[1:]) if role else ("", [])
        # "за кордоном" = abroad (open outside Ukraine); remote + Ukrainian cities = Ukraine-based;
        # plain "віддалено" (remote, no city) = not restricted here -> the posting text decides
        salary = next((p for p in places if re.search(r"[$€£\d]", p)), "")  # "$1500–2500", "від 3000"
        cities = [p for p in places if p not in ("віддалено", "за кордоном") and p != salary]
        locs = ["Worldwide"] if "за кордоном" in places else (["Ukraine (" + ", ".join(cities) + ")"] if cities else [])
        jid = re.search(r"/vacancies/(\d+)", it["link"])
        out.append(job("dou", jid.group(1) if jid else it["link"], role or it["title"], company,
                       it["link"].split("?")[0], "", locs, True, [], it["description"], it["pubDate"],
                       html.unescape(salary).replace("\xa0", " ")))
    return out


def fetch_djinni() -> list[dict]:
    """djinni.co public RSS (remote jobs). Company + applicant location come from the job page (enrich_djinni)."""
    out = []
    for it in _rss_items(get("https://djinni.co/jobs/rss/?employment=remote", "application/rss+xml")):
        jid = re.search(r"/jobs/(\d+)", it["link"])
        out.append(job("djinni", jid.group(1) if jid else it["link"], it["title"], "", it["link"], "", [], True,
                       it["categories"], it["description"], it["pubDate"]))
    return out


def fetch_remoteyeah() -> list[dict]:
    """remoteyeah.com RSS (linked from their homepage)."""
    out = []
    for it in _rss_items(get("https://remoteyeah.com/rss.xml", "application/rss+xml")):
        title = re.sub(r"^\s*Remote\s+", "", it["title"])
        if it["company"]:
            title = re.sub(rf"\s+at\s+{re.escape(it['company'])}\s*$", "", title)
        out.append(job("remoteyeah", it["link"].rstrip("/").rsplit("/", 1)[-1], title, it["company"], it["link"], "",
                       _list(it["location"]), True, _list(it["tags"]) + it["categories"], it["description"],
                       it["pubDate"]))
    return out


def fetch_jobgether() -> list[dict]:
    """jobgether.com feed for AI agents (/astroapi/ai/jobs.json, explicitly allowed in their robots.txt).
    It has no description; enrich_from_page reads the offer page for it."""
    data = json.loads(get("https://jobgether.com/astroapi/ai/jobs.json?limit=100"))
    out = []
    for j in data.get("jobs") or []:
        remote = "remote" in str(j.get("remote", "")).lower()
        out.append(job("jobgether", j.get("id"), j.get("title"), j.get("company"), j.get("url"), "",
                       _list(j.get("location")), remote, (j.get("jobFunctions") or []) + [j.get("experience") or ""],
                       "", j.get("postedAt"), j.get("salaryRange") or ""))
    return out


def enrich_djinni(j: dict) -> None:
    """Djinni pages carry JobPosting JSON-LD: company + where applicants may live."""
    from real_job import _jsonld_objects, fetch
    _, page = fetch(j["url"])
    # "Required languages" sidebar (not in the description or JSON-LD): English | B1 | Ukrainian | B2 ...
    text = html_to_text(page)
    m = re.search(r"Required languages\s*\n(.*?)(?:\n\s*Published|\n\s*\d+ views|$)", text, re.S)
    if m:
        names = [ln.strip() for ln in m.group(1).splitlines()
                 if ln.strip() and not re.search(r"\b[ABC][12]\b|native|fluent|intermediate|advanced|proficient|"
                                                  r"beginner|elementary|^-$", ln.strip(), re.I)]
        j["required_languages"] = names
    for o in _jsonld_objects(page):
        if o.get("@type") != "JobPosting":
            continue
        j["company"] = j["company"] or ((o.get("hiringOrganization") or {}).get("name") or "")
        reqs = o.get("applicantLocationRequirements") or []
        locs = []
        for r in reqs if isinstance(reqs, list) else [reqs]:
            a = (r or {}).get("address") or {}
            locs += [str(a[k]) for k in ("addressRegion", "addressCountry", "addressLocality") if a.get(k)]
            if r.get("name"):
                locs.append(str(r["name"]))
        j["locations"] = locs
        j["remote"] = o.get("jobLocationType") == "TELECOMMUTE" or j["remote"]
        if not j["description"]:
            j["description"] = html_to_text(o.get("description") or "")
        return


def enrich_from_page(j: dict) -> None:
    """Feeds without a description: read it from the job page."""
    if not j["description"]:
        r = read_job(j["url"])
        j["description"] = r.get("description") or ""


def _norm_title(t: str) -> str:
    t = re.sub(r"\(.*?\)|\[.*?\]", " ", (t or "").lower())
    t = re.sub(r"\b(?:remote|sr|jr)\b|[^a-z0-9+#]+", " ", t)
    return " ".join(t.split())


def _title_match(a: str, b: str) -> bool:
    x, y = _norm_title(a), _norm_title(b)
    if not x or not y:
        return False
    if x == y:
        return True
    wx, wy = set(x.split()), set(y.split())
    return len(wx & wy) / max(len(wx | wy), 1) >= 0.8


def _ats_slugs(company: str, homepage: str = "") -> list[str]:
    c = re.sub(r"[,.]?\s*\b(?:inc|llc|ltd|gmbh|corp|corporation|co|company|plc|s\.?a|b\.?v|ag|limited)\b\.?",
               "", (company or "").lower()).strip()
    words = re.findall(r"[a-z0-9]+", c)
    slugs = ["".join(words), "-".join(words)]
    host = urllib.parse.urlparse(homepage or "").netloc.lower().removeprefix("www.")
    if host:
        slugs.append(host.split(".")[0])
    return [s for s in dict.fromkeys(slugs) if s]


def find_employer_url(company: str, title: str, homepage: str = "") -> str:
    """Find the employer's own posting on public ATS job boards (Greenhouse, Lever, Ashby, Workable,
    SmartRecruiters) by company + title. Returns "" when not found."""
    def try_json(url):
        try:
            return json.loads(get(url))
        except Exception:
            return None
    for s in _ats_slugs(company, homepage):
        d = try_json(f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs")
        for p in (d or {}).get("jobs") or []:
            if _title_match(p.get("title"), title):
                return p.get("absolute_url") or ""
        for api in ("api.lever.co", "api.eu.lever.co"):
            d = try_json(f"https://{api}/v0/postings/{s}?mode=json")
            for p in d if isinstance(d, list) else []:
                if _title_match(p.get("text"), title):
                    return p.get("hostedUrl") or ""
        d = try_json(f"https://api.ashbyhq.com/posting-api/job-board/{s}")
        for p in (d or {}).get("jobs") or []:
            if _title_match(p.get("title"), title):
                return p.get("jobUrl") or ""
        d = try_json(f"https://apply.workable.com/api/v1/widget/accounts/{s}")
        for p in (d or {}).get("jobs") or []:
            if _title_match(p.get("title"), title):
                return p.get("url") or p.get("shortlink") or ""
        d = try_json(f"https://api.smartrecruiters.com/v1/companies/{s}/postings?limit=100")
        for p in (d or {}).get("content") or []:
            if _title_match(p.get("name"), title):
                return f"https://jobs.smartrecruiters.com/{s}/{p.get('id')}"
    return ""


def enrich_remoteyeah(j: dict) -> None:
    """RemoteYeah RSS has a short description; the job page's JobPosting JSON-LD has the full posting,
    the countries applicants may live in, and whether it is really remote (TELECOMMUTE).
    (The employer link sits behind RemoteYeah's "Apply now" form, so it is not read.)"""
    from real_job import _jsonld_objects, fetch
    _, page = fetch(j["url"])
    for o in _jsonld_objects(page):
        if o.get("@type") != "JobPosting":
            continue
        j["company"] = j["company"] or ((o.get("hiringOrganization") or {}).get("name") or "")
        reqs = o.get("applicantLocationRequirements") or []
        locs = []
        for r in reqs if isinstance(reqs, list) else [reqs]:
            if isinstance(r, dict):
                a = r.get("address") or {}
                locs += [str(a[k]) for k in ("addressRegion", "addressCountry") if isinstance(a, dict) and a.get(k)]
                if r.get("name"):
                    locs.append(str(r["name"]))
        if locs:
            j["locations"] = list(dict.fromkeys(locs))
        jlt = o.get("jobLocationType")
        if jlt:
            j["remote"] = "TELECOMMUTE" in (jlt if isinstance(jlt, list) else [jlt])
        full = html_to_text(o.get("description") or "")
        if len(full) > len(j["description"] or ""):
            j["description"] = full
        j["homepage"] = (o.get("hiringOrganization") or {}).get("sameAs") or ""
        return


ENRICH = {"djinni": enrich_djinni, "jobgether": enrich_from_page, "remoteyeah": enrich_remoteyeah}

FETCHERS = {"remoteok": fetch_remoteok, "remotive": fetch_remotive, "wwr": fetch_wwr,
            "himalayas": fetch_himalayas, "jobicy": fetch_jobicy, "arbeitnow": fetch_arbeitnow,
            "dou": fetch_dou, "djinni": fetch_djinni, "remoteyeah": fetch_remoteyeah, "jobgether": fetch_jobgether}


# ------------------------------------------------------------------ filters
OPEN = re.compile(r"worldwide|anywhere|global|world|europe|emea|\beu\b|european|\bcet\b|\bcest\b|"
                  r"serbia|belgrade|balkan|international|all countries|no restriction", re.I)
NEUTRAL = {"", "remote", "remote job", "fully remote", "100% remote", "work from home", "wfh"}


def location_ok(j: dict) -> tuple[bool, str]:
    if not j["remote"]:
        return False, "onsite/hybrid" + (f" in {', '.join(j['locations'][:2])}" if j["locations"] else "")
    locs = [l.strip().lower() for l in j["locations"]]
    if all(l in NEUTRAL for l in locs):
        return True, ""  # no restriction given -> worldwide (the text rules still check the description)
    if any(OPEN.search(l) for l in locs):
        return True, ""
    return False, "only for " + ", ".join(j["locations"][:3])


def dedupe_key(company: str, title: str) -> str:
    norm = lambda s: re.sub(r"[^a-z0-9]+", "", (s or "").lower())
    title = re.sub(r"\(.*?\)", "", title or "")  # "Engineer (AI)" == "Engineer"
    return norm(company) + "|" + norm(title)


# ------------------------------------------------------------------ main step
def check_extra_sources(cfg: dict, state: dict, hooks: dict) -> int:
    """hooks: functions from hirify_agent (matches_keywords, check_text, notify, open_url, queue_resume,
    save_state, csv_log, csv_header, jobs_dir, skip_csv)."""
    srcs = {**DEFAULT_SOURCES, **(cfg.get("extra_sources") or {})}
    state.setdefault("ext_seen", [])
    state.setdefault("ext_last", {})
    state.setdefault("ext_baseline", [])
    state.setdefault("seen_keys", [])
    seen, keys = set(state["ext_seen"]), set(state["seen_keys"])
    now, found = time.time(), 0
    for name, sc in srcs.items():
        if isinstance(sc, (int, float)):
            sc = {"enabled": True, "every_minutes": sc}
        if not sc.get("enabled", True) or name not in FETCHERS:
            continue
        if now - state["ext_last"].get(name, 0) < float(sc.get("every_minutes", 60)) * 60:
            continue  # not due yet
        try:
            jobs = FETCHERS[name]()
        except Exception as e:
            log.warning("source %s: %s", name, e)
            state["ext_last"][name] = now - float(sc.get("every_minutes", 60)) * 60 + 300  # retry in 5 min
            continue
        state["ext_last"][name] = now
        fresh = [j for j in jobs if j["id"] not in seen]
        if name not in state["ext_baseline"]:  # first fetch: remember, don't alert on the backlog
            state["ext_seen"] += [j["id"] for j in fresh]
            state["ext_baseline"].append(name)
            seen.update(j["id"] for j in fresh)
            log.info("source %s: first run, %d current jobs marked as seen", name, len(fresh))
            hooks["save_state"](state)
            continue
        log.info("source %s: %d jobs, %d new", name, len(jobs), len(fresh))
        for j in fresh:
            seen.add(j["id"])
            state["ext_seen"].append(j["id"])
            found += _process(j, cfg, state, keys, hooks)
            hooks["save_state"](state)
    state["ext_seen"] = state["ext_seen"][-20000:]
    state["seen_keys"] = state["seen_keys"][-5000:]
    return found


def _skip(j, why, hooks):
    log.info("skip [%s] %s (%s)", j["source"], j["title"], why)
    p = hooks["skip_csv"]
    new = not p.exists()
    with open(p, "a", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["Time", "Search", "VacancyID", "Title", "Reason", "URL", "RealURL"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), j["source"], j["id"], j["title"], why,
                    j["url"], j["apply_url"]])
    return 0


def _process(j: dict, cfg: dict, state: dict, keys: set, hooks: dict) -> int:
    if j["company"] and dedupe_key(j["company"], j["title"]) in keys:  # cheap early exit
        return _skip(j, "duplicate of a job already seen on another board", hooks)
    card = {"vacancy_id": j["id"], "title": j["title"], "skills": j["tags"], "specializations": [],
            "grades": [], "work_format": ["remote"], "remote_type": None, "regions": [], "cities": j["locations"],
            "english_level": None, "salary": j["salary"] or None, "_feed": j["source"]}
    # tech topic must show in the TITLE (board categories/tags are too broad to trust)
    has = lambda w: re.search(r"(?<![\w])" + re.escape(w.lower()) + r"(?![\w])", j["title"].lower())
    bad = user_title_excluded(j["title"], cfg) or next(
        (w for w in cfg.get("exclude_title_keywords", EXCLUDE_TITLE) if has(w)), None)
    if not bad and not TECH_TITLE.search(j["title"]):
        bad = next((w for w in SOFT_EXCLUDE_TITLE if has(w)), None)
    if bad:
        return _skip(j, f"non-engineering title ('{bad}')", hooks)
    ok, why = hooks["matches_keywords"](dict(card, skills=[]), None, cfg)
    if not ok:
        return _skip(j, f"not a tech role by title ({why})", hooks)
    # restrictions written into the title ("Developer - Canada", "Engineer (LATAM)", "... - Deutsch")
    m = TITLE_GEO.search(j["title"])
    if m and not OPEN.search(j["title"]):
        return _skip(j, f"title limited to {m.group(0)}", hooks)
    if cfg.get("exclude_hybrid", True) and re.search(r"\b(?:hybrid|on-?site|in-?office)\b(?!\s+(?:cloud|app|mobile|search))",
                                                     j["title"], re.I):
        return _skip(j, "hybrid/onsite in title", hooks)
    from job_rules import LANGUAGES
    for lang, names in LANGUAGES.items():
        if any(re.search(r"(?<![\w])" + re.escape(n) + r"(?![\w])", j["title"], re.I) for n in names if n.isascii()) \
                or re.search(r"\bdeutsch|:in\b|\(m/w/d\)|\(w/m/d\)", j["title"], re.I):
            return _skip(j, f"title asks for {lang if lang in j['title'].lower() else 'another language'}", hooks)
    # some feeds lack company / location / description: read the job page (only for jobs still in the running)
    if j["source"] in ENRICH:
        try:
            ENRICH[j["source"]](j)
        except Exception as e:
            log.warning("enrich %s: %s", j["id"], e)
        card["cities"] = j["locations"]
    bad = user_url_excluded([j["url"], j["apply_url"]], j["company"], cfg)
    if bad:
        return _skip(j, f"excluded site/company ('{bad}')", hooks)
    allowed = {a.lower() for a in cfg.get("allowed_languages") or ["english"]}
    other =[l for l in j.get("required_languages") or [] if l.lower() not in allowed]
    if other:
        return _skip(j, f"requires {', '.join(other).lower()} (board's 'Required languages')", hooks)
    key = dedupe_key(j["company"], j["title"])
    if key in keys:
        return _skip(j, "duplicate of a job already seen on another board", hooks)
    keys.add(key)
    state["seen_keys"].append(key)
    ok, why = location_ok(j)
    if not ok:
        return _skip(j, why, hooks)
    # real posting: the board text, plus the employer's page when the apply link leads elsewhere
    real = {"url": j["url"], "final_url": j["url"], "source": j["source"], "title": j["title"],
            "company": j["company"], "location": ", ".join(j["locations"]) or "Remote", "posted": j["posted"],
            "description": j["description"], "error": None}
    if j["source"] == "remoteyeah" and "remoteyeah.com" in (j["apply_url"] or "remoteyeah.com"):
        try:  # employer link is behind RemoteYeah's Apply form: look the job up on public ATS boards instead
            j["apply_url"] = find_employer_url(j["company"], j["title"], j.get("homepage") or "") or j["apply_url"]
        except Exception as e:
            log.warning("employer lookup %s: %s", j["id"], e)
    board_host = urllib.parse.urlparse(j["url"]).netloc
    if j["apply_url"] and urllib.parse.urlparse(j["apply_url"]).netloc not in ("", board_host):
        ext = read_job(j["apply_url"])
        if ext.get("description") and len(ext["description"]) > len(j["description"]) * 0.5:
            real = ext
    bad = user_url_excluded([real.get("final_url") or ""], real.get("company") or "", cfg)
    if bad:
        return _skip(j, f"excluded site/company ('{bad}')", hooks)
    text ="\n".join([j["description"], real.get("description") or ""])
    ok, why = hooks["check_text"](text, real.get("description") or j["description"], cfg)
    if not ok:
        return _skip(j, why, hooks)
    # ---- alert
    detail = {"title": j["title"], "company": j["company"], "description": j["description"],
              "created_at": j["posted"]}
    _save(j, card, detail, real, hooks)
    title = f"{j['title']} @ {j['company']}" if j["company"] else j["title"]
    log.info("NEW [%s] %s | %s | %s", j["source"], title, ", ".join(j["locations"]) or "remote", j["url"])
    hooks["notify"](title, f"{j['source']} | {', '.join(j['locations']) or 'Remote'}"
                    + (f" | {j['salary']}" if j["salary"] else ""), j["apply_url"] or j["url"], cfg)
    if cfg.get("open_in_browser"):
        for u in dict.fromkeys([j["url"], real.get("final_url") or j["apply_url"]]):
            if u:
                hooks["open_url"](u, cfg)
                time.sleep(0.7)
    if "log_alert" in hooks:
        lvl = next((t for t in j["tags"] if re.search(r"senior|junior|middle|lead|staff|principal|mid", t, re.I)), "")
        hooks["log_alert"]({"Source": j["source"], "Title": j["title"], "Company": j["company"],
                            "Location": ", ".join(j["locations"]) or "Remote (no restriction listed)",
                            "Remote": "remote" if j["remote"] else "onsite/hybrid", "Salary": j["salary"],
                            "Seniority": lvl, "Skills": ", ".join(t for t in j["tags"] if t != lvl)[:300],
                            "Posted": j["posted"], "JobURL": j["url"], "ApplyURL": j["apply_url"], "JobID": j["id"]})
    if cfg.get("generate_resume"):
        hooks["queue_resume"](card, detail, None, real, j["url"], title, cfg)
    return 1


def _save(j, card, detail, real, hooks) -> None:
    d: Path = hooks["jobs_dir"]
    d.mkdir(exist_ok=True)
    (d / f"{j['id']}.json").write_text(json.dumps(
        {"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "url": j["url"],
         "apply_links": [j["apply_url"]], "card": card, "detail": detail, "reveal": None, "real_posting": real,
         "source_job": {k: v for k, v in j.items() if k != "description"}}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    (d / f"{j['id']}.txt").write_text("\n".join([
        j["title"], f"Company:  {j['company'] or '-'}", f"Location: {', '.join(j['locations']) or 'Remote'}",
        f"Salary:   {j['salary'] or '-'}", f"Tags:     {', '.join(j['tags'])}", f"Posted:   {j['posted']}",
        f"Source:   {j['source']}", f"URL:      {j['url']}", f"Apply:    {j['apply_url']}", "",
        real.get("description") or j["description"]]), encoding="utf-8")
    p = hooks["csv_log"]
    new = not p.exists()
    with open(p, "a", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(hooks["csv_header"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), j["source"], j["id"], j["title"], j["company"],
                    j["salary"], "", "remote", ", ".join(j["locations"]), ", ".join(j["tags"]), j["posted"], "",
                    j["url"], j["apply_url"], f"hirify_jobs/{j['id']}.txt"])
