"""
Tailored resume for a job: Claude writes the resume JSON from "new prompt.txt" + the job
description, the JSON is filled into resume.html, and headless Chrome prints it to PDF.

Backends ("resume_backend" in hirify_agent.json):
  "claude_code"  Claude Code headless (`claude -p`) on your Claude subscription - no API key
  "api"          Anthropic API: env var ANTHROPIC_API_KEY or "anthropic_api_key"
  "auto"         api if a key is set, else claude_code (default)

CLI
  python resume_gen.py --job 1511681              (re)generate for a saved job (hirify_jobs/<id>.json)
  python resume_gen.py --render path/resume.json  only re-render HTML + PDF (after editing the JSON)
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROMPT_FILE = HERE / "new prompt.txt"
TEMPLATE_FILE = HERE / "resume.html"
OUT_ROOT = HERE / "hirify_jobs" / "resumes"
JOB_MARKER = "# TARGET JOB DESCRIPTION"

log = logging.getLogger("hirify")


# ------------------------------------------------------------------ job text for the prompt
def job_description_text(card: dict, detail: dict | None, reveal: dict | None, real: dict | None,
                         url: str = "") -> str:
    d, r = detail or {}, real or {}
    company = d.get("company") or (reveal or {}).get("company") or r.get("company") or "Not specified"
    salary = card.get("salary") or d.get("salary")
    lines = [
        f"Company: {company}",
        f"Job title: {d.get('title') or card.get('title', '')}",
        f"Seniority: {'/'.join(card.get('grades') or []) or 'Not specified'}",
        f"Work format: {', '.join(card.get('work_format') or []) or 'Not specified'}"
        f" (remote scope: {card.get('remote_type') or 'not specified'})",
        "Candidate regions: " + (", ".join((x.get("name_en") or x.get("code")) if isinstance(x, dict) else str(x)
                                           for x in card.get("regions") or []) or "Not specified"),
        f"Cities: {', '.join(card.get('cities') or []) or 'Not specified'}",
        f"English level: {card.get('english_level') or 'Not specified'}",
        f"Salary: {json.dumps(salary, ensure_ascii=False) if salary else 'Not specified'}",
        f"Skills tagged by the job board: {', '.join(card.get('skills') or [])}",
        f"Posting URL: {r.get('final_url') or url}",
    ]
    if d.get("application_instructions"):
        lines.append(f"Application instructions: {d['application_instructions']}")
    parts = ["\n".join(lines)]
    if r.get("description"):
        parts.append("## Original job posting (employer's own text)\n\n" + r["description"])
    if d.get("description"):
        parts.append("## Job description (job board's structured summary)\n\n" + d["description"])
    return "\n\n".join(parts)


# ------------------------------------------------------------------ Claude
CONFIRMED_FILE = HERE / "confirmed_skills.txt"  # skills you confirmed later; appended to the prompt


def _prompt_parts() -> tuple[str, str]:
    text = PROMPT_FILE.read_text(encoding="utf-8")
    extra = CONFIRMED_FILE.read_text(encoding="utf-8").strip() if CONFIRMED_FILE.exists() else ""
    i = text.find(JOB_MARKER)
    if i < 0:
        return text + ("\n\n" + extra if extra else ""), "Generate my complete ATS-optimized, job-specific resume JSON now."
    tail = text[i + len(JOB_MARKER):]
    closing = tail.split("]", 1)[-1].strip() if "[PASTE" in tail else ""
    system = text[:i].rstrip() + ("\n\n" + extra if extra else "")
    return system, closing or "Generate my complete ATS-optimized, job-specific resume JSON now."


def parse_json_reply(text: str) -> dict:
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    raw = m.group(1) if m else text[text.find("{"): text.rfind("}") + 1]
    return json.loads(raw)


def find_claude_cli(cfg: dict) -> str | None:
    """Claude Code CLI: config path, PATH, or the newest copy bundled with the VS Code extension."""
    import shutil
    if cfg.get("claude_cli_path") and os.path.exists(cfg["claude_cli_path"]):
        return cfg["claude_cli_path"]
    on_path = shutil.which("claude")
    if on_path:
        return on_path
    ext = Path.home() / ".vscode" / "extensions"
    found = sorted(ext.glob("anthropic.claude-code-*/resources/native-binary/claude.exe"),
                   key=lambda p: [int(x) if x.isdigit() else 0 for x in re.findall(r"\d+|\D+", p.parts[-4])])
    return str(found[-1]) if found else None


def pick_backend(cfg: dict) -> str:
    b = (cfg.get("resume_backend") or "auto").lower()
    if b != "auto":
        return b
    if os.environ.get("ANTHROPIC_API_KEY") or cfg.get("anthropic_api_key"):
        return "api"
    return "claude_code" if find_claude_cli(cfg) else "none"


def generate_via_claude_code(job_text: str, cfg: dict) -> dict:
    """No API key needed: runs Claude Code headless (`claude -p`) on your Claude subscription login."""
    exe = find_claude_cli(cfg)
    if not exe:
        raise RuntimeError("Claude Code CLI not found (set claude_cli_path in hirify_agent.json)")
    system_prompt, closing = _prompt_parts()
    user = f"{JOB_MARKER}\n\n{job_text}\n\n{closing}"
    with tempfile.TemporaryDirectory(prefix="resume-cc-") as tmp:  # empty cwd: no project CLAUDE.md
        sp = Path(tmp) / "system_prompt.txt"
        sp.write_text(system_prompt, encoding="utf-8")
        cmd = [exe, "-p", "--output-format", "json", "--system-prompt-file", str(sp),
               "--tools", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
               "--model", cfg.get("claude_code_model") or "opus", "--effort", cfg.get("resume_effort") or "high"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_CODE_") and k != "CLAUDECODE"}
        p = subprocess.run(cmd, input=user, capture_output=True, text=True, encoding="utf-8", cwd=tmp,
                           env=env, timeout=900, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        out = json.loads(p.stdout)
    except ValueError:
        raise RuntimeError(f"claude -p failed (exit {p.returncode}): {(p.stderr or p.stdout)[:300]}") from None
    if out.get("is_error") or p.returncode:
        raise RuntimeError(f"claude -p error: {str(out.get('result'))[:300]}")
    log.info("  resume: Claude Code %s, %.0fs, est. $%.2f (counts against your Claude plan)",
             ",".join((out.get("modelUsage") or {}).keys()) or "?", (out.get("duration_ms") or 0) / 1000,
             out.get("total_cost_usd") or 0)
    return parse_json_reply(out.get("result") or "")


def generate_resume_json(job_text: str, cfg: dict) -> dict:
    backend = pick_backend(cfg)
    if backend == "claude_code":
        return generate_via_claude_code(job_text, cfg)
    if backend != "api":
        raise RuntimeError("no resume backend: set an Anthropic API key or install Claude Code")
    import anthropic

    key = os.environ.get("ANTHROPIC_API_KEY") or cfg.get("anthropic_api_key") or None
    client = anthropic.Anthropic(api_key=key, max_retries=3)
    system_prompt, closing = _prompt_parts()
    user = f"{JOB_MARKER}\n\n{job_text}\n\n{closing}"
    with client.beta.messages.stream(
        model=cfg.get("resume_model") or "claude-opus-5-5",
        max_tokens=64000,
        thinking={"type": "adaptive"},
        output_config={"effort": cfg.get("resume_effort") or "high"},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",  # if the model declines, the API retries on a fallback model
        # the long master prompt is identical for every job -> cache it (1h: alerts come every 15 min)
        system=[{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
        messages=[{"role": "user", "content": user}],
    ) as stream:
        msg = stream.get_final_message()
    if msg.stop_reason == "refusal":
        raise RuntimeError(f"model declined: {getattr(msg.stop_details, 'category', None)}")
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("reply hit max_tokens before the JSON was complete")
    text = "".join(b.text for b in msg.content if b.type == "text")
    u = msg.usage
    log.info("  resume: %s, in=%s (cached %s) out=%s tokens", msg.model, u.input_tokens,
             u.cache_read_input_tokens, u.output_tokens)
    return parse_json_reply(text)


def check_resume(data: dict) -> list[str]:
    """Quick sanity checks against the prompt's hard rules; returns warnings."""
    w = []
    exp = data.get("experience") or []
    if [e.get("company") for e in exp] != ["Gualdev Inc", "Nimi", "Invensis", "Zennaxx Technology"]:
        w.append("employers differ from the official four")
    for e in exp:
        if len(e.get("bullets") or []) != 10:
            w.append(f"{e.get('company')}: {len(e.get('bullets') or [])} bullets (expected 10)")
    if data.get("name") != "Nikola Ilic" or (data.get("contact") or {}).get("email") != "nikolailicn2@gmail.com":
        w.append("personal details changed")
    if "|" in (data.get("role") or ""):
        w.append("role contains extra keywords")
    return w


# ------------------------------------------------------------------ tiny Mustache renderer
TAG = re.compile(r"\{\{(\{?)([#^/]?)\s*([\w.\-]+)\s*\}?\}\}")


def _lookup(stack: list, name: str):
    if name == ".":
        return stack[-1]
    for ctx in reversed(stack):
        if isinstance(ctx, dict) and name in ctx:
            return ctx[name]
    return None


def _find_close(tpl: str, name: str, start: int) -> tuple[int, int]:
    depth, pos = 1, start
    rx = re.compile(r"\{\{\s*([#^/])\s*" + re.escape(name) + r"\s*\}\}")
    while True:
        m = rx.search(tpl, pos)
        if not m:
            raise ValueError(f"unclosed section {name}")
        depth += -1 if m.group(1) == "/" else 1
        if depth == 0:
            return m.start(), m.end()
        pos = m.end()


def mustache(tpl: str, stack: list) -> str:
    out, pos = [], 0
    while True:
        m = TAG.search(tpl, pos)
        if not m:
            out.append(tpl[pos:])
            return "".join(out)
        out.append(tpl[pos:m.start()])
        triple, kind, name = m.groups()
        if kind in "#^" and kind:
            c0, c1 = _find_close(tpl, name, m.end())
            inner, val = tpl[m.end():c0], _lookup(stack, name)
            if kind == "#":
                if isinstance(val, list):
                    out += [mustache(inner, stack + [v]) for v in val]
                elif val:
                    out.append(mustache(inner, stack + [val] if isinstance(val, dict) else stack))
            elif not val:
                out.append(mustache(inner, stack))
            pos = c1
            continue
        val = _lookup(stack, name)
        s = "" if val is None or val is False else str(val)
        out.append(s if triple else html.escape(s))
        pos = m.end()


# ------------------------------------------------------------------ JSON -> template data
def _md(s: str) -> str:
    """escape text, keep **bold**"""
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html.escape(s or ""))


def template_data(r: dict) -> dict:
    c = r.get("contact") or {}
    li = c.get("linkedin") or ""
    skills = [_md(x.strip()) for x in re.split(r"\n|\\n", r.get("core_skills") or "") if x.strip()]
    if not skills and isinstance(r.get("skills"), dict):
        skills = [f"<strong>{html.escape(k)}:</strong> {html.escape(', '.join(map(str, v)))}"
                  for k, v in r["skills"].items()]
    exp = []
    for e in r.get("experience") or []:
        tech = e.get("tech") or ""
        if isinstance(tech, list):
            tech = ", ".join(tech)
        exp.append({
            "company": html.escape(e.get("company") or ""),
            "date": html.escape(e.get("duration") or f"{e.get('start_date', '')} – {e.get('end_date', '')}"),
            "title": html.escape(e.get("position") or e.get("role") or ""),
            "roleLineHtml": f'<p class="environment"><strong>Tech:</strong> {html.escape(tech)}</p>' if tech else "",
            "description": "",
            "bullets": [_md(b) for b in e.get("bullets") or []],
            "hasBullets": bool(e.get("bullets")),
        })
    edu = [{"degree": html.escape(x.get("degree") or ""), "school": html.escape(x.get("institution") or ""),
            "location": "", "date": html.escape(x.get("duration") or "")} for x in r.get("education") or []]
    return {
        "docTitle": html.escape(r.get("name") or ""),
        "justify": False,
        "name": html.escape(r.get("name") or ""),
        "title": html.escape(r.get("role") or ""),
        "contactLine": " | ".join(html.escape(x) for x in (c.get("email"), c.get("phone") or r.get("phone"),
                                                              c.get("address")) if x),
        "linkedinOwnLine": f'<a href="{html.escape(li)}">{html.escape(re.sub(r"^https?://(www\.)?", "", li))}</a>'
                           if li else "",
        "summary": _md(r.get("summary") or ""),
        "skills": skills, "hasSkills": bool(skills),
        "experience": exp,
        "education": edu,
    }


def render_html(resume: dict) -> str:
    return mustache(TEMPLATE_FILE.read_text(encoding="utf-8"), [template_data(resume)])


# ------------------------------------------------------------------ PDF
def chrome_path(cfg: dict | None = None) -> str:
    from hirify_agent import CHROME_PATHS
    p = (cfg or {}).get("chrome_path") or next((x for x in CHROME_PATHS if os.path.exists(x)), None)
    if not p:
        raise RuntimeError("Chrome not found (set chrome_path in hirify_agent.json)")
    return p


def html_to_pdf(html_file: Path, pdf_file: Path, cfg: dict | None = None) -> None:
    pdf_file = pdf_file.resolve()  # Chrome resolves relative paths against its own folder
    # separate throw-away profile, so it works while your normal Chrome is open
    with tempfile.TemporaryDirectory(prefix="resume-chrome-") as prof:
        subprocess.run([chrome_path(cfg), "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                        f"--user-data-dir={prof}", "--virtual-time-budget=3000",
                        f"--print-to-pdf={pdf_file}", html_file.resolve().as_uri()],
                       check=True, capture_output=True, timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if not pdf_file.exists() or pdf_file.stat().st_size < 1000:
        raise RuntimeError("Chrome did not produce the PDF")


def _slug(s: str, n: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s or "").strip("_")[:n] or "job"


def render_files(resume: dict, folder: Path, cfg: dict | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "resume.json").write_text(json.dumps(resume, ensure_ascii=False, indent=2), encoding="utf-8")
    if resume.get("cover_letter"):
        (folder / "cover_letter.txt").write_text(resume["cover_letter"].replace("\\n", "\n"), encoding="utf-8")
    html_file = folder / "resume.html"
    html_file.write_text(render_html(resume), encoding="utf-8")
    pdf = folder / f"{_slug(resume.get('name') or 'Resume')}_{_slug(resume.get('target_company'), 30)}.pdf"
    html_to_pdf(html_file, pdf, cfg)
    return pdf


def make_resume(card: dict, detail, reveal, real, cfg: dict, url: str = "", note: str = "") -> Path:
    """Full pipeline for one job -> path of the PDF. `note` = extra instruction for this job only."""
    job_text = job_description_text(card, detail, reveal, real, url)
    if note:
        job_text += f"\n\n## Additional instruction from the candidate for this resume\n\n{note}"
    resume = generate_resume_json(job_text, cfg)
    for w in check_resume(resume):
        log.warning("  resume check: %s", w)
    company = (detail or {}).get("company") or resume.get("target_company") or ""
    folder = OUT_ROOT / f"{card['vacancy_id']}_{_slug(company, 30)}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "job_description.txt").write_text(job_text, encoding="utf-8")
    return render_files(resume, folder, cfg)


if __name__ == "__main__":
    import argparse
    import sys

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", help="id of a saved job (hirify_jobs/<id>.json), e.g. 1511681 or remoteok-1138343")
    ap.add_argument("--render", type=Path, help="resume.json to re-render into HTML + PDF")
    ap.add_argument("--note", default="", help="extra instruction for this resume (with --job)")
    a = ap.parse_args()
    from hirify_agent import load_config
    cfg = load_config()
    if a.render:
        print(render_files(json.loads(a.render.read_text(encoding="utf-8")), a.render.parent, cfg))
    elif a.job:
        j = json.loads((HERE / "hirify_jobs" / f"{a.job}.json").read_text(encoding="utf-8"))
        print(make_resume(j["card"], j.get("detail"), j.get("reveal"), j.get("real_posting"), cfg, j.get("url", ""),
                          a.note))
    else:
        ap.print_help()
