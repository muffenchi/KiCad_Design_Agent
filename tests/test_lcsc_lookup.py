import unittest
from unittest.mock import patch

import core


class LcscLookupTests(unittest.TestCase):
    def test_lookup_requires_exact_lcsc_or_mpn_match(self):
        catalog = [
            {"lcsc": "C12345", "mpn": "REG-A", "package": "SOT-23", "stock": 10, "price": "0.10", "basic": False},
            {"lcsc": "C67890", "mpn": "REG-B", "package": "SOT-23", "stock": 20, "price": "0.20", "basic": True},
        ]
        with patch("core.search_lcsc", return_value=catalog):
            self.assertEqual(core.lookup_lcsc("C12345"), catalog[0])
            self.assertEqual(core.lookup_lcsc("REG-B"), catalog[1])
            with self.assertRaisesRegex(LookupError, "No exact"):
                core.lookup_lcsc("NOT-AN-MPN")


if __name__ == "__main__":
    unittest.main()
