"""
job_detector.py — Determines whether a page is a job listing,
and extracts the relevant raw text content from it.

extract_job_content() returns:
  - dict  if the page is a known structured board (Seek, etc.)
  - str   for all other pages (passed to job_parser.py)
"""

import re
from bs4 import BeautifulSoup


# ── URL patterns that identify job listing pages ──────────────────────────────

URL_JOB_PATTERNS = [
    r"/jobs?/",
    r"/careers?/",
    r"/position/",
    r"/opening/",
    r"/vacancy/",
    r"/role/",
    r"[?&]jk=",
    r"[?&]jobId=",
    r"[?&]job_id=",
    r"lever\.co/",
    r"greenhouse\.io/",
    r"workday\.com/",
    r"ashbyhq\.com/",
    r"smartrecruiters\.com/",
    r"bamboohr\.com/",
    r"myworkdayjobs\.com/",
    r"careers\.linkedin\.com/",
    r"/jd/",
    r"seek\.com\.au/job/",
    r"au\.indeed\.com/",
]

# ── Japanese job board URL patterns ──────────────────────────────────────────

URL_JP_JOB_PATTERNS = [
    r"rikunabi\.com",
    r"mynavi\.jp",
    r"doda\.jp",
    r"en-japan\.com",
    r"wantedly\.com",
    r"green-japan\.com",
    r"typejob\.net",
    r"careercross\.com",
    r"daijob\.com",
    r"jac-recruitment\.co\.jp",
    r"lapras\.com",
    r"offers\.jp",
    r"gaijinpot\.com",
    r"bighope\.jp",
    r"job\.nikkei\.com",
    r"jp\.indeed\.com",
    r"jobs\.m3\.com",           # M3 (medical)
    r"jobmedley\.com",
    r"workport\.co\.jp",
    r"rjob\.jp",
]

JOB_CONTENT_SIGNALS = [
    "job description", "responsibilities", "qualifications", "requirements",
    "what you'll do", "what you will do", "about the role", "about this role",
    "we are looking for", "we're looking for", "minimum qualifications",
    "apply now", "apply for this job", "years of experience",
    "salary range", "compensation", "equal opportunity employer",
]

# Japanese content signals — present on virtually every Japanese job listing
JOB_CONTENT_SIGNALS_JA = [
    "仕事内容",    # job description / duties
    "応募資格",    # application requirements
    "必須スキル",  # required skills
    "歓迎スキル",  # preferred / welcome skills
    "業務内容",    # business/work content
    "給与",        # salary
    "勤務地",      # work location
    "正社員",      # full-time employee
    "求人",        # job offer / recruitment
    "応募する",    # apply
    "福利厚生",    # benefits / welfare
    "雇用形態",    # employment type
]

MIN_SIGNALS_REQUIRED = 2


# ── Generic container selectors (non-Seek fallback) ───────────────────────────

JOB_CONTAINER_SELECTORS = [
    "main", "article", "[role='main']",
    ".job-description", ".job-details", ".job-content", ".job-posting",
    "#job-description", "#jobDescriptionText",
    ".jobsearch-jobDescriptionText",           # Indeed
    ".description__text", ".jobs-description", # LinkedIn
    "[data-testid='jobsearch-JobComponent']",
    ".job-view-layout", "#job-details",
    "[class*='jobDescription']", "[class*='JobDescription']",
]

POSTED_RE = re.compile(
    r"Posted\s+(?:\d+[a-z]+\s+ago|today|yesterday)",
    re.IGNORECASE,
)


# ── Public API ─────────────────────────────────────────────────────────────────

def is_job_page(html: str, url: str = "") -> bool:
    """True if the page is a job listing (URL heuristic first, then content signals)."""
    all_url_patterns = URL_JOB_PATTERNS + URL_JP_JOB_PATTERNS
    if any(re.search(p, url.lower()) for p in all_url_patterns):
        return True
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(separator=" ")
    en_hits = sum(1 for s in JOB_CONTENT_SIGNALS if s in text.lower())
    ja_hits = sum(1 for s in JOB_CONTENT_SIGNALS_JA if s in text)
    return en_hits >= MIN_SIGNALS_REQUIRED or ja_hits >= 2


def detect_page_language(html: str, url: str = "") -> str:
    """
    Returns 'ja' if the page is predominantly Japanese, 'en' otherwise.

    Detection order:
      1. HTML <html lang="ja"> attribute — most reliable
      2. URL match against known Japanese job board patterns
      3. Japanese character ratio in page text (hiragana / katakana / kanji)
    """
    soup = BeautifulSoup(html, "html.parser")

    # 1. HTML lang attribute
    html_tag = soup.find("html")
    if html_tag:
        lang = html_tag.get("lang", "")
        if isinstance(lang, str) and lang.lower().startswith("ja"):
            return "ja"

    # 2. URL matches a known Japanese job board
    if any(re.search(p, url.lower()) for p in URL_JP_JOB_PATTERNS):
        return "ja"

    # 3. Japanese character ratio (hiragana U+3040-309F, katakana U+30A0-30FF,
    #    CJK unified ideographs U+4E00-9FFF cover kanji shared with Chinese,
    #    but combined with hiragana/katakana presence this is reliable enough)
    text = soup.get_text()
    if text:
        ja_chars = sum(
            1 for c in text
            if "぀" <= c <= "ヿ"   # hiragana + katakana
            or "一" <= c <= "鿿"   # CJK ideographs (kanji)
        )
        if ja_chars / len(text) > 0.05:
            return "ja"

    return "en"


def extract_job_content(html: str) -> "dict | str":
    """
    Returns a structured dict for known boards (Seek), or raw text for others.
    Callers should check: isinstance(result, dict)
    """
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup.find_all(["script", "style", "noscript", "iframe",
                               "nav", "footer", "header"]):
        tag.decompose()

    # Seek
    if soup.find(attrs={"data-automation": "jobAdDetails"}):
        return _extract_seek(soup)

    # LinkedIn — the job-detail pane holds the description in an expandable text box
    if soup.find(attrs={"data-testid": "expandable-text-box"}):
        return _extract_linkedin(soup)

    # Mynavi (tenshoku.mynavi.jp and related)
    if soup.select_one(".occName") or soup.select_one(".majorJobOfferTable"):
        return _extract_mynavi(soup)

    # Generic fallback → raw text for job_parser.py
    container = None
    for selector in JOB_CONTAINER_SELECTORS:
        try:
            found = soup.select_one(selector)
            if found and len(found.get_text(strip=True)) > 200:
                container = found
                break
        except Exception:
            continue

    if not container:
        container = soup.find("main") or soup.find("article") or soup.find("body") or soup

    lines = _render_element(container)
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ── Seek structured extractor ──────────────────────────────────────────────────

def _txt(el) -> str:
    return el.get_text(separator=" ", strip=True) if el else ""


def _extract_seek(soup) -> dict:
    """
    Pulls each Seek field via its stable data-automation attribute.
    Returns a dict matching the shape job_parser.py would produce,
    so browser.py can print it directly without further parsing.
    """
    def grab(attr: str) -> str:
        return _txt(soup.find(attrs={"data-automation": attr}))

    salary = grab("job-detail-add-expected-salary")
    # Seek shows a placeholder when salary isn't listed — scan for an actual figure
    if not salary or "add expected" in salary.lower():
        salary = ""
        for span in soup.find_all("span"):
            t = _txt(span)
            if re.search(r"\$[\d,]|per year|per hour|p\.a\.", t, re.I) and len(t) < 80:
                salary = t
                break

    posted = ""
    for node in soup.find_all(string=POSTED_RE):
        posted = node.strip()
        break

    # Job description body → render to clean text
    desc_lines: list[str] = []
    desc_el = soup.find(attrs={"data-automation": "jobAdDetails"})
    if desc_el:
        desc_lines = _render_element(desc_el)

    # Employer questions
    q_lines: list[str] = []
    q_el = soup.find(attrs={"data-automation": "employerQuestions"})
    if q_el:
        q_lines = _render_element(q_el)

    description = re.sub(r"\n{3,}", "\n\n", "\n".join(desc_lines)).strip()
    questions   = re.sub(r"\n{3,}", "\n\n", "\n".join(q_lines)).strip()

    return {
        "title":          grab("job-detail-title"),
        "company":        grab("advertiser-name"),
        "location":       grab("job-detail-location"),
        "classification": grab("job-detail-classifications"),
        "job_type":       grab("job-detail-work-type"),
        "salary":         salary,
        "posted":         posted,
        "description":    description,
        "questions":      questions,
        # These would need separate parsing of the description body;
        # left empty so the dict shape stays consistent with job_parser output
        "requirements":     [],
        "responsibilities": [],
        "benefits":         [],
    }


# ── LinkedIn structured extractor ─────────────────────────────────────────────

_LI_WORKPLACE_RE = re.compile(r"^(on-?site|hybrid|remote)$", re.IGNORECASE)
_LI_JOBTYPE_RE   = re.compile(
    r"^(full-time|part-time|contract|casual|temporary|internship|volunteer|other)$",
    re.IGNORECASE,
)
_LI_SALARY_RE    = re.compile(
    r"(?:A?US?\$|A?\$)\s?\d|\d\s*[Kk]?\s*(?:AUD|USD)\s*/\s*(?:yr|hr|mo)",
    re.IGNORECASE,
)
_LI_AGO_RE       = re.compile(
    r"\d+\s*(?:second|minute|hour|day|week|month|year)s?\s+ago|reposted",
    re.IGNORECASE,
)


def _extract_linkedin(soup) -> dict:
    """
    Extracts a LinkedIn job from the detail pane (the lazy-column that holds
    the expandable description box). LinkedIn's CSS classes are hashed and
    change often, so this relies only on data-testid, hrefs and text shape.
    """
    box = soup.find(attrs={"data-testid": "expandable-text-box"})

    # Innermost lazy-column around the description = the detail pane
    col = box.parent
    for parent in box.parents:
        if parent.get("data-testid") == "lazy-column":
            col = parent
            break

    title_a = col.find("a", href=re.compile(r"/jobs/view/"))
    title   = _txt(title_a)

    company = ""
    for a in col.find_all("a", href=re.compile(r"/company/")):
        if _txt(a):
            company = _txt(a)
            break

    # Header zone = everything before the "About the job" heading
    header_tags = []
    for tag in col.find_all(True):
        if tag.name == "h2" and "about the job" in _txt(tag).lower():
            break
        header_tags.append(tag)

    location = posted = salary = ""
    workplace = job_type = ""
    for tag in header_tags:
        if tag.name not in ("p", "a", "span", "button"):
            continue
        text = _txt(tag)
        if not text or len(text) > 120:
            continue
        if not location and tag.name == "p" and "·" in text and _LI_AGO_RE.search(text):
            parts    = [p.strip() for p in text.split("·")]
            location = parts[0]
            posted   = parts[1] if len(parts) > 1 else ""
        elif not workplace and _LI_WORKPLACE_RE.match(text):
            workplace = text
        elif not job_type and _LI_JOBTYPE_RE.match(text):
            job_type = text
        elif (not salary and _LI_SALARY_RE.search(text)
              and "premium" not in text.lower() and "trial" not in text.lower()):
            salary = text

    # Description — the "… more" toggle is only UI; the full text is already in the DOM
    for btn in box.select("[data-testid='expandable-text-button']"):
        btn.decompose()
    description = re.sub(r"\n{3,}", "\n\n", "\n".join(_render_element(box))).strip()

    return {
        "title":          title,
        "company":        company,
        "location":       location,
        "classification": "",
        "job_type":       " · ".join(x for x in (workplace, job_type) if x),
        "salary":         salary,
        "posted":         posted,
        "description":    description,
        "questions":      "",
        "requirements":   [],
        "responsibilities": [],
        "benefits":       [],
    }


# ── Mynavi structured extractor ───────────────────────────────────────────────

def _extract_mynavi(soup) -> dict:
    """
    Extracts structured data from Mynavi (tenshoku.mynavi.jp) job pages.

    Header fields come from the .cassetteOfferRecapitulate summary block.
    Body content is collected from .cassetteJobOffer sections (each section
    covers one topic: 仕事内容, 求める人材, 福利厚生, etc.).
    """
    def grab(selector: str) -> str:
        el = soup.select_one(selector)
        return _txt(el) if el else ""

    # ── Structured header ──────────────────────────────────────────────────────
    title      = grab(".occName")
    company    = grab(".companyName")
    tagline    = grab(".companyNameAdd")
    location   = grab(".majorJobOfferTable__item.location dd")
    salary     = grab(".majorJobOfferTable__item.salary dd")
    employment = grab(".majorJobOfferTable__item.employment dd")
    date_info  = grab(".dateInfo")

    # Condition labels (remote OK, no-experience, etc.) → classification string
    labels = [_txt(el) for el in soup.select(".cassetteRecruit__attribute .labelCondition")
              if _txt(el)]

    # ── Strip elements that pollute the description ────────────────────────────
    # Header block already captured above — remove so it doesn't reappear
    for el in soup.select(".cassetteOfferRecapitulate"):
        el.decompose()
    # Tooltips (salary disclaimer text), readMore UI, logo images
    for el in soup.select(".tooltip, .tooltip__content, .readMore, .statusIcon, img"):
        el.decompose()

    # ── Description body ───────────────────────────────────────────────────────
    # Try named content containers in order; collect all matching sections.
    desc_lines: list[str] = []
    for sel in [".cassetteJobOffer", ".jobPointArea", ".jobOfferDetail",
                "#jobOfferDetail", ".jobOffer__detail", ".tabBody"]:
        for el in soup.select(sel):
            if len(el.get_text(strip=True)) > 100:
                desc_lines.extend(_render_element(el))
                desc_lines.append("")
        if desc_lines:
            break

    description = re.sub(r"\n{3,}", "\n\n", "\n".join(desc_lines)).strip()

    if tagline:
        description = f"会社アピール: {tagline}\n\n{description}" if description else f"会社アピール: {tagline}"

    return {
        "title":          title,
        "company":        company,
        "location":       location,
        "salary":         salary,
        "job_type":       employment,
        "classification": "  ".join(labels),
        "posted":         date_info,
        "description":    description,
        "questions":      "",
        "requirements":   [],
        "responsibilities": [],
        "benefits":       [],
    }


# ── DOM renderer ───────────────────────────────────────────────────────────────

# Matches text nodes that are developer/CSS annotations, not real content:
#   /* comment */          — JS/CSS block comments embedded as text nodes
#   /.className            — closing-tag comment shortcuts (Mynavi convention)
#   /[sectionName]         — bracket-style closing markers
_RENDER_NOISE_RE = re.compile(r'^/\*|^/[.\[(]|^/[a-z]\w*__')


def _is_render_noise(text: str) -> bool:
    return bool(_RENDER_NOISE_RE.match(text))


BLOCK_TAGS = {
    "p", "div", "section", "article", "aside",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "li", "dt", "dd", "blockquote", "pre",
    "tr", "td", "th", "caption", "figcaption",
}
HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def _render_element(el) -> list[str]:
    """Walk direct children only; each text node emitted exactly once."""
    from bs4 import NavigableString, Tag

    lines: list[str] = []

    for child in el.children:
        if isinstance(child, NavigableString):
            text = child.strip()
            if text and not _is_render_noise(text):
                lines.append(text)

        elif isinstance(child, Tag):
            name = child.name

            if name in HEADING_TAGS:
                text = child.get_text(separator=" ", strip=True)
                if text:
                    lines += ["", text, ""]

            elif name == "li":
                text = child.get_text(separator=" ", strip=True)
                if text:
                    lines.append(f"• {text}")

            elif name == "br":
                lines.append("")

            elif name == "a":
                text = child.get_text(separator=" ", strip=True)
                href = child.get("href", "")
                lines.append(f"[{text}]({href})" if (text and href) else text)

            elif name in BLOCK_TAGS:
                inner = _render_element(child)
                if any(l.strip() for l in inner):
                    lines += [""] + inner + [""]

            else:
                lines.extend(_render_element(child))

    # Collapse consecutive blanks
    collapsed: list[str] = []
    prev_blank = False
    for line in lines:
        blank = not line.strip()
        if blank and prev_blank:
            continue
        collapsed.append(line)
        prev_blank = blank

    return collapsed