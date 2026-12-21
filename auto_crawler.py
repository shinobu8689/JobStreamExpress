"""
auto_crawler.py — Automated job page crawler (Seek + LinkedIn) with anti-bot measures.

Anti-bot measures applied:
  - Persistent browser profile (real cookies, session history)
  - Randomised delays between every action
  - Human-like mouse movement to job cards before clicking
  - Random scroll behaviour on search results page
  - Randomised viewport size per session
  - Stealth JS patches (navigator.webdriver removed, plugins spoofed)
  - Realistic User-Agent rotation
  - Tab open/close timing randomisation
  - Random chance of "idle" pauses simulating reading

LinkedIn specifics:
  - The search page is a single-page app: job cards are NOT links, so each card
    is scrolled into view, hovered and clicked, and the detail pane (a second
    lazy-column) is read once it shows the clicked job.
  - Job ID comes from the card's componentkey ("job-card-component-ref-<id>").
    Reports are saved as L<id>.txt (Seek: S<id>.txt; old unprefixed = Seek).
  - Needs a logged-in session in the persistent profile. If a login wall is
    hit and the browser is visible, the crawler waits for you to log in.

Usage:
    python auto_crawler.py "https://au.seek.com/jobs?keywords=IT+Support&location=Melbourne"
    python auto_crawler.py "https://au.seek.com/jobs?keywords=IT+Support" --pages 5
    python auto_crawler.py "https://au.seek.com/jobs?keywords=IT+Support" --delay 4 --headless
    python auto_crawler.py "https://www.linkedin.com/jobs/search-results/?keywords=IT%20Support"
    python auto_crawler.py --site linkedin        # uses config/job_titles.txt
"""

import asyncio
import argparse
import random
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit
from playwright.async_api import (
    Error as PlaywrightError,
    async_playwright,
    Page,
    BrowserContext,
    Playwright,
    ElementHandle,
    TimeoutError as PlaywrightTimeoutError,
)

from job_detector import is_job_page, extract_job_content
from job_cleaner import clean_job, find_avoid_keyword_hits, load_config
from job_analyser import canonical_job_url, report_exists, linkedin_job_url
from job_workflow import analyse_with_fallback, save_analysis_report
from browser_profile import (
    ORIGINAL_PROFILE_DIR,
    active_profile_dir,
    profile_is_locked,
    recover_profile,
)
from skill_registry import startup_update


# ── Config ────────────────────────────────────────────────────────────────────

JOB_TITLES_FILE = Path(__file__).parent / "config" / "job_titles.txt"
SEARCH_URL_TEMPLATE = (
    "https://au.seek.com/{job_title}-jobs/"
    "in-Melbourne-CBD-&-Inner-Suburbs-Melbourne-VIC?tags=new"
)

LINKEDIN_SEARCH_URL_TEMPLATE = (
    "https://www.linkedin.com/jobs/search-results/"
    "?keywords={keywords}&location={location}"
)
LINKEDIN_LOCATION = "Melbourne, Victoria, Australia"

SEEK_JOB_CARD     = "[data-automation='jobTitle']"
SEEK_NEXT_PAGE    = "[data-automation='page-next']"
SEEK_RESULT_COUNT = "[data-automation='totalJobsCount']"

# LinkedIn selectors — LinkedIn's CSS classes are hashed and rotate, so only
# data-testid / componentkey / role attributes are used.
LI_LIST_COLUMN = "[data-testid='lazy-column'][componentkey='SearchResultsMainContent']"
LI_JOB_CARD    = "[role='button'][componentkey^='job-card-component-ref-']"
LI_CARD_PREFIX = "job-card-component-ref-"
LI_DESC_BOX    = "[data-testid='expandable-text-box']"
LI_NEXT_PAGE   = "[data-testid='pagination-controls-next-button-visible']"
LI_MAX_LIST_SCROLLS = 14      # safety cap when scrolling the list to load every card

# Delay ranges (seconds) — all actual waits are randint/uniform within these
DELAY_BETWEEN_JOBS   = (2.5, 6.0)    # between opening job tabs
DELAY_PAGE_TURN      = (3.0, 7.0)    # after clicking next page
DELAY_BEFORE_SCROLL  = (0.5, 2.0)    # before scrolling on results page
DELAY_SCROLL_STEP    = (0.1, 0.9)    # between individual scroll steps (drawn fresh each step)
SCROLL_DELTA         = (60, 460)     # wheel distance in px (drawn fresh each step)
SCROLL_PAUSE_CHANCE  = 0.20          # chance of a longer "reading" pause after a step
SCROLL_PAUSE_RANGE   = (0.7, 2.2)
SCROLL_BACK_CHANCE   = 0.12          # chance of a small scroll the opposite way
DELAY_IDLE_CHANCE    = 0.15          # probability of a longer idle pause
DELAY_IDLE_RANGE     = (8.0, 20.0)   # how long the idle pause lasts

# Viewport sizes — pick one randomly per session to avoid fingerprinting
VIEWPORTS = [
    {"width": 1920, "height": 1080},
    {"width": 1440, "height": 900},
    {"width": 1536, "height": 864},
    {"width": 1366, "height": 768},
    {"width": 1280, "height": 800},
]

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 Edg/122.0.0.0",
]

# Injected into every page to remove webdriver fingerprint signals
STEALTH_JS = """
(() => {
    // Remove navigator.webdriver flag
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

    // Spoof plugins to look like a real browser
    Object.defineProperty(navigator, 'plugins', {
        get: () => [
            { name: 'Chrome PDF Plugin' },
            { name: 'Chrome PDF Viewer' },
            { name: 'Native Client' },
        ],
    });

    // Spoof languages
    Object.defineProperty(navigator, 'languages', {
        get: () => ['en-AU', 'en-US', 'en'],
    });

    // Remove automation-related chrome properties
    delete window.cdc_adoQpoasnfa76pfcZLmcfl_Array;
    delete window.cdc_adoQpoasnfa76pfcZLmcfl_Promise;
    delete window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol;
})();
"""


# ── Shared queue ──────────────────────────────────────────────────────────────

_job_queue: asyncio.Queue
_processed_jobs = 0
_saved_reports: dict[str, int] = {}


# ── Human-like interaction helpers ───────────────────────────────────────────

async def human_delay(min_s: float = 0.5, max_s: float = 1.5) -> None:
    """Sleep for a random duration to simulate human reaction time."""
    await asyncio.sleep(random.uniform(min_s, max_s))


async def _wait_for_page_turn(page: Page) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=12_000)
    except PlaywrightTimeoutError:
        print("[crawler] Network did not become idle after pagination; continuing.")


async def _hover_anchor(page: Page, anchor) -> None:
    """
    Park the mouse over `anchor` (an element handle) so wheel events scroll that
    element's scroll container — e.g. the LinkedIn list pane vs the detail pane.
    The point is clamped inside the viewport and jittered a little each time.
    """
    box = await anchor.bounding_box()
    if not box:
        return
    vp = page.viewport_size or {"width": 1280, "height": 800}
    x = box["x"] + box["width"] * random.uniform(0.25, 0.75)
    y = box["y"] + min(box["height"], vp["height"]) * random.uniform(0.25, 0.75)
    x = min(max(x, 40), vp["width"] - 40)
    y = min(max(y, 120), vp["height"] - 80)
    await page.mouse.move(x, y, steps=random.randint(4, 12))


async def human_scroll(page: Page, direction: str = "down",
                        steps: int | None = None, anchor=None) -> None:
    """
    Scroll in small random increments, like a human reading.
    Distance AND timing are drawn fresh for every single step; there is an
    occasional longer pause and an occasional short scroll the other way.

    direction: "down" or "up"
    anchor:    optional element handle to hover first (scrolls that pane)
    """
    if steps is None:
        steps = random.randint(3, 8)

    await human_delay(*DELAY_BEFORE_SCROLL)

    if anchor is not None:
        try:
            await _hover_anchor(page, anchor)
        except Exception:
            pass

    sign = 1 if direction == "down" else -1
    for _ in range(steps):
        delta = random.randint(*SCROLL_DELTA) * sign
        await page.mouse.wheel(0, delta)
        await human_delay(*DELAY_SCROLL_STEP)

        if random.random() < SCROLL_BACK_CHANCE:
            await page.mouse.wheel(0, -sign * random.randint(40, 160))
            await human_delay(*DELAY_SCROLL_STEP)
        if random.random() < SCROLL_PAUSE_CHANCE:
            await human_delay(*SCROLL_PAUSE_RANGE)


async def human_mouse_move(page: Page, element) -> None:
    """
    Move the mouse to an element via a slightly randomised path
    rather than teleporting directly to it.
    """
    box = await element.bounding_box()
    if not box:
        return

    # Target slightly inside the element with a small random offset
    target_x = box["x"] + box["width"]  * random.uniform(0.3, 0.7)
    target_y = box["y"] + box["height"] * random.uniform(0.3, 0.7)

    # Move in two hops with a slight curve via a midpoint
    mid_x = target_x + random.randint(-80, 80)
    mid_y = target_y + random.randint(-40, 40)

    await page.mouse.move(mid_x, mid_y)
    await human_delay(0.05, 0.2)
    await page.mouse.move(target_x, target_y)
    await human_delay(0.05, 0.15)


async def maybe_idle() -> None:
    """Occasionally simulate a longer "reading" pause."""
    if random.random() < DELAY_IDLE_CHANCE:
        idle = random.uniform(*DELAY_IDLE_RANGE)
        print(f"  [crawler] Idle pause ({idle:.1f}s) ...")
        await asyncio.sleep(idle)


# ── Stealth setup ─────────────────────────────────────────────────────────────

async def apply_stealth(page: Page) -> None:
    """Inject stealth patches into the page before any navigation."""
    await page.add_init_script(STEALTH_JS)


# ── Pipeline worker (same as browser.py) ─────────────────────────────────────

def dict_to_string(info: dict) -> str:
    fields = [
        ("title",            "Role"),
        ("company",          "Company"),
        ("location",         "Location"),
        ("classification",   "Classification"),
        ("salary",           "Salary"),
        ("job_type",         "Type"),
        ("posted",           "Posted"),
        ("description",      "Description"),
        ("responsibilities", "Responsibilities"),
        ("requirements",     "Requirements"),
        ("benefits",         "Benefits"),
        ("questions",        "Employer questions"),
    ]
    lines: list[str] = []
    for key, label in fields:
        value = info.get(key)
        if not value:
            continue
        if isinstance(value, list):
            lines.append(f"{label}:")
            for item in value:
                lines.append(f"  • {item}")
        elif key in ("description", "questions"):
            lines.append(f"{label}:")
            for line in value.splitlines():
                lines.append(f"  {line}" if line.strip() else "")
        else:
            lines.append(f"{label}: {value}")
    return "\n".join(lines)


async def pipeline_worker() -> None:
    global _processed_jobs
    print("[worker] Started — waiting for jobs.")
    while True:
        url, html = await _job_queue.get()
        _processed_jobs += 1
        try:
            print(f"\n[worker] Processing job #{_processed_jobs} → {url}")

            print("[worker] Extracting job content...")
            raw      = extract_job_content(html)
            job_text = dict_to_string(raw) if isinstance(raw, dict) else raw

            print("[worker] Cleaning description...")
            clean = clean_job(job_text)
            print(f"[cleaner] {clean.summary()}")

            if not clean.passed:
                print("[worker] Skipped by cleaner filter.")
                continue

            print("[worker] Analyzing description...")
            result, failed = analyse_with_fallback(
                job_text, clean.cleaned_text, lang="en", url=url,
            )
            folder, path = save_analysis_report(result, url, failed)
            _saved_reports[folder] = _saved_reports.get(folder, 0) + 1
            print(f"[worker] Report saved → {path}")

        except Exception as e:
            import traceback
            print(f"[worker] ✗ Error: {e}")
            traceback.print_exc()
        finally:
            _job_queue.task_done()


# ── Search-card title filter ──────────────────────────────────────────────────

async def _candidate_job_links(
    cards: list[ElementHandle],
    avoid_keywords: list[str],
) -> list[tuple[ElementHandle, str, str]]:
    eligible: list[tuple[ElementHandle, str, str]] = []
    for card in cards:
        title = " ".join((await card.inner_text()).split())
        hits = find_avoid_keyword_hits(title, title, avoid_keywords)
        if hits:
            print(f"  [crawler] Filtered title {hits}: {title}")
            continue

        href = await card.get_attribute("href")
        if not href:
            continue
        if href.startswith("/"):
            href = "https://au.seek.com" + href
        href = canonical_job_url(href)
        exists, folder = report_exists(href)
        if exists:
            print(f"  [crawler] Already processed ({folder}) — skipping: {title}")
            continue
        eligible.append((card, href, title))
    return eligible


# ── Job tab fetcher ───────────────────────────────────────────────────────────

async def fetch_job_tab(context: BrowserContext, url: str) -> None:
    """
    Open a job in a new tab with human-like behaviour.
    Grabs the rendered HTML and pushes it to the queue, then closes.
    """
    url = canonical_job_url(url)
    exists, folder = report_exists(url)
    if exists:
        print(f"  [crawler] Already processed ({folder}) — skipping.")
        return

    tab = await context.new_page()
    await apply_stealth(tab)

    try:
        # Randomise viewport slightly per tab
        vp = random.choice(VIEWPORTS)
        await tab.set_viewport_size(vp)

        await tab.goto(url, wait_until="domcontentloaded", timeout=25_000)
        try:
            await tab.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:
            pass

        # Simulate reading the page
        await human_scroll(tab, direction="down", steps=random.randint(2, 5))
        await maybe_idle()

        html = await tab.content()

        if not is_job_page(html, url):
            print(f"  [crawler] Not a job page — {url}")
            return

        await _job_queue.put((url, html))
        print(f"  [crawler] Queued ✓  (depth: {_job_queue.qsize()})  {url}")

    except Exception as e:
        print(f"  [crawler] ✗ Failed {url}: {e}")
    finally:
        # Small delay before closing, like a human switching tabs
        await human_delay(0.8, 2.0)
        await tab.close()


# ── Browser session (shared by every site) ────────────────────────────────────

async def _launch_browser_context(
    pw: Playwright,
    headless: bool,
    user_agent: str,
) -> BrowserContext:
    profile_dir = active_profile_dir()
    launch_options = {
        "headless": headless,
        "args": [
            "--start-maximized",
            "--disable-blink-features=AutomationControlled",
            f"--user-agent={user_agent}",
        ],
        "no_viewport": True,
    }

    try:
        return await pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            **launch_options,
        )
    except PlaywrightError as error:
        if profile_dir != ORIGINAL_PROFILE_DIR:
            raise RuntimeError(
                f"Could not open the recovered browser profile at {profile_dir}: {error}"
            ) from error
        if profile_is_locked(profile_dir):
            raise RuntimeError(
                f"The saved browser profile is already in use: {profile_dir}. "
                "Close other Chromium windows using this profile and retry."
            ) from error

        print(
            "[crawler] The saved browser profile could not be opened: "
            f"{str(error).splitlines()[0]}\n"
            "[crawler] Copying saved login data to a clean persistent profile; "
            "the original profile will be left untouched."
        )
        try:
            profile_dir = recover_profile()
        except OSError as recovery_error:
            raise RuntimeError(
                f"Could not recover saved login data from {ORIGINAL_PROFILE_DIR}: "
                f"{recovery_error}"
            ) from recovery_error

        print(f"[crawler] Recovered browser profile: {profile_dir}")
        return await pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            **launch_options,
        )


@asynccontextmanager
async def browser_session(headless: bool):
    """
    Launches the persistent-profile browser with the anti-bot setup, starts the
    supervised pipeline worker, yields (context, page), then drains the queue
    and shuts everything down on a normal exit.
    """
    global _job_queue, _processed_jobs, _saved_reports
    _job_queue = asyncio.Queue()
    _processed_jobs = 0
    _saved_reports = {}

    ua = random.choice(USER_AGENTS)
    vp = random.choice(VIEWPORTS)

    async with async_playwright() as pw:
        context = await _launch_browser_context(pw, headless, ua)

        async def supervised_worker():
            while True:
                try:
                    await pipeline_worker()
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    import traceback
                    print(f"[worker] Crashed: {e} — restarting in 2s...")
                    traceback.print_exc()
                    await asyncio.sleep(2)

        worker_task = asyncio.create_task(supervised_worker())
        startup_update()

        page = context.pages[0] if context.pages else await context.new_page()
        await apply_stealth(page)
        await page.set_viewport_size(vp)

        print(f"[crawler] UA: {ua[:60]}...")
        print(f"[crawler] Viewport: {vp['width']}x{vp['height']}")

        try:
            yield context, page
            print(f"\n[crawler] All pages done. Queue draining "
                  f"({_job_queue.qsize()} remaining)...")
            await _job_queue.join()
        finally:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass
            await context.close()


def _session_totals() -> tuple[int, dict[str, int]]:
    reports_saved = dict(_saved_reports)
    print(
        f"[crawler] Search complete: {_processed_jobs} job(s) processed, "
        f"{sum(reports_saved.values())} report(s) saved."
    )
    return _processed_jobs, reports_saved


# ── Seek crawl loop ───────────────────────────────────────────────────────────

async def crawl_seek(search_url: str, max_pages: int, base_delay: float,
                     headless: bool) -> tuple[int, dict[str, int]]:
    avoid_keywords, _ = load_config()

    async with browser_session(headless) as (context, page):
        await page.goto(search_url, wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:
            pass

        # Initial human-like scroll on the results page
        await human_scroll(page, steps=random.randint(2, 4))

        try:
            count_el = await page.query_selector(SEEK_RESULT_COUNT)
            if count_el:
                print(f"\n[crawler] Results: {(await count_el.inner_text()).strip()}")
        except Exception:
            pass

        for page_num in range(1, max_pages + 1):
            print(f"\n[crawler] ── Page {page_num} / {max_pages} ──")

            try:
                await page.wait_for_selector(SEEK_JOB_CARD, timeout=10_000)
            except Exception:
                print("[crawler] No job cards found — stopping.")
                break

            cards = await page.query_selector_all(SEEK_JOB_CARD)
            jobs = await _candidate_job_links(cards, avoid_keywords)

            # Keep each card paired with its title and URL while randomising order.
            random.shuffle(jobs)
            print(f"[crawler] {len(jobs)} eligible cards found from {len(cards)}.")

            for card_el, url, title in jobs:
                # Move mouse to a job card before opening — looks more human
                try:
                    await human_mouse_move(page, card_el)
                except Exception:
                    pass

                print(f"[crawler] Opening listing: {title}")
                await fetch_job_tab(context, url)

                # Randomised delay between jobs, scaled by the base_delay arg
                jitter = random.uniform(
                    DELAY_BETWEEN_JOBS[0] * (base_delay / 2),
                    DELAY_BETWEEN_JOBS[1] * (base_delay / 2),
                )
                await asyncio.sleep(jitter)

            # Scroll back up before clicking next page (human behaviour)
            await human_scroll(page, direction="up", steps=random.randint(1, 3))
            await human_delay(1.0, 2.5)

            # ── Next page detection ───────────────────────────────────────
            # Seek renders pagination inside a <nav> — give it time to appear
            next_btn = None
            for selector in [
                "[data-automation='page-next']",
                "a[aria-label='Next']",
                "a[aria-label='next']",
                "button[aria-label='Next']",
                "nav a[rel='next']",
                "li.pagination-next a",
            ]:
                next_btn = await page.query_selector(selector)
                if next_btn:
                    print(f"[crawler] Next page found via: {selector}")
                    break

            if not next_btn:
                # Last-resort: scan all links/buttons for "Next" text
                candidates = await page.query_selector_all("a, button")
                for el in candidates:
                    try:
                        txt = (await el.inner_text()).strip().lower()
                        aria = (await el.get_attribute("aria-label") or "").lower()
                        if txt in ("next", "next page", "›", "»") or "next" in aria:
                            next_btn = el
                            print(f"[crawler] Next page found via text: '{txt or aria}'")
                            break
                    except Exception:
                        continue

            if not next_btn:
                print("[crawler] No next page button found — crawl complete.")
                break

            # Check disabled state — Seek uses aria-disabled or disabled attr
            is_disabled = (
                await next_btn.get_attribute("disabled") is not None
                or (await next_btn.get_attribute("aria-disabled")) == "true"
            )
            if is_disabled:
                print("[crawler] Next page button is disabled — crawl complete.")
                break

            await human_mouse_move(page, next_btn)
            await human_delay(0.3, 0.8)
            await next_btn.click()

            await _wait_for_page_turn(page)
            await human_delay(*DELAY_PAGE_TURN)

    return _session_totals()


# ── LinkedIn helpers ──────────────────────────────────────────────────────────

_LI_BLOCKED_RE = re.compile(r"/(?:login|authwall|checkpoint|uas/)", re.IGNORECASE)


def _li_blocked(page: Page) -> bool:
    """True if LinkedIn has bounced us to a login wall or security checkpoint."""
    return bool(_LI_BLOCKED_RE.search(page.url))


def _clean_li_title(raw: str) -> str:
    """Tidy a card title: drop 'Selected, ' / 'Dismiss ' prefixes and ' job' / '(Verified job)' suffixes."""
    title = " ".join((raw or "").split())
    title = re.sub(r"^(?:Selected,|Dismiss)\s*", "", title)
    title = re.sub(r"\s*\(Verified job\)\s*$", "", title)
    title = re.sub(r"\s+job$", "", title)
    return title.strip()


# Cards come in several shapes (verified / unverified / with salary pill), so the
# title is not always in the same element. The "Dismiss <title> job" button label
# is present on every card; the first visible text line is the fallback.
_LI_CARD_TITLE_JS = """
el => {
    const b = el.querySelector("button[aria-label^='Dismiss ']");
    if (b) return b.getAttribute('aria-label');
    return (el.innerText || '').split('\\n').map(t => t.trim()).find(Boolean) || '';
}
"""


async def _li_card_info(card: ElementHandle) -> tuple[str, str] | None:
    """Return (job_id, title) for a LinkedIn list card, or None."""
    key = await card.get_attribute("componentkey") or ""
    if not key.startswith(LI_CARD_PREFIX):
        return None
    job_id = key[len(LI_CARD_PREFIX):]
    if not job_id.isdigit():
        return None
    raw = await card.evaluate(_LI_CARD_TITLE_JS)
    return job_id, _clean_li_title(raw)


async def _li_wait_for_results(page: Page, headless: bool) -> bool:
    """
    Wait for job cards. If a login wall appears and the browser is visible,
    pause so the person can log in (the session is kept in the profile).
    """
    for attempt in (1, 2):
        try:
            await page.wait_for_selector(LI_JOB_CARD, timeout=15_000)
            return True
        except PlaywrightTimeoutError:
            pass

        if attempt == 2:
            break
        if _li_blocked(page) or "linkedin.com" in page.url:
            if headless:
                print("[crawler] LinkedIn shows no results (login wall?) and the "
                      "browser is headless — run once without --headless to log in.")
                return False
            print("\n[crawler] No job cards found. If LinkedIn is asking you to log in, "
                  "do so in the browser window and open the search results.")
            await asyncio.to_thread(
                input, "[crawler] Press Enter here once job cards are visible... "
            )
    return False


async def _li_collect_cards(page: Page) -> dict[str, str]:
    """
    Scroll the list pane until no new cards appear and return {job_id: title}
    in on-screen order. LinkedIn renders cards lazily, so a single query would
    miss the later ones.
    """
    found: dict[str, str] = {}
    stable = 0
    for _ in range(LI_MAX_LIST_SCROLLS):
        cards = await page.query_selector_all(LI_JOB_CARD)
        before = len(found)
        for card in cards:
            try:
                info = await _li_card_info(card)
            except Exception:
                continue
            if info:
                found.setdefault(info[0], info[1])

        stable = stable + 1 if len(found) == before else 0
        if stable >= 2:
            break

        anchor = cards[-1] if cards else None
        await human_scroll(page, "down", steps=random.randint(2, 4), anchor=anchor)
        await human_delay(0.6, 1.6)   # let lazy cards render

    return found


async def _li_scroll_into_view(page: Page, handle: ElementHandle,
                               max_tries: int = 14) -> bool:
    """
    Bring an element into the viewport with randomised wheel scrolling
    (no instant programmatic jumps). Falls back to a plain scroll if needed.
    """
    vp = page.viewport_size or {"width": 1280, "height": 800}
    for _ in range(max_tries):
        box = await handle.bounding_box()
        if not box:
            return False
        top, bottom = box["y"], box["y"] + box["height"]
        if top > 140 and bottom < vp["height"] - 70:
            return True
        direction = "down" if top > vp["height"] / 2 else "up"
        await human_scroll(page, direction, steps=random.randint(1, 3), anchor=handle)
    try:
        await handle.scroll_into_view_if_needed(timeout=3_000)
        return True
    except Exception:
        return False


_LI_DETAIL_JS = """
() => {
    const b = document.querySelector("[data-testid='expandable-text-box']");
    if (!b) return null;
    const col = b.closest("[data-testid='lazy-column']");
    return (col || b.parentElement).outerHTML;
}
"""


async def fetch_linkedin_job(page: Page, job_id: str, title: str) -> bool:
    """
    Click the card for `job_id`, wait for the detail pane to switch to it, read
    the pane like a person would, then queue its HTML. Returns True if queued.
    """
    url = linkedin_job_url(job_id)
    card = await page.query_selector(
        f"{LI_JOB_CARD}[componentkey='{LI_CARD_PREFIX}{job_id}']"
    )
    if not card:
        print(f"  [crawler] Card no longer in the list — skipping: {title}")
        return False

    if not await _li_scroll_into_view(page, card):
        print(f"  [crawler] Could not bring card into view — skipping: {title}")
        return False

    await human_mouse_move(page, card)
    await human_delay(0.2, 0.7)
    await card.click()

    # The detail pane is "ready" once it links to the job we clicked
    try:
        await page.wait_for_selector(
            f"[data-testid='lazy-column'] a[href*='/jobs/view/{job_id}']",
            timeout=12_000,
        )
        await page.wait_for_selector(LI_DESC_BOX, timeout=8_000)
    except PlaywrightTimeoutError:
        print(f"  [crawler] Detail pane did not load for {job_id} — skipping.")
        return False

    # Simulate reading the description (scrolls the detail pane, not the list)
    desc = await page.query_selector(LI_DESC_BOX)
    await human_scroll(page, "down", steps=random.randint(2, 5), anchor=desc)
    await maybe_idle()

    html = await page.evaluate(_LI_DETAIL_JS)
    if not html or f"/jobs/view/{job_id}" not in html:
        await human_delay(1.0, 2.0)            # one retry — pane may be mid-render
        html = await page.evaluate(_LI_DETAIL_JS)
    if not html or f"/jobs/view/{job_id}" not in html:
        print(f"  [crawler] Detail pane did not match job {job_id} — skipping.")
        return False

    await _job_queue.put((url, html))
    print(f"  [crawler] Queued ✓  (depth: {_job_queue.qsize()})  {url}")
    return True


async def _li_next_page(page: Page, prev_first_key: str | None) -> bool:
    """Click LinkedIn's Next button and wait for a different first card."""
    btn = await page.query_selector(LI_NEXT_PAGE)
    if not btn:
        print("[crawler] No visible Next button — crawl complete.")
        return False

    # Pagination sits under the list; scroll there gradually
    if not await _li_scroll_into_view(page, btn):
        print("[crawler] Could not reach the Next button — stopping.")
        return False

    await human_mouse_move(page, btn)
    await human_delay(0.3, 0.9)
    await btn.click()

    try:
        await page.wait_for_function(
            """(prev) => {
                const c = document.querySelector("[role='button'][componentkey^='job-card-component-ref-']");
                return !!c && c.getAttribute('componentkey') !== prev;
            }""",
            arg=prev_first_key,
            timeout=15_000,
        )
    except PlaywrightTimeoutError:
        print("[crawler] List did not change after clicking Next — stopping.")
        return False

    await human_delay(*DELAY_PAGE_TURN)
    return True


# ── LinkedIn crawl loop ───────────────────────────────────────────────────────

async def crawl_linkedin(search_url: str, max_pages: int, base_delay: float,
                         headless: bool) -> tuple[int, dict[str, int]]:
    avoid_keywords, _ = load_config()
    seen_this_session: set[str] = set()

    async with browser_session(headless) as (context, page):
        await page.goto(search_url, wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:
            pass

        if not await _li_wait_for_results(page, headless):
            print("[crawler] No LinkedIn job cards found — stopping.")
            return _session_totals()

        # Initial human-like scroll over the list pane
        first = await page.query_selector(LI_JOB_CARD)
        await human_scroll(page, steps=random.randint(2, 4), anchor=first)

        for page_num in range(1, max_pages + 1):
            if _li_blocked(page):
                print(f"[crawler] LinkedIn redirected to {page.url} — stopping.")
                break
            print(f"\n[crawler] ── Page {page_num} / {max_pages} ──")

            cards = await _li_collect_cards(page)
            first_card = await page.query_selector(LI_JOB_CARD)
            first_key = await first_card.get_attribute("componentkey") if first_card else None

            eligible: list[tuple[str, str]] = []
            for job_id, title in cards.items():
                if job_id in seen_this_session:
                    continue
                hits = find_avoid_keyword_hits(title, title, avoid_keywords)
                if hits:
                    print(f"  [crawler] Filtered title {hits}: {title}")
                    continue
                exists, folder = report_exists(linkedin_job_url(job_id))
                if exists:
                    print(f"  [crawler] Already processed ({folder}) — skipping: {title}")
                    continue
                eligible.append((job_id, title))

            random.shuffle(eligible)
            print(f"[crawler] {len(eligible)} eligible cards found from {len(cards)}.")

            for job_id, title in eligible:
                seen_this_session.add(job_id)
                print(f"[crawler] Opening listing: {title}")
                try:
                    await fetch_linkedin_job(page, job_id, title)
                except Exception as e:
                    print(f"  [crawler] ✗ Failed {job_id}: {e}")

                if _li_blocked(page):
                    print(f"[crawler] LinkedIn redirected to {page.url} — stopping.")
                    return_early = True
                    break

                jitter = random.uniform(
                    DELAY_BETWEEN_JOBS[0] * (base_delay / 2),
                    DELAY_BETWEEN_JOBS[1] * (base_delay / 2),
                )
                await asyncio.sleep(jitter)
            else:
                return_early = False

            if return_early or page_num == max_pages:
                break

            # Scroll back up a little, as a person would, then go to the next page
            await human_scroll(page, direction="up", steps=random.randint(1, 3),
                               anchor=await page.query_selector(LI_JOB_CARD))
            await human_delay(1.0, 2.5)

            if not await _li_next_page(page, first_key):
                break

    return _session_totals()


# ── Entry point ───────────────────────────────────────────────────────────────

def _site_for_url(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        return "linkedin"
    return "seek"


def resolve_search_urls(
    url: str | None,
    titles_file: Path = JOB_TITLES_FILE,
    site: str = "seek",
) -> list[str]:
    if url:
        return [url]

    titles = [
        line.strip()
        for line in titles_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not titles:
        raise ValueError(f"No job titles found in {titles_file}.")

    random.shuffle(titles)

    if site == "linkedin":
        return [
            LINKEDIN_SEARCH_URL_TEMPLATE.format(
                keywords=quote(title),
                location=quote(LINKEDIN_LOCATION),
            )
            for title in titles
        ]

    return [
        SEARCH_URL_TEMPLATE.format(
            job_title="-".join(title.lower().split()),
        )
        for title in titles
    ]


def main():
    started_at = time.perf_counter()
    parser = argparse.ArgumentParser(
        description="Auto-crawl Seek or LinkedIn job listings with anti-bot measures."
    )
    parser.add_argument(
        "url", nargs="?",
        help="Seek or LinkedIn search URL to crawl "
             "(defaults to the configured job title list)",
    )
    parser.add_argument(
        "--site", choices=["seek", "linkedin"], default=None,
        help="Site to search when no URL is given (default seek; "
             "inferred from the URL when one is given)",
    )
    parser.add_argument("--pages",    type=int,   default=10,  help="Max pages (default 10)")
    parser.add_argument("--delay",    type=float, default=2.0, help="Base delay multiplier (default 2.0)")
    parser.add_argument("--headless", action="store_true",     help="Run headless")
    args = parser.parse_args()

    site = args.site or (_site_for_url(args.url) if args.url else "seek")

    print(f"[crawler] Site:     {site}")
    print(f"[crawler] Pages:    {args.pages}")
    print(f"[crawler] Delay:    {args.delay}x")
    print(f"[crawler] Headless: {args.headless}\n")

    try:
        search_urls = resolve_search_urls(args.url, site=site)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    total_processed = 0
    total_reports: dict[str, int] = {}
    for index, search_url in enumerate(search_urls, start=1):
        print(f"\n[crawler] Search {index}/{len(search_urls)} → {search_url}")
        crawl = crawl_linkedin if _site_for_url(search_url) == "linkedin" else crawl_seek
        processed, reports = asyncio.run(
            crawl(search_url, args.pages, args.delay, args.headless),
        )
        total_processed += processed
        for folder, count in reports.items():
            total_reports[folder] = total_reports.get(folder, 0) + count

    print("\n[crawler] All searches complete.")
    print(f"[summary] Jobs processed: {total_processed}")
    print(f"[summary] Reports saved to reports/: {sum(total_reports.values())}")
    for folder, count in sorted(total_reports.items()):
        print(f"[summary]   reports/{folder}/: {count}")
    print(f"[summary] Total processing time: {time.perf_counter() - started_at:.2f} seconds")


if __name__ == "__main__":
    main()
