"""Targeted regressions for file boundaries. All inputs and transports are synthetic."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit/scripts"))
from icloud_contacts import ICloudContacts, ICloudError
from merge_cards import compare, load_books, merge_vcard
from review_fields import one_card
from review_server import ReviewSession
from test_icloud_contacts import BOOK, FakeBook


def sample(*fields, name="Example Row", uid="same-id"):
    rows = ("BEGIN:VCARD", "VERSION:3.0", "FN:" + name, "UID:" + uid, "TEL:+12025550123",
            "EMAIL:fixture@example.test", *fields, "END:VCARD", "")
    return "\r\n".join(rows).encode()


class ReviewSafety(unittest.TestCase):
    def test_matching_channels_must_not_preselect_another_books_notes(self):
        a, b = sample("NOTE:Desk"), sample("NOTE:Personal", "TITLE:Planner")
        session = ReviewSession("offline")
        snapshot = session.load([("a", a, 1), ("b", b, 1)])
        pair = dict(snapshot_id=snapshot["snapshot_id"], left_id="a:1", right_id="b:1")
        review = session.dispatch("/api/compare", pair)
        self.assertEqual(review["reason"], "likely")
        self.assertTrue(review["can_export"])
        self.assertNotIn("NOTE", review.get("suggested", {}))
        self.assertIn("NOTE", review["unresolved"])
        kept = session.dispatch("/api/export", dict(pair, choices={"TITLE": "right"}))
        self.assertIn(b"NOTE:Desk", kept)
        self.assertNotIn(b"Personal", kept)
        chosen = session.dispatch("/api/export", dict(pair, choices={"NOTE": "both"}))
        self.assertIn(br"NOTE:Desk\n\nPersonal", chosen)
        self.assertNotIn(b"UID:", chosen)

    def test_other_book_with_only_a_donor_note_requires_an_explicit_choice(self):
        session = ReviewSession("offline")
        snapshot = session.load([("one", sample(), 1), ("two", sample("NOTE:Private"), 1)])
        review = session.dispatch("/api/compare", dict(
            snapshot_id=snapshot["snapshot_id"], left_id="one:1", right_id="two:1"))
        self.assertNotIn("suggested", review)
        self.assertIn("NOTE", review["unresolved"])

    def test_orphan_annotations_cannot_vanish_or_attach_to_an_unrelated_number(self):
        for detail in ("X-ABLabel:Dispatch", "X-ABADR:us", "X-CONTACTS-SOURCE:Directory"):
            with self.subTest(kind=detail.partition(":")[0]):
                a = sample("item9.TEL:+12025550166", "item9.X-ABLabel:Home")
                b = sample("item9." + detail, uid="other")
                books = load_books([("one", a + b, 2)])
                pair = compare(books, "one:1", "one:2")
                self.assertFalse(pair["can_export"])
                self.assertTrue(any("unattached" in w for w in pair["warnings"]))
                with self.assertRaisesRegex(ValueError, "unattached"):
                    merge_vcard(books, "one:1", "one:2", {"TEL": "both"})
                independent = merge_vcard(books, "one:2", None, {"NAME": "left"})
                self.assertIn(("item9." + detail).encode(), independent)
                self.assertNotIn(b"Home", independent)

    def test_two_address_components_and_custom_fields_survive(self):
        a = sample("X-LEFT:Alpha", "item1.ADR:;;Sample St;East;;;US",
                   "item1.X-ABLabel:Old", "NOTE:A\u2028B\u2029C\u0085D")
        b = sample("X-RIGHT:Beta", "ITEM1.ADR:;;Sample St;West;;;US",
                   "ITEM1.X-ABLabel:New", "NOTE:Next", uid="second")
        session = ReviewSession("offline")
        snapshot = session.load([("one", a + b, 2)])
        pair = dict(snapshot_id=snapshot["snapshot_id"], left_id="one:1", right_id="one:2")
        review = session.dispatch("/api/compare", pair)
        self.assertEqual(review["suggested"]["NOTE"], "both")
        self.assertEqual(review["suggested"]["ADR"], "both")
        result = one_card(session.dispatch("/api/export", dict(pair, choices=review["suggested"])))
        self.assertEqual([p.value for p in result.fields["NOTE"]], ["A\u2028B\u2029C\u0085D" + r"\n\nNext"])
        self.assertEqual([result.fields[name][0].value for name in ("X-LEFT", "X-RIGHT")], ["Alpha", "Beta"])
        self.assertEqual([[p.value for p in group] for group in result.groups.values()],
                         [[";;Sample St;East;;;US", "Old"], [";;Sample St;West;;;US", "New"]])

    def test_matching_uid_from_a_file_is_not_enough_when_target_name_differs(self):
        session = ReviewSession("offline")
        session.cloud = Mock()
        session.cloud.resolve_uid.return_value = "local.vcf"
        session.cloud.read.return_value = (sample("TITLE:Before", name="Different Row"), '"v1"')
        session.cloud.prepare.return_value = {"id": "stub", "resource": "local.vcf"}
        left = one_card(sample("TITLE:Before"))
        for target in ({"mode": "update"}, {"mode": "update", "resource": "local.vcf"}):
            with self.assertRaisesRegex(ValueError, "name"):
                session.cloud_plan(target, left, sample("TITLE:After"), {"TITLE"})
        session.cloud.prepare.assert_not_called()

    def test_imported_uid_and_name_must_not_override_conflicting_channels(self):
        before = sample("TITLE:Before")
        other_phone = before.replace(b"+12025550123", b"+12025550124")
        for current in (other_phone, before.replace(b"fixture@", b"other@"),
                        other_phone.replace(b"fixture@", b"other@")):
            session = ReviewSession("offline")
            session.cloud = Mock()
            session.cloud.read.return_value = (current, '"v1"')
            session.cloud.prepare.return_value = {"id": "stub", "resource": "local.vcf"}
            # A file named "icloud" cannot pin a provider resource.
            session.load([("icloud", before, 1)])
            left = session.books.cards["icloud:1"]
            with self.assertRaisesRegex(ValueError, "phone|email"):
                session.cloud_plan({"mode": "update", "resource": "local.vcf"}, left,
                                   sample("TITLE:After"), {"TITLE"})
            session.cloud.prepare.assert_not_called()

    def test_imported_equivalent_channels_preserve_unrelated_server_fields(self):
        session = ReviewSession("offline")
        session.cloud = Mock()
        fresh = sample("TITLE:Before", "NOTE:Keep").replace(
            b"+12025550123", b"+1 (202) 555-0123").replace(b"@example.test", b"@EXAMPLE.test")
        session.cloud.read.return_value = (fresh, '"v2"')
        session.cloud.prepare.return_value = {"id": "stub", "resource": "local.vcf"}
        session.cloud_plan({"mode": "update", "resource": "local.vcf"}, one_card(sample("TITLE:Before")),
                           sample("TITLE:After"), {"TITLE"})
        prepared = session.cloud.prepare.call_args
        self.assertIn(b"NOTE:Keep", prepared.args[0])
        self.assertIn(b"TITLE:After", prepared.args[0])
        self.assertIn(b"TEL:+1 (202) 555-0123", prepared.args[0])
        self.assertEqual(prepared.kwargs, {"resource": "local.vcf", "expected_etag": '"v2"'})

    def test_lost_reply_then_external_change_blocks_retry_and_undo(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = FakeBook()
            book.edit("sample.vcf", sample("TITLE:Before"))
            adapter = ICloudContacts(BOOK, "fixture", "fixture", Path(tmp) / "state", book)
            token = adapter.prepare(sample("TITLE:After"), resource="sample.vcf", expected_etag='"v1"')["id"]
            book.slow = True
            with self.assertRaisesRegex(ICloudError, "Lost reply"):
                adapter.commit(token)
            newer = sample("TITLE:After", "NOTE:Added later")
            book.edit("sample.vcf", newer)
            for operation in (adapter.commit, adapter.rollback):
                with self.assertRaises(ICloudError):
                    operation(token)
            self.assertEqual(len(book.writes), 1)
            self.assertEqual(book.cards["sample.vcf"][0], newer)


if __name__ == "__main__":
    unittest.main()
