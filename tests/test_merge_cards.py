from hashlib import sha256
from pathlib import Path
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit/scripts"
sys.path.insert(0, str(SCRIPTS))
from audit_vcards import InvalidExport, parse_cards
from merge_cards import compare, inventory, load_books, merge_vcard


def card(*lines, version="3.0"):
    return "\r\n".join(("BEGIN:VCARD", f"VERSION:{version}", *lines, "END:VCARD", "")).encode()


def properties(raw):
    (entry,) = list(parse_cards(raw))
    return [prop.line for prop in entry[1]]


class MergeCardsTests(unittest.TestCase):
    def test_keeps_name_and_other_fields_while_taking_right_address(self):
        left = card("FN:Alex East", "N:East;Alex;;;", "NOTE:Keep this",
                    "UID:live-left", "REV:20250301T120000Z", "X-ABUID:provider-left",
                    "PRODID:-//Export//EN", "SOURCE:https://example.test/card",
                    "X-LOCAL-PROPERTY:unrecognized", "NAME:Unrelated property")
        right = card("FN:Alex North", "N:North;Alex;;;", "ADR;TYPE=HOME:;;24 Example Ave;Town;;;US",
                     "NOTE:Do not copy", "UID:live-right")
        books = load_books([("personal", left + right, 2)])
        pair = compare(books, "personal:1", "personal:2")
        self.assertTrue(pair["can_export"])
        fields = {field["id"]: field for field in pair["fields"]}
        self.assertEqual(fields["ADR"], {
            "id": "ADR", "left": [],
            "right": [{"header": "ADR;TYPE=HOME", "value": ";;24 Example Ave;Town;;;US"}],
            "options": ["left", "right"], "default": "left",
        })
        self.assertEqual(fields["NAME"]["options"], ["left", "right"])
        self.assertEqual(properties(merge_vcard(books, "personal:1", "personal:2", {
            "ADR": "right",
        })), [
            "VERSION:3.0", "FN:Alex East", "N:East;Alex;;;", "NOTE:Keep this",
            "X-LOCAL-PROPERTY:unrecognized", "NAME:Unrelated property",
            "ADR;TYPE=HOME:;;24 Example Ave;Town;;;US",
        ])
        renamed = properties(merge_vcard(books, "personal:1", "personal:2", {"NAME": "right"}))
        self.assertIn("FN:Alex North", renamed)
        self.assertIn("N:North;Alex;;;", renamed)
        self.assertIn("NAME:Unrelated property", renamed)

    def test_both_merges_repeatable_fields_and_renames_colliding_groups(self):
        left = card("FN:Left", "item1.TEL;TYPE=HOME:+12025550100",
                    "item1.X-ABLabel:Landline", "item2.EMAIL:private@example.test")
        right = card("FN:Right", "ITEM1.TEL;TYPE=WORK:+12025550101",
                     "ITEM1.X-ABLabel:Work direct",
                     "item2.ADR;TYPE=HOME:;;24 Example Ave;Town;;;US",
                     "item2.X-ABADR:us", "item2.X-ABLabel:Street")
        books = load_books([("personal", left + right, 2)])
        pair = compare(books, "personal:1", "personal:2")
        by_name = {field["id"]: field for field in pair["fields"]}
        self.assertEqual(by_name["TEL"]["options"], ["left", "right", "both"])
        self.assertEqual(by_name["TEL"]["left"][0]["label"], "Landline")
        self.assertEqual(by_name["TEL"]["right"][0]["label"], "Work direct")
        output = merge_vcard(books, "personal:1", "personal:2", {"ADR": "right", "TEL": "both"})
        self.assertEqual(properties(output), [
            "VERSION:3.0", "FN:Left", "item1.TEL;TYPE=HOME:+12025550100", "item1.X-ABLabel:Landline",
            "item2.EMAIL:private@example.test", "item3.TEL;TYPE=WORK:+12025550101",
            "item3.X-ABLabel:Work direct", "item4.ADR;TYPE=HOME:;;24 Example Ave;Town;;;US",
            "item4.X-ABADR:us", "item4.X-ABLabel:Street", "N:;;;;",
        ])
        self.assertEqual(output, merge_vcard(books, "personal:1", "personal:2",
                                            {"TEL": "both", "ADR": "right"}))
        replacement = properties(merge_vcard(books, "personal:1", "personal:2", {"TEL": "right"}))
        self.assertNotIn("item1.X-ABLabel:Landline", replacement)
        self.assertIn("item3.X-ABLabel:Work direct", replacement)

    def test_cross_scope_comparison_has_opaque_card_ids_and_informational_warning(self):
        left = card("FN:Sasha West", "EMAIL:person@example.test")
        right = card("FN:Sasha East", "EMAIL:person@example.test",
                     "ADR:;;1 Example Street;Town;;;US")
        books = load_books([("personal", left, 1), ("work", right, None)])
        data = inventory(books)
        self.assertEqual(data["scopes"], [
            {"scope": "personal", "sha256": sha256(left).hexdigest(),
             "cards_parsed": 1, "count_check": "matched"},
            {"scope": "work", "sha256": sha256(right).hexdigest(),
             "cards_parsed": 1, "count_check": "unverified"},
        ])
        self.assertEqual(data["cards"], [
            {"id": "personal:1", "scope": "personal", "name": "Sasha West"},
            {"id": "work:1", "scope": "work", "name": "Sasha East"},
        ])
        self.assertEqual(data["evidence"], [{"kind": "email", "cards": ["personal:1", "work:1"]}])
        pair = compare(books, "personal:1", "work:1")
        self.assertTrue(pair["can_export"])
        self.assertTrue(any("different source scopes" in warning for warning in pair["warnings"]))
        self.assertIn("ADR:;;1 Example Street;Town;;;US",
                      properties(merge_vcard(books, "personal:1", "work:1", {"ADR": "right"})))

    def test_versions_counts_and_identical_exports_block_only_affected_pairs(self):
        one = card("FN:One")
        two = card("FN:Two", version="4.0")
        for sources, expected in (
            ([("a", one, 1), ("b", two, 1)], "different vCard versions"),
            ([("a", one, 2), ("b", card("FN:Two"), 1)], "unmatched card count"),
            ([("a", one, 1), ("b", one, 1)], "copies of the same export"),
            ([("a", one, 1), ("b", card("FN:Two", "KIND:group"), 1)], "individual contact cards"),
            ([("a", one, 1), ("b", card("FN:Two", "TEL;PID=1.1:+12025550101"), 1)],
             "property identifiers"),
            ([("a", one, 1), ("b", card("FN:Two", "NOTE:Escape \x1b code"), 1)],
             "unsupported control characters"),
        ):
            with self.subTest(expected=expected):
                books = load_books(sources)
                pair = compare(books, "a:1", "b:1")
                self.assertFalse(pair["can_export"])
                self.assertTrue(any(expected in warning for warning in pair["warnings"]))
                with self.assertRaisesRegex(InvalidExport, expected):
                    merge_vcard(books, "a:1", "b:1", {"NAME": "left"})

    def test_complex_group_is_kept_intact_and_cannot_be_partially_replaced(self):
        left = card("FN:One", "item1.TEL:+12025550100", "item1.ADR:;;123 Example St;;;;",
                    "item1.X-ABLabel:Shared")
        right = card("FN:Two", "item1.TEL:+12025550101", "item1.X-ABLabel:Work",
                     "item2.NOTE:Right note", "item2.X-UNRECOGNIZED:Profile metadata")
        books = load_books([("a", left + right, 2)])
        fields = {row["id"]: row["options"] for row in compare(books, "a:1", "a:2")["fields"]}
        self.assertEqual(fields["TEL"], ["left", "both"])
        self.assertEqual(fields["NOTE"], ["left"])
        for choices in ({"TEL": "right"}, {"NOTE": "right"}, {"MISSING": "left"}, {"NAME": "both"}, {}):
            with self.subTest(choices=choices), self.assertRaises(InvalidExport):
                merge_vcard(books, "a:1", "a:2", choices)
        output = properties(merge_vcard(books, "a:1", "a:2", {"TEL": "both"}))
        self.assertIn("item1.X-ABLabel:Shared", output)
        self.assertIn("item3.X-ABLabel:Work", output)
        self.assertIn("item1.ADR:;;123 Example St;;;;", output)

    def test_version_four_folds_offline_export_on_utf8_boundaries(self):
        note = "NOTE:" + "э🚀" * 60
        left = card("FN:One", note, version="4.0")
        right = card("FN:Two", "ADR:;;123 Example St;;;;", version="4.0")
        books = load_books([("a", left + right, 2)])
        output = merge_vcard(books, "a:1", "a:2", {"ADR": "right"})
        self.assertTrue(output.endswith(b"END:VCARD\r\n"))
        for line in output.split(b"\r\n"):
            self.assertLessEqual(len(line), 75)
            line.decode("utf-8")
        self.assertEqual(properties(output), ["VERSION:4.0", "FN:One", note, "ADR:;;123 Example St;;;;"])

    def test_requires_valid_formatted_name_and_distinct_targets(self):
        books = load_books([("a", card("N:West;Sasha;;;") + card("FN:Sasha West"), 2)])
        self.assertEqual(inventory(books)["cards"][0]["name"], "West Sasha")
        self.assertTrue(compare(books, "a:1", "a:2")["can_export"])
        for pair in (("a:1", "a:1"), ("a:1", "missing:1")):
            with self.assertRaises(InvalidExport):
                compare(books, *pair)
        with self.assertRaisesRegex(InvalidExport, "formatted name"):
            merge_vcard(books, "a:1", "a:2", {"NAME": "left"})
        self.assertIn("FN:Sasha West", properties(merge_vcard(books, "a:1", "a:2", {"NAME": "right"})))

    def test_large_shared_signal_does_not_expand_pairs(self):
        data = b"".join(card(f"FN:Person {i}", "TEL:+12025550100") for i in range(1250))
        books = load_books([("test", data, 1250)])
        groups = inventory(books)["evidence"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["kind"], "international_phone")
        self.assertEqual(len(groups[0]["cards"]), 1250)


if __name__ == "__main__":
    unittest.main()
