"""Closest colour family for real filament colours."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bambu_telegram_bot"))
from spool_display import color_emoji, color_family, color_name, filament_hex


class ColorFamilyTest(unittest.TestCase):
    def test_common_filament_colours(self):
        cases = {
            "000000": "black", "1A1A1A": "black", "333333": "black", "FFFFFF": "white",
            "F5F5DC": "white", "8A8D8F": "gray", "C0C0C0": "gray", "FF0000": "red",
            "C1272D": "red", "F47C20": "orange", "FF8000": "orange", "F5E10A": "yellow",
            "D4AF37": "yellow", "00AE42": "green", "6B7A3A": "green", "2E9D4B": "green",
            "008080": "cyan", "00FFFF": "cyan", "0000FF": "blue", "2F6FD6": "blue",
            "1F2A44": "blue", "800080": "purple", "8A2BE2": "purple", "FFC0CB": "pink",
            "FF69B4": "pink", "FF00FF": "pink", "8B4513": "brown", "6F4E37": "brown",
        }
        for hexcode, family in cases.items():
            with self.subTest(hexcode):
                self.assertEqual(color_family(hexcode), family)
                self.assertEqual(color_family("#" + hexcode.lower()), family)

    def test_printer_and_bad_values(self):
        self.assertEqual(color_family("F5E10AFF"), "yellow")  # printer RRGGBBAA
        self.assertIsNone(color_family("00000000"))           # empty tray
        for bad in (None, "", "red", "12345", "GGGGGG", "#12345678901"):
            self.assertIsNone(color_family(bad))
            self.assertEqual(color_emoji(bad), "🧵")
            self.assertEqual(color_name(bad), "")

    def test_names_and_emoji_match_the_add_spool_colours(self):
        self.assertEqual((color_emoji("808080"), color_name("808080", "he")), ("🩶", "אפור"))
        self.assertEqual((color_emoji("FF69B4"), color_name("FF69B4")), ("🌸", "Pink"))
        self.assertEqual(color_emoji("2F6FD6"), "🔵")

    def test_spoolman_multicolour_uses_first_colour(self):
        self.assertEqual(filament_hex({"color_hex": "FF0000"}), "FF0000")
        self.assertEqual(filament_hex({"color_hex": None, "multi_color_hexes": "00AE42,FFFFFF"}), "00AE42")
        self.assertEqual(filament_hex(None), "")


class WizardColoursTest(unittest.TestCase):
    def test_each_add_spool_colour_shows_its_own_emoji(self):
        from spool_wizard import COLORS
        for english, _hebrew, hexcode in COLORS:
            with self.subTest(english):
                self.assertEqual(color_emoji(hexcode), english.split()[0])


if __name__ == "__main__":
    unittest.main()
