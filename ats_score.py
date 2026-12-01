"""
Estimated ATS keyword score: resume.json vs the job description it was made for.

Finds the skill/tool terms the job description mentions (from a built-in list of ~300 terms), weights them
  x3 in the job title, x2 in the requirements part, x1 elsewhere ("nice to have" counts x1),
and checks which appear in the resume's visible text (summary, skills, experience bullets, tech lines).
This approximates keyword-based ATS screening; it is NOT a real employer ATS result.

  python ats_score.py                    # every resume in hirify_jobs/resumes -> table + ats_report.txt each
  python ats_score.py <resume folder>    # one resume
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE / "hirify_jobs" / "resumes"

# term -> regex (lowercase text). Plain words get word boundaries automatically.
TERMS = {
    # languages
    "Python": r"python", "Java": r"\bjava\b(?!script)", "JavaScript": r"javascript|\bjs\b", "TypeScript": r"typescript",
    "Go": r"\bgolang\b|\bgo\b(?= developer| engineer|,|/| and)", "Rust": r"\brust\b", "C++": r"c\+\+", "C#": r"c#",
    ".NET": r"\.net\b|dotnet", "Kotlin": r"kotlin", "Scala": r"scala\b", "Ruby": r"\bruby\b", "PHP": r"\bphp\b",
    "Swift": r"\bswift\b", "Objective-C": r"objective-c", "Elixir": r"elixir", "Dart": r"\bdart\b", "R": r"\br\b(?= language| programming|,)",
    "SQL": r"\bsql\b", "Bash": r"\bbash\b|shell scripting", "Solidity": r"solidity",
    # frontend
    "React": r"\breact(?:\.js|js)?\b(?! native)", "React Native": r"react native", "Next.js": r"next\.?js",
    "Vue": r"\bvue", "Angular": r"angular", "Svelte": r"svelte", "Redux": r"redux", "TanStack Query": r"tanstack|react query",
    "HTML": r"\bhtml", "CSS": r"\bcss\b|tailwind|sass|scss", "Tailwind": r"tailwind", "Vite": r"\bvite\b", "Webpack": r"webpack",
    "Accessibility/WCAG": r"accessib|wcag|a11y", "i18n": r"i18n|internationali[sz]|locali[sz]ation",
    "SPA": r"\bspa\b|single[- ]page", "Flutter": r"flutter", "iOS": r"\bios\b", "Android": r"android",
    # backend frameworks
    "Node.js": r"node\.?js|\bnode\b", "NestJS": r"nestjs|nest\.js", "Express": r"express(?:\.js)?\b", "Fastify": r"fastify",
    "Django": r"django", "FastAPI": r"fastapi", "Flask": r"flask", "Spring": r"spring(?: boot)?", "Rails": r"\brails\b",
    "Laravel": r"laravel", "ASP.NET": r"asp\.net", "gRPC": r"grpc", "GraphQL": r"graphql", "REST APIs": r"\brest(?:ful)?\b|rest api",
    "WebSockets": r"websocket", "Microservices": r"micro-?services?", "Event-driven": r"event[- ]driven",
    "API design": r"api design|designing apis|api-first", "Distributed systems": r"distributed systems?",
    "System design": r"system design|software architecture|architect",
    # data
    "PostgreSQL": r"postgres", "MySQL": r"mysql", "MongoDB": r"mongo", "Redis": r"redis", "Elasticsearch": r"elastic(?:search)?",
    "DynamoDB": r"dynamodb", "Cassandra": r"cassandra", "ClickHouse": r"clickhouse", "Snowflake": r"snowflake",
    "BigQuery": r"bigquery", "Databricks": r"databricks", "Spark": r"\bspark|pyspark", "Kafka": r"kafka", "RabbitMQ": r"rabbitmq",
    "Airflow": r"airflow", "dbt": r"\bdbt\b", "ETL/ELT": r"\betl\b|\belt\b", "Data pipelines": r"data pipelines?",
    "Data modeling": r"data model", "Data warehouse": r"data warehouse|lakehouse|data lake", "Pandas": r"pandas",
    "NumPy": r"numpy", "Data engineering": r"data engineer", "Analytics": r"analytics", "Stream processing": r"stream(?:ing)? processing|real[- ]time data",
    # ML / AI
    "Machine learning": r"machine learning|\bml\b", "Deep learning": r"deep learning", "PyTorch": r"pytorch", "TensorFlow": r"tensorflow",
    "scikit-learn": r"scikit|sklearn", "LLM": r"\bllms?\b|large language model", "RAG": r"\brag\b|retrieval[- ]augmented",
    "AI agents": r"\bagents?\b|agentic", "Prompt engineering": r"prompt engineering|prompting", "LangChain": r"langchain",
    "LangGraph": r"langgraph", "MCP": r"\bmcp\b|model context protocol", "Embeddings": r"embedding", "Vector DB": r"vector (?:db|database|search|store)",
    "Generative AI": r"generative ai|genai|gen ai", "NLP": r"\bnlp\b|natural language", "Computer vision": r"computer vision",
    "MLOps": r"mlops", "Fine-tuning": r"fine[- ]tun", "OpenAI": r"openai", "Hugging Face": r"hugging ?face",
    "Model evaluation": r"evaluation|evals?\b", "Statistics": r"statistic", "AI-assisted development": r"ai-assisted|copilot|cursor|claude code",
    # cloud / devops
    "AWS": r"\baws\b|amazon web services", "GCP": r"\bgcp\b|google cloud", "Azure": r"azure", "Docker": r"docker|container",
    "Kubernetes": r"kubernetes|\bk8s\b", "Helm": r"\bhelm\b", "Terraform": r"terraform", "Ansible": r"ansible",
    "CI/CD": r"ci/cd|continuous (?:integration|delivery|deployment)", "GitHub Actions": r"github actions", "GitLab CI": r"gitlab",
    "Jenkins": r"jenkins", "Git": r"\bgit\b", "Linux": r"linux|unix", "Serverless": r"serverless|lambda", "Infrastructure as code": r"infrastructure as code|\biac\b",
    "Observability": r"observability|monitoring", "Prometheus": r"prometheus", "Grafana": r"grafana", "Datadog": r"datadog",
    "Sentry": r"sentry", "Logging": r"logging", "SRE": r"\bsre\b|site reliability", "Networking": r"networking|tcp/ip|dns",
    "Security": r"security|owasp|appsec", "OAuth": r"oauth|openid|\bsso\b", "Performance optimization": r"performance|optimi[sz]",
    "Scalability": r"scalab|high[- ]traffic|high[- ]load", "Caching": r"caching|\bcache", "Concurrency": r"concurren|multithread|async",
    # practices
    "Unit testing": r"unit test", "Integration testing": r"integration test", "E2E testing": r"end-to-end|\be2e\b|playwright|cypress|selenium",
    "TDD": r"\btdd\b|test[- ]driven", "Test automation": r"test automation|automated test", "QA": r"\bqa\b|quality assurance",
    "Code review": r"code review", "Clean code": r"clean code|maintainable", "Design patterns": r"design patterns?", "SOLID": r"\bsolid principles|\bsolid\b(?=,| and (?:dry|kiss))",
    "Functional programming": r"functional programming", "OOP": r"\boop\b|object[- ]oriented", "Agile/Scrum": r"agile|scrum|kanban",
    "Mentoring": r"mentor", "Leadership": r"leadership|tech lead|team lead", "Documentation": r"documentation",
    "Stakeholder communication": r"stakeholder|cross-functional", "Debugging": r"debug|troubleshoot", "Open source": r"open[- ]source",
    # domains / products
    "Payments": r"payment|stripe|billing", "Fintech": r"fintech|banking", "E-commerce": r"e-?commerce|shopify|magento",
    "SaaS": r"\bsaas\b", "Blockchain": r"blockchain|web3|crypto", "Healthcare": r"healthcare|health tech|medical",
    "Gaming": r"gaming|game", "CRM": r"\bcrm\b|salesforce|hubspot|dynamics 365", "ERP": r"\berp\b|\bsap\b|odoo|netsuite",
    "Telecom": r"telecom", "IoT": r"\biot\b|embedded",
}
REQ_HEAD = re.compile(r"requirements|qualifications|what you(?:'| wi)ll (?:need|bring)|must have|you have|you bring|"
                      r"we(?:'| a)re looking for|about you|skills", re.I)
NICE_HEAD = re.compile(r"nice[- ]to[- ]have|bonus|preferred|a plus|will be a plus|good to have|desirable", re.I)
OTHER_HEAD = re.compile(r"we offer|benefits|about us|company|culture|what we offer|perks|hiring process", re.I)


def resume_text(r: dict) -> str:
    parts = [r.get("role") or "", r.get("summary") or "", r.get("core_skills") or "", json.dumps(r.get("skills") or {})]
    for e in r.get("experience") or []:
        parts += [e.get("position") or "", " ".join(e.get("bullets") or []), str(e.get("tech") or "")]
    parts += [x.get("degree", "") for x in r.get("education") or []]
    return "\n".join(parts).lower()


def jd_sections(jd: str) -> tuple[str, str, str, str]:
    """(title, required, nice, other) - from job_description.txt as written by resume_gen."""
    title = (re.search(r"^Job title:\s*(.+)$", jd, re.M) or [None, ""])[1]
    req, nice, other, mode = [], [], [], "req"
    for line in jd.splitlines():
        s = line.strip()
        low = s.lower()
        # catalog lines ("we hire Go, Rust, C++, Ruby, Scala, Vue, Angular ...") are marketing, not requirements
        if sum(1 for rx in TERMS.values() if re.search(rx, low)) >= 7 and not s.startswith(("Skills tagged", "Job title")):
            continue
        short = len(s) < 70
        if short and NICE_HEAD.search(s):
            mode = "nice"
        elif short and OTHER_HEAD.search(s) and not REQ_HEAD.search(s):
            mode = "other"
        elif short and REQ_HEAD.search(s):
            mode = "req"
        {"req": req, "nice": nice, "other": other}[mode].append(s)
    return title.lower(), "\n".join(req).lower(), "\n".join(nice).lower(), "\n".join(other).lower()


def score(folder: Path) -> dict:
    r = json.loads((folder / "resume.json").read_text(encoding="utf-8"))
    jd = (folder / "job_description.txt").read_text(encoding="utf-8")
    title, req, nice, other = jd_sections(jd)
    rt = resume_text(r)
    found, missing, tot, got = [], [], 0, 0
    for term, rx in TERMS.items():
        w = 3 if re.search(rx, title) else 2 if re.search(rx, req) else 1 if re.search(rx, nice + other) else 0
        if not w:
            continue
        tot += w
        if re.search(rx, rt):
            got += w
            found.append((term, w))
        else:
            missing.append((term, w))
    g = r.get("application_guidance") or {}
    claude = ((g.get("technical_match") or {}).get("ats_assessment") or {}).get("estimated_technical_match", "")
    blockers = [u.get("skill") for u in g.get("unconfirmed_requirements") or []
                if "blocker" in str(u.get("priority", "")).lower()]
    return {"folder": folder.name, "company": r.get("target_company"), "role": r.get("target_role"),
            "score": round(100 * got / tot) if tot else 0, "got": got, "total": tot,
            "found": sorted(found, key=lambda x: -x[1]), "missing": sorted(missing, key=lambda x: -x[1]),
            "claude": claude, "blockers": blockers}


def report(s: dict) -> str:
    lab = {3: "title", 2: "required", 1: "other"}
    return "\n".join([
        f"ATS keyword estimate: {s['score']}%  ({s['got']}/{s['total']} weighted points)",
        f"Job: {s['role']} @ {s['company']}",
        f"Claude's own estimate: {s['claude']}",
        "Eligibility blockers: " + ("; ".join(s["blockers"]) if s["blockers"] else "none flagged"), "",
        "Matched: " + ", ".join(f"{t} [{lab[w]}]" for t, w in s["found"]),
        "Missing: " + ", ".join(f"{t} [{lab[w]}]" for t, w in s["missing"]), "",
        "Weights: job title x3, requirements x2, nice-to-have/other x1. Keyword estimate only - not an employer ATS result."])


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    folders = [Path(a) for a in sys.argv[1:]] or sorted(p.parent for p in ROOT.glob("*/resume.json"))
    rows = []
    for f in folders:
        if not (f / "job_description.txt").exists():
            continue
        s = score(f)
        (f / "ats_report.txt").write_text(report(s), encoding="utf-8")
        rows.append(s)
    rows.sort(key=lambda s: -s["score"])
    for s in rows:
        top_miss = ", ".join(t for t, w in s["missing"] if w >= 2)[:70]
        print(f"{s['score']:3}%  {(s['role'] or '')[:42]:42} @ {(s['company'] or '')[:22]:22} "
              f"| blockers {len(s['blockers'])} | missing req: {top_miss or '-'}")


if __name__ == "__main__":
    main()
