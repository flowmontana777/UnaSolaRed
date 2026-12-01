import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


class PublicRouteAccountBankMappingTests(unittest.TestCase):
    def test_all_public_route_bank_ids_resolve_to_the_expected_names(self):
        start = SOURCE.index("def route_account_bank_name(")
        end = SOURCE.index("# =====================================\n# SOLICITAR DETALLES", start)
        block = SOURCE[start:end]
        expected = {
            "chase": "JPMorgan Chase",
            "boa": "Bank of America",
            "wells": "Wells Fargo",
            "citi": "Citibank",
            "capital": "Capital One",
            "pnc": "PNC Bank",
            "navy": "Navy Federal Credit Union",
            "discover": "Discover Bank",
            "truist": "Truist Bank",
            "citizens": "Citizens Bank",
            "regions": "Regions Bank",
            "dcu": "DCU",
        }
        for bank_id, name in expected.items():
            with self.subTest(bank_id=bank_id):
                self.assertIn(f'"{bank_id}": "{name}"', block)
        self.assertIn("return names.get(bank_id)", block)


if __name__ == "__main__":
    unittest.main()
