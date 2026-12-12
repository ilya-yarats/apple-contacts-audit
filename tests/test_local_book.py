"""Only generated input, in-memory sessions and private temporary output paths."""

from hashlib import sha256
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit/scripts"))
from review_server import ApiError, ReviewSession
from audit_vcards import parse_cards
from test_contacts_mcp import SCRIPTS, StdioClient


def card(name, *lines):
    return "\r\n".join(("BEGIN:VCARD", "VERSION:3.0", "FN:" + name, *lines, "END:VCARD", "")).encode()


A = card("One", "UID:a", "REV:20260901T120000Z", "item1.TEL:+12025550123", "item1.X-ABLabel:Work",
         "NOTE:One", "PHOTO;ENCODING=b;TYPE=PNG:YWJj", "X-LEFT:keep")
B = card("Other", "UID:b", "item1.TEL:+12025550124", "item1.X-ABLabel:Home", "NOTE:Two", "X-RIGHT:extra")
OTHER = card("Untouched", "ITEM1.X-CUSTOM:unchanged", "NOTE:Multi", " line").replace(b"\r\n", b"\n")
GROUP = card("Group", "KIND:group", "MEMBER:urn:uuid:b", "X-TEST:keep")
CHOICES = {"TEL": "both", "NOTE": "both", "X-RIGHT": "right"}


class FileCopies(unittest.TestCase):
    def setUp(self):
        self.s = ReviewSession("offline")

    def plan(self, raw, choices=CHOICES, left=1, right=2):
        self.s.load([("src", raw, None)])
        return self.s.dispatch("/api/book/plan", dict(snapshot_id=self.s.snapshot_id, left_id=f"src:{left}",
                               right_id=f"src:{right}", choices=choices))

    def act(self, plan, op="apply", confirmed=True):
        return self.s.dispatch("/api/book/" + op, dict(snapshot_id=self.s.snapshot_id, id=plan["id"],
                                                      confirmed=confirmed))

    def export(self):
        return self.s.dispatch("/api/book/export", {"snapshot_id": self.s.snapshot_id})

    def test_reverse_order_with_groups_and_byte_exact_undo(self):
        before = b"\xef\xbb\xbf\n" + B + OTHER + A + GROUP
        plan = self.plan(before, left=3, right=1)
        self.assertEqual(plan["omitted"], {"left": [], "right": ["NAME"]})
        self.assertEqual(plan["groups"], ["Group"])
        self.assertEqual(self.export(), before)
        with self.assertRaises(ValueError):
            self.act(plan, confirmed=False)
        applied = self.act(plan)
        after = self.export()
        self.assertEqual(applied["left_id"], "src:2")
        self.assertTrue(after.startswith(b"\xef\xbb\xbf\n" + OTHER))
        self.assertIn(b"UID:a", after)
        self.assertIn(b"REV:20260901T120000Z", after)
        self.assertIn(b"MEMBER:urn:uuid:a", after)
        self.assertIn(b"PHOTO;ENCODING=b;TYPE=PNG:YWJj", after)
        self.assertIn(br"NOTE:One\n\nTwo", after)
        self.assertIn(b"X-LEFT:keep", after)
        self.assertIn(b"X-RIGHT:extra", after)
        self.assertEqual(after.count(b".X-ABLabel:"), 2)
        self.assertEqual(sha256(after).hexdigest(), plan["after_sha256"])
        self.assertEqual(len(list(parse_cards(after))), 3)
        with self.assertRaises(ValueError):
            self.act(plan)
        self.assertEqual(self.export(), after)
        self.act(plan, "undo")
        self.assertEqual(self.export(), before)
        with self.assertRaises(ValueError):
            self.act(plan, "undo")

    def test_multiple_merges_without_uid_undo_in_reverse_order(self):
        original = card("First") + card("Second") + card("Third") + card("Fourth")
        first = self.plan(original, {"NAME": "left"})
        self.act(first)
        intermediate = self.export()
        second = self.s.dispatch("/api/book/plan", dict(snapshot_id=self.s.snapshot_id, left_id="src:3",
                                 right_id="src:1", choices={"NAME":"right"}))
        self.act(second)
        with self.assertRaises(ValueError):
            self.act(first, "undo")
        self.act(second, "undo")
        self.assertEqual(self.export(), intermediate)
        self.act(first, "undo")
        self.assertEqual(self.export(), original)

    def test_block_ambiguous_and_cross_book_operations(self):
        for raw in (A + B.replace(b"UID:b", b"UID:a"), A + B + card("Person", "RELATED:urn:uuid:b"),
                    A + B + card("Group", "KIND:group", "MEMBER:b", "MEMBER:urn:uuid:b"),
                    A + B.replace(b"UID:b", b"UID:b\r\nX-ABUID:extra") + GROUP.replace(b":uuid:b", b":uuid:extra"),
                    A + B.replace(b"UID:b\r\n", b"") + GROUP):
            with self.assertRaises(ValueError):
                self.plan(raw)
            self.assertEqual(self.export(), raw)
        self.s.load([("a", A, 1), ("b", B, 1)])
        with self.assertRaises(ValueError):
            self.export()
        self.s = ReviewSession("demo")
        with self.assertRaises(ValueError):
            self.export()

    def test_group_uri_and_omissions(self):
        plan = self.plan(A + B.replace(b"UID:b", b"UID:urn:uuid:b") + GROUP, {"NAME": "left"})
        self.assertIn("NOTE", plan["omitted"]["right"])
        self.assertIn("TEL", plan["omitted"]["right"])
        self.act(plan)
        self.assertIn(b"MEMBER:urn:uuid:a", self.export())

    def test_stale_after_change_of_draft_pair_or_import(self):
        raw = A + B + OTHER
        for path in ("draft", "compare"):
            plan = self.plan(raw)
            self.s.dispatch("/api/" + path, dict(snapshot_id=self.s.snapshot_id, left_id="src:1",
                            right_id="src:2" if path == "draft" else "src:3", choices={"NAME": "left"}))
            with self.assertRaises(ValueError):
                self.act(plan)
        plan = self.plan(raw)
        snap = self.s.snapshot_id
        self.s.load([("src", raw, 3)])
        with self.assertRaises(ApiError):
            self.s.dispatch("/api/book/apply", dict(id=plan["id"], snapshot_id=snap, confirmed=True))
        with self.assertRaises(ValueError):
            self.act(plan)
        self.assertEqual(self.export(), raw)


class BookRoundTrip(StdioClient):
    def check_book_round_trip(self, script):
        self.start_client(script)
        self.initialize()
        original = A + B + OTHER
        self.source.write_bytes(original)
        loaded = self.call("contacts_open", {"sources": [{"scope": "test", "path": str(self.source)}]})
        pair = dict(snapshot_id=loaded["snapshot_id"], left_id="test:1", right_id="test:2")
        self.call("contacts_compare", pair)
        plan = self.call("contacts_book_plan", dict(pair, choices=CHOICES))
        action = dict(snapshot_id=pair["snapshot_id"], id=plan["id"], confirmed=True)
        self.call("contacts_book_apply", dict(action, confirmed=False), True)
        applied = self.call("contacts_book_apply", action)
        self.assertEqual(applied["steps"], 1)
        self.call("contacts_book_apply", action, True)
        original_path = dict(snapshot_id=applied["snapshot_id"], path=str(self.source))
        self.call("contacts_book_export", original_path, True)
        out = self.dir / "copy.vcf"
        self.call("contacts_book_export", dict(original_path, path=str(out)))
        self.assertEqual(os.stat(out).st_mode & 0o777, 0o600)
        self.assertEqual(sha256(out.read_bytes()).hexdigest(), plan["after_sha256"])
        restored = self.call("contacts_book_undo", dict(action, snapshot_id=applied["snapshot_id"]))
        reverse = self.dir / "restored.vcf"
        self.call("contacts_book_export", dict(snapshot_id=restored["snapshot_id"], path=str(reverse)))
        self.assertEqual(reverse.read_bytes(), original)
        self.assertEqual(self.source.read_bytes(), original)


class FileMcp(BookRoundTrip, unittest.TestCase):
    def test_merge_export_and_undo_via_stdio(self):
        self.check_book_round_trip(SCRIPTS / "contacts_mcp.py")
