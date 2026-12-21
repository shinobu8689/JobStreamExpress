import asyncio
import os
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, patch

import server


class FakeStdout:
    def __init__(self, lines):
        self.lines = iter(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self.lines)
        except StopIteration:
            raise StopAsyncIteration


class FakeProcess:
    def __init__(self):
        self.stdout = FakeStdout([b"[crawler] Browser started\n"])
        self.stdin = None
        self.returncode = None

    async def wait(self):
        self.returncode = 0
        return self.returncode


class CrawlerProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_runs_cli_and_streams_output_to_subscribers(self):
        crawler = server.Crawler()
        subscriber = asyncio.Queue()
        crawler.subs.add(subscriber)
        process = FakeProcess()
        pump_tasks = []
        create_task = asyncio.create_task

        def capture_task(coroutine):
            task = create_task(coroutine)
            pump_tasks.append(task)
            return task

        with (
            patch(
                "server.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=process),
            ) as start_process,
            patch("server.asyncio.create_task", side_effect=capture_task),
        ):
            await crawler.start(["--pages", "2"])
            await pump_tasks[0]

        args, kwargs = start_process.call_args
        self.assertEqual(args[:3], (sys.executable, "-u", "auto_crawler.py"))
        self.assertEqual(args[3:], ("--pages", "2"))
        self.assertEqual(kwargs["cwd"], str(server.BASE_DIR))
        self.assertEqual(kwargs["stdout"], asyncio.subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], asyncio.subprocess.STDOUT)
        expected_flags = (
            subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0
        )
        self.assertEqual(kwargs["creationflags"], expected_flags)

        events = []
        while not subscriber.empty():
            events.append(subscriber.get_nowait())
        lines = [event["text"] for event in events if event["type"] == "line"]
        self.assertIn("[crawler] Browser started", lines)
        self.assertIn("[server] Crawler exited (code 0).", lines)
        self.assertIn(
            {"type": "state", "running": False},
            events,
        )


if __name__ == "__main__":
    unittest.main()
