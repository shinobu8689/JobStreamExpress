"""
browser.py — Playwright browser with persistent profile.

Navigation flow:
  framenavigated → fast check (dedup, already-processed) → push to queue
  worker()       → pulls from queue, runs full pipeline, saves report

The browser stays fully responsive while the worker processes jobs in the
background. Multiple clicks queue up and are handled one at a time.
"""

import asyncio
import re
import time
from pathlib import Path
from playwright.async_api import async_playwright, Page, Frame

from job_detector import is_job_page, extract_job_content, detect_page_language
from job_cleaner import clean_job
from job_analyser import AnalysisResult, report_exists
from job_workflow import analyse_with_fallback, save_analysis_report
from browser_profile import active_profile_dir
from skill_registry import startup_update


# ── Config ────────────────────────────────────────────────────────────────────

START_URL    = "about:blank"

# Set True to save raw/cleaned text to temp/ when processing Japanese pages.
DEBUG_JA     = True


# ── Shared state ──────────────────────────────────────────────────────────────

_last_processed: dict[int, str] = {}   # id(page) → last url seen
_job_queue: asyncio.Queue                # url → pipeline worker
_processed_jobs = 0
_saved_reports: dict[str, int] = {}


# ── Navigation handler (fast path — never blocks) ─────────────────────────────

async def on_frame_navigated(frame: Frame, page: Page) -> None:
    """
    Fires on every frame navigation. Does only fast, cheap checks then
    either discards or pushes the URL to the worker queue.
    Never awaits the pipeline — returns immediately.
    """
    if frame != page.main_frame:
        return

    url = page.url

    # Dedup — same URL as last navigation on this tab
    if _last_processed.get(id(page)) == url:
        return
    _last_processed[id(page)] = url

    # Wait for the page to settle before grabbing HTML
    try:
        await page.wait_for_load_state("networkidle", timeout=8_000)
    except Exception:
        pass

    # Re-read URL after settle (handles redirects)
    url  = page.url
    html = await page.content()

    print(f"\n[browser] Navigated → {url}")

    # Already have a saved report for this URL — skip entirely
    exists, existing_folder = report_exists(url)
    if exists:
        print(f"[browser] Already processed → reports/{existing_folder}/ — skipping.")
        return

    # Fast content check — no LLM involved
    if not is_job_page(html, url):
        print("[browser] Not a job page — skipping.")
        return

    # Push to queue and give a quick glance message
    await _job_queue.put((url, html))
    queue_size = _job_queue.qsize()
    print(f"[browser] Job page queued ✓  (queue depth: {queue_size})")
    print(f"[browser] Processing in background — you can keep browsing.\n")


# ── Worker (runs for the lifetime of the browser) ─────────────────────────────

async def pipeline_worker() -> None:
    """
    Pulls (url, html) pairs from the queue one at a time and runs the
    full pipeline. Restarts itself on unexpected errors so the queue
    never silently stalls.
    """
    global _processed_jobs
    print("[worker] Started — waiting for jobs.")
    while True:
        url, html = await _job_queue.get()
        _processed_jobs += 1

        try:
            print(f"\n[worker] Processing job #{_processed_jobs} → {url}")

            # ── Step 1: extract ───────────────────────────────────────────────
            print("[worker] Extracting job content...")
            lang     = detect_page_language(html, url)
            lang_tag = "Japanese 🇯🇵" if lang == "ja" else "English"
            print(f"[detector] Language: {lang_tag}")

            raw      = extract_job_content(html)
            job_text = dict_to_string(raw) if isinstance(raw, dict) else raw

            if lang == "ja" and DEBUG_JA:
                _save_debug("raw", job_text, url)

            # ── Step 2: clean + keyword scan ──────────────────────────────────
            print("[worker] Cleaning description...")
            clean = clean_job(job_text)
            print(f"[cleaner] {clean.summary()}")

            if not clean.passed:
                print("[worker] Skipped by cleaner filter.")
                continue

            if lang == "ja" and DEBUG_JA:
                _save_debug("cleaned", clean.cleaned_text, url)

            # ── Step 3: LLM analysis + report ─────────────────────────────────
            print("[worker] Analyzing description...")
            result, failed = analyse_with_fallback(
                job_text, clean.cleaned_text, lang=lang, url=url,
                debug=lang == "ja" and DEBUG_JA,
            )
            _save_job_report(result, url, failed)

        except Exception as e:
            import traceback
            print(f"[worker] ✗ Pipeline error: {e}")
            traceback.print_exc()

        finally:
            _job_queue.task_done()


# ── Helpers ───────────────────────────────────────────────────────────────────

_TEMP_DIR = Path(__file__).parent / "temp"


def _save_job_report(
    result: AnalysisResult | None,
    url: str,
    failed: bool,
) -> None:
    folder, path = save_analysis_report(result, url, failed)
    _saved_reports[folder] = _saved_reports.get(folder, 0) + 1
    print(f"[worker] Report saved → {path}")


def _print_processing_summary(started_at: float) -> None:
    reports_saved = sum(_saved_reports.values())
    print("\n[summary] Processing complete.")
    print(f"[summary] Jobs processed: {_processed_jobs}")
    print(f"[summary] Reports saved to reports/: {reports_saved}")
    for folder, count in sorted(_saved_reports.items()):
        print(f"[summary]   reports/{folder}/: {count}")
    print(f"[summary] Total processing time: {time.perf_counter() - started_at:.2f} seconds")


def _save_debug(label: str, text: str, url: str) -> None:
    """Save raw or cleaned job text to temp/ for inspection."""
    _TEMP_DIR.mkdir(exist_ok=True)
    slug = re.sub(r"[^\w\-]", "_", url)[-60:]
    path = _TEMP_DIR / f"{label}_{slug}.txt"
    path.write_text(text, encoding="utf-8")
    print(f"[debug] {label:7s} → temp/{path.name}  ({len(text)} chars)")


def dict_to_string(info: dict) -> str:
    """Format a Seek structured dict into plain text for the pipeline."""
    fields = [
        ("title",            "Role"),
        ("company",          "Company"),
        ("location",         "Location"),
        ("classification",   "Classification"),
        ("salary",           "Salary"),
        ("job_type",         "Type"),
        ("posted",           "Posted"),
        ("apply_url",        "Apply"),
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


# ── Browser loop ──────────────────────────────────────────────────────────────

async def run() -> None:
    started_at = time.perf_counter()
    global _job_queue, _processed_jobs, _saved_reports
    _job_queue = asyncio.Queue()
    _processed_jobs = 0
    _saved_reports = {}

    async with async_playwright() as pw:
        profile_dir = active_profile_dir()
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            args=["--start-maximized"],
            no_viewport=True,
        )

        page = context.pages[0] if context.pages else await context.new_page()

        if START_URL != "about:blank":
            await page.goto(START_URL)

        startup_update()
        print(f"[browser] Profile: {profile_dir}")
        print("[browser] Browse normally — job pages are queued automatically.")
        print("[browser] Close the browser window to exit.\n")

        # Start the background worker — wrap in a supervisor that restarts on crash
        async def supervised_worker():
            while True:
                try:
                    await pipeline_worker()
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    import traceback
                    print(f"[worker] ✗ Worker crashed: {e} — restarting in 2s...")
                    traceback.print_exc()
                    await asyncio.sleep(2)

        worker_task = asyncio.create_task(supervised_worker())

        def attach_listener(p: Page) -> None:
            p.on(
                "framenavigated",
                lambda frame: asyncio.ensure_future(on_frame_navigated(frame, p)),
            )

        context.on("page", attach_listener)
        attach_listener(page)

        await page.wait_for_event("close", timeout=0)

        # Stop new navigation events, then finish every job already queued.
        await context.close()
        print(f"[browser] Browser closed; draining {_job_queue.qsize()} queued job(s)...")
        await _job_queue.join()
        worker_task.cancel()
        await worker_task
        _print_processing_summary(started_at)


if __name__ == "__main__":
    asyncio.run(run())
