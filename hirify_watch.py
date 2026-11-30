"""
Watch messages from a Telegram bot (default @hirifyme_bot) and extract job URLs.

Uses Telethon (Telegram's official MTProto API, logged in as *your* account), so it gets
the real link targets: plain URLs, hidden hyperlinks, and URL buttons ("Apply", "Open"...).

Setup (once)
  1. Get api_id / api_hash at https://my.telegram.org -> "API development tools".
  2. pip install telethon
  3. Put them in config.json next to this script:
        {"api_id": 1234567, "api_hash": "abcdef0123456789..."}
     (or set env vars TG_API_ID / TG_API_HASH)
  4. First run asks for your phone number + login code; a session file is saved
     (hirify.session -- keep it private, it is a login to your account).

Run
  python hirify_watch.py                   # live: print + log every new job URL
  python hirify_watch.py --history 50      # also scan the last 50 bot messages first
  python hirify_watch.py --open            # open each new job URL in your browser
  python hirify_watch.py --bot other_bot   # watch a different bot/channel
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import sys
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from telethon import TelegramClient, events
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl


def button_url(b) -> str | None:
    """URL of an inline button, across Telethon versions (old: button.url, new: button.type.url)."""
    u = getattr(b, "url", None)                      # MessageButton.url (URL buttons)
    if u:
        return u
    raw = getattr(b, "button", None)
    for obj in (raw, getattr(raw, "type", None)):    # web-app / login-url buttons also carry a url
        u = getattr(obj, "url", None)
        if isinstance(u, str) and u:
            return u
    return None

HERE = Path(__file__).resolve().parent
URL_RX = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
APPLY_WORDS = ("apply", "view", "open", "job", "vacancy", "details", "more",
               "відгукнутися", "детальніше", "вакансія", "откликнуться", "подробнее", "вакансия")


def load_creds() -> tuple[int, str]:
    cfg = HERE / "config.json"
    data = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
    api_id = data.get("api_id") or os.environ.get("TG_API_ID")
    api_hash = data.get("api_hash") or os.environ.get("TG_API_HASH")
    if not api_id or not api_hash:
        sys.exit(f"Missing api_id/api_hash. Create {cfg} or set TG_API_ID / TG_API_HASH (see my.telegram.org).")
    return int(api_id), str(api_hash)


def extract_urls(msg, bot_username: str) -> list[dict]:
    """All links in a message: {'url', 'label', 'source'} -- buttons first, then hidden links, then plain."""
    found: list[dict] = []
    text = msg.raw_text or ""

    # 1) inline keyboard URL buttons
    if msg.buttons:
        for row in msg.buttons:
            for b in row:
                u = button_url(b)
                if u:
                    found.append({"url": u, "label": b.text or "", "source": "button"})

    # 2) entities: hidden hyperlinks + auto-detected URLs
    for ent, inner in (msg.get_entities_text() or []):
        if isinstance(ent, MessageEntityTextUrl):
            found.append({"url": ent.url, "label": inner, "source": "link"})
        elif isinstance(ent, MessageEntityUrl):
            u = inner if inner.lower().startswith("http") else "https://" + inner
            found.append({"url": u, "label": inner, "source": "text"})

    # 3) fallback regex on the raw text
    for u in URL_RX.findall(text):
        found.append({"url": u.rstrip(".,;:!?"), "label": "", "source": "text"})

    # dedupe, drop links back to the bot itself / Telegram internals
    seen, out = set(), []
    for f in found:
        u = f["url"]
        host = urlparse(u).netloc.lower()
        if u in seen:
            continue
        if host in ("t.me", "telegram.me") and bot_username.lower() in u.lower():
            continue
        seen.add(u)
        out.append(f)
    return out


def pick_job_url(urls: list[dict]) -> str | None:
    """Best guess for 'the' job URL: an Apply/View button, else first non-Telegram link."""
    for f in urls:
        if f["source"] == "button" and any(w in f["label"].lower() for w in APPLY_WORDS):
            return f["url"]
    for f in urls:
        if urlparse(f["url"]).netloc.lower() not in ("t.me", "telegram.me"):
            return f["url"]
    return urls[0]["url"] if urls else None


def title_of(text: str) -> str:
    for line in text.splitlines():
        line = line.strip(" *_-•|")
        if line:
            return line[:150]
    return ""


async def main() -> None:
    ap = argparse.ArgumentParser(description="Extract job URLs from a Telegram bot's messages.")
    ap.add_argument("--bot", default="hirifyme_bot", help="bot / channel username (without @)")
    ap.add_argument("--history", type=int, default=0, help="also scan the last N messages first")
    ap.add_argument("--open", action="store_true", help="open each new job URL in the browser")
    ap.add_argument("--click-callbacks", action="store_true",
                    help="press non-URL buttons to ask the bot for a link (only if links are hidden behind them)")
    ap.add_argument("--log", type=Path, default=HERE / "hirify-jobs.csv")
    ap.add_argument("--session", default=str(HERE / "hirify"))
    args = ap.parse_args()

    api_id, api_hash = load_creds()
    client = TelegramClient(args.session, api_id, api_hash)
    await client.start()  # prompts for phone/code (and 2FA password) on first run

    bot = await client.get_entity(args.bot)
    bot_name = getattr(bot, "username", None) or args.bot

    # remember URLs already logged so restarts / --history don't duplicate
    logged: set[str] = set()
    if args.log.exists():
        with open(args.log, encoding="utf-8-sig", newline="") as f:
            logged = {r["JobURL"] for r in csv.DictReader(f) if r.get("JobURL")}
    new_file = not args.log.exists()
    logf = open(args.log, "a", encoding="utf-8-sig", newline="")
    w = csv.writer(logf)
    if new_file:
        w.writerow(["Time", "MessageID", "Title", "JobURL", "AllURLs", "Text"])

    async def handle(msg, live: bool) -> None:
        urls = extract_urls(msg, bot_name)

        if not urls and args.click_callbacks and msg.buttons:
            for row in msg.buttons:
                for b in row:
                    if b.data is not None and not button_url(b):   # callback button
                        try:
                            ans = await b.click()
                            if ans is not None and getattr(ans, "url", None):
                                urls.append({"url": ans.url, "label": b.text, "source": "callback"})
                        except Exception as e:  # bot may not answer / timeout
                            print(f"  (button '{b.text}' gave no link: {e})")

        job = pick_job_url(urls)
        if not job or job in logged:
            return
        logged.add(job)
        text = msg.raw_text or ""
        when = msg.date.astimezone() if msg.date else datetime.now()
        title = title_of(text)
        print(f"\n[{when:%Y-%m-%d %H:%M}] {title}\n  JOB URL: {job}")
        for f in urls:
            if f["url"] != job:
                print(f"  other ({f['source']}{': ' + f['label'] if f['label'] else ''}): {f['url']}")
        w.writerow([when.isoformat(timespec="seconds"), msg.id, title, job,
                    " | ".join(f["url"] for f in urls), text.replace("\r", "")])
        logf.flush()
        if live and args.open:
            webbrowser.open(job)

    if args.history:
        print(f"Scanning last {args.history} messages from @{bot_name}...")
        msgs = [m async for m in client.iter_messages(bot, limit=args.history)]
        for m in reversed(msgs):
            if m.sender_id == bot.id or not m.out:
                await handle(m, live=False)

    @client.on(events.NewMessage(chats=bot, incoming=True))
    async def on_new(event):
        await handle(event.message, live=True)

    @client.on(events.MessageEdited(chats=bot, incoming=True))
    async def on_edit(event):  # bots often edit a message to add the link/buttons
        await handle(event.message, live=True)

    print(f"Watching @{bot_name} for job links. Log: {args.log}. Ctrl+C to stop.")
    try:
        await client.run_until_disconnected()
    finally:
        logf.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped.")
