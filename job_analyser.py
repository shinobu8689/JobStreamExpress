"""
job_analyser.py — Step 3: LLM analysis pipeline.

Flow:
  analyse_job(text) -> AnalysisResult
    1. Send cleaned job text to local Ollama LLM with analyse prompt
    2. Parse LLM JSON response into structured data
    3. Load user profile (skills + interests)
    4. Normalise skill strings via alias map
    5. Compare job skills against user profile
    6. Build + print + save report

Config:
  config/llm_config.txt       — model name, ollama URL
  config/profile.json         — user skills, interests, projects
  config/skill_aliases.json   — canonical skill names + aliases
  prompts/analyse.txt         — LLM prompt template (uses {text} placeholder)

Reports saved to:
  reports/strong_match/   score >= 75%
  reports/possible/       score >= 50%
  reports/no_match/       everything else (avoids re-running LLM on revisit)
  reports/failed/         no skills parsed after browser retries
"""

import json
import re
import requests
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from skill_registry import record_skills


# ── Config paths ──────────────────────────────────────────────────────────────

BASE_DIR    = Path(__file__).parent
CONFIG_DIR  = BASE_DIR / "config"
PROMPT_DIR  = BASE_DIR / "prompts"

LLM_CONFIG_FILE  = CONFIG_DIR / "llm_config.txt"
PROFILE_FILE     = CONFIG_DIR / "profile.json"
ALIASES_FILE     = CONFIG_DIR / "skill_aliases.json"
ANALYSE_PROMPT   = PROMPT_DIR / "analyse.txt"
ANALYSE_PROMPT_JA = PROMPT_DIR / "analyse_ja.txt"

DEFAULT_MODEL      = "gemma3:12b"
DEFAULT_OLLAMA_URL = "http://localhost:11434/api/generate"
DEFAULT_MAX_TOKENS = 4096
DEFAULT_NUM_CTX    = 8192   # context window — must fit prompt + response


# ── Skill normaliser ──────────────────────────────────────────────────────────

class SkillNormaliser:
    """
    Loads skill_aliases.json once at startup and maps any alias
    back to its canonical name. Transparent for unknown skills.

    Usage:
        norm = SkillNormaliser()
        norm.normalise("Win10")      # → "windows"
        norm.normalise("Python 3")   # → "python"
        norm.normalise("unknownthing") # → "unknownthing"
    """

    def __init__(self) -> None:
        self._map: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not ALIASES_FILE.exists():
            print("[normaliser] ⚠  skill_aliases.json not found — normalisation disabled.")
            return
        raw   = json.loads(ALIASES_FILE.read_text(encoding="utf-8"))
        count = 0
        for canonical, aliases in raw.items():
            if canonical.startswith("_"):
                continue
            canon_lower = canonical.lower().strip()
            self._map[canon_lower] = canon_lower
            for alias in aliases:
                self._map[alias.lower().strip()] = canon_lower
                count += 1
        print(f"[normaliser] Loaded {len(raw)} canonical skills, {count} aliases.")

    def normalise(self, skill: str) -> str:
        return self._map.get(skill.lower().strip(), skill.lower().strip())

    def normalise_set(self, skills: list[str]) -> set[str]:
        return {self.normalise(s) for s in skills}


# Module-level singleton — loaded once on first import
_normaliser: SkillNormaliser | None = None

def get_normaliser() -> SkillNormaliser:
    global _normaliser
    if _normaliser is None:
        _normaliser = SkillNormaliser()
    return _normaliser


# ── Config / profile loaders ──────────────────────────────────────────────────

def load_llm_config() -> dict:
    defaults = {
        "model":      DEFAULT_MODEL,
        "model_ja":   "",              # optional — uses "model" if blank
        "url":        DEFAULT_OLLAMA_URL,
        "max_tokens": DEFAULT_MAX_TOKENS,
        "num_ctx":    DEFAULT_NUM_CTX,
    }
    if not LLM_CONFIG_FILE.exists():
        return defaults
    int_keys = {"max_tokens", "num_ctx"}
    for line in LLM_CONFIG_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if key in defaults:
            defaults[key] = int(val) if key in int_keys else val
    return defaults


def load_profile() -> dict:
    if not PROFILE_FILE.exists():
        print(f"[analyser] ⚠  profile.json not found at {PROFILE_FILE}")
        return {"skills": [], "interests": [], "projects": []}
    return json.loads(PROFILE_FILE.read_text(encoding="utf-8"))


def load_prompt(path: Path, **kwargs) -> str:
    if not path.exists():
        raise FileNotFoundError(f"Prompt file not found: {path}")
    return path.read_text(encoding="utf-8").format(**kwargs)


# ── LLM call ──────────────────────────────────────────────────────────────────

def call_ollama(prompt: str, cfg: dict, model: str | None = None) -> str:
    target_model = model or cfg["model"]
    try:
        resp = requests.post(
            cfg["url"],
            json={
                "model":   target_model,
                "prompt":  prompt,
                "stream":  False,
                "options": {
                    "num_predict": int(cfg["max_tokens"]),
                    "num_ctx":     int(cfg["num_ctx"]),
                },
            },
            timeout=120,
        )
        resp.raise_for_status()
        raw = resp.json()["response"]
        if not raw.strip():
            raise RuntimeError(
                f"Empty response from {target_model} — context window too small? "
                f"Current num_ctx={cfg['num_ctx']}. "
                f"Try raising num_ctx in config/llm_config.txt."
            )
        return raw
    except requests.exceptions.ConnectionError:
        raise RuntimeError(
            f"Cannot reach Ollama at {cfg['url']}. Is it running? → `ollama serve`"
        )


def parse_json_response(raw: str) -> dict:
    # Strategy 1 — fenced ```json``` block
    match = re.search(r"```(?:json)?\s*(.*?)\s*```", raw, re.DOTALL | re.IGNORECASE)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass

    # Strategy 2 — bare { } object
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass

    # Strategy 3 — orphaned fields without wrapping braces
    stripped = raw.strip().strip(",")
    if stripped and not stripped.startswith("{"):
        try:
            return json.loads("{" + stripped + "}")
        except json.JSONDecodeError:
            pass

    print(f"[analyser] ✗  Full LLM response:\n{'─'*40}\n{raw}\n{'─'*40}")
    raise ValueError("Could not parse JSON from LLM response (see above)")


# ── Result dataclass ──────────────────────────────────────────────────────────

@dataclass
class AnalysisResult:
    raw:              dict
    matched_skills:   list[str]
    missing_skills:   list[str]
    matched_optional: list[str]
    interest_hits:    list[str]
    profile:          dict
    # Maps english_skill → original_japanese (populated only for Japanese pages)
    skill_translations: dict[str, str] = field(default_factory=dict)
    lang: str = "en"


# ── Core analysis pipeline ────────────────────────────────────────────────────

def _save_temp(label: str, text: str, url: str = "") -> None:
    """Save a debug file to temp/ — label is used as the filename prefix."""
    temp_dir = BASE_DIR / "temp"
    temp_dir.mkdir(exist_ok=True)
    slug = re.sub(r"[^\w\-]", "_", url)[-60:] if url else "latest"
    path = temp_dir / f"{label}_{slug}.txt"
    path.write_text(text, encoding="utf-8")
    print(f"[analyser] {label:10s} → temp/{path.name}  ({len(text)} chars)")


def _is_japanese(text: str) -> bool:
    return any('぀' <= c <= 'ヿ' or '一' <= c <= '鿿' for c in text)


def _translate_ja_skills(ja_skills: list[str], cfg: dict,
                         model: str | None = None) -> dict[str, str]:
    """Translate Japanese skill names to English via LLM. Returns {japanese: english}."""
    if not ja_skills:
        return {}
    skills_json = json.dumps(ja_skills, ensure_ascii=False)
    prompt = (
        "Translate these Japanese tech/job skill names to English. "
        "Return ONLY a valid JSON object mapping each Japanese skill to its English translation. "
        "Keep brand names, product names, and already-English terms unchanged. "
        "Use lowercase for the English translations.\n\n"
        f"Skills: {skills_json}\n\nOutput (JSON only):"
    )
    print(f"[analyser] ⟲  Translating {len(ja_skills)} Japanese skill name(s)...")
    try:
        raw = call_ollama(prompt, cfg, model=model)
        data = parse_json_response(raw)
        return {k: v.lower().strip() for k, v in data.items()
                if isinstance(k, str) and isinstance(v, str)}
    except Exception as e:
        print(f"[analyser] ⚠  Skill translation failed: {e} — using original names")
        return {}


def analyse_job(cleaned_text: str, lang: str = "en", url: str = "",
                debug: bool = False) -> AnalysisResult | None:
    cfg     = load_llm_config()
    profile = load_profile()
    norm    = get_normaliser()

    # Truncate input to prevent context-window overflow.
    # Japanese characters are information-dense; 4000 chars covers a full job post.
    max_chars = 4000 if lang == "ja" else 8000
    if len(cleaned_text) > max_chars:
        cleaned_text = cleaned_text[:max_chars]
        print(f"[analyser] ⚠  Input truncated to {max_chars} chars")

    prompt_file = ANALYSE_PROMPT_JA if lang == "ja" else ANALYSE_PROMPT
    lang_tag    = "ja 🇯🇵" if lang == "ja" else "en"
    model       = (cfg["model_ja"] or cfg["model"]) if lang == "ja" else cfg["model"]
    print(f"[analyser] ⟲  Calling {model} (lang={lang_tag})...")
    try:
        prompt  = load_prompt(prompt_file, text=cleaned_text)
        if debug:
            _save_temp("prompt", prompt, url)
        raw_llm = call_ollama(prompt, cfg, model=model)
    except Exception as e:
        print(f"[analyser] ✗  LLM call failed: {e}")
        return None

    if debug:
        _save_temp("llm", raw_llm, url)

    try:
        data = parse_json_response(raw_llm)
    except ValueError as e:
        print(f"[analyser] ✗  JSON parse failed: {e}")
        return None

    # ── Japanese skill translation ─────────────────────────────────────────────
    # Translate Japanese skill names to English so profile matching and the
    # registry stay English-only. Keep originals for display as "en [ja]".
    skill_translations: dict[str, str] = {}  # en → ja (for display)

    if lang == "ja":
        raw_required = data.get("skills") or []
        raw_optional = data.get("optional_skills") or []
        ja_only = list({s for s in raw_required + raw_optional if _is_japanese(s)})
        if ja_only:
            ja_to_en = _translate_ja_skills(ja_only, cfg, model=model)  # {ja: en}
            data["skills"]          = [ja_to_en.get(s, s) for s in raw_required]
            data["optional_skills"] = [ja_to_en.get(s, s) for s in raw_optional]
            skill_translations = {en: ja for ja, en in ja_to_en.items()}

    user_skills  = norm.normalise_set(profile.get("skills", []))
    job_required = [norm.normalise(s) for s in (data.get("skills") or [])]
    job_optional = [norm.normalise(s) for s in (data.get("optional_skills") or [])]

    matched_skills   = [s for s in job_required if s in user_skills]
    missing_skills   = [s for s in job_required if s not in user_skills]
    matched_optional = [s for s in job_optional if s in user_skills]

    # Record only English skills in the registry (skip any untranslated Japanese)
    record_skills([s for s in set(job_required + job_optional) if not _is_japanese(s)])

    # Interest match against title + responsibilities + company focus
    job_text_lower = " ".join(filter(None, [
        data.get("title") or "",
        data.get("company_focus") or "",
        " ".join(data.get("responsibilities") or []),
    ])).lower()
    user_interests = [i.lower().strip() for i in profile.get("interests", [])]
    interest_hits  = [i for i in user_interests if i in job_text_lower]

    return AnalysisResult(
        raw=data,
        matched_skills=matched_skills,
        missing_skills=missing_skills,
        matched_optional=matched_optional,
        interest_hits=interest_hits,
        profile=profile,
        skill_translations=skill_translations,
        lang=lang,
    )


# ── Report helpers ────────────────────────────────────────────────────────────

def _score_label(result: AnalysisResult) -> tuple[float, str, str]:
    """Return (score 0-1, display label, folder name)."""
    total = len(result.raw.get("skills") or [])
    n_hit = len(result.matched_skills)
    score = n_hit / total if total > 0 else 0
    if score >= 0.75:
        return score, "Strong match 🟢", "strong_match"
    elif score >= 0.50:
        return score, "Possible     🟡", "possible"
    elif score >= 0.30:
        return score, "Stretch      🟠", "no_match"
    else:
        return score, "Skip         🔴", "no_match"


def _legacy_url_to_slug(url: str) -> str:
    """
    Extract the unprefixed filename stem used by reports created before
    platform prefixes were added.

    Priority:
      1. Numeric job ID from the URL path — e.g. seek.com.au/job/91995152 -> "91995152"
         Covers Seek, Indeed, and most ATS systems that put IDs in the path.
      2. Sanitised URL fallback for boards without a numeric ID.

    Two URLs for the same job with different ?ref= or #sol= params
    resolve to the same filename and are correctly identified as duplicates.
    """
    # Match a numeric ID anywhere after a job-related path segment
    # Handles: /job/123, /jobs/view/123, /position/123, /opening/123 etc.
    m = re.search(
        r"/(?:jobs?|jobdetail|position|opening|vacancy)(?:/[^/]+)?/(\d{5,})",
        url, re.IGNORECASE
    )
    if m:
        return m.group(1)

    # Fallback — strip query string and fragment, then sanitise
    slug = re.sub(r"https?://", "", url)
    slug = slug.split("?")[0].split("#")[0]
    slug = re.sub(r'[/:*?"<>|&=#\\]', "_", slug)
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug[:120]


def _is_seek_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return (
        host in {"seek.com", "seek.com.au"}
        or host.endswith(".seek.com")
        or host.endswith(".seek.com.au")
    )


def _is_linkedin_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def canonical_job_url(url: str) -> str:
    """Remove tracking query parameters and fragments from a job URL."""
    if not url:
        return ""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")).strip()


# LinkedIn exposes the job ID in two places:
#   search-results page : ...?currentJobId=4501835504&keywords=...
#   direct job page     : /jobs/view/4501835504/  or  /jobs/view/some-title-4501835504/
_LINKEDIN_ID_RES = (
    re.compile(r"[?&]currentJobId=(\d+)"),
    re.compile(r"/jobs/view/(?:[^/?#]*-)?(\d{5,})"),
)


def linkedin_job_id(url: str) -> str | None:
    """Return the numeric LinkedIn job ID found in a URL, or None."""
    for pattern in _LINKEDIN_ID_RES:
        m = pattern.search(url)
        if m:
            return m.group(1)
    return None


def linkedin_job_url(job_id: str) -> str:
    """Canonical URL for a LinkedIn job — used so every route maps to one report."""
    return f"https://www.linkedin.com/jobs/view/{job_id}/"


def _url_to_slug(url: str) -> str:
    """
    Return a stable, platform-prefixed report filename stem.

      Seek     -> S<id>   (e.g. S91995152)
      LinkedIn -> L<id>   (e.g. L4501835504)
      other    -> unprefixed, as before
    """
    if _is_linkedin_url(url):
        return "L" + (linkedin_job_id(url) or _legacy_url_to_slug(url))
    if _is_seek_url(url):
        return "S" + _legacy_url_to_slug(url)
    return _legacy_url_to_slug(url)


def _fmt_skill(skill: str, translations: dict[str, str]) -> str:
    """Display the original Japanese name when available, English otherwise."""
    return translations.get(skill.lower()) or skill


def _job_summary_line(
    data: dict,
    url: str,
    lang: str = "en",
    match: int | None = None,
) -> str:
    """Format the JSON job record appended to each report."""
    url = canonical_job_url(url)
    location = str(data.get("location") or "").strip()
    job_type = str(data.get("job_type") or "").strip()
    salary = str(data.get("salary") or "").strip()
    title = str(data.get("title") or "").strip() or "-"
    company = str(data.get("company") or "").strip() or "-"

    host = (urlsplit(url).hostname or "").lower()
    jp_text = any(_is_japanese(value) for value in (location, job_type, title, company))
    au_host = host.endswith(".au") or host.startswith("au.seek.")
    if au_host:
        region = "AU"
    elif lang == "ja" or host.endswith(".jp") or jp_text:
        region = "JP"
    else:
        region = "AU"

    type_text = job_type.lower()
    if any(term in type_text for term in (
        "full-time", "full time", "permanent", "正社員", "フルタイム",
    )):
        work_type = "F"
    elif any(term in type_text for term in ("part-time", "part time", "パート", "アルバイト")):
        work_type = "P"
    elif "casual" in type_text:
        work_type = "C"
    else:
        work_type = "-"

    if (
        "remote" in type_text or "remote" in location.lower()
        or any(term in job_type + location for term in ("リモート", "在宅", "テレワーク"))
    ):
        location = "Remote"
    location = location or "-"

    salary = re.sub(r"\s+", " ", salary)
    period_patterns = (
        (r"per\s+hour|hourly|/hr\b|/hour\b|時給", "/hour"),
        (r"per\s+week|weekly|/wk\b|/week\b|週給", "/week"),
        (r"per\s+fortnight|fortnightly|/fortnight\b|隔週", "/fortnight"),
        (r"per\s+month|monthly|/mo\b|/month\b|月給", "/month"),
        (r"per\s+annum|per\s+year|annually|annual|p\.?a\.?|/yr\b|/year\b|年収|年俸", "/year"),
    )
    pay_period = next(
        (suffix for pattern, suffix in period_patterns if re.search(pattern, salary, re.I)),
        None,
    )
    if salary and pay_period:
        salary = re.sub(r"^(?:時給|週給|月給|年収|年俸)\s*", "", salary)
        salary = re.sub(
            r"\s*(?:per\s+hour|hourly|/hr\b|/hour\b|per\s+week|weekly|/wk\b|/week\b|"
            r"per\s+fortnight|fortnightly|/fortnight\b|per\s+month|monthly|/mo\b|/month\b|"
            r"per\s+annum|per\s+year|annually|annual|p\.?a\.?|/yr\b|/year\b|時給|週給|"
            r"隔週|月給|年収|年俸)\s*$",
            "",
            salary,
            flags=re.I,
        ).strip()
        if salary.endswith("円"):
            salary = salary[:-1].strip()
            if not salary.startswith(("¥", "￥")):
                salary = "¥" + salary
        else:
            salary = re.sub(r"^AUD\s*A?\$?\s*", "A$", salary, flags=re.I)
            salary = re.sub(r"^USD\s*A?\$?\s*", "US$", salary, flags=re.I)
            salary = re.sub(r"^JPY\s*[¥￥]?\s*", "¥", salary, flags=re.I)
        if not re.search(r"[$¥￥€£]", salary):
            salary = ("¥" if region == "JP" else "$") + salary
        salary = re.sub(r"\s*[-–—]\s*", "–", salary) + pay_period
    else:
        salary = "-"

    record = {
        "visited": datetime.now().strftime("%d/%m/%Y"),
        "region": region,
        "work_type": work_type,
        "location": location,
        "company": company,
        "pay_rate": salary,
        "title": title,
        "url": url or "-",
        "match": match,
    }
    return json.dumps(record, ensure_ascii=False)


def build_report(result: AnalysisResult, url: str = "") -> tuple[str, str, str]:
    """
    Build the full report as a string.
    Returns (report_text, label, folder).
    """
    url = canonical_job_url(url)
    d     = result.raw
    sep   = "━" * 60
    lines = []

    # Header
    if url:
        lines.append(url)
    lines.append(f"Checked: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    lines.append(sep)
    lines.append(f"  {d.get('title', 'Unknown Role')}  —  {d.get('company', '')}")
    lines.append(f"  {d.get('location', '')}  |  {d.get('job_type', '')}  |  {d.get('salary') or 'Salary N/A'}")
    lines.append(sep)

    # Skills comparison
    norm      = get_normaliser()
    trans     = result.skill_translations  # en → ja (empty for non-Japanese pages)
    raw_req   = d.get("skills") or []
    raw_opt   = d.get("optional_skills") or []
    req_norm  = [norm.normalise(s) for s in raw_req]
    opt_norm  = [norm.normalise(s) for s in raw_opt]
    matched   = set(result.matched_skills)
    opt_match = set(result.matched_optional)
    col_w     = 40

    # Build reverse map for missing skills section: canonical → display name
    norm_to_display: dict[str, str] = {}
    for raw_s, norm_s in zip(raw_req + raw_opt, req_norm + opt_norm):
        norm_to_display.setdefault(norm_s, _fmt_skill(raw_s, trans))

    lines.append(f"\n  {'● Required Skills':<{col_w}}  ● Optional Skills")
    for i in range(max(len(raw_req), len(raw_opt), 1)):
        left = right = ""
        if i < len(raw_req):
            tick = "✔" if req_norm[i] in matched else "✗"
            left = f"  {tick}  {_fmt_skill(raw_req[i], trans)}"
        if i < len(raw_opt):
            tick = "✔" if opt_norm[i] in opt_match else "-"
            right = f"  {tick}  {_fmt_skill(raw_opt[i], trans)}"
        lines.append(f"  {left:<{col_w}}  {right}")

    # Score bar
    score, label, folder = _score_label(result)
    n_hit  = len(result.matched_skills)
    total  = len(raw_req)
    pct    = int(score * 100)
    filled = int(30 * score)
    bar    = "█" * filled + "░" * (30 - filled)

    lines.append(f"\n  Skill match: [{bar}] {pct}%  {label}")
    lines.append(f"  {n_hit}/{total} required  |  +{len(result.matched_optional)} optional")

    if result.interest_hits:
        lines.append(f"\n  ● Interest alignment: {', '.join(result.interest_hits)}")

    if result.missing_skills:
        lines.append("\n  ● Missing required skills:")
        for s in result.missing_skills:
            lines.append(f"      ✗  {norm_to_display.get(s) or _fmt_skill(s, trans)}")

    exp = d.get("min_experience_years")
    if exp:
        lines.append("\n  ● Experience requirements:")
        for e in exp:
            min_yrs = e.get("min_years")
            max_yrs = e.get("max_years")
            yrs_str = f"{min_yrs}–{max_yrs} yrs" if max_yrs else f"{min_yrs}+ yrs"
            lines.append(f"      {yrs_str}  ({e.get('phrase', '')})")

    responsibilities = d.get("responsibilities") or []
    if responsibilities:
        lines.append("\n  ● Responsibilities:")
        for r in responsibilities:
            lines.append(f"      •  {r}")

    if focus := d.get("company_focus"):
        lines.append(f"\n  ● Company: {focus}")

    lines.append(f"\n{sep}")
    lines.append(_job_summary_line(d, url, result.lang, pct))
    return "\n".join(lines), label, folder


def save_report(report_text: str, folder: str, url: str) -> Path:
    """Save report to reports/<folder>/<url-slug>.txt — returns the path."""
    url = canonical_job_url(url)
    out_dir = BASE_DIR / "reports" / folder
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / (_url_to_slug(url) + ".txt")
    path.write_text(report_text, encoding="utf-8")
    return path


def report_exists(url: str) -> tuple[bool, str | None]:
    """
    Check whether a report for this URL already exists in any reports subfolder.
    Unprefixed legacy report names are treated as Seek reports.
    Returns (True, folder_name) or (False, None).
    """
    url = canonical_job_url(url)
    slug = _url_to_slug(url) + ".txt"
    legacy_slug = _legacy_url_to_slug(url) + ".txt" if _is_seek_url(url) else None
    reports   = BASE_DIR / "reports"
    if not reports.exists():
        return False, None
    for folder in reports.iterdir():
        if folder.is_dir():
            if (folder / slug).exists():
                return True, folder.name
            if legacy_slug and (folder / legacy_slug).exists():
                return True, folder.name
    return False, None


def print_report(result: AnalysisResult, url: str = "",
                 folder_override: str | None = None) -> tuple[str, str]:
    """Build, print, save the report. Returns (folder, file_path_str)."""
    report_text, _, folder = build_report(result, url)
    if folder_override is not None:
        folder = folder_override
    print(report_text)
    path = save_report(report_text, folder, url)
    print(f"  📄 Saved → reports/{folder}/{path.name}\n")
    return folder, str(path)
