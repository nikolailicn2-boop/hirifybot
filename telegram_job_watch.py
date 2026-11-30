"""
Detect job postings in Telegram Desktop notification popups on Windows.

How it works
  1. Finds small popup windows belonging to Telegram.exe (its own notification popups)
     -- and optionally Windows toast popups ("New notification") if you use native notifications.
  2. Screenshots each popup with Pillow (PIL.ImageGrab).
  3. OCRs the image (Windows built-in OCR via `winocr`, or Tesseract via `pytesseract`).
  4. Scores the text against keywords.json; matches are printed, logged to CSV,
     the screenshot is saved, and you get a beep / Windows toast.

Install
  pip install pillow winocr            # Windows OCR (English unless you add language packs)
  pip install pytesseract              # optional: Tesseract engine (needs Tesseract + ukr/rus data)
  pip install winotify                 # optional: nicer alert toast

Run
  python telegram_job_watch.py
  python telegram_job_watch.py --ocr tesseract --lang eng+ukr+rus --show-all
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageGrab, ImageOps

HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------- Win32 helpers
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

try:  # make window coordinates match screenshot pixels on scaled displays
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    user32.SetProcessDPIAware()

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
# 64-bit handles: declare signatures so ctypes doesn't truncate HWNDs
user32.EnumWindows.argtypes = [EnumWindowsProc, wt.LPARAM]
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsIconic.argtypes = [wt.HWND]
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.CloseHandle.argtypes = [wt.HANDLE]


def _process_name(hwnd: int) -> str:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name.lower()
        return ""
    finally:
        kernel32.CloseHandle(h)


def _window_text(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value


def find_popups(include_native: bool) -> dict[int, tuple[int, int, int, int]]:
    """Return {hwnd: (left, top, right, bottom)} of visible notification popups."""
    found: dict[int, tuple[int, int, int, int]] = {}

    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        r = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return True
        w, h = r.right - r.left, r.bottom - r.top
        if w < 120 or h < 40:
            return True
        proc = _process_name(hwnd)
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if proc == "telegram.exe":
            # Telegram's own popups: small, always-on-top/tool windows (main window is large)
            if w <= 700 and h <= 400 and ex & (WS_EX_TOPMOST | WS_EX_TOOLWINDOW):
                found[hwnd] = (r.left, r.top, r.right, r.bottom)
        elif include_native and proc == "shellexperiencehost.exe" and _window_text(hwnd) == "New notification":
            found[hwnd] = (r.left, r.top, r.right, r.bottom)
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    return found


# ---------------------------------------------------------------- OCR
def make_ocr(engine: str, lang: str):
    if engine == "windows":
        try:
            import winocr
        except ImportError:
            sys.exit("winocr not installed: pip install winocr   (or use --ocr tesseract)")

        async def _recognize(img: Image.Image):
            return await winocr.recognize_pil(img.convert("RGBA"), lang)

        def run(img: Image.Image) -> str:
            res = asyncio.run(_recognize(img))
            return "\n".join(line.text for line in res.lines)
        return run

    try:
        import pytesseract
    except ImportError:
        sys.exit("pytesseract not installed: pip install pytesseract  (and install Tesseract-OCR)")
    default = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
    if default.exists():
        pytesseract.pytesseract.tesseract_cmd = str(default)

    def run(img: Image.Image) -> str:
        return pytesseract.image_to_string(img, lang=lang)
    return run


def prepare(img: Image.Image) -> Image.Image:
    """Popup text is small: grayscale + 2x upscale improves OCR a lot.
    Telegram's dark theme gives light text on dark background -> invert it."""
    g = ImageOps.grayscale(img)
    if g.resize((1, 1)).getpixel((0, 0)) < 110:  # average brightness low -> dark theme
        g = ImageOps.invert(g)
    return g.resize((g.width * 2, g.height * 2), Image.LANCZOS)


def fingerprint(img: Image.Image) -> str:
    small = ImageOps.grayscale(img).resize((32, 16))
    return hashlib.md5(small.tobytes()).hexdigest()


# ---------------------------------------------------------------- scoring
class JobScorer:
    def __init__(self, path: Path):
        kw = json.loads(path.read_text(encoding="utf-8"))
        word = lambda w: re.compile(r"(?<![\w'])" + re.escape(w.lower()) + r"(?![\w'])")
        self.rules = (
            [(w, word(w), 3) for w in kw.get("strong", [])]
            + [(w, word(w), 1) for w in kw.get("medium", [])]
            + [(f"/{r}/", re.compile(r), 2) for r in kw.get("regex", [])]
            + [(f"-{w}", word(w), -5) for w in kw.get("exclude", [])]
        )

    def score(self, text: str) -> tuple[int, list[str]]:
        t = text.lower()
        hits = [(name, pts) for name, rx, pts in self.rules if rx.search(t)]
        return sum(p for _, p in hits), [n for n, _ in hits]


# ---------------------------------------------------------------- alerts
def alert(title: str, body: str, use_toast: bool) -> None:
    import winsound
    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    if not use_toast:
        return
    try:
        from winotify import Notification
        Notification(app_id="Telegram Job Watch", title=title, msg=body[:200]).show()
    except ImportError:
        pass  # beep only


# ---------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description="Detect job postings in Telegram notification popups.")
    ap.add_argument("--ocr", choices=["windows", "tesseract"], default="windows")
    ap.add_argument("--lang", help="OCR language: 'en'/'uk'/'ru' for windows, 'eng+ukr+rus' for tesseract")
    ap.add_argument("--threshold", type=int, default=3)
    ap.add_argument("--interval", type=float, default=0.4, help="seconds between window scans")
    ap.add_argument("--settle", type=float, default=0.6, help="wait after popup appears (fade-in) before OCR")
    ap.add_argument("--native", action="store_true", help="also read Windows toast popups ('native notifications')")
    ap.add_argument("--keywords", type=Path, default=HERE / "keywords.json")
    ap.add_argument("--log", type=Path, default=HERE / "job-alerts.csv")
    ap.add_argument("--shots", type=Path, default=HERE / "shots", help="folder for screenshots of matches")
    ap.add_argument("--no-toast", action="store_true")
    ap.add_argument("--show-all", action="store_true", help="print every popup's OCR text and score")
    args = ap.parse_args()

    lang = args.lang or ("en" if args.ocr == "windows" else "eng+ukr+rus")
    ocr = make_ocr(args.ocr, lang)
    scorer = JobScorer(args.keywords)
    args.shots.mkdir(exist_ok=True)
    new_log = not args.log.exists()
    logf = open(args.log, "a", newline="", encoding="utf-8-sig")
    writer = csv.writer(logf)
    if new_log:
        writer.writerow(["Time", "Score", "Chat", "Message", "Matched", "Screenshot"])

    first_seen: dict[int, float] = {}
    last_fp: dict[int, str] = {}
    recent_texts: dict[str, float] = {}  # dedupe same message across re-renders

    print(f"Watching Telegram popups (OCR={args.ocr}/{lang}, threshold={args.threshold}). Ctrl+C to stop.")
    try:
        while True:
            now = time.time()
            popups = find_popups(args.native)
            for hwnd in list(first_seen):
                if hwnd not in popups:
                    first_seen.pop(hwnd, None)
                    last_fp.pop(hwnd, None)

            for hwnd, bbox in popups.items():
                first_seen.setdefault(hwnd, now)
                if now - first_seen[hwnd] < args.settle:
                    continue
                try:
                    img = ImageGrab.grab(bbox=bbox, all_screens=True)
                except OSError:
                    continue
                fp = fingerprint(img)
                if last_fp.get(hwnd) == fp:
                    continue  # unchanged since last OCR
                last_fp[hwnd] = fp

                text = ocr(prepare(img)).strip()
                if not text:
                    continue
                key = re.sub(r"\W+", "", text.lower())
                if now - recent_texts.get(key, 0) < 600:
                    continue
                recent_texts[key] = now

                lines = [l for l in text.splitlines() if l.strip()]
                chat, body = lines[0], " ".join(lines[1:])
                score, hits = scorer.score(text)
                stamp = datetime.now()
                if args.show_all:
                    print(f"[{stamp:%H:%M:%S}] score {score:>2}  {chat}: {body}")
                if score >= args.threshold:
                    shot = args.shots / f"{stamp:%Y%m%d_%H%M%S}_{hwnd}.png"
                    img.save(shot)
                    print(f"\n[{stamp:%Y-%m-%d %H:%M:%S}] JOB POSTING (score {score}) from '{chat}'\n{body}\n"
                          f"  matched: {', '.join(hits)}\n  screenshot: {shot}")
                    writer.writerow([stamp.isoformat(timespec="seconds"), score, chat, body, ", ".join(hits), str(shot)])
                    logf.flush()
                    alert(f"Job posting in {chat}", body, not args.no_toast)

            # forget old dedupe entries
            for k in [k for k, t in recent_texts.items() if now - t > 600]:
                del recent_texts[k]
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        logf.close()


if __name__ == "__main__":
    main()
