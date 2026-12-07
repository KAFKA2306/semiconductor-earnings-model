import importlib.util
import math
from pathlib import Path
import unittest

MODULE_PATH = Path(__file__).parents[1] / "src" / "publish_investor2_jquants_private.py"
SPEC = importlib.util.spec_from_file_location("publish_investor2_jquants_private", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class PrivateJQuantsTests(unittest.TestCase):
    def test_normalize_prefers_adjusted_values(self):
        bar = MODULE.normalize_bar({
            "Date": "2026-01-05",
            "Code": "72030",
            "O": 100,
            "H": 120,
            "L": 90,
            "C": 110,
            "Vo": 1000,
            "AdjO": 50,
            "AdjH": 60,
            "AdjL": 45,
            "AdjC": 55,
            "AdjVo": 2000,
        })
        self.assertEqual(bar["close"], 55.0)
        self.assertEqual(bar["open"], 50.0)
        self.assertEqual(bar["volume"], 2000.0)

if __name__ == "__main__":
    unittest.main()
