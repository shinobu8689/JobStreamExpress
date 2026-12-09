import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import job_analyser
from job_analyser import AnalysisResult, print_report
from browser import _analyse_with_fallback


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
            patch("browser.clean_job", return_value=loose_clean_result) as cleaner,
            patch("browser.analyse_job", side_effect=[
                empty_result, empty_result, empty_result,
            ]) as analyser,
        ):
            result, failed = _analyse_with_fallback(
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
            patch("browser.clean_job", return_value=SimpleNamespace(
                cleaned_text="loose original",
            )),
            patch("browser.analyse_job", side_effect=[
                empty_result, skilled_result,
            ]) as analyser,
        ):
            result, failed = _analyse_with_fallback(
                "original description", "strict description", "en", "https://example.test/job",
            )

        self.assertIs(result, skilled_result)
        self.assertFalse(failed)
        self.assertEqual(analyser.call_count, 2)


class FailedReportTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
