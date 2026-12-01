"""
One-off scan of the jobs CURRENTLY listed on the extra boards (the watcher only alerts on new ones).

Runs every job through the same filters, saves the matches to backlog_matches.csv (+ hirify_jobs/<id>.json
so resumes can be made from them), ranks them by fit with your background, and optionally generates
resumes for the best N. No notifications and no Chrome tabs.

  python scan_backlog.py                # list only
  python scan_backlog.py --resumes 15   # list + resumes for the top 15
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

import extra_sources as x
import hirify_agent as h

HERE = Path(__file__).resolve().parent
OUT_CSV = HERE / "backlog_matches.csv"
SKIP_CSV = HERE / "backlog_skipped.csv"

# your strongest areas (from "new prompt.txt" + confirmed_skills.txt), used only for ranking
FIT = {3: ["python", "django", "react", "next.js", "nextjs", "typescript", "node.js", "nestjs", "rust", "golang",
           "full stack", "full-stack", "fullstack", "backend", "back-end", "data engineer", "machine learning",
           "llm", "rag", "ai engineer", "genai", "generative ai", "agent"],
       2: ["kafka", "spark", "databricks", "snowflake", "airflow", "postgresql", "aws", "gcp", "azure",
           "kubernetes", "docker", "terraform", "pytorch", "java", "kotlin", "c#", ".net", "fastapi", "devops",
           "platform", "distributed systems", "microservices", "stripe", "payments"],
       1: ["sql", "redis", "graphql", "ci/cd", "observability", "grafana", "computer vision", "ocr", "mlops",
           "tdd", "i18n", "accessibility", "vite", "tanstack"]}


def fit_score(title: str, text: str) -> int:
    t, d = title.lower(), text.lower()
    s = 0
    for w, words in FIT.items():
        for k in words:
            rx = r"(?<![\w])" + re.escape(k) + r"(?![\w])"
            if re.search(rx, t):
                s += 3 * w
            elif re.search(rx, d):
                s += w
    if re.search(r"\b(senior|sr\.?|lead|staff|principal)\b", t):
        s += 4
    if re.search(r"\b(junior|jr\.?|entry|graduate)\b", t):
        s -= 6
    return s


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--resumes", type=int, default=0, help="generate resumes for the best N matches")
    ap.add_argument("--sources", nargs="*", help="limit to these sources (default: all enabled)")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    h.setup_logging(console=True)
    logging.getLogger("hirify").setLevel(logging.WARNING)
    cfg = dict(h.load_config(), toast=False, open_in_browser=False, generate_resume=False)
    state = h.load_state()
    keys = set(state.get("seen_keys") or [])  # jobs already alerted (Hirify or boards) are skipped as duplicates

    matches: list[dict] = []
    hooks = {"matches_keywords": h.matches_keywords, "check_text": h.check_text,
             "notify": lambda *a_: None, "open_url": lambda *a_: None, "save_state": lambda s: None,
             "queue_resume": lambda card, detail, reveal, real, url, title, c: matches.append(
                 {"card": card, "detail": detail, "real": real, "url": url, "title": title}),
             "csv_log": HERE / "_backlog_tmp.csv", "csv_header": h.CSV_HEADER, "jobs_dir": h.JOBS_DIR,
             "skip_csv": SKIP_CSV}
    cfg["generate_resume"] = True  # makes _process hand every match to queue_resume above (we just collect)
    srcs = a.sources or [n for n, sc in {**x.DEFAULT_SOURCES, **(cfg.get("extra_sources") or {})}.items()
                         if (sc if isinstance(sc, dict) else {}).get("enabled", True)]
    for name in srcs:
        if name == "remotive":
            print("remotive   skipped (its API allows ~4 calls/day; the watcher already uses them)")
            continue
        try:
            jobs = x.FETCHERS[name]()
        except Exception as e:
            print(f"{name:10} fetch failed: {e}")
            continue
        before = len(matches)
        for j in jobs:
            try:
                x._process(j, cfg, {"seen_keys": []}, keys, hooks)
            except Exception as e:
                print(f"  error on {j['id']}: {e}")
        print(f"{name:10} {len(jobs):4} listed -> {len(matches) - before:3} match")
    (HERE / "_backlog_tmp.csv").unlink(missing_ok=True)

    for m in matches:
        m["fit"] = fit_score(m["title"], (m["real"] or {}).get("description") or "")
    matches.sort(key=lambda m: -m["fit"])
    with open(OUT_CSV, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Rank", "Fit", "Source", "Title", "Location", "URL", "JobID", "Resume"])
        for i, m in enumerate(matches, 1):
            w.writerow([i, m["fit"], m["card"]["_feed"], m["title"], ", ".join(m["card"]["cities"]) or "Remote",
                        m["url"], m["card"]["vacancy_id"], ""])
    print(f"\n{len(matches)} matches saved to {OUT_CSV.name} (best first)")
    for i, m in enumerate(matches[:25], 1):
        print(f"{i:3}. [{m['fit']:2}] {m['card']['_feed']:10} {m['title'][:75]}")

    if a.resumes:
        from resume_gen import make_resume
        done = {}
        for i, m in enumerate(matches[:a.resumes], 1):
            print(f"\nresume {i}/{a.resumes}: {m['title']}", flush=True)
            try:
                pdf = make_resume(m["card"], m["detail"], None, m["real"], cfg, m["url"])
                done[m["card"]["vacancy_id"]] = str(pdf)
                print(f"  -> {pdf}", flush=True)
            except Exception as e:
                print(f"  failed: {e}", flush=True)
        rows = list(csv.reader(open(OUT_CSV, encoding="utf-8-sig")))
        for r in rows[1:]:
            r[7] = done.get(r[6], "")
        with open(OUT_CSV, "w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerows(rows)
        print(f"\n{len(done)} resumes created ({datetime.now():%H:%M}); paths are in {OUT_CSV.name}")


if __name__ == "__main__":
    main()
