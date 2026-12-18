"""Shared analysis retry and report-saving flow for browser workers."""

from pathlib import Path

from job_analyser import (
    AnalysisResult, _job_summary_line, analyse_job, build_report,
    canonical_job_url, save_report,
)
from job_cleaner import clean_job


def has_parsed_skills(result: AnalysisResult | None) -> bool:
    if result is None:
        return False
    return bool(result.raw.get("skills") or result.raw.get("optional_skills"))


def analyse_with_fallback(
    original_text: str,
    cleaned_text: str,
    lang: str,
    url: str,
    debug: bool = False,
) -> tuple[AnalysisResult | None, bool]:
    result = analyse_job(cleaned_text, lang=lang, url=url, debug=debug)
    if has_parsed_skills(result):
        return result, False

    reason = "analysis could not be parsed" if result is None else "no skills were parsed"
    print(f"[worker] First attempt: {reason}; retrying with relaxed cleaning.")
    loose = clean_job(original_text, loose=True)
    result = analyse_job(loose.cleaned_text, lang=lang, url=url, debug=debug)
    if has_parsed_skills(result):
        return result, False

    reason = "analysis could not be parsed" if result is None else "no skills were parsed"
    print(f"[worker] Second attempt: {reason}; retrying with the full description.")
    result = analyse_job(original_text, lang=lang, url=url, debug=debug)
    return result, not has_parsed_skills(result)


def save_analysis_report(
    result: AnalysisResult | None,
    url: str,
    failed: bool,
) -> tuple[str, Path]:
    url = canonical_job_url(url)
    if result is None:
        report_text = (
            f"{url}\n"
            "Status: Analysis did not produce a parseable result after retries.\n"
            f"\n{'━' * 60}\n"
            f"{_job_summary_line({}, url)}"
        )
        folder = "failed"
    else:
        report_text, _, folder = build_report(result, url)
        if failed:
            folder = "failed"

    return folder, save_report(report_text, folder, url)
