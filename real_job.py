"""
Read the job description from the *real* posting link (the employer / ATS page).

Order of attempts:
  1. lnkd.in short links -> follow LinkedIn's redirect page to the real site
  2. linkedin.com        -> skipped (needs login; LinkedIn forbids automated reading)
  3. Greenhouse / Lever / SmartRecruiters -> their public job-board JSON APIs
  4. schema.org JobPosting JSON-LD embedded in the page (most career sites, Workable,
     SmartRecruiters, Teamtailor, company sites...)
  5. fallback: readable text of the page's <main>/<article>

Test:  python real_job.py <url>
"""
from __future__ import annotations

import html
import json
import re
import sys
import urllib.error
import urllib.request
import zlib
from html.parser import HTMLParser
from urllib.parse import urlparse

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
MAX_BYTES = 3_000_000


# ------------------------------------------------------------------ http
def fetch(url: str, accept: str = "text/html,application/xhtml+xml,*/*") -> tuple[str, str]:
    """GET url -> (final_url, text); one retry on network errors (flaky DNS)."""
    try:
        return _fetch(url, accept)
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        import time
        time.sleep(3)
        return _fetch(url, accept)


def _fetch(url: str, accept: str) -> tuple[str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept,
                                               "Accept-Language": "en-US,en;q=0.9",
                                               "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read(MAX_BYTES)
        if r.headers.get("Content-Encoding") == "gzip":
            # decompressobj tolerates a stream cut off at MAX_BYTES (gzip.decompress does not)
            raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, MAX_BYTES * 5)
        charset = r.headers.get_content_charset() or "utf-8"
        return r.geturl(), raw.decode(charset, "replace")


# ------------------------------------------------------------------ html -> text
class _Text(HTMLParser):
    BLOCK = {"p", "div", "section", "article", "ul", "ol", "table", "tr", "h1", "h2", "h3", "h4",
             "h5", "h6", "header", "footer", "br", "hr", "blockquote", "pre"}
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "nav", "form", "button"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK or tag == "li":
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(s: str) -> str:
    if "<" not in s:  # already plain (maybe html-escaped)
        s = html.unescape(s)
        if "<" not in s:
            return s.strip()
    p = _Text()
    p.feed(s)
    t = "".join(p.out).replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r" *\n *", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


# ------------------------------------------------------------------ sources
def resolve_lnkd(url: str) -> str:
    """lnkd.in serves an interstitial page that contains the real target link."""
    _, page = fetch(url)
    m = re.search(r'data-tracking-control-name="external_url_click"[^>]*href="([^"]+)"', page) or \
        re.search(r'href="(https?://(?!(?:www\.)?(?:linkedin\.com|lnkd\.in|static\.licdn))[^"]+)"', page)
    return html.unescape(m.group(1)) if m else url


def greenhouse(url: str) -> dict | None:
    u = urlparse(url)
    if "greenhouse.io" not in u.netloc:
        return None
    m =re.search(r"/([^/]+)/jobs/(\d+)", u.path)
    if not m:
        return None
    board, jid = m.groups()
    _, body = fetch(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{jid}", "application/json")
    j = json.loads(body)
    return {"source": "greenhouse", "title": j.get("title"), "company": j.get("company_name") or board,
            "location": (j.get("location") or {}).get("name"), "posted": j.get("first_published") or j.get("updated_at"),
            "description": html_to_text(html.unescape(j.get("content") or ""))}


def lever(url: str) -> dict | None:
    u = urlparse(url)
    if u.netloc not in ("jobs.lever.co", "jobs.eu.lever.co"):
        return None
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 2:
        return None
    api = "api.eu.lever.co" if ".eu." in u.netloc else "api.lever.co"
    _, body = fetch(f"https://{api}/v0/postings/{parts[0]}/{parts[1]}", "application/json")
    j = json.loads(body)
    lists = "\n\n".join(f"{l.get('text', '')}\n{html_to_text(l.get('content', ''))}" for l in j.get("lists") or [])
    desc = "\n\n".join(x for x in (html_to_text(j.get("description") or ""), lists,
                                   html_to_text(j.get("additional") or "")) if x)
    return {"source": "lever", "title": j.get("text"), "company": parts[0],
            "location": (j.get("categories") or {}).get("location"), "posted": j.get("createdAt"),
            "description": desc}


def smartrecruiters(url: str) -> dict | None:
    u = urlparse(url)
    if u.netloc not in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com"):
        return None
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 2:
        return None
    pid = re.match(r"\d+", parts[1])
    if not pid:
        return None
    _, body = fetch(f"https://api.smartrecruiters.com/v1/companies/{parts[0]}/postings/{pid.group()}",
                    "application/json")
    j = json.loads(body)
    secs = (j.get("jobAd") or {}).get("sections") or {}
    desc = "\n\n".join(f"{(s or {}).get('title') or k}\n{html_to_text((s or {}).get('text') or '')}"
                       for k, s in secs.items() if (s or {}).get("text"))
    loc = j.get("location") or {}
    return {"source": "smartrecruiters", "title": j.get("name"), "company": (j.get("company") or {}).get("name"),
            "location": (loc.get("fullLocation") or "") + (" (remote)" if loc.get("remote") else ""),
            "posted": j.get("releasedDate"), "description": desc}


def _jsonld_objects(page: str):
    for m in re.finditer(r'(?is)<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', page):
        s = m.group(1).strip()
        try:
            data = json.loads(s, strict=False)
        except ValueError:
            try:  # sloppy JSON-LD: trailing commas
                data = json.loads(re.sub(r",(\s*[}\]])", r"\1", s), strict=False)
            except ValueError:
                continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, dict):
                yield x
                stack.extend(v for k, v in x.items() if k == "@graph")


def jsonld(page: str) -> dict | None:
    for o in _jsonld_objects(page):
        t = o.get("@type")
        if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
            org = o.get("hiringOrganization") or {}
            locs = o.get("jobLocation") or []
            locs = locs if isinstance(locs, list) else [locs]
            where = []
            for l in locs:
                a = (l or {}).get("address") or {}
                if isinstance(a, dict):
                    where.append(", ".join(str(a[k]) for k in ("addressLocality", "addressRegion", "addressCountry")
                                           if isinstance(a.get(k), str) and a.get(k)))
            if o.get("jobLocationType"):
                where.append(str(o["jobLocationType"]))
            return {"source": "json-ld", "title": o.get("title"),
                    "company": org.get("name") if isinstance(org, dict) else org,
                    "location": "; ".join(w for w in where if w) or None, "posted": o.get("datePosted"),
                    "description": html_to_text(o.get("description") or "")}
    return None


def page_text(page: str) -> dict | None:
    m = re.search(r"(?is)<main[^>]*>(.*)</main>", page) or re.search(r"(?is)<article[^>]*>(.*)</article>", page)
    body = m.group(1) if m else (re.search(r"(?is)<body[^>]*>(.*)</body>", page) or [None, page])[1]
    text = html_to_text(body)
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
    if len(text) < 200:  # JS-only page, nothing useful server-side
        return None
    return {"source": "page-text", "title": html.unescape(title.group(1)).strip() if title else None,
            "company": None, "location": None, "posted": None, "description": text[:20000]}


# ------------------------------------------------------------------ entry
def read_job(url: str) -> dict:
    """{'url', 'final_url', 'source', 'title', 'company', 'location', 'posted', 'description', 'error'}"""
    res = {"url": url, "final_url": url, "source": None, "title": None, "company": None,
           "location": None, "posted": None, "description": "", "error": None}
    try:
        if urlparse(url).netloc.lower() == "lnkd.in":
            url = resolve_lnkd(url)
            res["final_url"] = url
        host = urlparse(url).netloc.lower()
        if host.endswith("linkedin.com"):
            res["error"] = "LinkedIn page: needs login, not read automatically"
            return res
        found = greenhouse(url) or lever(url) or smartrecruiters(url)
        if not found:
            final, page = fetch(url)
            res["final_url"] = final
            found = jsonld(page) or page_text(page)
        if found and found.get("description"):
            res.update({k: v for k, v in found.items() if v})
        else:
            res["error"] = "no job description found on the page (JavaScript-only site?)"
    except urllib.error.HTTPError as e:
        linkedin = urlparse(url).netloc.lower() in ("lnkd.in",) or "linkedin.com" in url
        res["error"] = f"HTTP {e.code}" + (" (LinkedIn blocks automated reading)" if linkedin else "")
    except Exception as e:  # never let one odd page break the watcher
        res["error"] = f"{type(e).__name__}: {e}"
    return res


if __name__ == "__main__":
    for s in (sys.stdout,):
        s.reconfigure(encoding="utf-8", errors="replace")
    for u in sys.argv[1:]:
        r = read_job(u)
        desc = r.pop("description")
        print(json.dumps(r, ensure_ascii=False, indent=1))
        print(desc[:1500] + ("\n..." if len(desc) > 1500 else ""), "\n" + "=" * 60)
