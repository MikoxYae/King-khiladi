import unittest
from urllib.parse import parse_qs, urlparse

from services.qr_service import build_upi_url, make_qr


class BuildUpiUrlTests(unittest.TestCase):
    def test_contains_all_required_fields(self) -> None:
        url = build_upi_url(upi_id="shop@bank", payee_name="My Shop", amount=499, order_id="PR-499-1-1700000000-AB12")
        self.assertTrue(url.startswith("upi://pay?"))

        params = parse_qs(urlparse(url).query)
        self.assertEqual(params["pa"], ["shop@bank"])
        self.assertEqual(params["pn"], ["My Shop"])
        self.assertEqual(params["am"], ["499"])
        self.assertEqual(params["cu"], ["INR"])
        self.assertEqual(params["tn"], ["PR-499-1-1700000000-AB12"])
        self.assertEqual(params["tr"], ["PR-499-1-1700000000-AB12"])

    def test_amount_is_always_stringified_from_the_int_argument(self) -> None:
        url = build_upi_url(upi_id="a@b", payee_name="X", amount=1, order_id="ID")
        self.assertIn("am=1", url)


class MakeQrTests(unittest.TestCase):
    def test_returns_a_valid_in_memory_png(self) -> None:
        buffer = make_qr(amount=100, order_id="ORDER-1", upi_id="shop@bank", payee_name="Shop")
        header = buffer.read(8)
        self.assertEqual(header, b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()
