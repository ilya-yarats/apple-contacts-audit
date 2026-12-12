import base64
import http.client
import json
from pathlib import Path
import sys
import threading
import unittest


SKILL = Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit"
sys.path.insert(0, str(SKILL / "scripts"))

from review_server import HTML, ReviewServer


def vcard(*fields):
    return ("\r\n".join(("BEGIN:VCARD", "VERSION:3.0", *fields, "END:VCARD")) + "\r\n").encode()


class ReviewServerTests(unittest.TestCase):
    def setUp(self):
        self.server = ReviewServer(0, HTML.read_text(encoding="utf-8"))
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cookie = None

    def request(self, method, path, data=None, **overrides):
        headers = {"Origin": self.server.origin}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if data is not None:
            headers["Content-Type"] = "application/json"
        headers.update(overrides)
        connection = http.client.HTTPConnection(self.server.authority, timeout=15)
        try:
            body = json.dumps(data).encode("utf-8") if data is not None else None
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def open_page(self):
        self.assertEqual(self.request("GET", "/")[0], 403)
        self.assertEqual(self.request("GET", "/open/wrong")[0], 404)
        status, headers, _ = self.request("GET", self.server.entry_path)
        self.assertEqual((status, headers["Location"]), (303, "/"))
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertIn(self.server.nonce, headers["Content-Security-Policy"])
        self.assertIn(self.server.nonce.encode(), body)
        self.assertNotIn(b"__REVIEW_NONCE__", body)

    def load(self, expected=2):
        raw = vcard("FN:Alex Sample", "NOTE:Keep this note", "UID:old-left")
        raw += vcard("FN:Alex Other", "ADR:;;100 Sample Road;Example;;;", "UID:old-right")
        source = {"scope": "home", "vcard_base64": base64.b64encode(raw).decode(),
                  "expected_count": expected}
        return self.request("POST", "/api/sources", {"sources": [source]})

    def test_example_requires_auth_and_cannot_replace_or_access_the_file_book(self):
        self.assertEqual(self.request("GET", "/example")[0], 403)
        self.assertEqual(self.request("POST", "/example/api/resume", {})[0], 403)
        self.open_page()
        self.assertEqual(self.request("POST", "/example/api/resume", {}, Origin="null")[0], 403)
        self.assertIsNone(self.server.example)
        original = json.loads(self.load()[2])
        example = json.loads(self.request("POST", "/example/api/resume", {})[2])["snapshot"]
        self.assertNotEqual(original["snapshot_id"], example["snapshot_id"])
        self.assertEqual(self.request("POST", "/example/api/compare", {
            "snapshot_id": original["snapshot_id"], "left_id": "home:1",
        })[0], 409)
        self.assertEqual(self.request("POST", "/example/api/sources", {})[0], 400)
        self.assertEqual(self.request("POST", "/example/api/cloud/books", {})[0], 400)
        self.assertEqual(self.request("POST", "/example/api/public/search", {})[0], 400)
        self.assertEqual(self.request("POST", "/api/demo/apply", {})[0], 400)
        self.assertEqual(json.loads(self.request("POST", "/api/resume", {})[2])["snapshot"], original)

    def test_file_draft_survives_preview_and_pair_change_until_next_import(self):
        self.open_page()
        book = json.loads(self.load()[2])
        pair = dict(snapshot_id=book["snapshot_id"], left_id="home:1", right_id="home:2")
        self.server.dispatch("/api/compare", pair)
        saved = self.server.dispatch("/api/draft", dict(pair, choices={"ADR": "right"}))
        other = self.server.dispatch("/api/preview", dict(pair, choices={"ADR": "left"}))
        self.assertNotEqual(saved["selection"], other["selection"])
        self.assertEqual(self.server.dispatch("/api/resume", {})["selection"], saved["selection"])
        swapped = dict(pair, left_id="home:2", right_id="home:1")
        self.assertNotIn("saved_choices", self.server.dispatch("/api/compare", swapped))
        self.assertEqual(self.server.dispatch("/api/compare", pair)["saved_choices"], {"ADR": "right"})
        pair["snapshot_id"] = json.loads(self.load()[2])["snapshot_id"]
        self.assertNotIn("saved_choices", self.server.dispatch("/api/compare", pair))

    def test_parallel_reviews_do_not_replace_each_others_login(self):
        self.open_page()
        with ReviewServer(0, "") as second:
            self.assertNotEqual(self.server.cookie_name, second.cookie_name)
            self.cookie += f"; {second.cookie_name}={second.session}"
            self.assertEqual(self.request("GET", "/")[0], 200)

    def test_merge_uses_chosen_address_and_keeps_target_name(self):
        self.open_page()
        status, _, body = self.load()
        self.assertEqual(status, 200, body)
        result = json.loads(body)
        self.assertEqual(result["scopes"][0]["cards_parsed"], 2)
        self.assertEqual(result["scopes"][0]["count_check"], "matched")
        selection = {"snapshot_id": result["snapshot_id"], "left_id": "home:1", "right_id": "home:2"}

        status, _, body = self.request("POST", "/api/compare", selection)
        self.assertEqual(status, 200, body)
        comparison = json.loads(body)
        self.assertTrue(comparison["can_export"])
        addresses = next(field for field in comparison["fields"] if field["id"] == "ADR")
        self.assertIn("right", addresses["options"])

        status, headers, output = self.request("POST", "/api/export", {
            **selection, "choices": {"ADR": "right"},
        })
        self.assertEqual(status, 200, output)
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="merged-contact.vcf"')
        self.assertIn(b"FN:Alex Sample\r\n", output)
        self.assertIn(b"ADR:;;100 Sample Road", output)
        self.assertIn(b"NOTE:Keep this note", output)
        self.assertNotIn(b"Alex Other", output)
        self.assertNotIn(b"old-left", output)
        self.assertNotIn(b"old-right", output)

    def test_invalid_origin_and_missing_session_are_rejected(self):
        status, _, _ = self.load()
        self.assertEqual(status, 403)
        self.open_page()
        self.assertEqual(self.request("POST", "/api/sources", {}, Origin="https://example.test")[0],
                         403)
        self.assertEqual(self.request("GET", "/", Host="example.test")[0], 403)

    def test_new_upload_invalidates_stale_review_even_with_same_card_ids(self):
        self.open_page()
        status, _, first = self.load()
        self.assertEqual(status, 200)
        status, _, second = self.load()
        self.assertEqual(status, 200)
        self.assertNotEqual(json.loads(first)["snapshot_id"], json.loads(second)["snapshot_id"])
        status, _, _ = self.request("POST", "/api/export", {
            "snapshot_id": json.loads(first)["snapshot_id"],
            "left_id": "home:1",
            "right_id": "home:2",
            "choices": {"ADR": "right"},
        })
        self.assertEqual(status, 409)

    def test_photo_difference_survives_redaction(self):
        self.open_page()
        raw = vcard("FN:Alex Sample", "PHOTO;VALUE=URI:https://example.test/left")
        raw += vcard("FN:Alex Other", "PHOTO;VALUE=URI:https://example.test/right")
        status, _, loaded = self.request("POST", "/api/sources", {
            "sources": [{"scope": "home", "vcard_base64": base64.b64encode(raw).decode()}],
        })
        self.assertEqual(status, 200)
        status, _, body = self.request("POST", "/api/compare", {
            "snapshot_id": json.loads(loaded)["snapshot_id"], "left_id": "home:1", "right_id": "home:2",
        })
        self.assertEqual(status, 200)
        photo = next(field for field in json.loads(body)["fields"] if field["id"] == "PHOTO")
        self.assertTrue(photo["different"])
        self.assertEqual(photo["left"][0]["value"], "[photo]")
        self.assertEqual(photo["right"][0]["value"], "[photo]")
        self.assertNotIn(b"example.test", body)

    def test_known_count_mismatch_blocks_export(self):
        self.open_page()
        status, _, body = self.load(expected=3)
        self.assertEqual(status, 200, body)
        result = json.loads(body)
        self.assertEqual(result["scopes"][0]["count_check"], "mismatch")
        selection = {"snapshot_id": result["snapshot_id"], "left_id": "home:1", "right_id": "home:2"}
        status, _, body = self.request("POST", "/api/compare", selection)
        self.assertEqual(status, 200, body)
        self.assertFalse(json.loads(body)["can_export"])
        self.assertEqual(self.request("POST", "/api/export", {**selection, "choices": {"ADR": "right"}})[0],
                         400)


if __name__ == "__main__":
    unittest.main()
