import unittest

from utils import (
    clean_display_text,
    html_to_plain_text,
    mask_order_id,
    mask_secret,
    mask_upi_id,
    parse_positive_user_id,
    safe_text,
)


class CleanDisplayTextTests(unittest.TestCase):
    def test_strips_surrounding_whitespace(self) -> None:
        self.assertEqual(clean_display_text("  Hello  "), "Hello")

    def test_rejects_blank_input(self) -> None:
        self.assertIsNone(clean_display_text("   "))

    def test_rejects_too_long_input(self) -> None:
        self.assertIsNone(clean_display_text("x" * 100, max_length=10))

    def test_rejects_control_characters(self) -> None:
        self.assertIsNone(clean_display_text("bad\x07value"))

    def test_none_input_returns_none(self) -> None:
        self.assertIsNone(clean_display_text(None))


class ParsePositiveUserIdTests(unittest.TestCase):
    def test_valid_id(self) -> None:
        self.assertEqual(parse_positive_user_id("123456"), 123456)

    def test_rejects_negative(self) -> None:
        self.assertIsNone(parse_positive_user_id("-5"))

    def test_rejects_zero(self) -> None:
        self.assertIsNone(parse_positive_user_id("0"))

    def test_rejects_non_numeric(self) -> None:
        self.assertIsNone(parse_positive_user_id("abc"))

    def test_strips_whitespace(self) -> None:
        self.assertEqual(parse_positive_user_id("  42  "), 42)


class MaskingTests(unittest.TestCase):
    def test_mask_secret_short_value(self) -> None:
        self.assertEqual(mask_secret("abc"), "***")

    def test_mask_secret_long_value_keeps_ends(self) -> None:
        masked = mask_secret("supersecretkey123")
        self.assertTrue(masked.startswith("supe"))
        self.assertTrue(masked.endswith("y123"))

    def test_mask_secret_none_is_not_set(self) -> None:
        self.assertEqual(mask_secret(None), "ɴᴏᴛ sᴇᴛ")

    def test_mask_upi_id(self) -> None:
        masked = mask_upi_id("shopowner@bank")
        self.assertTrue(masked.endswith("@bank"))
        self.assertNotIn("shopowner", masked)

    def test_mask_upi_id_none(self) -> None:
        self.assertEqual(mask_upi_id(None), "ɴᴏᴛ sᴇᴛ")

    def test_mask_order_id_keeps_prefix_and_suffix_only(self) -> None:
        masked = mask_order_id("PR-199-42-1737000000-a1b2")
        self.assertEqual(masked, "PR-****-a1b2")
        self.assertNotIn("199", masked)
        self.assertNotIn("42", masked)
        self.assertNotIn("1737000000", masked)

    def test_mask_order_id_none_is_unknown(self) -> None:
        self.assertEqual(mask_order_id(None), "ᴜɴᴋɴᴏᴡɴ")

    def test_mask_order_id_empty_string_is_unknown(self) -> None:
        self.assertEqual(mask_order_id(""), "ᴜɴᴋɴᴏᴡɴ")

    def test_mask_order_id_without_dashes_falls_back_to_mask_secret(self) -> None:
        masked = mask_order_id("plainvalue")
        self.assertNotEqual(masked, "plainvalue")
        self.assertNotIn("plainvalue", masked)


class HtmlHelpersTests(unittest.TestCase):
    def test_safe_text_escapes_html(self) -> None:
        self.assertEqual(safe_text("<script>"), "&lt;script&gt;")

    def test_html_to_plain_text_strips_tags(self) -> None:
        self.assertEqual(html_to_plain_text("<b>hello</b>"), "hello")


if __name__ == "__main__":
    unittest.main()
