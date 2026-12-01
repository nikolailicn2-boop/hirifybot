"""
Find DOU remote jobs from the last N days that pass your filters, save them to a CSV and open them in Chrome.

DOU's RSS feed only holds the 25 newest jobs, so this reads one official feed per tech category
(each with its own 25 newest), keeps jobs published in the last N days, and runs them through the
same rules as the watcher. No notifications, no resumes.

  python scan_dou.py              # last 20 days, open matches in Chrome
  python scan_dou.py --days 10 --no-open
"""
from __future__ import annotations

import argparse
import csv
import logging
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import extra_sources as x
import hirify_agent as h

HERE = Path(__file__).resolve().parent


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--no-open", action="store_true", help="only save the CSV")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.getLogger("hirify").setLevel(logging.ERROR)
    cfg = dict(h.load_config(), toast=False, open_in_browser=False, generate_resume=False)
    since = datetime.now(timezone.utc) - timedelta(days=a.days)

    jobs: dict[str, dict] = {}
    for cat in x.DOU_TECH_CATEGORIES:
        try:
            got = x.fetch_dou(cat)
        except Exception as e:
            print(f"  {cat}: fetch failed ({e})")
            continue
        recent = 0
        for j in got:
            try:
                posted = parsedate_to_datetime(j["posted"])
            except (TypeError, ValueError):
                posted = None
            if posted and posted < since:
                continue
            j["category"] = cat
            jobs.setdefault(j["id"], j)
            recent += 1
        print(f"  {cat:20} {len(got):2} in feed, {recent:2} from the last {a.days} days")
        time.sleep(1)  # be gentle with DOU
    print(f"\n{len(jobs)} different remote jobs from the last {a.days} days")

    tmp = Path(tempfile.mkdtemp(prefix="scan-dou-"))
    out_csv = HERE / f"dou_last{a.days}days.csv"
    passed, skipped = [], {}
    hooks = {"matches_keywords": h.matches_keywords, "check_text": h.check_text, "notify": lambda *_: None,
             "open_url": lambda *_: None, "queue_resume": lambda *_: None, "save_state": lambda s: None,
             "csv_log": tmp / "j.csv", "csv_header": h.CSV_HEADER, "jobs_dir": h.JOBS_DIR, "skip_csv": tmp / "s.csv",
             "log_alert": lambda row: passed.append(row)}
    for j in sorted(jobs.values(), key=lambda j: j["posted"], reverse=True):
        x._process(j, cfg, {"seen_keys": []}, set(), hooks)
    for r in csv.DictReader(open(tmp / "s.csv", encoding="utf-8-sig")) if (tmp / "s.csv").exists() else []:
        reason = r["Reason"].split(":")[0].split("(")[0].strip()[:40]
        skipped[reason] = skipped.get(reason, 0) + 1

    with open(out_csv, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=h.ALERT_COLS, extrasaction="ignore")
        w.writeheader()
        for row in passed:
            w.writerow({"Time": datetime.now().isoformat(timespec="seconds"), **row})
    print(f"\n{len(passed)} pass all filters -> {out_csv.name}")
    for row in passed:
        print(f"  {row['Posted'][5:16]}  {row['Title'][:55]:55} @ {row['Company'][:22]:22} {row.get('Salary') or ''}")
    print("\nskipped:", ", ".join(f"{k} {v}" for k, v in sorted(skipped.items(), key=lambda kv: -kv[1])))

    if passed and not a.no_open:
        for row in passed:
            h.open_url(row["JobURL"], h.load_config())
            time.sleep(0.8)
        print(f"opened {len(passed)} tabs in Chrome")


if __name__ == "__main__":
    main()
