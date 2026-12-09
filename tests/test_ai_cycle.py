import datetime as dt
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from unittest.mock import patch

import update_ai_cycle as cycle
from update_ai_cycle import earnings_values, nv, update, yield_pair


class AiCycleTests(unittest.TestCase):
    def setUp(self):
        # Keep normal tests offline even on a developer machine with SEC credentials.
        self.enterContext(patch.dict(os.environ, {"SEC_CONTACT_EMAIL": "", "SEC_COMPANYFACTS_ZIP": ""}))

    def test_release_uses_financial_statement_values_in_millions(self):
        period, values = earnings_values("""
            <p>Revenue for the quarter ended October 25, 2026.</p>
            <table>
              <tr><td>Revenue</td><td>$115.8</td><td>20</td></tr>
              <tr><td>Revenue</td><td>$</td><td>115,844</td><td>57,006</td></tr>
              <tr><td></td><td>Inventories</td><td>39,724</td></tr>
              <tr><td></td><td>Accounts receivable, net</td><td>81,033</td></tr>
            </table>
        """)
        self.assertEqual(period, dt.date(2026, 10, 25))
        self.assertEqual(values, {
            "revenue": 115_844_000_000,
            "inventory": 39_724_000_000,
            "receivables": 81_033_000_000,
        })

    def test_yield_uses_latest_observation_at_least_a_week_old(self):
        observations = {
            dt.date(2026, 11, 23): 4.92,
            dt.date(2026, 11, 17): 5.07,
            dt.date(2026, 11, 13): 5.12,
        }
        row = yield_pair(observations, "Treasury", "https://home.treasury.gov/")["yield"]
        self.assertEqual(row["previous"], 5.12)
        self.assertIn("2026-11-13", row["source"])

    def test_sec_failure_uses_official_earnings_filings(self):
        dates = [dt.date.fromisoformat(value) for value in
                 ("2025-07-27", "2025-10-26", "2026-07-26", "2026-10-25")]
        revenue = dict(zip(dates, (100, 200, 120, 220)))
        balance = dict(zip(dates, (10, 20, 15, 22)))
        with patch("update_ai_cycle.sec_quarters", side_effect=OSError("403")), \
             patch("update_ai_cycle.newsroom_quarters",
                   return_value=(revenue, {"inventory": balance}, "NVIDIA", "https://nvidianews.nvidia.com/")):
            row = nv()["inventory"]
        self.assertEqual(row["date"], "2026-10-25")
        self.assertAlmostEqual(row["current"], 0)
        self.assertAlmostEqual(row["previous"], 30)
        self.assertTrue(row["source"].startswith("NVIDIA"))

    def test_failed_collection_keeps_previous_data(self):
        point = {"current": 4.92, "previous": 5.12, "date": "2026-11-23"}
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "ai-cycle.json")
            with patch("update_ai_cycle.collect", return_value={"yield": point}), \
                 patch("update_ai_cycle.nv", side_effect=OSError("SEC unavailable")):
                update(path)
            with patch("update_ai_cycle.collect", side_effect=OSError("Treasury unavailable")), \
                 patch("update_ai_cycle.nv", side_effect=OSError("SEC unavailable")):
                result = update(path)
            self.assertEqual(result["yield"], point)
            self.assertEqual(result["_status"]["yield"], "retained")
            self.assertEqual(result["_status"]["inventory"], "unavailable")

    def test_sec_stops_after_denial_and_hides_response_details(self):
        for status in (403, 429):
            with self.subTest(status=status):
                client = cycle.SecClient()
                # Isolated header test only. This opener never makes an HTTP request.
                contact = "fixture@example.invalid"
                error = urllib.error.HTTPError(cycle.SEC, status, contact, {}, None)
                with patch.dict(os.environ, SEC_CONTACT_EMAIL=contact), \
                     patch.object(client.opener, "open", side_effect=error) as request:
                    for cik in (320193, 320193, 789019):
                        with self.assertRaisesRegex(ValueError, f"SEC HTTP {status}") as caught:
                            client.facts(cik)
                        self.assertNotIn(contact, str(caught.exception))
                    request.assert_called_once()
                    self.assertIn(cycle.UA, request.call_args.args[0].get_header("User-agent"))
                    self.assertIn(contact, request.call_args.args[0].get_header("User-agent"))

    def test_pacing_and_once_per_issuer_cache(self):
        payload = json.dumps({"cik": 320193, "facts": {"us-gaap": {}}}).encode()
        client = cycle.SecClient()
        with patch.dict(os.environ, SEC_CONTACT_EMAIL="fixture@example.invalid"), \
             patch.object(client.opener, "open", side_effect=[io.BytesIO(payload), io.BytesIO(b"{}")]) as opened, \
             patch.object(cycle.time, "monotonic", return_value=10), patch.object(cycle.time, "sleep") as sleep:
            self.assertIs(client.facts(320193), client.facts(320193))
            client.get(cycle.SEC + "/submissions/CIK0000320193.json")
        self.assertEqual(opened.call_count, 2)
        self.assertGreaterEqual(sleep.call_args.args[0], 0.5)

    def test_financial_failures_retain_complete_last_good_point(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "ai-cycle.json")
            saved = {"current": 8, "previous": 7, "date": "2024-09-28", "unit": "USD billion",
                     "source": "SEC 10-K", "url": cycle.SEC, "components": [{"cik": 320193}]}
            path.write_text(json.dumps({"fcf": saved, "capex": saved}))
            with patch.object(cycle, "collect", return_value={}), patch.object(cycle, "nv", return_value={}):
                update(path)
            result = json.loads(path.read_text())
            for key in ("fcf", "capex"):
                self.assertEqual(result[key], saved)
                self.assertEqual(result["_status"][key], "retained")
            self.assertNotIn("debt", result)
            self.assertEqual(result["_status"]["debt"], "unavailable")
            for key in cycle.METRIC_SOURCES:
                self.assertIn("SEC_CONTACT_EMAIL missing", result["_errors"][key])

    def test_apple_filing_through_single_issuer_cli_and_bulk_member(self):
        # FY2025 10-K pp. 31 and 33, source statement amounts are USD millions.
        # https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/aapl-20250927.htm
        company = {}
        periods = [("2023-10-01", "2024-09-28"), ("2024-09-29", "2025-09-27")]
        for tags, values, flow in [
            (cycle.CFO, (118254, 111482), True), (cycle.CAPEX, (9447, 12715), True),
            (cycle.CASH, (29943, 35934), False), (cycle.DEBT_CURRENT, (10912, 12350), False),
            (cycle.DEBT_LONG, (85750, 78328), False),
        ]:
            rows = []
            for (start, end), value in zip(periods, values):
                row = {"end": end, "filed": "2025-10-31", "form": "10-K", "val": value * 10**6}
                if flow:
                    row["start"] = start
                rows.append(row)
            company[tags[0]] = {"units": {"USD": rows}}
        with tempfile.TemporaryDirectory() as directory:
            archive = pathlib.Path(directory, "companyfacts.zip")
            with zipfile.ZipFile(archive, "w") as out:
                out.writestr("CIK0000320193.json", json.dumps({"cik": 320193, "facts": {"us-gaap": company}}))
            script = str(pathlib.Path(cycle.__file__).resolve())
            command = [sys.executable, script, "--diagnose-cik", "320193"]
            missing = subprocess.run(command, cwd=directory, capture_output=True, text=True)
            self.assertEqual(missing.returncode, 1)
            self.assertIn("SEC_CONTACT_EMAIL missing", missing.stderr)
            check = subprocess.run(command, cwd=directory, check=True, capture_output=True, text=True,
                                   env={**os.environ, "SEC_COMPANYFACTS_ZIP": str(archive)})
            result = json.loads(check.stdout)
            self.assertEqual(result["unit"], "USD billion")
            for key, expected in {"fcf": (98.767, 108.807), "debt": (54.744, 66.719),
                                  "capex": (12.715, 9.447)}.items():
                point = result["metrics"][key]
                self.assertEqual((point["current"], point["previous"]), expected)
                self.assertEqual((point["date"], point["previous_date"]), ("2025-09-27", "2024-09-28"))
            self.assertFalse(pathlib.Path(directory, "data").exists())
        # Missing current debt must not drag the other metrics back to an older fiscal year.
        company[cycle.DEBT_CURRENT[0]]["units"]["USD"].pop()
        with patch.object(cycle.SecClient, "facts", return_value=company) as lookup:
            values, errors = cycle.bigtech(cycle.SecClient())
        self.assertEqual([call.args[0] for call in lookup.call_args_list], list(cycle.BIGTECH))
        self.assertEqual(set(values), {"fcf", "capex"})
        self.assertEqual(set(errors), {"debt"})
