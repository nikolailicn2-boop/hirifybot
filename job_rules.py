"""
Requirement checks on the job *text* (real posting + Hirify description).

  posting_language_ok  -> the real posting itself is written in English
  languages_ok         -> no language other than English is required
                          ("fluent German", "Russian-speaking", "Spanish C1", "польский язык"...);
                          optional ones ("German is a plus", "nice to have") are fine
  location_ok          -> rejects US-only / single-country / EU-work-permit requirements,
                          unless the text also opens the job to Europe/worldwide/Serbia

Each returns (ok, reason). Rules are heuristics: every skip is logged with its reason.
"""
from __future__ import annotations

import re

# language -> words that name it (English + native + Russian forms)
LANGUAGES = {
    "german": ["german", "deutsch", "немецк"],
    "french": ["french", "français", "francais", "французск"],
    "spanish": ["spanish", "español", "espanol", "castellano", "испанск"],
    "italian": ["italian", "italiano", "итальянск"],
    "portuguese": ["portuguese", "português", "portugues", "португальск"],
    "dutch": ["dutch", "nederlands", "flemish", "нидерландск", "голландск"],
    "polish": ["polish", "polski", "польск"],
    "russian": ["russian", "русск", "русскоязычн"],
    "ukrainian": ["ukrainian", "українськ", "украинск"],
    "serbian": ["serbian", "srpski", "сербск"],
    "croatian": ["croatian", "hrvatski"],
    "czech": ["czech", "čeština", "чешск"],
    "romanian": ["romanian", "română", "румынск"],
    "hungarian": ["hungarian", "magyar"],
    "turkish": ["turkish", "türkçe", "турецк"],
    "greek": ["greek", "греческ"],
    "swedish": ["swedish", "svenska"],
    "danish": ["danish", "dansk"],
    "norwegian": ["norwegian", "norsk"],
    "finnish": ["finnish", "suomi"],
    "hebrew": ["hebrew", "иврит"],
    "arabic": ["arabic", "арабск"],
    "chinese": ["chinese", "mandarin", "cantonese", "китайск"],
    "japanese": ["japanese", "японск"],
    "korean": ["korean", "корейск"],
    "hindi": ["hindi"],
    "vietnamese": ["vietnamese"],
    "thai": ["thai"],
    "indonesian": ["indonesian", "bahasa"],
}
# words that make a sentence about *language skill* (so "German market" or "Polish office" don't count)
SKILL = re.compile(
    r"fluen|native|proficien|speak|spoken|written|verbal|mother tongue|bilingual|language|languages|"
    r"\b[abc][12]\b|business[- ]level|working knowledge|knowledge of|command of|"
    r"язык|владени|говорящ|носител|свободн", re.I)
OPTIONAL = re.compile(
    r"nice[- ]to[- ]have|is a plus|a plus\b|plus\b|bonus|advantage|advantageous|preferred|preferabl|desirabl|"
    r"beneficial|optional|would be great|not required|not mandatory|is an asset|an asset|"
    r"будет плюсом|плюсом|желательн|преимуществ", re.I)

EN_STOP = set("the and to of in a you we with for our is are will be on as your this that or at an by "
              "from have it team work experience".split())


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?;])\s+|\n+|•|·", text or "") if s.strip()]


# ------------------------------------------------------------------ language
def posting_language_ok(text: str) -> tuple[bool, str]:
    """Is the (real) posting written in English? Short/empty texts pass."""
    if not text or len(text) < 300:
        return True, ""
    letters = re.findall(r"[^\W\d_]", text)
    if letters and sum("Ѐ" <= ch <= "ӿ" for ch in letters) / len(letters) > 0.25:
        return False, "posting written in Cyrillic (not English)"
    words = re.findall(r"[a-zA-Z']+", text.lower())
    if len(words) > 80 and sum(w in EN_STOP for w in words) / len(words) < 0.06:
        return False, "posting not written in English"
    return True, ""


def languages_ok(text: str, allowed: list[str] | None = None) -> tuple[bool, str]:
    """No required language other than the allowed ones (default: English only)."""
    allowed = {a.lower() for a in (allowed or ["english"])}
    for s in sentences(text):
        low = s.lower()
        if not SKILL.search(low):
            continue
        for lang, names in LANGUAGES.items():
            if lang in allowed:
                continue
            for n in names:
                if n.isascii():
                    # Latin names: whole word, Capitalized as languages are written ("polish the UI" is a verb)
                    m = re.search(r"(?<![\w])(?:" + re.escape(n.capitalize()) + "|" + re.escape(n.upper())
                                  + r")(?![\w])", s)
                    pos = m.start() if m else -1
                else:  # Cyrillic stems: русск -> русский/русского
                    pos = low.find(n)
                if pos < 0:
                    continue
                near = low[max(0, pos - 60): pos + len(n) + 60]  # skill word must be close by
                if not SKILL.search(near):
                    continue
                if OPTIONAL.search(low):
                    break  # optional language: fine
                return False, f"requires {lang}: \"{s.strip()[:120]}\""
    return True, ""


# ------------------------------------------------------------------ location
US = r"(?:u\.?s\.?a?\.?|united states|america)"
US_ONLY = [
    # "US-based" only about the candidate/role ("a US-based clinic" describes the company)
    rf"\b{US}[- ]based (?:candidates?|applicants?|talent|engineers?|developers?|role|position|employees?|team members?)\b",
    rf"\b(?:you|candidates?|applicants?)\s+(?:must|should|need to|will)\s+be\s+{US}[- ]based\b",
    rf"\b{US}[- ]only\b", rf"\bonly (?:in|within|from) (?:the )?{US}\b",
    rf"\b(?:located|based|reside|residing|living|live) (?:in|within) (?:the )?{US}\b(?! or)",
    rf"\b(?:authori[sz]ed|eligible|authori[sz]ation) to work in (?:the )?{US}\b",
    rf"\b{US} (?:citizens?|citizenship|residents?|work authori[sz]ation|green card)\b",
    r"\bgreen card\b", r"\bsecurity clearance\b", r"\bw-?2 only\b",
    rf"\bremote\s*[-–(:]\s*{US}\b(?!\s*(?:or|/|,|and))",
    rf"\bwithin (?:the )?{US}\b",
]
EU_PERMIT = [
    r"\b(?:eu|european union|eea|schengen) (?:work (?:permit|authori[sz]ation|visa)|citizen(?:ship)?|passport)\b",
    r"\b(?:right|authori[sz]ed|eligible|permit|permission) to work in (?:the )?(?:eu|european union|eea)\b",
]
COUNTRY_ONLY = re.compile(  # verbs case-insensitive, country must be Capitalized
    r"\b(?i:must|should|need to|required to|have to)\s+(?i:be\s+)?(?i:physically\s+)?"
    r"(?i:located|based|residing|reside|living|live)\s+(?i:in|within)\s+(?i:the\s+)?([A-Z][a-zA-Z]+(?: [A-Z][a-zA-Z]+)?)"
    r"|\b(?i:only|exclusively)\s+(?i:open\s+to\s+)?(?i:candidates|applicants|people)\s+"
    r"(?i:from|in|based in|located in)\s+(?i:the\s+)?([A-Z][a-zA-Z]+(?: [A-Z][a-zA-Z]+)?)"
    r"|\b([A-Z][a-zA-Z]+)[- ](?i:based candidates only)\b")
OPEN_WIDE = re.compile(
    r"\b(?:anywhere|worldwide|globally|global remote|fully remote from any|any country|any location|"
    r"europe|european|emea|eu\b|cet|cest|serbia|belgrade|balkans?)\b", re.I)


def location_ok(text: str, accept: list[str] | None = None) -> tuple[bool, str]:
    """Reject text that limits candidates to the US / one other country / EU work permit."""
    accept = {a.lower() for a in (accept or ["europe", "serbia"])}
    for s in sentences(text):
        low = s.lower()
        for p in US_ONLY:
            if re.search(p, low):
                if "serbia" in low or ("europe" in low and "europe" in accept):
                    break  # "US or Europe" style sentence -> still open to us
                return False, f"US-only: \"{s.strip()[:120]}\""
        if "serbia" not in low:
            for p in EU_PERMIT:
                if re.search(p, low):
                    if OPTIONAL.search(low):
                        break
                    return False, f"needs EU work permit (Serbia is not EU): \"{s.strip()[:120]}\""
        m = COUNTRY_ONLY.search(s)
        if m:
            country = next(g for g in m.groups() if g).lower()
            if country not in accept and not OPEN_WIDE.search(country) and not OPEN_WIDE.search(low):
                return False, f"only for {country}: \"{s.strip()[:120]}\""
    return True, ""


# ------------------------------------------------------------------ travel
TRAVEL = re.compile(
    r"\b(?:willing(?:ness)?|able|ability|availab(?:le|ility)|open(?:ness)?|prepared|ready|requires?|required)"
    r"\s+(?:\w+\s+){0,2}to\s+travel\b"
    r"|\btravel\s+(?:is\s+|will\s+be\s+)?(?:required|expected|necessary|mandatory)\b"
    r"|\btravel\s+(?:up\s+to\s+)?\d{1,3}\s*%|\b\d{1,3}\s*%\s+(?:of\s+(?:the\s+)?time\s+)?travel"
    r"|\b(?:frequent|regular|occasional|business|domestic|international|some|extensive)\s+travel(?:ling|ing)?\b"
    r"|\btravel(?:ling|ing)?\s+to\s+(?:customer|client|partner)s?(?:'|’)?\s+(?:sites?|offices?|locations?|premises)\b"
    r"|\bon-?site\s+(?:customer|client)\s+visits?\b", re.I)
NO_TRAVEL = re.compile(r"\b(?:no|without|not\s+required\s+to|zero|minimal)\s+(?:\w+\s+)?travel"
                       r"|\btravel\s+(?:is\s+)?(?:not\s+required|optional)\b"
                       r"|\b(?:retreats?|offsites?|off-sites?|meet-?ups?|team\s+gatherings?)\b", re.I)


HYBRID = re.compile(
    r"\bhybrid\s+(?:role|position|work(?:ing)?|model|schedule|set-?up|arrangement|policy|job|opportunity|"
    r"environment|basis|format|mode|from)\b"
    r"|\b(?:role|position|job|this|it)\s+is\s+(?:a\s+)?(?:fully\s+)?hybrid\b|\(hybrid\)|\bhybrid\s*[-–:|]\s*[A-Z]"
    r"|\b(?:location|work\s*(?:type|mode|format|model)|workplace(?:\s+type)?)\s*:\s*(?:hybrid|on-?site|in-?office)\b"
    r"|\b(?:\d|one|two|three|four)(?:\s*(?:-|to|or)\s*(?:\d|two|three|four))?\s*(?:days?|x)\s*(?:a|per|/)\s*week\s+"
    r"(?:in|at|from|on)\s+(?:the|our|an?)\s+(?:\w+\s+)?office\b"
    r"|\b(?:\d|one|two|three|four)(?:\s*(?:-|to|or)\s*(?:\d|two|three|four))?\s*(?:days?|x)\s*(?:a|per|/)\s*week\s+"
    r"(?:on-?site|in-?office|in[- ]person)\b"
    r"|\b(?:on-?site|in-?office|in[- ]person|in\s+the\s+office)\s+(?:\w+\s+){0,2}(?:\d|one|two|three|four)"
    r"(?:\s*(?:-|to|or)\s*(?:\d|two|three|four))?\s*days?\b", re.I)
REMOTE_OK = re.compile(r"\b(?:remote\s*(?:or|/)\s*hybrid|hybrid\s*(?:or|/)\s*remote|fully\s+remote|100%\s+remote|"
                       r"not\s+(?:a\s+)?hybrid|no\s+office|remote[- ]first|optional)\b", re.I)


def hybrid_ok(text: str) -> tuple[bool, str]:
    """Reject hybrid / part-time-in-office postings (hybrid cloud/app/search etc. are fine)."""
    for s in sentences(text):
        if HYBRID.search(s) and not REMOTE_OK.search(s):
            return False, f"hybrid/office: \"{s.strip()[:120]}\""
    return True, ""


def travel_ok(text: str) -> tuple[bool, str]:
    """Reject postings that require business travel (company retreats/meetups are fine)."""
    for s in sentences(text):
        if TRAVEL.search(s) and not NO_TRAVEL.search(s):
            return False, f"requires travel: \"{s.strip()[:120]}\""
    return True, ""


def check_text(text: str, real_text: str, cfg: dict) -> tuple[bool, str]:
    """All text rules. text = everything known (Hirify + real), real_text = the employer's own posting."""
    ok, why = posting_language_ok(real_text)
    if not ok:
        return ok, why
    ok, why = languages_ok(text, cfg.get("allowed_languages") or ["english"])
    if not ok:
        return ok, why
    if cfg.get("exclude_hybrid", True):
        ok, why = hybrid_ok(text)
        if not ok:
            return ok, why
    if cfg.get("exclude_travel", True):
        ok, why = travel_ok(text)
        if not ok:
            return ok, why
    accept = (cfg.get("locations") or {}).get("accept_regions") or ["europe", "serbia"]
    return location_ok(text, accept)
