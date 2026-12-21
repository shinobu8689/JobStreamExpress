import json
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import server


class ApplicationStatusTests(unittest.TestCase):
    def test_marking_applied_saves_today_and_keeps_date_if_reselected(self):
        with TemporaryDirectory() as temp_dir:
            reports_dir = Path(temp_dir)
            status_file = reports_dir / "status.json"
            with (
                patch.object(server, "REPORTS_DIR", reports_dir),
                patch.object(server, "STATUS_FILE", status_file),
            ):
                result = server.set_status(server.StatusBody(id="job-1", status="applied"))
                expected = date.today().strftime("%d/%m/%Y")
                self.assertEqual(result["applied_on"], expected)

                statuses = json.loads(status_file.read_text(encoding="utf-8"))
                self.assertEqual(statuses["job-1"]["applied_on"], expected)

                previous_date = (date.today() - timedelta(days=3)).strftime("%d/%m/%Y")
                statuses["job-1"]["applied_on"] = previous_date
                status_file.write_text(json.dumps(statuses), encoding="utf-8")
                server.set_status(server.StatusBody(id="job-1", status="applied"))

                statuses = json.loads(status_file.read_text(encoding="utf-8"))
                self.assertEqual(statuses["job-1"]["applied_on"], previous_date)

    def test_report_refresh_marks_applied_status_ghosted_after_fourteen_days(self):
        today = date.today()
        applied_on = (today - timedelta(days=14)).strftime("%d/%m/%Y")
        recent_date = (today - timedelta(days=13)).strftime("%d/%m/%Y")
        with TemporaryDirectory() as temp_dir:
            reports_dir = Path(temp_dir)
            status_file = reports_dir / "status.json"
            status_file.write_text(
                json.dumps({
                    "job-1": {"status": "applied", "applied_on": applied_on},
                    "job-2": {"status": "applied", "applied_on": recent_date},
                }),
                encoding="utf-8",
            )
            with (
                patch.object(server, "REPORTS_DIR", reports_dir),
                patch.object(server, "STATUS_FILE", status_file),
            ):
                server.list_reports()

            statuses = json.loads(status_file.read_text(encoding="utf-8"))
            self.assertEqual(statuses["job-1"]["status"], "ghosted")
            self.assertEqual(statuses["job-1"]["applied_on"], applied_on)
            self.assertEqual(statuses["job-2"]["status"], "applied")
            self.assertEqual(statuses["job-2"]["applied_on"], recent_date)

    def test_legacy_applied_status_gets_a_saved_start_date(self):
        with TemporaryDirectory() as temp_dir:
            reports_dir = Path(temp_dir)
            status_file = reports_dir / "status.json"
            status_file.write_text(json.dumps({"job-1": "applied"}), encoding="utf-8")
            with (
                patch.object(server, "REPORTS_DIR", reports_dir),
                patch.object(server, "STATUS_FILE", status_file),
            ):
                statuses = server.load_statuses()

            expected = date.today().strftime("%d/%m/%Y")
            self.assertEqual(statuses["job-1"]["applied_on"], expected)
            self.assertEqual(
                json.loads(status_file.read_text(encoding="utf-8"))["job-1"]["applied_on"],
                expected,
            )


if __name__ == "__main__":
    unittest.main()
