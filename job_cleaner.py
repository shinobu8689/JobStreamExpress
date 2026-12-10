"""
job_cleaner.py — Step 2: tidy up raw job text before handing to LLM.

Pipeline:
  1. Strip boilerplate sections (company culture, diversity, about us, etc.)
  2. Strip fluff lines (generic corporate filler)
  3. Scan for avoid-keywords from user config — bail early if found
  4. Extract years-of-experience requirements (regex, fast pre-LLM filter)
  5. Skip jobs requiring 5+ years of experience
  6. Return a CleanResult with the purified text and scan findings

Public API:
  clean_job(text: str, loose: bool = False) -> CleanResult
"""

import re
from dataclasses import dataclass, field
from pathlib import Path


# ── Config paths ──────────────────────────────────────────────────────────────

CONFIG_DIR = Path(__file__).parent / "config"

# Each file is a newline-separated list of lowercase terms.
# Create these files to customise filtering — defaults are used if missing.
AVOID_KEYWORDS_FILE  = CONFIG_DIR / "avoid_keywords.txt"
FLUFF_KEYWORDS_FILE  = CONFIG_DIR / "fluff_keywords.txt"


# ── Built-in defaults (used if config files are absent) ───────────────────────

DEFAULT_AVOID_KEYWORDS = [
    # Seniority — edit to taste
    "senior", "lead", "principal", "staff engineer",
    "head of", "vp ", "director", "manager",
    "10+ years", "10 years", "8+ years", "8 years",
]

DEFAULT_FLUFF_KEYWORDS = [
    # Generic corporate filler that adds no signal for LLM matching
    "equal opportunity employer",
    "we celebrate diversity",
    "we are committed to",
    "inclusive workplace",
    "all qualified applicants",
    "regardless of race",
    "regardless of gender",
    "regardless of age",
    "privacy policy",
    "cookie policy",
    "terms of service",
    "by applying you",
    "only shortlisted",
    "only successful candidates",
    "thank you for your interest",
    "due to the volume",
    "right to work in australia",
    "must be an australian",
    "applicants must have",          # too vague on its own — pair with work rights context
    # Japanese — metadata and page noise lines
    "原稿id",                        # internal manuscript ID
    "掲載開始日",                    # posting start date
    "掲載終了日",                    # posting end date
    "掲載期間",                      # posting period
    "このページをシェア",            # "share this page"
    "お気に入りに追加",              # "add to favourites"
    "印刷する",                      # "print"
    "ページトップへ",                # "back to page top"
    "求人情報をシェア",              # "share job info"
    "※決済単位",                    # payment unit footnote (financial filing metadata)
    "決算情報",                      # financial results info (not relevant to job)
    # Mynavi-specific noise
    "マイナビ転職の勤務地区分では",  # intro to redundant prefecture classification list
    "プロジェクト先によって異なります",  # generic "depends on project" transit filler
    "最寄り駅",                      # "nearest station" header (value is always generic)
    "閉じる",                        # "close" button text from read-more widgets
]

# Sections whose headings signal the start of company-promo content.
# Everything from this heading onward is dropped.
SECTION_CUTOFF_HEADERS = [
    # English — company promo sections
    "about us",
    "who we are",
    "our story",
    "our mission",
    "our values",
    "our culture",
    "life at",
    "why join us",
    "why work with us",
    "what we stand for",
    "diversity",
    "inclusion",
    "belonging",
    "perks and benefits",    # keep "benefits" alone — it's useful; full phrase is promo
    # Japanese — navigation / recommendation sections that follow the job post
    "関連条件で探す",        # "search by related conditions"
    "この求人に関連する求人", # "jobs related to this posting"
    "関連する求人",          # "related jobs"
    "類似の求人",            # "similar jobs"
    "おすすめ求人",          # "recommended jobs"
    "この企業の他の求人",    # "other jobs at this company" (navigation block)
    "他の求人を見る",        # "see other jobs"
    "求人を探す",            # "search for jobs" (site nav leaked in)
    "条件を変えて探す",      # "search with different conditions"
    "この条件の新着求人",    # "new jobs matching these conditions"
    # Japanese — recruiter / disclaimer sections at page bottom
    "紹介企業情報",          # recruiting agency's own company profile
    "問題を報告する",        # "report a problem" — end-of-page marker
    "求人エントリーにあたって", # application disclaimer block
    "仕事に関するpr",        # "job PR" section — usually repeats the description
]


# ── Japanese section-level filter ────────────────────────────────────────────
#
# Some sections are entirely low-signal (benefits details, hours).
# Others (company info) should be collapsed to a single key field.
# These constants drive a state-machine pass in clean_job().

# Sections to drop in full (header + all content until the next section)
JA_SKIP_SECTIONS = {
    "待遇・福利厚生",   # benefits details — verbose, low signal for matching
    "勤務時間",         # working-hours details
    "休日・休暇",       # holiday / vacation details
    "試用期間",         # trial period — duration already in the header zone
    "賃金形態",         # salary form details (redundant after the salary line)
    "モデル年収例",     # model salary examples — verbose tables, no skills signal
    "初年度の年収",     # salary tooltip explanation — legal boilerplate
    "交通アクセス",     # transit access — not relevant for skill matching
    "諸手当",           # allowance details — verbose itemisation
}

# Sections to keep partially — only lines that contain one of the given keywords
JA_PARTIAL_SECTIONS: dict[str, list[str]] = {
    "採用企業情報": ["事業内容"],   # company info → keep only the business description
}

# Any of these headers signals the start of a new section (exits skip/partial state)
JA_SECTION_HEADERS = {
    "仕事概要", "仕事内容", "仕事の内容", "求めている人材", "必要な経験・能力等",
    "職場環境", "勤務地", "予定勤務地", "給与", "雇用形態", "賃金形態",
    "勤務時間", "休日・休暇", "待遇・福利厚生", "試用期間",
    "採用企業情報", "採用企業情報・求人取扱いエージェント",
    "応募について", "選考の流れ", "応募する", "学歴・資格",
    "配属先情報", "紹介企業情報", "備考", "求人エントリーにあたって",
    "募集職種", "仕事に関するpr", "企業・求人の特色", "仕事の特徴",
    # Mynavi-specific section headers
    "モデル年収例", "初年度の年収", "交通アクセス", "諸手当",
    "対象となる方", "昇給・賞与", "募集要項",
}


# ── Experience extraction ─────────────────────────────────────────────────────

_WORD_NUM   = r"(?:one|two|three|four|five|six|seven|eight|nine|ten)"
_DIGIT      = r"\d+"
_NUMBER     = rf"(?:{_DIGIT}|{_WORD_NUM})"
_RANGE      = rf"(?P<min>{_NUMBER})\s*[-–to]+\s*(?P<max>{_NUMBER})\+?"
_SINGLE     = rf"(?P<single>{_NUMBER})\+?"
_EXP_PATTERN = re.compile(
    rf"((?:{_RANGE}|{_SINGLE})\s+years?\s*(?:of\s+)?(?:\w+\s+){{0,4}}?experience)",
    re.IGNORECASE | re.VERBOSE,
)

_WORD_TO_NUM = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}

MIN_EXPERIENCE_FILTER_YEARS = 5


def _to_num(val: str | None) -> int | None:
    if not val:
        return None
    val = val.strip().lower()
    return int(val) if val.isdigit() else _WORD_TO_NUM.get(val)


def extract_experience(text: str) -> list[dict]:
    """
    Returns a list of dicts: {phrase, min_years, max_years}
    e.g. "2-4 years of experience" → {min_years: 2, max_years: 4}
         "3+ years experience"     → {min_years: 3, max_years: None}
    """
    results = []
    for m in _EXP_PATTERN.finditer(text):
        results.append({
            "phrase":    m.group(0).strip(),
            "min_years": _to_num(m.group("min") or m.group("single")),
            "max_years": _to_num(m.group("max") if "max" in m.groupdict() else None),
        })
    return results


# ── Config loader ─────────────────────────────────────────────────────────────

def _load_list(path: Path, default: list[str]) -> list[str]:
    """Load a newline-separated keyword file; fall back to default if missing."""
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
        return [l.strip().lower() for l in lines if l.strip() and not l.startswith("#")]
    return [k.lower() for k in default]


def load_config() -> tuple[list[str], list[str]]:
    """Returns (avoid_keywords, fluff_keywords) from config files or defaults."""
    return (
        _load_list(AVOID_KEYWORDS_FILE,  DEFAULT_AVOID_KEYWORDS),
        _load_list(FLUFF_KEYWORDS_FILE,  DEFAULT_FLUFF_KEYWORDS),
    )


def find_avoid_keyword_hits(
    text: str,
    header_text: str | None = None,
    avoid_keywords: list[str] | None = None,
) -> list[str]:
    """Find configured avoid keywords using the cleaner's matching rules."""
    if avoid_keywords is None:
        avoid_keywords, _ = load_config()

    text_lower = text.lower()
    header_lower = (header_text if header_text is not None else text).lower()
    hits: list[str] = []
    for keyword in avoid_keywords:
        keyword_lower = keyword.lower()
        if re.search(r"\d", keyword_lower):
            pattern = rf"(?<!\d){re.escape(keyword_lower)}(?!\d)"
            match_text = text_lower
        else:
            pattern = rf"\b{re.escape(keyword_lower)}\b"
            match_text = header_lower
        if re.search(pattern, match_text):
            hits.append(keyword)
    return hits


# ── Result dataclass ──────────────────────────────────────────────────────────

@dataclass
class CleanResult:
    passed:          bool          # False = hit an avoid-keyword, discard this job
    avoid_hits:      list[str]     # which avoid-keywords triggered (if any)
    experience:      list[dict]    # extracted experience requirements
    cleaned_text:    str           # purified text ready for LLM
    removed_sections: list[str]    # section headers that were cut (debug info)
    removed_lines:   int           # count of fluff lines removed (debug info)

    def summary(self) -> str:
        """One-line status string for terminal output."""
        if not self.passed:
            return f"⚠  Filter hit: {self.avoid_hits}"
        exp_str = ""
        if self.experience:
            ranges = []
            for e in self.experience:
                if e["max_years"]:
                    ranges.append(f"{e['min_years']}–{e['max_years']}yrs")
                else:
                    ranges.append(f"{e['min_years']}+yrs")
            exp_str = f" | exp: {', '.join(ranges)}"
        return f"✓  Clean ({len(self.cleaned_text)} chars{exp_str})"


# ── Core cleaning pipeline ────────────────────────────────────────────────────

def clean_job(text: str,
              avoid_keywords: list[str] | None = None,
              fluff_keywords: list[str] | None = None,
              loose: bool = False) -> CleanResult:
    """
    Full cleaning pipeline for a raw job string.

    Args:
        text:             Raw job text from on_frame_navigated() or extract_job_content()
        avoid_keywords:   Override the config-file list for this call
        fluff_keywords:   Override the config-file list for this call
        loose:            Skip content filters while keeping basic cleanup

    Returns:
        CleanResult — check .passed before proceeding to LLM
    """
    cfg_avoid, cfg_fluff = load_config()
    avoid_kw = [k.lower() for k in (avoid_keywords or cfg_avoid)]
    fluff_kw = [k.lower() for k in (fluff_keywords or cfg_fluff)]

    # ── 0. Navigation artifact removal ───────────────────────────────────────
    # Strips breadcrumb links and separator chars leaked from HTML rendering.
    # Targets:  [text](/relative-path)  [text](#anchor)  and lone separators
    _NAV_LINK_RE = re.compile(r"^\[.{0,50}\]\((?:/|#)[^)]*\)\s*$")
    _NAV_SEP     = {"/", "|", "›", "»", "·", "・"}
    nav_stripped = []
    for ln in text.splitlines():
        s = ln.strip()
        if s in _NAV_SEP or _NAV_LINK_RE.match(s):
            continue
        nav_stripped.append(ln)
    text = "\n".join(nav_stripped)

    # ── 0b. Japanese section filter ───────────────────────────────────────────
    # State-machine: drops JA_SKIP_SECTIONS entirely; collapses JA_PARTIAL_SECTIONS
    # to only the lines matching their keep-keywords.
    ja_mode = "normal"   # "normal" | "skip" | "partial"
    ja_keep: list[str] = []
    ja_out:  list[str] = []

    for _ln in text.splitlines() if not loose else []:
        _s = _ln.strip()

        if _s in JA_SKIP_SECTIONS:
            ja_mode = "skip"
            continue                         # drop the section header too

        if _s in JA_PARTIAL_SECTIONS:
            ja_mode = "partial"
            ja_keep = JA_PARTIAL_SECTIONS[_s]
            ja_out.append(_ln)              # keep the section header
            continue

        if ja_mode != "normal" and _s in JA_SECTION_HEADERS:
            ja_mode = "normal"
            ja_keep = []
            # fall through — keep this new header

        if ja_mode == "skip":
            continue
        elif ja_mode == "partial":
            if any(kw in _s for kw in ja_keep):
                ja_out.append(_ln)
        else:
            ja_out.append(_ln)

    if not loose:
        text = "\n".join(ja_out)

    # ── 1. Avoid-keyword scan ─────────────────────────────────────────────────
    #
    # Seniority keywords (e.g. "senior", "manager") are ONLY checked against
    # the header zone — the first few lines where Role/Title/Type live.
    # Scanning the full description would false-positive on lines like
    # "liaise with senior stakeholders" or "report to the manager", which are
    # normal duties in a junior role, not indicators of seniority.
    #
    # Experience-threshold keywords (e.g. "8+ years") are checked against the
    # full text but with word-boundary matching so "8 years" doesn't hit "18 years".
    #
    # The header zone is defined as lines before the first blank line after
    # the opening block — typically Role / Company / Location / Type / Salary.

    lines_for_scan = text.splitlines()

    # Build header zone: take lines until we hit the description body.
    # Heuristic: stop at the first line that starts with a bullet or is very long.
    header_zone_lines = []
    for ln in lines_for_scan:
        stripped = ln.strip()
        if stripped.startswith("•") or len(stripped) > 120:
            break
        header_zone_lines.append(stripped)
        if len(header_zone_lines) >= 12:   # cap at 12 lines — plenty for header fields
            break

    header_zone = "\n".join(header_zone_lines).lower()

    hits = (
        find_avoid_keyword_hits(text, header_zone, avoid_kw)
        if not loose else []
    )

    if hits:
        return CleanResult(
            passed=False,
            avoid_hits=hits,
            experience=[],
            cleaned_text="",
            removed_sections=[],
            removed_lines=0,
        )

    # ── 2. Section cutoff ─────────────────────────────────────────────────────
    # Walk lines; when a line matches a cutoff header, drop it and everything after.
    lines = lines_for_scan
    cutoff_idx = len(lines)
    removed_sections: list[str] = []

    for i, line in enumerate(lines if not loose else []):
        stripped = line.strip().lower().rstrip(":").rstrip()
        if any(hdr in stripped for hdr in SECTION_CUTOFF_HEADERS):
            # Make sure it looks like a heading (short, not mid-sentence)
            if len(stripped) < 60:
                cutoff_idx = i
                removed_sections.append(line.strip())
                break

    lines = lines[:cutoff_idx]

    # ── 3. Fluff line removal ─────────────────────────────────────────────────
    # Remove any line that contains a fluff phrase.
    clean_lines = []
    removed_count = 0
    for line in lines:
        lower = line.lower()
        if not loose and any(kw in lower for kw in fluff_kw):
            removed_count += 1
        else:
            clean_lines.append(line)

    # ── 4. Collapse excessive blank lines left by removals ────────────────────
    collapsed: list[str] = []
    prev_blank = False
    for line in clean_lines:
        is_blank = not line.strip()
        if is_blank and prev_blank:
            continue
        collapsed.append(line)
        prev_blank = is_blank

    # ── 4b. Deduplicate long repeated lines ───────────────────────────────────
    # Long identical lines (e.g. full prefecture lists) frequently appear twice
    # on Japanese pages — once in the structured header, once in 募集要項.
    seen_long: set[str] = set()
    deduped: list[str] = []
    for line in collapsed:
        stripped = line.strip()
        if len(stripped) > 50 and stripped in seen_long:
            continue
        deduped.append(line)
        if len(stripped) > 50:
            seen_long.add(stripped)

    cleaned = "\n".join(deduped).strip()

    # ── 5. Experience extraction and threshold filter ──────────────────────────
    experience = extract_experience(cleaned)
    experience_hits = [
        item["phrase"] for item in experience
        if item["min_years"] is not None
        and item["min_years"] >= MIN_EXPERIENCE_FILTER_YEARS
    ]
    if experience_hits and not loose:
        return CleanResult(
            passed=False,
            avoid_hits=experience_hits,
            experience=experience,
            cleaned_text="",
            removed_sections=removed_sections,
            removed_lines=removed_count,
        )

    return CleanResult(
        passed=True,
        avoid_hits=[],
        experience=experience,
        cleaned_text=cleaned,
        removed_sections=removed_sections,
        removed_lines=removed_count,
    )