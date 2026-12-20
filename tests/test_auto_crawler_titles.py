import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import auto_crawler


class FakeJobCard:
    def __init__(self, title, href):
        self.title = title
        self.href = href
        self.href_read = False

    async def inner_text(self):
        return self.title

    async def get_attribute(self, name):
        if name == "href":
            self.href_read = True
            return self.href
        return None


class SearchUrlTests(unittest.TestCase):
    def test_default_titles_build_urls_with_slugged_titles(self):
        with patch("auto_crawler.random.shuffle"):
            urls = auto_crawler.resolve_search_urls(None)

        self.assertEqual(
            urls,
            [
                "https://au.seek.com/programmer-jobs/in-Melbourne-CBD-&-Inner-Suburbs-Melbourne-VIC",
                "https://au.seek.com/it-support-jobs/in-Melbourne-CBD-&-Inner-Suburbs-Melbourne-VIC",
                "https://au.seek.com/software-engineer-jobs/in-Melbourne-CBD-&-Inner-Suburbs-Melbourne-VIC",
                "https://au.seek.com/developer-jobs/in-Melbourne-CBD-&-Inner-Suburbs-Melbourne-VIC",
                "https://au.seek.com/backend-engineer-jobs/in-Melbourne-CBD-&-Inner-Suburbs-Melbourne-VIC",
                "https://au.seek.com/qa-automation-jobs/in-Melbourne-CBD-&-Inner-Suburbs-Melbourne-VIC",
            ],
        )

    def test_title_list_is_shuffled_before_building_urls(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            titles_file = Path(temp_dir) / "titles.txt"
            titles_file.write_text("First Role\nSecond Role\n", encoding="utf-8")

            with patch(
                "auto_crawler.random.shuffle",
                side_effect=lambda titles: titles.reverse(),
            ) as shuffle:
                urls = auto_crawler.resolve_search_urls(None, titles_file)

        shuffle.assert_called_once()
        self.assertEqual(
            [url.split("/")[3] for url in urls],
            ["second-role-jobs", "first-role-jobs"],
        )

    def test_explicit_url_bypasses_title_file(self):
        url = "https://au.seek.com/custom-search"
        self.assertEqual(
            auto_crawler.resolve_search_urls(url, Path("missing-titles.txt")),
            [url],
        )

    def test_no_url_crawls_each_title_sequentially(self):
        events = []

        async def fake_crawl(url, max_pages, base_delay, headless):
            events.append(("started", url, max_pages, base_delay, headless))
            await asyncio.sleep(0)
            events.append(("finished", url))
            return 0, {}

        with (
            patch.object(sys, "argv", ["auto_crawler.py"]),
            patch("auto_crawler.crawl", side_effect=fake_crawl),
            patch("auto_crawler.random.shuffle"),
            patch("builtins.print"),
        ):
            auto_crawler.main()

            urls = auto_crawler.resolve_search_urls(None)
        expected = []
        for url in urls:
            expected.extend((
                ("started", url, 10, 2.0, False),
                ("finished", url),
            ))
        self.assertEqual(events, expected)

    def test_summary_includes_total_processing_time(self):
        with (
            patch.object(sys, "argv", ["auto_crawler.py", "https://example.test/jobs"]),
            patch("auto_crawler.crawl_seek", return_value=(0, {})),
            patch("auto_crawler.time.perf_counter", side_effect=[10.0, 12.5]),
            patch("builtins.print") as print_mock,
        ):
            auto_crawler.main()

        printed = "\n".join(str(call.args[0]) for call in print_mock.call_args_list)
        self.assertIn("[summary] Total processing time: 2.50 seconds", printed)

    def test_title_file_skips_empty_and_comment_lines(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            titles_file = Path(temp_dir) / "titles.txt"
            titles_file.write_text(
                "\n# comment\nQA  Automation\nIT Support \n",
                encoding="utf-8",
            )

            with patch("auto_crawler.random.shuffle"):
                urls = auto_crawler.resolve_search_urls(None, titles_file)

        self.assertEqual(
            [url.split("/")[3] for url in urls],
            ["qa-automation-jobs", "it-support-jobs"],
        )

    def test_filtered_title_is_rejected_before_its_href_is_read(self):
        senior_card = FakeJobCard("Senior Software Engineer", "/job/senior")
        regular_card = FakeJobCard("Software Engineer", "/job/regular#tracking")

        with patch("auto_crawler.report_exists", return_value=(False, None)) as report_exists:
            eligible = asyncio.run(auto_crawler._candidate_job_links(
                [senior_card, regular_card],
                ["senior"],
            ))

        self.assertFalse(senior_card.href_read)
        self.assertTrue(regular_card.href_read)
        report_exists.assert_called_once_with("https://au.seek.com/job/regular")
        self.assertEqual(
            [(url, title) for _, url, title in eligible],
            [("https://au.seek.com/job/regular", "Software Engineer")],
        )

    def test_previously_checked_jobs_are_filtered_by_card_link_before_processing(self):
        checked_card = FakeJobCard("Software Engineer", "/job/123456?ref=search")
        unchecked_card = FakeJobCard("IT Support", "/job/654321#tracking")

        with tempfile.TemporaryDirectory() as temp_dir:
            report_dir = Path(temp_dir) / "reports" / "possible"
            report_dir.mkdir(parents=True)
            (report_dir / "123456.txt").write_text("Previously checked job")
            with patch("job_analyser.BASE_DIR", Path(temp_dir)):
                eligible = asyncio.run(auto_crawler._candidate_job_links(
                    [checked_card, unchecked_card],
                    [],
                ))

        self.assertTrue(checked_card.href_read)
        self.assertEqual(
            [(url, title) for _, url, title in eligible],
            [("https://au.seek.com/job/654321", "IT Support")],
        )


class PageTurnWaitTests(unittest.TestCase):
    def test_networkidle_timeout_does_not_abort_crawl(self):
        class FakePage:
            async def wait_for_load_state(self, state, timeout):
                raise auto_crawler.PlaywrightTimeoutError("network still active")

        asyncio.run(auto_crawler._wait_for_page_turn(FakePage()))


if __name__ == "__main__":
    unittest.main()
