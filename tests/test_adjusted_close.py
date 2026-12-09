import unittest
from unittest.mock import patch

import update_data


class AdjustedCloseTests(unittest.TestCase):
    def test_provider_history(self):
        for supplied, expected in [
            ([90, 101], [90, 101]), (None, [None, None]),
            ([90, None], [90, None]), ([100], [100, None]),
            ([0, -2], [None, None]),
        ]:
            with self.subTest(supplied=supplied):
                indicators = {"quote": [{"close": [100, 101]}]}
                if supplied is not None:
                    indicators["adjclose"] = [{"adjclose": supplied}]
                result = {"meta": {"currency": "KRW"}, "timestamp": [86400, 172800],
                          "indicators": indicators}
                with patch.object(update_data, "MOCK", False), patch.object(
                    update_data, "yahoo", return_value={"chart": {"result": [result]}}
                ):
                    asset = update_data.fetch("EXAMPLE.KS")
                self.assertEqual(asset["adjustedCloseVersion"], 1)
                self.assertEqual([r[1] for r in asset["data"]], [100, 101])
                self.assertEqual([r[2] for r in asset["data"]], expected)
