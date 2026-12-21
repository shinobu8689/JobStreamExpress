import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import job_analyser
from job_analyser import AnalysisResult, print_report
import auto_crawler
import browser
from job_workflow import analyse_with_fallback, save_analysis_report


def analysis_result(skills):
    return AnalysisResult(
        raw={"skills": skills, "optional_skills": []},
        matched_skills=[],
        missing_skills=[],
        matched_optional=[],
        interest_hits=[],
        profile={},
    )


class AnalysisFallbackTests(unittest.TestCase):
    def test_retries_loose_then_original_and_marks_empty_final_result_failed(self):
        empty_result = analysis_result([])
        loose_clean_result = SimpleNamespace(cleaned_text="loose original")

        with (
            patch("job_workflow.clean_job", return_value=loose_clean_result) as cleaner,
            patch("job_workflow.analyse_job", side_effect=[
                empty_result, empty_result, empty_result,
            ]) as analyser,
        ):
            result, failed = analyse_with_fallback(
                "original description", "strict description", "en", "https://example.test/job",
            )

        self.assertIs(result, empty_result)
        self.assertTrue(failed)
        cleaner.assert_called_once_with("original description", loose=True)
        self.assertEqual(
            [call.args[0] for call in analyser.call_args_list],
            ["strict description", "loose original", "original description"],
        )

    def test_stops_retrying_when_loose_analysis_finds_skills(self):
        empty_result = analysis_result([])
        skilled_result = analysis_result(["python"])

        with (
            patch("job_workflow.clean_job", return_value=SimpleNamespace(
                cleaned_text="loose original",
            )),
            patch("job_workflow.analyse_job", side_effect=[
                empty_result, skilled_result,
            ]) as analyser,
        ):
            result, failed = analyse_with_fallback(
                "original description", "strict description", "en", "https://example.test/job",
            )

        self.assertIs(result, skilled_result)
        self.assertFalse(failed)
        self.assertEqual(analyser.call_count, 2)

    def test_parse_failure_retries_all_stages(self):
        with (
            patch("job_workflow.clean_job", return_value=SimpleNamespace(
                cleaned_text="loose original",
            )),
            patch("job_workflow.analyse_job", side_effect=[None, None, None]) as analyser,
        ):
            result, failed = analyse_with_fallback(
                "original description", "strict description", "en", "https://example.test/job",
            )

        self.assertIsNone(result)
        self.assertTrue(failed)
        self.assertEqual(
            [call.args[0] for call in analyser.call_args_list],
            ["strict description", "loose original", "original description"],
        )


class FailedReportTests(unittest.TestCase):
    def test_failed_report_also_uses_bare_url_and_summary_line(self):
        url = "https://au.seek.com/job/12345"

        with TemporaryDirectory() as temp_dir:
            with patch.object(job_analyser, "BASE_DIR", Path(temp_dir)):
                folder, path = save_analysis_report(None, url, failed=True)
                report = path.read_text(encoding="utf-8")

        self.assertEqual(folder, "failed")
        self.assertEqual(report.splitlines()[0], url)
        self.assertNotIn("URL:", report)
        record = json.loads(report.splitlines()[-1])
        self.assertEqual(record["region"], "AU")
        self.assertEqual(record["url"], url)
        self.assertIsNone(record["match"])

    def test_report_uses_bare_url_and_appends_json_job_record(self):
        result = AnalysisResult(
            raw={
                "title": "ICT Support Technician",
                "company": "PhoneCycle Pty Ltd",
                "location": "Ringwood, Melbourne VIC",
                "job_type": "Full-time",
                "salary": "$79,500 – $85,000 per year",
                "skills": [],
            },
            matched_skills=[],
            missing_skills=[],
            matched_optional=[],
            interest_hits=[],
            profile={},
        )
        url = "https://au.seek.com/job/96326477?token=abc"
        bare_url = "https://au.seek.com/job/96326477"

        report, _, _ = job_analyser.build_report(result, url)
        lines = report.splitlines()

        self.assertEqual(lines[0], bare_url)
        self.assertNotIn("URL:", lines[0])
        record = json.loads(lines[-1])
        self.assertEqual(record["region"], "AU")
        self.assertEqual(record["work_type"], "F")
        self.assertEqual(record["location"], "Ringwood, Melbourne VIC")
        self.assertEqual(record["company"], "PhoneCycle Pty Ltd")
        self.assertEqual(record["pay_rate"], "$79,500–$85,000/year")
        self.assertEqual(record["title"], "ICT Support Technician")
        self.assertEqual(record["url"], bare_url)
        self.assertIsInstance(record["match"], int)

    def test_japanese_report_formats_remote_part_time_and_monthly_pay(self):
        result = AnalysisResult(
            raw={
                "title": "カスタマーサポート",
                "company": "株式会社サンプル",
                "location": "東京",
                "job_type": "パート・リモート",
                "salary": "月給 250,000円",
                "skills": [],
            },
            matched_skills=[],
            missing_skills=[],
            matched_optional=[],
            interest_hits=[],
            profile={},
            lang="ja",
        )

        report, _, _ = job_analyser.build_report(result, "https://example.jp/jobs/123")
        record = json.loads(report.splitlines()[-1])

        self.assertEqual(
            record,
            {
                "visited": record["visited"],
                "region": "JP",
                "work_type": "P",
                "location": "Remote",
                "company": "株式会社サンプル",
                "pay_rate": "¥250,000/month",
                "title": "カスタマーサポート",
                "url": "https://example.jp/jobs/123",
                "match": 0,
            },
        )

    def test_report_filenames_are_prefixed_by_platform(self):
        self.assertEqual(
            job_analyser._url_to_slug("https://www.seek.com.au/job/91995152"),
            "S91995152",
        )
        self.assertEqual(
            job_analyser._url_to_slug("https://www.linkedin.com/jobs/view/43012345"),
            "L43012345",
        )

    def test_unprefixed_legacy_report_is_only_a_seek_duplicate(self):
        with TemporaryDirectory() as temp_dir:
            reports = Path(temp_dir) / "reports" / "possible"
            reports.mkdir(parents=True)
            (reports / "91995152.txt").write_text("legacy report", encoding="utf-8")

            with patch.object(job_analyser, "BASE_DIR", Path(temp_dir)):
                seek_exists, seek_folder = job_analyser.report_exists(
                    "https://www.seek.com.au/job/91995152",
                )
                linkedin_exists, _ = job_analyser.report_exists(
                    "https://www.linkedin.com/jobs/view/91995152",
                )

        self.assertTrue(seek_exists)
        self.assertEqual(seek_folder, "possible")
        self.assertFalse(linkedin_exists)

    def test_saved_linkedin_report_uses_linkedin_prefix(self):
        with TemporaryDirectory() as temp_dir:
            with patch.object(job_analyser, "BASE_DIR", Path(temp_dir)):
                path = job_analyser.save_report(
                    "report text",
                    "possible",
                    "https://www.linkedin.com/jobs/view/43012345",
                )

        self.assertEqual(path.name, "L43012345.txt")

    def test_report_folder_override_saves_report_under_failed(self):
        result = analysis_result([])

        with TemporaryDirectory() as temp_dir:
            with (
                patch.object(job_analyser, "BASE_DIR", Path(temp_dir)),
                patch("job_analyser.build_report", return_value=(
                    "report text", "Skip", "no_match",
                )),
                patch("builtins.print"),
            ):
                folder, report_path = print_report(
                    result, url="https://example.test/job", folder_override="failed",
                )
                exists, existing_folder = job_analyser.report_exists(
                    "https://example.test/job",
                )

            self.assertEqual(folder, "failed")
            self.assertEqual(Path(report_path).parent.name, "failed")
            self.assertEqual(Path(report_path).read_text(encoding="utf-8"), "report text")
            self.assertTrue(exists)
            self.assertEqual(existing_folder, "failed")

    def test_browser_saves_report_without_printing_report_body(self):
        result = analysis_result(["python"])

        with TemporaryDirectory() as temp_dir:
            browser._saved_reports = {}
            with (
                patch.object(job_analyser, "BASE_DIR", Path(temp_dir)),
                patch("job_workflow.build_report", return_value=(
                    "full report contents", "Strong match", "strong_match",
                )),
                patch("builtins.print") as print_mock,
            ):
                folder, report_path = save_analysis_report(
                    result, "https://example.test/job", failed=False,
                )
                browser._save_job_report(
                    result, "https://example.test/job", failed=False,
                )

            report_path = Path(report_path)
            printed = "\n".join(str(call.args[0]) for call in print_mock.call_args_list)

            self.assertEqual(
                report_path.read_text(encoding="utf-8"),
                "full report contents",
            )
            self.assertIn(str(report_path), printed)
            self.assertNotIn("full report contents", printed)
            self.assertEqual(folder, "strong_match")
            self.assertEqual(browser._saved_reports, {"strong_match": 1})

    def test_summary_reports_processed_and_saved_counts(self):
        browser._processed_jobs = 3
        browser._saved_reports = {"failed": 1, "possible": 1}

        with (
            patch("browser.time.perf_counter", return_value=5.25),
            patch("builtins.print") as print_mock,
        ):
            browser._print_processing_summary(1.0)

        printed = "\n".join(str(call.args[0]) for call in print_mock.call_args_list)
        self.assertIn("Jobs processed: 3", printed)
        self.assertIn("Reports saved to reports/: 2", printed)
        self.assertIn("reports/failed/: 1", printed)
        self.assertIn("Total processing time: 4.25 seconds", printed)


class AutoCrawlerPipelineTests(unittest.TestCase):
    def test_worker_saves_status_without_printing_report(self):
        async def run_worker():
            auto_crawler._job_queue = asyncio.Queue()
            auto_crawler._processed_jobs = 0
            auto_crawler._saved_reports = {}
            await auto_crawler._job_queue.put(("https://example.test/job", "html"))
            worker = asyncio.create_task(auto_crawler.pipeline_worker())
            await auto_crawler._job_queue.join()
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass

        with (
            patch("auto_crawler.extract_job_content", return_value="job description"),
            patch("auto_crawler.clean_job", return_value=SimpleNamespace(
                passed=True,
                cleaned_text="cleaned description",
                summary=lambda: "clean",
            )),
            patch("auto_crawler.analyse_with_fallback", return_value=(
                analysis_result(["python"]), False,
            )) as analyse,
            patch("auto_crawler.save_analysis_report", return_value=(
                "possible", Path("reports/possible/job.txt"),
            )),
            patch("builtins.print") as print_mock,
        ):
            asyncio.run(run_worker())

        analyse.assert_called_once_with(
            "job description",
            "cleaned description",
            lang="en",
            url="https://example.test/job",
        )
        printed = "\n".join(str(call.args[0]) for call in print_mock.call_args_list)
        self.assertIn(f"Report saved → {Path('reports/possible/job.txt')}", printed)
        self.assertNotIn("full report", printed)
        self.assertEqual(auto_crawler._saved_reports, {"possible": 1})


if __name__ == "__main__":
    unittest.main()
