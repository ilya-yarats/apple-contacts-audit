"""Regression coverage for review evidence, provider identity and cloud draft readback."""

import base64
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit/scripts"))
from audit_vcards import display_text
from review_fields import apply_facts, diff, field_signature, one_card, reviewed_update, uid
from review_server import ReviewServer, public_sources


def card(*fields, version="3.0"):
    return ("\r\n".join(["BEGIN:VCARD", "VERSION:" + version, *fields, "END:VCARD", ""])).encode()


def fact(field="ORG", **kwargs):
    return dict({"id": "sample-fact", "field": field, "value": "Example, Ltd.",
                 "eligible": True, "checked_at": "2026-11-20",
                 "source_url": "https://www.wikidata.org/wiki/Special:PermanentLink/100#P108"}, **kwargs)


def no_photo(url):
    raise AssertionError("Unexpected request for a photo")


class FieldsTests(unittest.TestCase):
    def test_merge_updates_only_requested_field_preserving_live_uid_and_private_metadata(self):
        left = one_card(card("FN:A", "UID:aa", "REV:1", "item1.ADR:;;Old;;;;", "item1.X-ABLabel:Work"))
        live = card("FN:Updated on iPhone", "UID:aa", "REV:2", "X-ABUID:device-ref", "NOTE:New note",
                    "item1.ADR:;;Old;;;;", "item1.X-ABLabel:Work", "item2.EMAIL:a@example.test")
        wanted = card("FN:A", "UID:bb", "item2.ADR:;;New;;;;", "item2.X-ABLabel:Home")
        merged = one_card(reviewed_update(left, live, wanted, {"ADR"}))
        self.assertEqual(uid(merged), "aa")
        self.assertEqual(merged.name, "Updated on iPhone")
        lines = [prop.line for prop in merged.properties]
        for original in ["REV:2", "X-ABUID:device-ref", "NOTE:New note", "item2.EMAIL:a@example.test"]:
            self.assertIn(original, lines)
        address = field_signature(merged, "ADR")
        group = address[0].split(".")[0]
        self.assertNotEqual(group, "item2")
        self.assertEqual(address, [group + ".ADR:;;New;;;;", group + ".X-ABLabel:Home"])
        self.assertEqual([entry["field"] for entry in diff(one_card(live), merged)], ["ADR"])

    def test_aborts_if_target_uid_version_field_label_or_group_changed(self):
        old = ["FN:A", "UID:aa", "item1.TEL:+12025550101", "item1.X-ABLabel:Work"]
        left = one_card(card(*old))
        draft = card("FN:A", "TEL:+12025550102")
        for live in [card(*old, version="4.0"), card(*old, "UID:aa"),
                     card(old[0], "UID:bb", *old[2:]), card(*old[:2], "item1.TEL:+12025550103", old[3]),
                     card(*old[:3], "item1.X-ABLabel:Mobile"), card(*old, "item1.X-CUSTOM:Provider"),
                     card(*old, "CLIENTPIDMAP:1;urn:uuid:x")]:
            with self.subTest(live=live), self.assertRaises(ValueError):
                reviewed_update(left, live, draft, {"TEL"})

    def test_live_card_must_still_be_an_individual(self):
        old = ["FN:A", "UID:uid-one", "TITLE:Old"]
        with self.assertRaises(ValueError):
            reviewed_update(one_card(card(*old)), card(*old, "KIND:group"), card("FN:A", "TITLE:New"), {"TITLE"})

    def test_photo_credit_date_and_encoding_in_each_supported_version(self):
        photo = fact("PHOTO", value="https://upload.wikimedia.org/portrait.png", author="Alice Example",
                     license="CC BY 4.0", license_url="https://creativecommons.org/licenses/by/4.0/",
                     statement_url="https://www.wikidata.org/wiki/Q1#P18")
        data = b"fixture image"
        for version in ("3.0", "4.0"):
            with self.subTest(version=version):
                fetch = Mock(return_value=("image/png", data))
                applied = one_card(apply_facts(card("FN:A", "item1.PHOTO:old", "item1.X-ABLabel:Old label",
                                                      version=version), [photo], fetch))
                fetch.assert_called_once_with(photo["value"])
                lines = field_signature(applied, "PHOTO")
                expected = "PHOTO;ENCODING=b;TYPE=PNG:" if version == "3.0" else "PHOTO:data:image/png;base64,"
                self.assertTrue(lines[0].endswith(expected + base64.b64encode(data).decode()))
                source = next(prop for prop in applied.properties if prop.name == "X-CONTACTS-SOURCE")
                meta = json.loads(display_text(source.value))
                for key in ("source_url", "statement_url", "checked_at", "author", "license", "license_url"):
                    self.assertEqual(meta[key], photo[key])
                self.assertFalse(any(prop.name == "X-ABLABEL" for prop in applied.properties))

    def test_historical_competing_or_unrelated_fields_cannot_be_applied(self):
        source = card("FN:A", "ORG:Keep", "N:A;;;;")
        for facts in [[fact(eligible=False)], [fact(), fact(id="other")], [fact("FN")], [fact(value="A\nB")]]:
            with self.subTest(facts=facts), self.assertRaises(ValueError):
                apply_facts(source, facts, no_photo)


class ReviewIntegrationTests(unittest.TestCase):
    def setUp(self):
        # An empty configuration ensures the test cannot select a real account.
        with patch.dict("os.environ", {}, clear=True):
            self.server = ReviewServer(0, "", mode="connected")
        self.addCleanup(self.server.server_close)
        source = card("FN:Alex", "UID:left-uid", "ORG:Old")
        right = card("FN:Alex", "UID:other-account", "ADR:;;Right street;;;;")
        snapshot = self.server.dispatch("/api/sources", {"sources": [
            {"scope": scope, "vcard_base64": base64.b64encode(raw).decode(), "expected_count": 1}
            for scope, raw in [("home", source), ("work", right)]
        ]})
        self.pair = {"snapshot_id": snapshot["snapshot_id"], "left_id": "home:1", "right_id": None}

    def load_person(self):
        person = {"id": "Q1", "label": "Alex", "url": "https://www.wikidata.org/wiki/Q1"}
        with patch.object(public_sources, "search_people", return_value=[person]):
            self.server.dispatch("/api/public/search", {**self.pair, "query": "Alex"})
        with patch.object(public_sources, "get_evidence", return_value=[fact()]):
            self.server.dispatch("/api/public/person", {**self.pair, "person_id": "Q1"})

    def test_single_card_export_resume_and_credentialless_status(self):
        status = self.server.dispatch("/api/cloud/status", {})
        self.assertFalse(status["configured"])
        self.assertTrue(status["message"])
        self.load_person()
        req = {**self.pair, "choices": {"NAME": "left"}, "verified_person_id": "Q1", "fact_ids": ["sample-fact"]}
        self.assertEqual(self.server.dispatch("/api/draft", req)["changes"][0]["field"], "ORG")
        data = self.server.dispatch("/api/export", req)
        self.assertIn(b"FN:Alex\r\n", data)
        self.assertIn(b"ORG:Example\\, Ltd.", data)
        self.assertNotIn(b"UID:", data)
        saved = self.server.dispatch("/api/resume", {})
        self.assertEqual(saved["selection"]["fact_ids"], ["sample-fact"])
        self.assertIsNone(saved["selection"]["right_id"])
        self.assertEqual(saved["person"]["id"], "Q1")

    def test_fact_selection_requires_explicit_verification_for_current_profile(self):
        self.load_person()
        req = {**self.pair, "choices": {}, "fact_ids": ["sample-fact"]}
        for verified in (None, False, "Q2"):
            with self.assertRaisesRegex(ValueError, "independent evidence"):
                self.server.dispatch("/api/export", {**req, "verified_person_id": verified})

    def test_conflicting_wikidata_link_blocks_fetch(self):
        loaded = self.server.load([("home", card("FN:Alex", "URL:https://www.wikidata.org/wiki/Q2"), 1)])
        self.pair["snapshot_id"] = loaded["snapshot_id"]
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.load_person()

    def test_new_query_invalidates_old_identity_and_fact_even_after_failed_search(self):
        self.load_person()
        with patch.object(public_sources, "search_people", side_effect=ValueError("offline")), self.assertRaises(ValueError):
            self.server.dispatch("/api/public/search", {**self.pair, "query": "Another Alex"})
        with self.assertRaises(ValueError):
            self.server.dispatch("/api/public/person", {**self.pair, "person_id": "Q1"})
        with self.assertRaises(ValueError):
            self.server.dispatch("/api/export", {**self.pair, "choices": {}, "fact_ids": ["sample-fact"]})

    def test_searching_again_invalidates_uncommitted_cloud_plan(self):
        self.load_person()
        self.server.cloud = Mock()
        self.server.cloud.commit.return_value = {"receipt": "unexpected", "resource": "entry.vcf"}
        self.server.cloud.prepare.return_value = {"id": "old-plan", "resource": "entry.vcf", "mode": "create"}
        self.server.dispatch("/api/cloud/prepare", {**self.pair, "mode": "create", "choices": {}, "verified_person_id": "Q1", "fact_ids": ["sample-fact"]})
        with patch.object(public_sources, "search_people", return_value=[]):
            self.server.dispatch("/api/public/search", {**self.pair, "query": "Another Alex"})
        with self.assertRaises(ValueError):
            self.server.dispatch("/api/cloud/apply", {**self.pair, "plan_id": "old-plan"})
        self.server.cloud.commit.assert_not_called()

    def test_cross_provider_pair_never_updates_other_account_by_matching_name(self):
        self.server.cloud = Mock()
        self.server.cloud.read.return_value = (card("FN:Alex", "UID:other-account", "ORG:Old"), '"etag"')
        req = {**self.pair, "right_id": "work:1", "choices": {"ADR": "right"}, "mode": "update", "resource": "other.vcf"}
        with self.assertRaisesRegex(ValueError, "UID"):
            self.server.dispatch("/api/cloud/prepare", req)
        self.server.cloud.prepare.assert_not_called()
        self.server.cloud.read.return_value = (card("FN:Alex", "UID:left-uid", "NOTE:Keep"), '"etag"')
        self.server.cloud.prepare.return_value = {"id": "valid", "mode": "update", "resource": "entry.vcf"}
        self.server.cloud.resolve_uid.return_value = "entry.vcf"
        req.pop("resource")
        plan = self.server.dispatch("/api/cloud/prepare", req)
        self.server.cloud.resolve_uid.assert_called_once_with("left-uid")
        args, kwargs = self.server.cloud.prepare.call_args
        self.assertIn(b"NOTE:Keep", args[0])
        self.assertIn(b"ADR:;;Right street;;;;", args[0])
        self.assertEqual(kwargs, {"resource": "entry.vcf", "expected_etag": '"etag"'})
        self.assertEqual([item["field"] for item in plan["changes"]], ["ADR"])

    def test_cloud_loaded_contact_pins_update_to_the_read_resource(self):
        live = card("FN:Alex", "UID:provider-uid", "TITLE:Old title", "NOTE:Keep")
        incoming = card("FN:Other", "TITLE:Reviewed title")
        cloud = self.server.cloud = Mock()
        cloud.find_contact.return_value = ("verified.vcf", live, '"first"')
        loaded = self.server.dispatch("/api/cloud/load", {
            "name": "Alex", "incoming": {"scope": "incoming", "vcard_base64": base64.b64encode(incoming).decode()},
        })
        cloud.find_contact.assert_called_once_with("Alex")
        self.assertEqual(loaded["live_card_id"], "icloud:1")
        self.assertEqual(self.server.dispatch("/api/resume", {})["snapshot"]["live_card_id"], "icloud:1")
        cloud.read.return_value = (live, '"current"')
        cloud.prepare.return_value = {"id": "ok", "resource": "verified.vcf"}
        review = {"snapshot_id": loaded["snapshot_id"], "left_id": "icloud:1", "right_id": "incoming:1",
                  "choices": {"TITLE": "right"}, "mode": "update"}
        with self.assertRaisesRegex(ValueError, "on the left"):
            self.server.dispatch("/api/cloud/prepare", {
                **review, "left_id": "incoming:1", "right_id": "icloud:1",
            })
        with self.assertRaisesRegex(ValueError, "resource differs"):
            self.server.dispatch("/api/cloud/prepare", {**review, "resource": "different.vcf"})
        cloud.read.assert_not_called()
        plan = self.server.dispatch("/api/cloud/prepare", review)
        self.assertEqual(plan["changes"], [{"field": "TITLE", "before": ["TITLE: Old title"],
                                            "after": ["TITLE: Reviewed title"]}])
        cloud.read.assert_called_once_with("verified.vcf")
        cloud.resolve_uid.assert_not_called()
        args, params = cloud.prepare.call_args
        self.assertIn(b"NOTE:Keep", args[0])
        self.assertEqual(params, {"resource": "verified.vcf", "expected_etag": '"current"'})
        self.server.dispatch("/api/cloud/disconnect", {})
        self.assertEqual(self.server.dispatch("/api/resume", {}), {})


if __name__ == "__main__":
    unittest.main()
