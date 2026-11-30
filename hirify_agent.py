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
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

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
    "open_in_browser": False,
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

    def get(self, path: str, params: dict | None = None) -> dict:
        q: list = []
        flatten_params("", params or {}, q)
        url = API + path + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self.key}",
            "Accept": "application/json",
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
        if isinstance(i, dict):
            out.append(str(i.get("name") or i.get("title") or i.get("label") or i.get("slug") or ""))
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


def matches_location(card: dict, cfg: dict) -> tuple[bool, str]:
    loc = cfg.get("locations") or {}
    fmts = {_norm(f) for f in loc.get("work_format") or []}
    if fmts and not fmts & {_norm(f) for f in card.get("work_format") or []}:
        return False, f"work format {'/'.join(card.get('work_format') or ['?'])}"
    places = job_places(card)
    want = lambda xs: {ALIASES.get(_norm(x), _norm(x)) for x in xs or [] if str(x).strip()}
    exc, inc = want(loc.get("exclude")), want(loc.get("include"))
    if exc & places:
        return False, f"location {', '.join(sorted(exc & places))} excluded"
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
    if url and cfg.get("open_in_browser"):
        import webbrowser
        webbrowser.open(url)


def save_job(card: dict, detail: dict | None) -> None:
    JOBS_DIR.mkdir(exist_ok=True)
    vid = card["vacancy_id"]
    d = detail or {}
    (JOBS_DIR / f"{vid}.json").write_text(
        json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "url": job_url(card), "card": card, "detail": detail},
                   ensure_ascii=False, indent=2), encoding="utf-8")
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
        if d.get("application_instructions"):
            head.append(f"Apply:    {d['application_instructions']}")
        (JOBS_DIR / f"{vid}.txt").write_text("\n".join(head) + "\n\n" + (d.get("description") or ""),
                                             encoding="utf-8")
    new = not CSV_LOG.exists()
    with open(CSV_LOG, "a", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["Time", "Search", "VacancyID", "Title", "Company", "Salary", "Grades", "WorkFormat",
                        "Cities", "Skills", "Posted", "ApplyDirectly", "URL", "DetailFile"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), card.get("_feed", ""), vid,
                    card.get("title", ""), d.get("company", ""),
                    fmt_salary(card.get("salary")), "/".join(card.get("grades") or []),
                    ", ".join(card.get("work_format") or []), ", ".join(card.get("cities") or []),
                    ", ".join(card.get("skills") or []), d.get("created_at", ""),
                    card.get("can_apply_directly"), job_url(card),
                    f"hirify_jobs/{vid}.txt" if detail else ""])


# ------------------------------------------------------------------ main loop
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
    details_left = int(cfg.get("max_details_per_check", 10))
    for card in reversed(fresh):  # oldest first
        state["seen"].append(card["vacancy_id"])
        ok, why = matches_location(card, cfg)
        langs = {str(x).lower()[:2] for x in cfg.get("vacancy_languages") or []}
        vl = (card.get("vacancy_language") or "").lower()
        if ok and langs and vl and vl not in langs:
            ok, why = False, f"language {vl}"
        if not ok:
            log.info("skip %s (%s)", card.get("title"), why)
            continue
        # cheap pre-check on the card; if keywords may also be in the description, read it first
        deep = has_keywords(cfg) and cfg.get("keywords_in_description", True)
        ok, why = matches_keywords(card, None, cfg)
        if not ok and not (deep and why == "no include keyword"):
            log.info("skip %s (%s)", card.get("title"), why)
            continue
        detail = None
        if (cfg.get("fetch_details") or deep) and details_left > 0:
            try:
                detail = api.detail(card["vacancy_id"])
                details_left -= 1
            except ApiError as e:
                log.warning("detail %s: %s", card["vacancy_id"], e)
                if e.status == 429:
                    details_left = 0  # out of read allowance -- keep the card only
        if has_keywords(cfg):
            ok, why = matches_keywords(card, detail if deep else None, cfg)
            if not ok:
                log.info("skip %s (%s)", card.get("title"), why)
                continue
        save_job(card, detail)
        url = job_url(card)
        company = (detail or {}).get("company") or ""
        title = card.get("title", "New Hirify vacancy") + (f" @ {company}" if company else "")
        log.info("NEW [%s] %s | %s | %s", card.get("_feed", ""), title, summary_line(card), url)
        notify(title, (summary_line(card) or ", ".join(card.get("skills") or [])[:200])
               + f"\nSearch: {card.get('_feed', '')}", url, cfg)
        found += 1
    state["baseline_done"] = True
    save_state(state)
    return found


def run_forever(api: Hirify, cfg: dict, state: dict) -> None:
    delay = cfg["poll_minutes"] * 60
    failures = 0
    while True:
        wait = delay
        try:
            n = check_once(api, cfg, state)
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
