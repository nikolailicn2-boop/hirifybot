"""
Hirify job watcher -- runs in the Windows background, detects new Hirify vacancies and
saves their full details.

It uses Hirify's *official* Agent REST API (https://api.hirify.me/api/agent), which is the
only automated access Hirify's terms (section 3) allow. Scraping the site or calling its
internal API is forbidden there.

Setup (once)
  1. On https://hirify.me/mcp-api choose "API", accept the terms and create a personal key
     (Agent access is part of Hirify Plus).
  2. Copy hirify_agent.example.json -> hirify_agent.json and put the key in it
     (or set the environment variable HIRIFY_API_KEY instead).
  3. Either set "feed_id" to one of your saved searches (python hirify_agent.py --feeds
     lists them), or describe a search in "filters".

Run
  python hirify_agent.py --once        test: one check, prints to the console
  python hirify_agent.py --feeds       list your saved searches (feed ids)
  python hirify_agent.py --test-toast  show a sample notification
  pythonw hirify_agent.py              run in the background (no window)
  python hirify_agent.py --install     start in the background now and at every logon
  python hirify_agent.py --uninstall   remove from logon and stop it
  python hirify_agent.py --stop        stop the background copy

Output (next to this script)
  hirify_jobs/<id>.json   full vacancy details as returned by the API
  hirify_jobs.csv         one summary row per new vacancy
  hirify_agent.log        activity / errors
"""
from __future__ import annotations

import argparse
import csv
import ctypes
import json
import logging
import os
import queue
import re
import subprocess
import threading
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from job_rules import check_text
from real_job import read_job

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "hirify_agent.json"
STATE = HERE / "hirify_state.json"
PIDFILE = HERE / "hirify_agent.pid"
LOGFILE = HERE / "hirify_agent.log"
JOBS_DIR = HERE / "hirify_jobs"
CSV_LOG = HERE / "hirify_jobs.csv"
STARTUP_LNK = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup\Hirify Job Watch.lnk"

API = "https://api.hirify.me/api/agent"
SITE = "https://hirify.me/jobs/"
APP_ID = "Hirify Job Watch"
USER_AGENT = "hirify-job-watch/1.0 (personal job search)"

DEFAULTS = {
    "api_key": "",
    "feed_ids": "all",          # "all" active saved searches, a list of ids, or [] to use "filters"
    "filters": {},              # used when feed_ids is empty; see GET /api/agent/filters/guide
    "poll_minutes": 15,
    "per_page": 50,
    "fetch_details": True,      # GET /vacancies/{id} for each new one (uses the daily read allowance)
    "max_details_per_check": 30,
    "include_keywords": [],     # alert only if ANY of these whole words/phrases appears (empty = everything)
    "exclude_keywords": [],     # ...and NONE of these appears
    "keywords_in_description": True,  # also search the full description (reads details of new jobs)
    "locations": {
        "include": [],          # alert only if the job is in ANY of these: country/region (serbia, europe,
                                #   united_states), city (belgrade), or "worldwide" = remote from anywhere
        "exclude": [],          # skip if the job is in any of these
        "work_format": [],      # allowed formats: remote / hybrid / onsite (empty = any)
        "allow_unknown": True,  # jobs with no location info pass the include list
    },
    "vacancy_languages": [],    # only jobs written/required in these languages, e.g. ["en"] (empty = any)
    "toast": True,
    "reveal_apply_link": True,  # get the real posting URL via the official reveal (200/day allowance)
    "max_reveals_per_check": 30,
    "read_real_posting": True,  # read the job description from the real link (real_job.py)
    "open_in_browser": False,   # open each new job in Chrome: Hirify page, then the real posting
    "open_hirify_page": True,   # False = open only the real posting (Hirify page if none found)
    "chrome_profile": "",       # Chrome profile: folder ("Profile 3"), account email or name
    "chrome_path": "",          # optional; found automatically
    "generate_resume": True,    # tailored resume JSON + PDF per alerted job (resume_gen.py, needs Claude API key)
    "resume_backend": "auto",   # "claude_code" (your Claude plan, no key) | "api" | "auto"
    "claude_code_model": "opus",
    "anthropic_api_key": "",    # or env var ANTHROPIC_API_KEY
    "resume_model": "claude-opus-5-5",
    "resume_effort": "high",
    "open_resume_pdf": False,   # open the PDF when it is ready (the toast always links to it)
    "max_resumes_per_day": 15,  # cap on generated resumes per day (each uses Claude plan / API credit)
    "extra_sources_enabled": True,  # RemoteOK, Remotive, WWR, Himalayas, Jobicy, Arbeitnow
    "extra_sources": {},        # per source: {"enabled": bool, "every_minutes": n}; see extra_sources.py
}

log = logging.getLogger("hirify")


# ------------------------------------------------------------------ setup helpers
def setup_logging(console: bool) -> None:
    for s in (sys.stdout, sys.stderr):  # Cyrillic titles on a cp1252 console
        if s and hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    log.setLevel(logging.INFO)
    fh = RotatingFileHandler(LOGFILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(fh)
    if console and sys.stdout:  # pythonw has no stdout
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        log.addHandler(sh)


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG.exists():
        cfg.update(json.loads(CONFIG.read_text(encoding="utf-8-sig")))
    cfg["api_key"] = os.environ.get("HIRIFY_API_KEY") or cfg.get("api_key") or ""
    if not cfg["api_key"]:
        raise SystemExit(f"No API key. Put it in {CONFIG} (\"api_key\") or set HIRIFY_API_KEY. "
                         "Create one at https://hirify.me/mcp-api")
    cfg["poll_minutes"] = max(5, float(cfg["poll_minutes"]))  # be polite to the API
    cfg["per_page"] = min(50, max(1, int(cfg["per_page"])))
    return cfg


def load_state() -> dict:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except ValueError:
            log.warning("state file unreadable, starting fresh")
    return {"seen": [], "baseline_done": False}


def save_state(state: dict) -> None:
    state["seen"] = state["seen"][-5000:]  # keep it bounded
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(STATE)


# ------------------------------------------------------------------ API client
class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: float | None = None):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status, self.code, self.retry_after = status, code, retry_after


def flatten_params(prefix: str, value, out: list) -> None:
    """{'filters': {'skills': ['python']}} -> filters[skills][]=python (Laravel-style query)."""
    if isinstance(value, dict):
        for k, v in value.items():
            flatten_params(f"{prefix}[{k}]" if prefix else k, v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            flatten_params(f"{prefix}[]", v, out)
    elif value is not None:
        out.append((prefix, str(value).lower() if isinstance(value, bool) else str(value)))


class Hirify:
    def __init__(self, key: str):
        self.key = key

    def get(self, path: str, params: dict | None = None, method: str = "GET") -> dict:
        q: list = []
        flatten_params("", params or {}, q)
        url = API + path + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, method=method, data=b"{}" if method == "POST" else None, headers={
            "Authorization": f"Bearer {self.key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                err = json.loads(raw).get("error") or {}
            except ValueError:
                err = {"message": raw[:200]}
            ra = e.headers.get("Retry-After") or err.get("retry_after")
            raise ApiError(e.code, err.get("code", ""), err.get("message", ""),
                           float(ra) if ra not in (None, "") else None) from None
        if not body.get("ok", True):
            err = body.get("error") or {}
            raise ApiError(200, err.get("code", ""), err.get("message", ""))
        return body

    def me(self) -> dict:
        return self.get("/me").get("data") or {}

    def feeds(self) -> list:
        return self.get("/feeds").get("data") or []

    def feed_ids(self, cfg: dict) -> dict[int, str]:
        """{feed_id: name} to watch, re-read each check so new saved searches are picked up."""
        want = cfg.get("feed_ids")
        if cfg.get("feed_id"):  # older single-feed config
            want = [cfg["feed_id"]]
        if not want:
            return {}
        feeds = {int(f["id"]): f.get("name") or str(f["id"]) for f in self.feeds() if f.get("is_active", True)}
        if want == "all":
            return feeds
        return {int(i): feeds.get(int(i), str(i)) for i in want}

    def latest(self, cfg: dict) -> list[dict]:
        """Newest cards across the watched feeds; each card gets a '_feed' name."""
        feeds = self.feed_ids(cfg)
        if not feeds:
            body = self.get("/vacancies", {"filters": cfg.get("filters") or {}, "page": 1,
                                           "per_page": cfg["per_page"], "mode": "compact"})
            return [dict(c, _feed="search") for c in body.get("data") or []]
        out, ids = [], set()
        for fid, name in feeds.items():
            body = self.get(f"/feeds/{fid}/vacancies", {"page": 1, "per_page": cfg["per_page"]})
            for c in body.get("data") or []:
                if c.get("vacancy_id") not in ids:
                    ids.add(c.get("vacancy_id"))
                    out.append(dict(c, _feed=name))
        return out

    def detail(self, vacancy_id: int) -> dict:
        return self.get(f"/vacancies/{int(vacancy_id)}").get("data") or {}

    def reveal(self, vacancy_id: int) -> dict:
        """Official 'how to apply': the real posting link / contacts (daily contact allowance)."""
        return self.get(f"/vacancies/{int(vacancy_id)}/reveal", method="POST").get("data") or {}


def apply_links(reveal: dict | None) -> list[str]:
    """Openable links from a reveal: real posting URLs first, then Telegram/email contacts."""
    urls, other = [], []
    for c in (reveal or {}).get("contacts") or []:
        t, v = str(c.get("type") or "").lower(), str(c.get("value") or "").strip()
        if not v:
            continue
        if v.startswith(("http://", "https://")):
            urls.append(v)
        elif t == "telegram":
            other.append("https://t.me/" + v.lstrip("@").removeprefix("t.me/"))
        elif t == "email" or "@" in v:
            other.append("mailto:" + v.removeprefix("mailto:"))
    return urls + other


# ------------------------------------------------------------------ formatting
def fmt_salary(s) -> str:
    if not s:
        return ""
    if not isinstance(s, dict):
        return str(s)
    lo = s.get("from") or s.get("min") or s.get("salary_from")
    hi = s.get("to") or s.get("max") or s.get("salary_to")
    cur = s.get("currency") or s.get("currency_code") or ""
    per = s.get("period") or s.get("per") or ""
    if lo or hi:
        rng = f"{lo:,}" if lo and not hi else f"up to {hi:,}" if hi and not lo else f"{lo:,}-{hi:,}"
        return " ".join(x for x in (rng, str(cur), f"/{per}" if per else "") if x)
    return s.get("text") or s.get("label") or ""


def names(items) -> list[str]:
    out = []
    for i in items or []:
        if isinstance(i, dict):  # e.g. {'code': 'backend_dev', 'name': 'Бэкенд', 'name_en': 'Backend'}
            out += [str(i[k]).replace("_", " ") for k in ("code", "name_en", "name", "title", "label") if i.get(k)]
        else:
            out.append(str(i))
    return [x for x in out if x]


def job_url(card: dict) -> str:
    return SITE + card["slug"] if card.get("slug") else f"https://hirify.me/jobs/{card.get('vacancy_id')}"


def summary_line(card: dict) -> str:
    parts = [
        fmt_salary(card.get("salary")),
        "/".join(card.get("grades") or []),
        ", ".join(card.get("work_format") or []) or (card.get("remote_type") or ""),
        ", ".join((card.get("cities") or [])[:2]),
    ]
    return " | ".join(p for p in parts if p)


def has_keywords(cfg: dict) -> bool:
    return bool(cfg.get("include_keywords") or cfg.get("exclude_keywords"))


def _kw_rx(word: str) -> re.Pattern:
    # whole word / phrase, case-insensitive: "go" won't match "google", "c#" and ".net" still work
    return re.compile(r"(?<![\w])" + re.escape(word.strip().lower()) + r"(?![\w])")


def _norm(s: str) -> str:
    s = re.sub(r"[\s\-]+", "_", str(s).strip().lower())
    return re.sub(r"_\d+$", "", s)  # amsterdam_5107152 -> amsterdam


ALIASES = {"worldwide": "global", "anywhere": "global", "usa": "united_states", "us": "united_states",
           "uk": "united_kingdom", "eu": "europe", "uae": "united_arab_emirates"}


def job_places(card: dict) -> set[str]:
    """All location tokens of a job: region codes + English/Russian names, cities, remote scope."""
    out = set()
    for r in card.get("regions") or []:
        if isinstance(r, dict):
            out |= {_norm(r[k]) for k in ("code", "name_en", "name") if r.get(k)}
        else:
            out.add(_norm(r))
    out |= {_norm(c) for c in card.get("cities") or []}
    rt = card.get("remote_type")
    if rt:
        out.add(_norm(rt))
        if _norm(rt) == "usa":
            out.add("united_states")
    return out


def candidate_area_ok(card: dict, loc: dict, accept: set[str]) -> tuple[bool, str]:
    """Where may the candidate live? Hirify: remote_type = global / europe / usa,
    regions = the countries (or 'europe') the job is open to.
      - region list contains an accepted region (europe, serbia...)  -> OK
      - no country list + worldwide or Europe-wide remote             -> OK
      - USA-only remote, or only specific other countries             -> skip"""
    regions = {_norm(r.get("code") if isinstance(r, dict) else r) for r in card.get("regions") or []}
    rt = _norm(card.get("remote_type") or "")
    if rt == "usa" and "serbia" not in regions:  # remote limited to the US, even if Europe is also tagged
        return False, "US-only remote"
    if regions & accept:
        return True, ""
    if not regions:
        if rt == "global" and loc.get("accept_worldwide", True):
            return True, ""
        if rt and rt in accept:  # e.g. europe-wide remote
            return True, ""
        if not rt:
            return (True, "") if loc.get("allow_unknown", True) else (False, "no location info")
        return False, f"remote only in {rt}"
    return False, "only for " + ", ".join(sorted(regions)[:4]) + ("…" if len(regions) > 4 else "")


def matches_location(card: dict, cfg: dict) -> tuple[bool, str]:
    loc = cfg.get("locations") or {}
    fmts = {_norm(f) for f in loc.get("work_format") or []}
    job_fmts = {_norm(f) for f in card.get("work_format") or []}
    if fmts and job_fmts and not fmts & job_fmts:  # no format listed -> let it through
        return False, f"work format {'/'.join(card.get('work_format') or ['?'])}"
    places = job_places(card)
    want = lambda xs: {ALIASES.get(_norm(x), _norm(x)) for x in xs or [] if str(x).strip()}
    exc, inc = want(loc.get("exclude")), want(loc.get("include"))
    if exc & places:
        return False, f"location {', '.join(sorted(exc & places))} excluded"
    if loc.get("accept_regions") is not None:
        return candidate_area_ok(card, loc, want(loc.get("accept_regions")))
    if inc:
        if not places:
            return (True, "") if loc.get("allow_unknown", True) else (False, "no location info")
        if not inc & places:
            return False, f"location {', '.join(sorted(places)) or '?'} not wanted"
    return True, ""


def matches_keywords(card: dict, detail: dict | None, cfg: dict) -> tuple[bool, str]:
    """(passes, reason). Searches title, skills, specializations, and the description if detail is given."""
    parts = [card.get("title", ""), " ".join(card.get("skills") or []), " ".join(names(card.get("specializations")))]
    if detail:
        parts += [detail.get("title") or "", detail.get("company") or "", detail.get("description") or ""]
    hay = "\n".join(parts).lower()
    inc = [k for k in cfg.get("include_keywords") or [] if k.strip()]
    exc = [k for k in cfg.get("exclude_keywords") or [] if k.strip()]
    hit_exc = next((k for k in exc if _kw_rx(k).search(hay)), None)
    if hit_exc:
        return False, f"excluded '{hit_exc}'"
    if inc:
        hits = [k for k in inc if _kw_rx(k).search(hay)]
        return (True, "matched " + ", ".join(hits)) if hits else (False, "no include keyword")
    return True, ""


# ------------------------------------------------------------------ output
def notify(title: str, body: str, url: str | None, cfg: dict) -> None:
    if cfg.get("toast", True):
        try:
            from winotify import Notification, audio
            n = Notification(app_id=APP_ID, title=title[:120], msg=body[:250], duration="long",
                             launch=url or "")
            n.set_audio(audio.Default, loop=False)
            if url:
                n.add_actions(label="Open job", launch=url)
            n.show()
        except Exception as e:  # winotify missing / toast blocked -> just beep
            log.warning("toast failed: %s", e)
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass


CHROME_PATHS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")]


def chrome_profile_dir(want: str) -> str | None:
    """Resolve a Chrome profile given as folder ('Profile 3'), account email or display name."""
    if not want:
        return None
    try:
        state = Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data\Local State"))
        cache = json.loads(state.read_text(encoding="utf-8"))["profile"]["info_cache"]
    except (OSError, ValueError, KeyError):
        return want
    w = want.strip().lower()
    for key in ("dir", "user_name", "name", "gaia_name"):  # most specific first
        for d, info in cache.items():
            if (d if key == "dir" else info.get(key) or "").lower() == w:
                return d
    log.warning("Chrome profile '%s' not found; using it as a folder name", want)
    return want


def open_url(url: str, cfg: dict) -> None:
    chrome = cfg.get("chrome_path") or next((p for p in CHROME_PATHS if os.path.exists(p)), None)
    if not chrome:
        import webbrowser
        webbrowser.open(url)
        return
    args = [chrome]
    prof = chrome_profile_dir(cfg.get("chrome_profile") or "")
    if prof:
        args.append(f"--profile-directory={prof}")
    try:
        subprocess.Popen(args + [url], close_fds=True)
    except OSError as e:
        log.warning("could not open Chrome: %s", e)


CSV_HEADER = ["Time", "Search", "VacancyID", "Title", "Company", "Salary", "Grades", "WorkFormat",
              "Cities", "Skills", "Posted", "ApplyDirectly", "URL", "ApplyURL", "DetailFile"]


def save_job(card: dict, detail: dict | None, reveal: dict | None = None, real: dict | None = None) -> None:
    JOBS_DIR.mkdir(exist_ok=True)
    vid = card["vacancy_id"]
    d = detail or {}
    links = apply_links(reveal)
    (JOBS_DIR / f"{vid}.json").write_text(
        json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "url": job_url(card), "apply_links": links, "card": card, "detail": detail,
                    "reveal": reveal, "real_posting": real}, ensure_ascii=False, indent=2), encoding="utf-8")
    if real and real.get("description"):  # the employer's own text, from the real link
        (JOBS_DIR / f"{vid}_real.txt").write_text("\n".join([
            real.get("title") or card.get("title", ""),
            f"Company:  {real.get('company') or '-'}",
            f"Location: {real.get('location') or '-'}",
            f"Posted:   {real.get('posted') or '-'}",
            f"URL:      {real.get('final_url')}",
            f"Read via: {real.get('source')}", "", real["description"]]), encoding="utf-8")
    if detail:  # human-readable copy
        head = [d.get("title") or card.get("title", ""),
                f"Company:  {d.get('company') or '(hidden)'}",
                f"Salary:   {fmt_salary(d.get('salary') or card.get('salary')) or '-'}",
                f"Grade:    {'/'.join(card.get('grades') or []) or '-'}",
                f"Format:   {', '.join(card.get('work_format') or []) or '-'} ({card.get('remote_type') or '-'})",
                f"Skills:   {', '.join(card.get('skills') or [])}",
                f"Posted:   {d.get('created_at', '')}",
                f"Search:   {card.get('_feed', '')}",
                f"URL:      {job_url(card)}"]
        head += [f"Real URL: {u}" for u in links]
        if real:
            head.append(f"Original: hirify_jobs/{vid}_real.txt ({real.get('source')})" if real.get("description")
                        else f"Original: not read - {real.get('error')}")
        if d.get("application_instructions"):
            head.append(f"Apply:    {d['application_instructions']}")
        (JOBS_DIR / f"{vid}.txt").write_text("\n".join(head) + "\n\n" + (d.get("description") or ""),
                                             encoding="utf-8")
    if CSV_LOG.exists():  # older file with different columns -> keep it aside, start a new one
        with open(CSV_LOG, encoding="utf-8-sig", newline="") as f:
            if next(csv.reader(f), None) != CSV_HEADER:
                f.close()
                CSV_LOG.replace(CSV_LOG.with_name(f"hirify_jobs_{datetime.now():%Y%m%d_%H%M%S}.csv"))
    new = not CSV_LOG.exists()
    with open(CSV_LOG, "a", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(CSV_HEADER)
        w.writerow([datetime.now().isoformat(timespec="seconds"), card.get("_feed", ""), vid,
                    card.get("title", ""), d.get("company", ""),
                    fmt_salary(card.get("salary")), "/".join(card.get("grades") or []),
                    ", ".join(card.get("work_format") or []), ", ".join(card.get("cities") or []),
                    ", ".join(card.get("skills") or []), d.get("created_at", ""),
                    card.get("can_apply_directly"), job_url(card), " ".join(links),
                    f"hirify_jobs/{vid}.txt" if detail else ""])


# ------------------------------------------------------------------ main loop
SKIPPED_CSV = HERE / "hirify_skipped.csv"
ALERTS_CSV = HERE / "job_alerts.csv"  # one clean row per alerted job, all sources
ALERT_COLS = ["Time", "Source", "Title", "Company", "Location", "Remote", "Salary", "Seniority", "Skills",
              "Posted", "JobURL", "ApplyURL", "JobID"]


def log_alert(row: dict) -> None:
    new = not ALERTS_CSV.exists()
    with open(ALERTS_CSV, "a", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ALERT_COLS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow({"Time": datetime.now().isoformat(timespec="seconds"), **{k: v for k, v in row.items() if v}})


def skip(card: dict, why: str, state: dict, url: str = "", links: list | None = None) -> None:
    """Mark as seen and record why it was not alerted (hirify_skipped.csv) so the rules can be audited."""
    state["seen"].append(card["vacancy_id"])
    log.info("skip %s (%s)", card.get("title"), why)
    new = not SKIPPED_CSV.exists()
    with open(SKIPPED_CSV, "a", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["Time", "Search", "VacancyID", "Title", "Reason", "URL", "RealURL"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), card.get("_feed", ""), card["vacancy_id"],
                    card.get("title", ""), why, url or job_url(card), " ".join(links or [])])


def check_once(api: Hirify, cfg: dict, state: dict, alert_existing: bool = False) -> int:
    cards = api.latest(cfg)
    seen = set(state["seen"])
    fresh = [c for c in cards if c.get("vacancy_id") and c["vacancy_id"] not in seen]

    if not state.get("baseline_done") and not alert_existing:
        # first run: remember what is already there instead of alerting on dozens of old jobs
        state["seen"].extend(c["vacancy_id"] for c in fresh)
        state["baseline_done"] = True
        save_state(state)
        log.info("first run: %d current vacancies marked as seen; alerts start with the next new one", len(fresh))
        return 0

    found = 0
    details_left = int(cfg.get("max_details_per_check", 30))
    reveals_left = int(cfg.get("max_reveals_per_check", 30))
    for card in reversed(fresh):  # oldest first
        vid = card["vacancy_id"]
        # ---- 1. quick pre-filter on Hirify's tags (free)
        ok, why = matches_location(card, cfg)
        langs = {str(x).lower()[:2] for x in cfg.get("vacancy_languages") or []}
        vl = (card.get("vacancy_language") or "").lower()
        if ok and langs and vl and vl not in langs:
            ok, why = False, f"language {vl}"
        deep = has_keywords(cfg) and cfg.get("keywords_in_description", True)
        if ok:
            from extra_sources import user_title_excluded
            bad = user_title_excluded(card.get("title", ""), cfg)
            if bad:
                ok, why = False, f"excluded title ('{bad}')"
        if ok:
            ok, why = matches_keywords(card, None, cfg)
            if not ok and deep and why == "no include keyword":
                ok = True  # keyword may still be in the description
        if not ok:
            skip(card, why, state)
            continue
        # ---- 2. read everything: Hirify description, real link, real posting
        if details_left <= 0 or (cfg.get("reveal_apply_link") and reveals_left <= 0):
            log.info("per-check limit reached; %s waits for the next check", card.get("title"))
            break  # not marked seen -> handled next time
        detail = None
        try:
            detail = api.detail(vid)
            details_left -= 1
        except ApiError as e:
            log.warning("detail %s: %s", vid, e)
            if e.status == 429:
                break  # out of read allowance: retry later
        reveal = None
        if cfg.get("reveal_apply_link"):
            try:
                reveal = api.reveal(vid)
                reveals_left -= 1
            except ApiError as e:
                log.warning("reveal %s: %s", vid, e)
                if e.status in (402, 403, 429):
                    reveals_left = 0
        url = job_url(card)
        links = apply_links(reveal)
        real = None
        if cfg.get("read_real_posting", True):
            for u in [x for x in links if x.startswith("http")][:3]:
                real = read_job(u)
                if real.get("description"):
                    break
            if not (real and real.get("description")):  # LinkedIn etc.: Hirify's copy of the original
                try:
                    orig = api.get(f"/vacancies/{vid}/original").get("data") or {}
                    if orig.get("available") and orig.get("text"):
                        real = {"url": url, "final_url": url, "source": "hirify-original", "title": None,
                                "company": None, "location": None, "posted": None,
                                "description": orig["text"], "error": None}
                except ApiError as e:
                    log.warning("original %s: %s", vid, e)
            if real:
                log.info("  original posting: %s", f"read via {real['source']} ({len(real['description'])} chars)"
                         if real.get("description") else real.get("error"))
        # ---- 3. final checks on all text (Hirify description + the employer's own posting)
        real_text = (real or {}).get("description") or ""
        all_text = "\n".join([(detail or {}).get("description") or "", real_text])
        ok, why = matches_keywords(card, {"title": "", "company": "", "description": all_text} if deep else None, cfg)
        if ok:
            from extra_sources import user_url_excluded
            bad = user_url_excluded(links + [(real or {}).get("final_url") or ""],
                                    (detail or {}).get("company") or (reveal or {}).get("company") or "", cfg)
            if bad:
                ok, why = False, f"excluded site/company ('{bad}')"
        if ok:
            ok, why = check_text(all_text, real_text, cfg)
        if not ok:
            skip(card, why, state, url, links)
            continue
        # ---- 4. alert
        state["seen"].append(vid)
        from extra_sources import dedupe_key  # so the same job on another board isn't alerted twice
        state.setdefault("seen_keys", []).append(
            dedupe_key((detail or {}).get("company") or (reveal or {}).get("company") or "", card.get("title", "")))
        save_job(card, detail, reveal, real)
        company = (detail or {}).get("company") or (reveal or {}).get("company") or ""
        title = card.get("title", "New Hirify vacancy") + (f" @ {company}" if company else "")
        log.info("NEW [%s] %s | %s | %s%s", card.get("_feed", ""), title, summary_line(card), url,
                 "".join(f"\n    real: {u}" for u in links))
        web = [u for u in links if u.startswith("http")]
        silent = cfg.get("hirify_silent")  # paused: no popup / no tabs, the job is still saved to job_alerts.csv
        if not silent:
            notify(title, (summary_line(card) or ", ".join(card.get("skills") or [])[:200])
                   + f"\nSearch: {card.get('_feed', '')}", web[0] if web else url, cfg)
        if cfg.get("open_in_browser") and not silent:
            to_open = ([url] if cfg.get("open_hirify_page", True) or not web else []) + web[:3]
            for u in to_open:
                open_url(u, cfg)
                time.sleep(0.7)  # keep tab order: Hirify page, then the real posting
        found += 1
        save_state(state)  # progress per job: a later error won't re-alert this one
        log_alert({"Source": f"hirify ({card.get('_feed', '')})", "Title": card.get("title", ""), "Company": company,
                   "Location": ", ".join([r.get("name_en") or r.get("code", "") for r in card.get("regions") or []
                                          if isinstance(r, dict)] + list(card.get("cities") or [])) or "",
                   "Remote": f"{', '.join(card.get('work_format') or [])} ({card.get('remote_type') or '-'})",
                   "Salary": fmt_salary(card.get("salary")), "Seniority": "/".join(card.get("grades") or []),
                   "Skills": ", ".join(card.get("skills") or []), "Posted": (detail or {}).get("created_at", ""),
                   "JobURL": url, "ApplyURL": " ".join(web), "JobID": vid})
        if cfg.get("generate_resume"):
            queue_resume(card, detail, reveal, real, url, title, cfg)
    state["baseline_done"] = True
    save_state(state)
    return found


# ------------------------------------------------------------------ resumes (background thread)
_resume_q: "queue.Queue | None" = None
_resume_off = False


def queue_resume(card, detail, reveal, real, url, title, cfg) -> None:
    """Hand the job to a worker thread: a resume takes a minute or two and must not delay alerts."""
    global _resume_q
    if _resume_off:
        return
    cap = int(cfg.get("max_resumes_per_day", 15))  # protects your Claude plan on busy days
    today = datetime.now().date()
    from resume_gen import OUT_ROOT
    made = sum(1 for p in OUT_ROOT.glob("*/resume.json")
               if datetime.fromtimestamp(p.stat().st_mtime).date() == today) if OUT_ROOT.exists() else 0
    queued = _resume_q.qsize() if _resume_q is not None else 0
    if made + queued >= cap:
        log.info("  resume skipped: daily limit of %d reached (max_resumes_per_day)", cap)
        return
    from resume_gen import pick_backend
    if pick_backend(cfg) == "none":
        log.warning("  resume skipped: no Claude API key and no Claude Code CLI found")
        return
    if _resume_q is None:
        _resume_q = queue.Queue()
        threading.Thread(target=_resume_worker, args=(cfg,), daemon=True, name="resume").start()
    _resume_q.put((card, detail, reveal, real, url, title))


def _resume_worker(cfg: dict) -> None:
    global _resume_off
    from resume_gen import make_resume
    while True:
        card, detail, reveal, real, url, title = _resume_q.get()
        try:
            log.info("  resume: generating for %s", title)
            pdf = make_resume(card, detail, reveal, real, cfg, url)
            log.info("  resume ready: %s", pdf)
            notify(f"Resume ready: {title}"[:120], pdf.name, pdf.as_uri(), cfg)
            if cfg.get("open_resume_pdf"):
                os.startfile(pdf)
        except Exception as e:
            log.exception("  resume failed for %s", title)
            if type(e).__name__ in ("AuthenticationError", "PermissionDeniedError"):
                _resume_off = True  # bad key: stop trying until restart
                notify("Resume generation stopped", "Claude API key rejected - check ANTHROPIC_API_KEY.", None, cfg)
        finally:
            _resume_q.task_done()


def run_extra_sources(cfg: dict, state: dict) -> int:
    """RemoteOK, Remotive, We Work Remotely, Himalayas, Jobicy, Arbeitnow (extra_sources.py)."""
    if not cfg.get("extra_sources_enabled", True):
        return 0
    from extra_sources import check_extra_sources
    try:
        return check_extra_sources(cfg, state, {
            "matches_keywords": matches_keywords, "check_text": check_text, "notify": notify,
            "open_url": open_url, "queue_resume": queue_resume, "save_state": save_state,
            "csv_log": CSV_LOG, "csv_header": CSV_HEADER, "jobs_dir": JOBS_DIR, "skip_csv": SKIPPED_CSV,
            "log_alert": log_alert})
    except Exception:
        log.exception("extra sources failed")
        return 0


def wait_for_resumes() -> None:
    if _resume_q is not None:
        _resume_q.join()


def run_forever(api: Hirify, cfg: dict, state: dict) -> None:
    delay = cfg["poll_minutes"] * 60
    failures = 0
    while True:
        wait = delay
        try:
            n = check_once(api, cfg, state)
            n += run_extra_sources(cfg, state)
            log.info("check done: %d new", n)
            failures = 0
        except ApiError as e:
            log.error("%s", e)
            if e.status in (401, 403):
                notify("Hirify Job Watch stopped", f"API key rejected ({e.status}). Check hirify_agent.json.", None, cfg)
                raise SystemExit(1)
            if e.status == 429:
                wait = max(delay, e.retry_after or 0)
                log.info("rate limited; next check in %.0f min", wait / 60)
            else:
                failures += 1
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            failures += 1
            log.warning("network: %s", e)
        except Exception:  # unexpected bug: log it, keep watching
            failures += 1
            log.exception("check failed")
        if failures:
            wait = min(delay, 60 * 2 ** min(failures, 4))  # retry sooner after network blips
        time.sleep(wait)


# ------------------------------------------------------------------ process management
def single_instance() -> object:
    h = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\HirifyJobWatch")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        raise SystemExit("Hirify Job Watch is already running (use --stop first).")
    PIDFILE.write_text(str(os.getpid()))
    return h


def stop_running() -> None:
    if not PIDFILE.exists():
        print("Not running.")
        return
    pid = PIDFILE.read_text().strip()
    r = subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True, text=True)
    print(r.stdout.strip() or r.stderr.strip())
    PIDFILE.unlink(missing_ok=True)


def pythonw() -> str:
    p = Path(sys.executable).with_name("pythonw.exe")
    return str(p if p.exists() else sys.executable)


def install() -> None:
    load_config()  # fail early if no key
    ps = (f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{STARTUP_LNK}');"
          f"$s.TargetPath='{pythonw()}';$s.Arguments='\"{Path(__file__).resolve()}\"';"
          f"$s.WorkingDirectory='{HERE}';$s.Description='{APP_ID}';$s.Save()")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
    subprocess.Popen([pythonw(), str(Path(__file__).resolve())], cwd=HERE,
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    print(f"Installed: starts at logon ({STARTUP_LNK}).\nStarted now in the background. Log: {LOGFILE}")


def uninstall() -> None:
    STARTUP_LNK.unlink(missing_ok=True)
    stop_running()
    print("Removed from logon.")


# ------------------------------------------------------------------ entry
def main() -> None:
    ap = argparse.ArgumentParser(description="Watch Hirify for new vacancies (official Agent API).")
    ap.add_argument("--once", action="store_true", help="one check, print to console, then exit")
    ap.add_argument("--alert-existing", action="store_true", help="with --once: treat current results as new")
    ap.add_argument("--feeds", action="store_true", help="list your saved searches")
    ap.add_argument("--test-toast", action="store_true")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--stop", action="store_true")
    a = ap.parse_args()

    if a.stop:
        return stop_running()
    if a.uninstall:
        return uninstall()
    if a.install:
        return install()

    interactive = a.once or a.feeds or a.test_toast
    setup_logging(console=interactive or bool(sys.stdout))
    if a.test_toast:
        return notify("Senior Python Developer", "5,000-7,000 USD | senior | remote", "https://hirify.me", DEFAULTS)

    cfg = load_config()
    api = Hirify(cfg["api_key"])

    if a.feeds:
        for f in api.feeds():
            print(f"feed_id={f.get('id') or f.get('feed_id')}  {f.get('name') or f.get('title') or ''}")
        return

    for attempt in range(1, 1000):  # at logon the network may not be up yet
        try:
            me = api.me()
            break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if a.once:
                raise SystemExit(f"network error: {e}")
            log.warning("network not ready (%s); retrying", e)
            time.sleep(min(300, 15 * attempt))
        except ApiError as e:
            if e.status in (401, 403):
                notify("Hirify Job Watch stopped", f"API key rejected ({e.status}). Check hirify_agent.json.",
                       None, cfg)
            raise SystemExit(str(e))
    log.info("connected to Hirify as %s; plan=%s", me.get("name") or me.get("email") or "?",
             me.get("plan") or me.get("subscription") or "?")
    state = load_state()

    if a.once:
        n = check_once(api, cfg, state, alert_existing=a.alert_existing)
        n += run_extra_sources(cfg, state)
        wait_for_resumes()
        log.info("%d new vacancies", n)
        return

    _mutex = single_instance()
    try:
        log.info("watching saved searches=%s every %g min", cfg.get("feed_id") or cfg.get("feed_ids") or "filters",
                 cfg["poll_minutes"])
        run_forever(api, cfg, state)
    finally:
        PIDFILE.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0) and isinstance(e.code, str):
            log.error(e.code)
        raise
    except Exception:
        log.exception("crashed")
        raise
