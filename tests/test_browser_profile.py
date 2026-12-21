import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from playwright.async_api import Error as PlaywrightError

import auto_crawler
from browser_profile import profile_is_locked, recover_profile


class BrowserProfileRecoveryTests(unittest.TestCase):
    def test_recovery_copies_login_data_and_skips_cache_and_session_files(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "original"
            destination = root / "recovered"

            for relative_path in (
                "Local State",
                "Default/Preferences",
                "Default/Secure Preferences",
                "Default/Network/Cookies",
                "Default/Login Data",
                "Default/Web Data",
                "Default/Local Storage/leveldb/data",
                "Default/IndexedDB/data",
                "Default/Service Worker/Database/data",
                "Default/Cache/discard-me",
                "Default/Sessions/discard-me",
            ):
                path = source / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(relative_path, encoding="utf-8")

            recovered = recover_profile(source, destination)

            self.assertEqual(recovered, destination)
            self.assertEqual(
                (destination / "Default/Network/Cookies").read_text(encoding="utf-8"),
                "Default/Network/Cookies",
            )
            self.assertTrue((destination / "Default/Local Storage/leveldb/data").is_file())
            self.assertFalse((destination / "Default/Cache").exists())
            self.assertFalse((destination / "Default/Sessions").exists())

    def test_profile_lock_is_detected_before_recovery(self):
        with TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir)
            (profile / "SingletonLock").touch()
            self.assertTrue(profile_is_locked(profile))


class BrowserLaunchRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_original_launch_retries_with_persistent_recovered_profile(self):
        original_profile = auto_crawler.ORIGINAL_PROFILE_DIR
        recovered_profile = Path("recovered-profile")
        context = object()
        chromium = SimpleNamespace(
            launch_persistent_context=AsyncMock(
                side_effect=[PlaywrightError("profile failed"), context],
            ),
        )
        playwright = SimpleNamespace(chromium=chromium)

        with (
            patch("auto_crawler.active_profile_dir", return_value=original_profile),
            patch("auto_crawler.profile_is_locked", return_value=False),
            patch("auto_crawler.recover_profile", return_value=recovered_profile),
            patch("builtins.print"),
        ):
            actual_context = await auto_crawler._launch_browser_context(
                playwright, headless=False, user_agent="test-agent",
            )

        self.assertIs(actual_context, context)
        calls = chromium.launch_persistent_context.await_args_list
        self.assertEqual(calls[0].kwargs["user_data_dir"], str(original_profile))
        self.assertEqual(calls[1].kwargs["user_data_dir"], str(recovered_profile))

    async def test_locked_profile_is_not_copied(self):
        chromium = SimpleNamespace(
            launch_persistent_context=AsyncMock(
                side_effect=PlaywrightError("profile is in use"),
            ),
        )
        playwright = SimpleNamespace(chromium=chromium)

        with (
            patch(
                "auto_crawler.active_profile_dir",
                return_value=auto_crawler.ORIGINAL_PROFILE_DIR,
            ),
            patch("auto_crawler.profile_is_locked", return_value=True),
            patch("auto_crawler.recover_profile") as recover,
        ):
            with self.assertRaisesRegex(RuntimeError, "already in use"):
                await auto_crawler._launch_browser_context(
                    playwright, headless=False, user_agent="test-agent",
                )

        recover.assert_not_called()


if __name__ == "__main__":
    unittest.main()
