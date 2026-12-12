import base64
import datetime as dt
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit/scripts"))
import public_sources as public


def snak(value):
    return {"snaktype": "value", "datavalue": {"value": value}}


def item(qid, **extra):
    return dict({"rank": "normal", "mainsnak": snak({"id": qid})}, **extra)


def label(text):
    return {"labels": {"en": {"value": text}}}


PHOTO_URL = "https://thumb.wikimedia.org/wikipedia/commons/thumb/b/bb/Test.png/330px-Test.png"


class PublicSourcesTests(unittest.TestCase):
    def test_search_is_scoped_to_humans_and_preserves_homonyms(self):
        pages = {"query": {"pages": [{"index": 2, "title": "Q2"}, {"index": 1, "title": "Q1"}]}}
        with patch.object(public, "_api", return_value=pages) as query, patch.object(
            public, "_entities", return_value={"Q1": label("Alex Example"), "Q2": label("Alex Example")}
        ):
            rows = public.search_people("Alex Example")
        self.assertEqual([row["id"] for row in rows], ["Q1", "Q2"])
        self.assertEqual(query.call_args.kwargs["gsrsearch"], "Alex Example haswbstatement:P31=Q5")

    def test_reject_private_identifiers_and_operator_or_url_before_request(self):
        with patch.object(public, "_read") as network:
            for value in ["x", {"name": "Someone"}, "+1 555 555 0123", "example@example.org",
                          "X haswbstatement:P31", "https://example.org", "Alex\nExample", " " * 30]:
                with self.subTest(value=value), self.assertRaises(public.PublicSourceError):
                    public.search_people(value)
            with self.assertRaises(public.PublicSourceError):
                public.get_evidence("Q5|Q9")
            network.assert_not_called()

    def test_evidence_includes_revision_and_distinguishes_history_role_and_employer(self):
        ended = {"P582": [snak({"time": "+2008-00-00T00:00:00Z", "precision": 9})]}
        history = item("Q2", qualifiers=ended)
        claims = {"P31": [item("Q5")], "P108": [item("Q1"), history, history], "P39": [item("Q3")],
                  "P106": [item("Q4"), item("Q6", rank="deprecated")]}
        person = {"Q10": {"lastrevid": 12345, "claims": claims}}
        labels = {qid: label(text) for qid, text in (
            ("Q1", "Acme"), ("Q2", "Old employer"), ("Q3", "Mayor"), ("Q4", "Artist"))}
        with patch.object(public, "_entities", side_effect=[person, labels]):
            rows = public.get_evidence("Q10")
        by_value = {row["value"]: row for row in rows}
        self.assertEqual(len(rows), 4)
        self.assertEqual(by_value["Acme"]["field"], "ORG")
        self.assertEqual(by_value["Mayor"]["field"], "TITLE")
        self.assertEqual(by_value["Artist"]["field"], "ROLE")
        self.assertIn("Special:PermanentLink/12345#P108", by_value["Acme"]["source_url"])
        self.assertEqual(by_value["Acme"]["checked_at"], dt.datetime.now(dt.timezone.utc).date().isoformat())
        self.assertFalse(by_value["Old employer"]["eligible"])
        self.assertIn("2008", by_value["Old employer"]["detail"])
        self.assertTrue(by_value["Acme"]["eligible"])

    def test_unknown_and_future_periods_and_deceased(self):
        date = dt.date(2026, 11, 20)
        for qualifiers in [{"P582": [{"snaktype": "somevalue"}]}, {"P585": []},
                           {"P580": [snak({"time": "+2027-00-00T00:00:00Z", "precision": 9})]}]:
            self.assertFalse(public._when({"qualifiers": qualifiers}, False, date)[0])
        self.assertFalse(public._when({}, True, date)[0])

    def test_refuse_ambiguous_nonhuman_source(self):
        with patch.object(public, "_entities", return_value={"Q10": {"claims": {"P31": [item("Q11")]}}}):
            with self.assertRaises(public.PublicSourceError):
                public.get_evidence("Q10")

    def test_photo_uses_commons_page_plain_credits_and_strips_analytics(self):
        info = {"mime": "image/png", "thumburl": PHOTO_URL + "?utm_campaign=imageinfo", "extmetadata": {
            "Artist": {"value": '<a href="https://example.org">A. Example</a>'},
            "LicenseShortName": {"value": "CC BY 4.0"},
            "LicenseUrl": {"value": "https://creativecommons.org/licenses/by/4.0/"}}}
        with patch.object(public, "_api", return_value={"query": {"pages": [{"imageinfo": [info]}]}}):
            row = public._photo("Test.png", "https://www.wikidata.org/wiki/Q9#P18")
            del info["extmetadata"]["Artist"]
            self.assertIsNone(public._photo("Test.png", "https://www.wikidata.org/wiki/Q9#P18"))
        self.assertTrue(row["eligible"])
        self.assertEqual(row["value"], PHOTO_URL)
        self.assertEqual(row["source_url"], "https://commons.wikimedia.org/wiki/File:Test.png")
        self.assertEqual(row["author"], "A. Example")
        self.assertIn("CC BY 4.0", row["detail"])

    def test_photo_failure_preserves_job_results(self):
        person = {"Q10": {"claims": {"P31": [item("Q5")], "P108": [item("Q1")],
                                     "P18": [{"rank": "normal", "mainsnak": snak("Test.png")}]}}}
        with patch.object(public, "_entities", side_effect=[person, {"Q1": label("Acme")}]), patch.object(
            public, "_photo", side_effect=public.PublicSourceError("Фотография недоступна.")
        ):
            result = public.get_evidence("Q10")
        self.assertTrue(result[0]["eligible"])
        self.assertFalse(result[1]["eligible"])

    def test_selected_photo_checks_pixel_dimensions(self):
        data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42"
                                "mP8/x8AAwMCAO+/eK0AAAAASUVORK5CYII=")
        with patch.object(public, "_read", return_value=("image/png", data)):
            self.assertEqual(public.fetch_photo(PHOTO_URL), ("image/png", data))
        bomb = data[:16] + b"\xff" * 8 + data[24:]
        with patch.object(public, "_read", return_value=("image/png", bomb)):
            with self.assertRaises(public.PublicSourceError):
                public.fetch_photo(PHOTO_URL)

    def test_photo_requires_fixed_host_path_and_image_bytes(self):
        with patch.object(public, "_read", return_value=("image/jpeg", b"html")) as network:
            for url in ["https://private.invalid/file", "http://upload.wikimedia.org/wikipedia/commons/x",
                        PHOTO_URL.replace("thumb.", "user@thumb."), PHOTO_URL.replace("/b/", "/../"),
                        PHOTO_URL + "?extra=yes", PHOTO_URL.replace("/b/", "/%2e%2e/")]:
                with self.subTest(url=url), self.assertRaises(public.PublicSourceError):
                    public.fetch_photo(url)
            network.assert_not_called()
            with self.assertRaises(public.PublicSourceError):
                public.fetch_photo(PHOTO_URL)
            network.assert_called_once()
