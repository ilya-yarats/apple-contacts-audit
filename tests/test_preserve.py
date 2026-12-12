"""Synthetic-only checks for the review, composition and reversible exercise."""

from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit/scripts"
sys.path.insert(0, str(SCRIPTS))

from audit_vcards import display_text
from contacts_mcp import ContactTools
from merge_cards import compare, load_books, merge_vcard
from review_fields import one_card, uid
from review_queue import pair_reason, preserving_choices, queues
from review_server import ReviewServer, public_sources
from trial_book import SAMPLE, demo_facts, PROFILE
from test_icloud_contacts import FakeBook, BOOK, ICloudContacts, ICloudError
from test_merge_cards import card


def book(*records):
    return load_books([("demo", b"".join(records), len(records))])


def props(record, name):
    return [p.value for p in record.properties if p.name == name]


def index(books):
    return {uid(c): [p.line for p in c.properties] for c in books.cards.values()}


A, B = "demo:1", "demo:2"


class Composition(unittest.TestCase):
    def test_both_notes_round_trip_unicode_folding_and_reimport(self):
        first = r"Согласовать\, уточнить\; ответить.\nВторая строка." + " 💬" * 70
        second = r"Код \\n и <svg>."
        a = card("FN:Dev", "NOTE:" + first, "X-FOO:unchanged")
        b = card("FN:Dev", "NOTE:" + second)
        choices = {"NOTE": "both"}
        merged = merge_vcard(book(a, b), A, B, choices)
        self.assertEqual(props(one_card(merged), "NOTE"), [first + r"\n\n" + second])
        self.assertEqual(props(one_card(merged), "X-FOO"), ["unchanged"])
        self.assertEqual(merge_vcard(book(merged, b), A, B, choices), merged)
        self.assertEqual(props(one_card(merge_vcard(book(a, a), A, B, choices)), "NOTE"), [first])

    def test_literal_newline_escape_is_not_a_paragraph_boundary(self):
        a, b = card("FN:A", r"NOTE:Left\\n\nright"), card("FN:B", "NOTE:right")
        result = one_card(merge_vcard(book(a, b), A, B, {"NOTE": "both"}))
        self.assertEqual(props(result, "NOTE"), [r"Left\\n\nright\n\nright"])

    def test_metadata_conflict_blocks_preset_and_keeps_typed_notes_separate(self):
        a = card("FN:User", "NOTE;LANGUAGE=en:Hello", "item1.ADR:;;street;;;;", "item1.X-ABADR:us")
        b = card("FN:User", "NOTE;LANGUAGE=fr:Bonjour", "item1.ADR:;;street;;;;", "item1.X-ABADR:ca")
        books = book(a, b)
        fields = compare(books, A, B)["fields"]
        choices, conflicts = preserving_choices(fields)
        self.assertEqual(conflicts, ["NOTE"])
        self.assertEqual(choices["ADR"], "both")
        result = one_card(merge_vcard(books, A, B, choices))
        self.assertEqual(props(result, "X-ABADR"), ["us", "ca"])
        self.assertEqual([p.line for p in result.fields["NOTE"]], ["NOTE;LANGUAGE=en:Hello"])
        with self.assertRaises(ValueError):
            merge_vcard(books, A, B, {"NOTE": "both"})

    def test_distinct_labels_extensions_and_local_numbers_are_not_collapsed(self):
        a = card("FN:One", "item1.TEL:+1 202 555 0100", "item1.X-ABLabel:Desk",
                 "TEL:+1 202 555 0198;ext=2", "TEL:555 0101")
        b = card("FN:Two", "item1.TEL:+12025550100", "item1.X-ABLabel:Reception",
                 "TEL:+12025550198;ext=3", "TEL:5550101")
        merged = one_card(merge_vcard(book(a, b), A, B, {"TEL": "both"}))
        self.assertEqual(len(props(merged, "TEL")), 6)
        self.assertEqual(props(merged, "X-ABLABEL"), ["Desk", "Reception"])

    def test_shared_signal_does_not_promote_identity_or_enumerate_a_group(self):
        records = [card("FN:User", "TEL:+12025550100", "EMAIL:same@example.test", "NOTE:" + str(i))
                   for i in range(2)]
        books = book(*records, *(card(f"FN:Other {i}", "TEL:+12025550100") for i in range(1250)))
        matches = queues(books)["matches"]
        self.assertEqual(len(matches), 2)
        self.assertEqual(matches[0]["reason"], "shared_email")
        self.assertEqual(pair_reason(books, A, B), matches[0]["reason"])
        self.assertEqual(len(matches[1]["ids"]), 1252)
        self.assertEqual(matches[1]["reason"], "group")
        self.assertEqual(pair_reason(books, A, "demo:3"), "group")

    def test_public_link_is_exact_and_names_alone_do_not_offer_facts(self):
        records = book(card("FN:Ори Маяк"), card("FN:Ори Маяк", "URL:" + PROFILE + ".example"),
                       card("FN:Other", "URL:" + PROFILE),
                       card("FN:User", "URL:https://www.wikidata.org/wiki/Q123"),
                       card("FN:User 2", "URL:https://www.wikidata.org.example.test/wiki/Q123"))
        self.assertEqual([e["ids"] for e in queues(records)["enrich"]], [["demo:4"]])
        self.assertFalse(any(demo_facts(c) for c in records.cards.values()))


class Rehearsal(unittest.TestCase):
    def setUp(self):
        with patch.object(ICloudContacts, "from_env", side_effect=AssertionError("ambient credentials")):
            self.server = ReviewServer(0, "", mode="demo")
        self.addCleanup(self.server.server_close)
        self.call = self.server.dispatch
        self.pair = {"left_id": A, "right_id": B, "snapshot_id": self.server.snapshot_id}
        self.review = self.call("/api/compare", self.pair)
        self.choice = {**self.pair, "choices": self.review["suggested"]}

    def plan(self):
        return self.call("/api/demo/plan", self.choice)

    def test_three_lists_and_no_delete_or_automatic_merge_of_ambiguous_cards(self):
        lists = self.server.snapshot()["queues"]
        self.assertEqual([m["reason"] for m in lists["matches"]],
                         ["likely", "same_data", "shared_phone", "namesakes"])
        self.assertEqual(lists["unnamed"][0]["ids"], ["demo:9"])
        self.assertIn("NOTE", lists["unnamed"][0]["details"])
        self.assertEqual(lists["enrich"][0]["ids"], ["demo:10"])
        for pair in lists["matches"][2:]:
            a, b = pair["ids"]
            req = {**self.pair, "left_id": a, "right_id": b}
            self.assertNotIn("suggested", self.call("/api/compare", req))
            with self.assertRaises(ValueError):
                self.call("/api/demo/plan", {**req, "choices": {"NAME": "left"}})
        self.assertFalse(self.call("/api/compare", {**self.pair, "left_id": "demo:9",
                                                   "right_id": None})["can_export"])
        self.assertEqual(self.server.trial.raw, SAMPLE.read_bytes())

    def test_rehearse_preserves_both_and_restores_all_records_exactly(self):
        before = index(self.server.books)
        raw = SAMPLE.read_bytes()
        a, b = [uid(self.server.books.cards[k]) for k in (A, B)]
        plan = self.plan()
        self.assertEqual(plan["groups"], ["Студия"])
        self.assertEqual(plan["before_sha256"], sha256(raw).hexdigest())
        self.assertIn({"header": "UID", "value": a}, plan["retained"])
        request = {"id": plan["id"], "confirmed": True}
        self.assertTrue(self.call("/api/demo/apply", request)["changed"])
        self.assertFalse(self.call("/api/demo/apply", request)["changed"])
        self.assertEqual(plan["after_sha256"], sha256(self.server.trial.raw).hexdigest())
        after = index(self.server.books)
        self.assertEqual(set(after), set(before) - {b})
        for key in before.keys() - {a, b, "art"}:
            self.assertEqual(before[key], after[key])
        self.assertEqual([line.replace(b, a) for line in before["art"] if "MEMBER" in line],
                         [line for line in after["art"] if "MEMBER" in line])
        self.assertEqual([s for s in after["art"] if "MEMBER" not in s],
                         [s for s in before["art"] if "MEMBER" not in s])
        self.assertEqual([s for s in before[a] if s.startswith("PHOTO")],
                         [s for s in after[a] if s.startswith("PHOTO")])
        result = self.server.books.cards[A]
        self.assertEqual(props(result, "TEL"), ["+1 (202) 555-0100", "+1 202 555 0101", "+1 202 555 0102;ext=42"])
        self.assertEqual(props(result, "EMAIL"), ["leaf@example.test", "studio@example.test"])
        self.assertEqual(props(result, "CATEGORIES"), ["Клуб", "Студия"])
        self.assertEqual(props(result, "X-ABLABEL"), ["Личный", "Студия"])
        self.assertIn("item3.X-ABLabel:Студия", after[a])
        self.assertIn("item3.TEL;TYPE=WORK:+1 202 555 0102;ext=42", after[a])
        for prop in ["X-LOCAL-REF:A-17", "X-STUDIO-CODE:V-09", "ADR;TYPE=WORK:;;Аллея 3;Город;;;"]:
            self.assertIn(prop, after[a])
        self.assertEqual(display_text(props(result, "NOTE")[0]),
                         "Звонить после 12.\nНе в пятницу.\n\nВстреча в среду, зал 3.")
        with self.assertRaises(ValueError):
            self.call("/api/demo/undo", {"id": plan["id"]})
        self.assertTrue(self.call("/api/demo/undo", request)["changed"])
        self.assertFalse(self.call("/api/demo/undo", request)["changed"])
        self.assertEqual(self.server.trial.raw, raw)
        self.assertEqual(index(self.server.books), before)
        with self.assertRaises(ValueError):
            self.call("/api/demo/apply", request)

    def test_stale_unconfirmed_and_superseded_actions_are_rejected(self):
        plan = self.plan()
        request = {"id": plan["id"], "confirmed": True}
        for value in (None, 1, "true", False):
            with self.assertRaises(ValueError):
                self.call("/api/demo/apply", {**request, "confirmed": value})
        self.call("/api/draft", self.choice)
        with self.assertRaises(ValueError):
            self.call("/api/demo/apply", request)
        request["id"] = self.plan()["id"]
        self.server.trial.raw += b"\n"
        with self.assertRaises(ValueError):
            self.call("/api/demo/apply", request)
        self.server.trial.raw = SAMPLE.read_bytes()
        request["id"] = self.plan()["id"]
        self.call("/api/demo/apply", request)
        self.server.trial.raw += b"\n"
        with self.assertRaises(ValueError):
            self.call("/api/demo/undo", request)

    def test_identical_pair_rehearsal_preserves_group_and_original_pair(self):
        before = SAMPLE.read_bytes()
        pair = {**self.pair, "left_id": "demo:3", "right_id": "demo:4"}
        fields = self.call("/api/compare", pair)
        plan = self.call("/api/demo/plan", {**pair, "choices": fields["suggested"]})
        self.assertEqual(plan["groups"], [])
        request = {"id": plan["id"], "confirmed": True}
        self.call("/api/demo/apply", request)
        self.assertEqual(props(self.server.books.cards["demo:3"], "NOTE"), ["Один текст"])
        self.call("/api/demo/undo", request)
        self.assertEqual(self.server.trial.raw, before)

    def test_resume_follows_the_applied_pair_through_reload_retry_and_undo(self):
        pair = {**self.pair, "left_id": "demo:3", "right_id": "demo:4"}
        fields = self.call("/api/compare", pair)
        plan = self.call("/api/demo/plan", {**pair, "choices": fields["suggested"]})
        request = {"id": plan["id"], "confirmed": True}
        for action, right in (("apply", None), ("undo", "demo:4")):
            for changed in (True, False):
                result = self.call("/api/demo/" + action, request)
                self.assertEqual(result["changed"], changed)
                self.assertEqual(result["snapshot"]["undo_card"], "demo:3" if action == "apply" else None)
                self.assertEqual((result["left_id"], result["right_id"]), ("demo:3", right))
                current = {"left_id": "demo:3", "right_id": right, "snapshot_id": self.server.snapshot_id}
                self.call("/api/compare", current)
                saved = self.call("/api/resume", {})["selection"]
                self.assertEqual((saved["left_id"], saved["right_id"]), ("demo:3", right))

    def test_incomplete_plan_cannot_consume_donor(self):
        for field in ("NOTE", "X-STUDIO-CODE", "TEL", "EMAIL", "CATEGORIES"):
            with self.assertRaises(ValueError):
                self.call("/api/demo/plan", {**self.pair, "choices": {**self.choice["choices"], field: "left"}})
        self.assertEqual(self.server.trial.raw, SAMPLE.read_bytes())

    def test_demo_and_default_block_external_actions(self):
        with patch.object(ICloudContacts, "from_env", side_effect=AssertionError("ambient credentials")), \
                ReviewServer(0, "") as default:
            for server in (self.server, default):
                self.assertFalse(server.dispatch("/api/cloud/status", {})["configured"])
                for path in ("public/search", "public/person", "cloud/books", "cloud/connect", "cloud/load",
                             "cloud/prepare", "cloud/apply", "cloud/undo", "delete"):
                    with self.assertRaises(ValueError):
                        server.dispatch("/api/" + path, self.pair)
            with self.assertRaises(ValueError):
                self.call("/api/sources", {})
            with self.assertRaises(ValueError):
                default.dispatch("/api/demo/apply", {"id": "demo", "confirmed": True})

    def test_profile_facts_are_bound_to_one_card_and_opt_in_per_field(self):
        pair = {**self.pair, "left_id": "demo:10", "right_id": None}
        facts = self.call("/api/compare", pair)["demo_facts"]
        self.assertEqual(len(facts), 3)
        self.assertEqual({f["source_url"] for f in facts}, {PROFILE})
        with patch.object(public_sources, "fetch_photo", side_effect=AssertionError("external request")):
            out = self.call("/api/export", {**pair, "choices": {}, "fact_ids": ["job"]})
            record = one_card(out)
            self.assertEqual(props(record, "TITLE"), ["Куратор выставок"])
            self.assertFalse(props(record, "PHOTO") or props(record, "ORG"))
            source = json.loads(display_text(props(record, "X-CONTACTS-SOURCE")[0]))
            self.assertEqual((source["checked_at"], source["source_url"]), ("2026-12-12", PROFILE))
            with self.assertRaises(ValueError):
                self.call("/api/export", {**self.choice, "fact_ids": ["portrait"]})

    def test_fake_carddav_readback_and_conditional_recovery_with_combined_note(self):
        remote = FakeBook()
        original = SAMPLE.read_bytes().split(b"END:VCARD\n")[0] + b"END:VCARD\n"
        remote.edit("a.vcf", original)
        with tempfile.TemporaryDirectory() as root, patch.object(ICloudContacts, "from_env", side_effect=ICloudContacts), \
                ReviewServer(0, "", mode="connected") as connected:
            connected.cloud = ICloudContacts(BOOK, "sample", "sample", Path(root) / "test", remote)
            snapshot = connected.load([("demo", SAMPLE.read_bytes(), 12)])
            args = {**self.choice, "snapshot_id": snapshot["snapshot_id"], "mode": "update", "resource": "a.vcf"}
            plan = connected.dispatch("/api/cloud/prepare", args)
            request = {"snapshot_id": snapshot["snapshot_id"], "plan_id": plan["plan_id"]}
            saved = connected.dispatch("/api/cloud/apply", request)
            self.assertEqual(saved["status"], "verified")
            connected.dispatch("/api/cloud/apply", request)
            self.assertEqual(len(remote.writes), 1)
            record = one_card(remote.cards["a.vcf"][0])
            self.assertEqual(len(props(record, "TEL")), 3)
            self.assertEqual(props(record, "NOTE"), props(one_card(self.call("/api/export", self.choice)), "NOTE"))
            self.assertEqual(props(record, "PHOTO"), props(one_card(original), "PHOTO"))
            self.assertEqual(props(record, "UID"), props(one_card(original), "UID"))
            self.assertTrue(connected.cloud.status()["configured"])
            undo = {"snapshot_id": snapshot["snapshot_id"], "receipt_id": saved["receipt_id"]}
            self.assertEqual(connected.dispatch("/api/cloud/undo", undo)["status"], "rolled_back")
            self.assertEqual(remote.cards["a.vcf"][0], original)
            self.assertEqual([entry[0] for entry in remote.writes], ["PUT", "PUT"])
            self.assertTrue(all("If-Match" in entry[2] for entry in remote.writes))
            refreshed = connected.dispatch("/api/cloud/prepare", {**args, "choices": {"NOTE": "both"}})
            remote.edit("a.vcf", original.replace(b"A-17", b"A-18"))
            with self.assertRaises(ICloudError):
                connected.dispatch("/api/cloud/apply", {**request, "plan_id": refreshed["plan_id"]})
            self.assertEqual(len(remote.writes), 2)

    def test_mcp_minimal_queues_and_draft(self):
        tools = ContactTools()
        self.addCleanup(tools.close)
        snap = tools.call("contacts_open", {"sources": [{"scope": "demo", "path": str(SAMPLE.resolve())}]})
        args = {"snapshot_id": snap["snapshot_id"]}
        lists = tools.call("contacts_queues", args)
        self.assertEqual(len(lists["matches"]), 4)
        self.assertNotIn("Мира", str(lists))
        self.assertNotIn("example.test", str(lists))
        draft = tools.call("contacts_draft", {**self.choice, **args})
        self.assertEqual(sum(item["header"] == "NOTE" for item in draft["retained"]), 1)
        self.assertEqual(len(next(r for r in draft["changes"] if r["field"] == "TEL")["after"]), 3)
