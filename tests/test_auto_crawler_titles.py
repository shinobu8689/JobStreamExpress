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

        eligible = asyncio.run(auto_crawler._candidate_job_links(
            [senior_card, regular_card],
            ["senior"],
        ))

        self.assertFalse(senior_card.href_read)
        self.assertTrue(regular_card.href_read)
        self.assertEqual(
            [(url, title) for _, url, title in eligible],
            [("https://au.seek.com/job/regular", "Software Engineer")],
        )


if __name__ == "__main__":
    unittest.main()
