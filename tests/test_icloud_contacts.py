from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

SCRIPTS = Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit/scripts"
sys.path.insert(0, str(SCRIPTS))
from icloud_contacts import (
    CARD, DAV, CloudConnectionSetup, ICloudConnectionError, ICloudContacts, ICloudError,
    ICloudHTTPError, ICloudSetupError, discover_books, terminal_setup,
)


BOOK = "https://p01-contacts.icloud.com/123/carddavhome/book/"
NEW = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Fictional Example\r\nN:Example;Fictional;;;\r\nEND:VCARD\r\n"
OLD = NEW.replace(b"END:", b"UID:uid-1\r\nitem1.TEL:1234\r\nitem1.X-ABLabel:local\r\nEND:")
TARGET = OLD.replace(b"END:", b"TITLE:Test role\r\nEND:")


def metadata(href, props):
    top = ET.Element(DAV + "multistatus")
    response = ET.SubElement(top, DAV + "response")
    ET.SubElement(response, DAV + "href").text = href
    propstat = ET.SubElement(response, DAV + "propstat")
    ET.SubElement(propstat, DAV + "status").text = "HTTP/1.1 200 OK"
    for_parent = ET.SubElement(propstat, DAV + "prop")
    for name, value in props:
        element = ET.SubElement(for_parent, name)
        if isinstance(value, tuple):
            ET.SubElement(element, value[0]).text = value[1]
        else:
            element.text = value
    return 207, None, ET.tostring(top), None


class FakeBook:
    def __init__(self):
        self.cards = {}
        self.version = 0
        self.writes = []
        self.requests = []
        self.slow = False
        self.decorate = lambda b: b

    def dav(self, method, url, depth, body):
        assert (method, depth, url) == ("PROPFIND", 0, BOOK)
        return metadata(url, [(DAV + "resourcetype", (CARD + "addressbook", None))])

    def edit(self, path, body):
        self.version += 1
        self.cards[path] = body, f'"v{self.version}"'

    def __call__(self, method, path, headers, body=None):
        self.requests.append(method)
        current = self.cards.get(path)
        if method == "GET":
            return (200, current[1], current[0]) if current else (404, None, b"")
        if "If-None-Match" in headers:
            assert headers["If-None-Match"] == "*"
            if current:
                return 412, None, b""
        elif not current or current[1] != headers["If-Match"]:
            return 412, None, b""
        self.writes.append((method, path, headers, body))
        tag = None
        if method == "PUT":
            self.edit(path, self.decorate(body))
            tag = self.cards[path][1]
        elif method == "DELETE":
            self.cards.pop(path)
        else:
            raise AssertionError("unexpected method")
        if self.slow:
            self.slow = False
            raise ICloudError("Lost reply.")
        return 204, tag, b""


class ICloudTests(unittest.TestCase):
    def setUp(self):
        self.run = tempfile.TemporaryDirectory()
        self.addCleanup(self.run.cleanup)
        self.folder = Path(self.run.name) / "private"
        self.fake = FakeBook()
        self.client = self.adapter()

    def adapter(self, **kw):
        return ICloudContacts(kw.get("book", BOOK), kw.get("user", "fake"), "fictional", self.folder, self.fake)

    def test_requires_configuration_and_exact_apple_collection(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(ICloudContacts.from_env().status()["configured"])
        for url in ["https://p01-contacts.icloud.com.evil.test/book/", "https://accounts.icloud.com/book/",
                    "https://contacts.icloud.com/", BOOK + "../", BOOK + "%2f//", BOOK + "?query=secret",
                    "https://user@contacts.icloud.com/book/", "https://contacts.icloud.com:123/book/"]:
            self.assertFalse(self.adapter(book=url).status()["configured"], url)
        for resource in ["../../thing.vcf", "https://contacts.icloud.com/evil.vcf", "a%2fb.vcf", "book"]:
            with self.assertRaises(ICloudError):
                self.client.read(resource)
        self.assertEqual(self.fake.requests, [])
        self.assertFalse(self.folder.exists())

    def test_browser_setup_uses_ephemeral_opaque_choices(self):
        books = [{"name": "Demo", "url": BOOK}, {"name": "Second", "url": BOOK + "second/"}]
        now = [1000]
        setup = CloudConnectionSetup(lambda *args: args, lambda u, p: books, lambda: now[0])
        self.addCleanup(setup.cancel)
        candidates = setup.start("demo@example.test", "test-app-key")
        self.assertEqual([b["name"] for b in candidates], ["Demo", "Second"])
        self.assertTrue(all(set(b) == {"id", "name"} for b in candidates))
        for secret in ("example.test", "test-app-key", "icloud.com"):
            self.assertNotIn(secret, str(candidates))
        with self.assertRaisesRegex(ICloudError, "active setup"):
            setup.finish(BOOK)
        self.assertEqual(setup.finish(candidates[1]["id"]), (BOOK + "second/", "demo@example.test", "test-app-key"))
        with self.assertRaisesRegex(ICloudError, "expired"):
            setup.finish(candidates[1]["id"])
        old = setup.start("demo", "old-pass")
        fresh = setup.start("demo", "new-pass")
        with self.assertRaisesRegex(ICloudError, "active setup"):
            setup.finish(old[0]["id"])
        now[0] += 300
        with self.assertRaisesRegex(ICloudError, "expired"):
            setup.finish(fresh[0]["id"])
        cancelled = setup.start("demo", "test-app-key")
        setup.cancel()
        with self.assertRaisesRegex(ICloudError, "expired"):
            setup.finish(cancelled[0]["id"])

    def test_browser_setup_rejects_input_and_redacts_provider_failure(self):
        def broken(user, password):
            raise OSError("unexpected provider message " + user + password)
        setup = CloudConnectionSetup(discovery=broken)
        for user, password in [("a:b", "secret"), ("a\n", "secret"), ("u", ""), ("u", "X" * 257),
                               ("u", "ab\x1bcd"), ([], "secret")]:
            with self.assertRaisesRegex(ICloudError, "Enter the Apple Account"):
                setup.start(user, password)
        with self.assertRaises(ICloudError) as failure:
            setup.start("private-account", "private-password")
        self.assertNotIn("private", str(failure.exception))

    def test_setup_reports_authentication_access_format_and_network_separately(self):
        failures = [(ICloudHTTPError(401), "authentication"), (ICloudHTTPError(403), "forbidden"),
                    (ICloudHTTPError(503), "provider_unavailable"),
                    (ICloudConnectionError("private diagnostic"), "network"),
                    (ICloudError("private metadata"), "provider_format")]
        for error, code in failures:
            def fail(_user, _password):
                raise error
            with self.subTest(code=code), self.assertRaises(ICloudSetupError) as failure:
                CloudConnectionSetup(discovery=fail).start("fake@example.test", "secret")
            self.assertEqual(failure.exception.code, code)
            self.assertNotIn("private", str(failure.exception))

    def test_private_setup_prompts_for_account_and_one_explicit_book(self):
        books = [{"name": "Demo", "url": BOOK}]
        with patch.dict("os.environ", {}, clear=True), patch("sys.stdin.isatty", return_value=True), \
                patch("builtins.input", side_effect=["demo@example.test", "1"]), \
                patch("getpass.getpass", return_value="local-app-secret"), \
                patch("icloud_contacts.discover_books", return_value=books) as discover, \
                patch("builtins.print") as output:
            self.assertEqual(terminal_setup(), (BOOK, "demo@example.test", "local-app-secret"))
            discover.assert_called_once_with("demo@example.test", "local-app-secret")
            self.assertNotIn("local-app-secret", str(output.call_args_list))
        with patch("sys.stdin.isatty", return_value=False), self.assertRaisesRegex(ICloudError, "interactive"):
            terminal_setup()
        with patch("icloud_contacts.fcntl", None):
            self.assertFalse(self.adapter().status()["configured"])

    def test_synthetic_create_update_server_readback_and_rollback(self):
        preview = self.client.prepare(NEW)
        self.assertEqual(preview["mode"], "create")
        self.assertFalse(self.fake.requests)
        receipt = self.client.commit(preview["id"])
        self.assertEqual(receipt["status"], "verified")
        self.assertFalse(receipt["iphone_verified"])
        resource = receipt["resource"]
        self.assertEqual(self.fake.writes[0][2]["If-None-Match"], "*")
        created, tag = self.client.read(resource)
        self.assertIn(b"UID:", created)
        updated = created.replace(b"END:", b"ORG:Fictional Company\r\nTITLE:Fictional Role\r\nEND:")
        changed = self.client.prepare(updated, resource=resource, expected_etag=tag)
        self.adapter().commit(changed["id"])
        self.assertEqual(self.fake.writes[-1][2]["If-Match"], tag)
        self.assertEqual(self.client.read(resource)[0], updated)
        self.assertEqual(self.adapter().rollback(changed["id"])["status"], "rolled_back")
        self.assertEqual(self.client.read(resource)[0], created)
        self.assertEqual(self.client.rollback(changed["id"])["status"], "rolled_back")
        # Undo of a previous revision must not erase later work, even after restoring identical values.
        with self.assertRaisesRegex(ICloudError, "changed"):
            self.client.rollback(receipt["receipt"])
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.folder / "receipts.sqlite").stat().st_mode & 0o777, 0o600)

    def test_endpoint_must_be_an_actual_address_book(self):
        self.fake.dav = lambda *args: metadata(BOOK, [(DAV + "resourcetype", (DAV + "collection", None))])
        plan = self.client.prepare(NEW)
        with self.assertRaisesRegex(ICloudError, "address-book collection"):
            self.client.commit(plan["id"])
        self.assertFalse(self.fake.requests)

    def test_conflicts_weak_etag_identity_and_versions(self):
        self.fake.edit("a.vcf", OLD)
        tag = self.fake.cards["a.vcf"][1]
        for kwargs, card in [
            ({"resource": "a.vcf", "expected_etag": 'W/"v1"'}, TARGET),
            ({"resource": "a.vcf", "expected_etag": tag}, TARGET.replace(b"uid-1", b"uid-2")),
            ({}, OLD), ({}, NEW.replace(b"3.0", b"4.0")), ({}, NEW + NEW), ({}, NEW.replace(b"FN:", b"KIND:group\r\nFN:")),
            ({"resource": "a.vcf", "expected_etag": tag}, OLD),
        ]:
            with self.assertRaises(ICloudError):
                self.client.prepare(card, **kwargs)
        plan = self.client.prepare(TARGET, resource="a.vcf", expected_etag=tag)
        self.fake.edit("a.vcf", OLD + b"\r\n")
        with self.assertRaisesRegex(ICloudError, "changed"):
            self.client.commit(plan["id"])
        self.assertFalse(self.fake.writes)
        self.fake.cards["a.vcf"] = (OLD, 'W/"weak"')
        with self.assertRaisesRegex(ICloudError, "strong ETag"):
            self.client.read("a.vcf")

    def test_inflight_network_loss_recovers_by_readback_after_restart(self):
        plan = self.client.prepare(NEW)
        self.fake.slow = True
        with self.assertRaisesRegex(ICloudError, "Lost"):
            self.client.commit(plan["id"])
        client = self.adapter()
        with self.assertRaisesRegex(ICloudError, "Unknown"):
            self.adapter(user="other").commit(plan["id"])
        self.assertEqual(client.inspect(plan["id"])["status"], "applying")
        self.assertEqual(client.commit(plan["id"])["status"], "verified")
        self.assertEqual(client.commit(plan["id"])["status"], "verified")
        self.assertEqual(len(self.fake.writes), 1)
        self.fake.slow = True
        with self.assertRaisesRegex(ICloudError, "Lost"):
            self.client.rollback(plan["id"])
        self.assertEqual(self.adapter().rollback(plan["id"])["status"], "rolled_back")
        self.assertEqual(len(self.fake.writes), 2)
        self.assertFalse(self.fake.cards)
        with self.assertRaises(ICloudError):
            client.commit(plan["id"])

    def test_durable_receipt_listing_and_private_backup_without_provider_access(self):
        self.fake.edit("a.vcf", OLD)
        plan = self.client.prepare(TARGET, resource="a.vcf", expected_etag=self.fake.cards["a.vcf"][1])
        self.assertEqual(self.client.receipts()[0]["receipt"], plan["id"])
        self.assertFalse(self.adapter(user="other").receipts())
        target = Path(self.run.name) / "backup.vcf"
        self.fake.cards.clear()
        self.assertEqual(self.client.backup(plan["id"], target)["status"], "backup_exported")
        self.assertEqual(target.read_bytes(), OLD)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(ICloudError, "new file"):
            self.client.backup(plan["id"], target)
        with self.assertRaisesRegex(ICloudError, "no original"):
            self.client.backup(self.client.prepare(NEW)["id"], target)

    def test_provider_normalization_and_mismatched_data_undo(self):
        self.fake.decorate = lambda b: b.replace(b"END:", b"REV:test\r\nEND:")
        plan = self.client.prepare(NEW)
        self.assertEqual(self.client.commit(plan["id"])["status"], "verified")
        self.client.rollback(plan["id"])
        self.fake.decorate = lambda b: b.replace(b"FN:Fictional Example", b"FN:Someone else")
        plan = self.client.prepare(NEW)
        with self.assertRaisesRegex(ICloudError, "readback differs"):
            self.client.commit(plan["id"])
        self.assertEqual(self.client.rollback(plan["id"])["status"], "rolled_back")

    def test_stale_write_and_undo_preconditions_on_server(self):
        self.fake.edit("a.vcf", OLD)
        plan = self.client.prepare(TARGET, resource="a.vcf", expected_etag=self.fake.cards["a.vcf"][1])
        def intercept(method, path, headers, body=None):
            if method == "PUT":
                self.fake.edit(path, OLD.replace(b"UID:", b"NOTE:Racing edit\r\nUID:"))
            return self.fake(method, path, headers, body)
        intercept.dav = self.fake.dav
        self.client.transport = intercept
        with self.assertRaisesRegex(ICloudError, "stale precondition"):
            self.client.commit(plan["id"])
        self.assertIn(b"NOTE:Racing edit", self.fake.cards["a.vcf"][0])
        self.assertFalse(self.fake.writes)
        self.client.transport = self.fake
        new = self.client.prepare(NEW)
        self.client.commit(new["id"])
        self.fake.edit(new["resource"], self.fake.cards[new["resource"]][0].replace(b"END:", b"ORG:new\r\nEND:"))
        with self.assertRaisesRegex(ICloudError, "changed"):
            self.client.rollback(new["id"])
        self.assertEqual(len(self.fake.writes), 1)

    def test_journal_permissions_and_symlink_refused_before_any_write(self):
        self.folder.mkdir(mode=0o755)
        self.folder.chmod(0o755)
        with self.assertRaisesRegex(ICloudError, "0700"):
            self.client.prepare(NEW)
        self.folder.chmod(0o700)
        link = self.folder / "operations.lock"
        link.symlink_to(self.folder / "unrelated")
        with self.assertRaises((OSError, ICloudError)):
            self.client.prepare(NEW)
        self.assertFalse((self.folder / "unrelated").exists())
        self.assertEqual(self.fake.writes, [])

    def test_exact_uid_query_escapes_xml_and_verifies_name_independent_identity(self):
        resource = "john.vcf"
        uid = "uid<&>"
        self.fake.edit(resource, OLD.replace(b"uid-1", uid.encode()))
        self.client._check_book()
        def dav(method, url, depth, body):
            self.assertEqual((method, url, depth), ("REPORT", BOOK, 1))
            root = ET.fromstring(body)
            self.assertEqual(root.find(".//" + CARD + "text-match").text, uid)
            self.assertEqual(root.find(".//" + CARD + "nresults").text, "2")
            return metadata(resource, [(DAV + "getetag", '"v1"')])
        self.fake.dav = dav
        self.assertEqual(self.client.resolve_uid(uid), resource)
        self.fake.edit(resource, OLD)
        with self.assertRaisesRegex(ICloudError, "different UID"):
            self.client.resolve_uid(uid)
        self.fake.dav = lambda *args: metadata("/other/" + resource, [(DAV + "getetag", '"v1"')])
        with self.assertRaisesRegex(ICloudError, "outside"):
            self.client.resolve_uid(uid)

    def test_find_live_contact_by_literal_formatted_name(self):
        resource = "fiction.vcf"
        self.client._check_book()
        name = "René, A & B"
        raw = OLD.replace(b"FN:Fictional Example", "FN:Rene\u0301\\, A & B".encode())
        self.fake.edit(resource, raw)

        def dav(method, url, depth, body):
            self.assertEqual((method, url, depth), ("REPORT", BOOK, 1))
            tree = ET.fromstring(body)
            prop = tree.find(".//" + CARD + "prop-filter")
            self.assertEqual(prop.get("name"), "FN")
            self.assertEqual(prop.find(CARD + "text-match").get("match-type"), "equals")
            self.assertEqual(prop.find(CARD + "text-match").text, name)
            self.assertEqual(tree.find(".//" + CARD + "nresults").text, "2")
            return metadata(resource, [(DAV + "getetag", '"v1"')])
        self.fake.dav = dav
        self.assertEqual(self.client.find_contact(name), (resource, raw, '"v1"'))
        self.fake.edit(resource, raw.replace(b"FN:Rene", b"FN:rene"))
        with self.assertRaisesRegex(ICloudError, "formatted name differs"):
            self.client.find_contact(name)
        self.assertFalse(self.fake.writes)

    def test_find_live_contact_stops_on_zero_multiple_and_foreign_matches(self):
        self.client._check_book()
        for count in [0, 2]:
            root = ET.Element(DAV + "multistatus")
            for i in range(count):
                _, _, data, _ = metadata(f"same-{i}.vcf", [(DAV + "getetag", '"v1"')])
                root.append(ET.fromstring(data)[0])
            self.fake.dav = lambda *args: (207, None, ET.tostring(root), None)
            with self.assertRaisesRegex(ICloudError, "exactly one"):
                self.client.find_contact("Person Example")
        self.fake.dav = lambda *args: metadata("https://contacts.icloud.com/other/a.vcf",
                                              [(DAV + "getetag", '"v1"')])
        with self.assertRaisesRegex(ICloudError, "outside"):
            self.client.find_contact("Person Example")
        with self.assertRaisesRegex(ICloudError, "exact formatted name"):
            self.client.find_contact("a\nb")
        self.assertEqual(self.fake.requests, [])

    def test_scoped_discovery_lists_only_books_and_rejects_foreign_redirect(self):
        self.fake.dav = lambda *args: (302, None, b"", "https://bad.test/")
        with self.assertRaises(ICloudError):
            discover_books("fake", "fake", self.fake)
        explicit_https = BOOK.replace(".icloud.com/", ".icloud.com:443/")
        stages = [
            metadata("/", [(DAV + "current-user-principal", (DAV + "href", "/principal/"))]),
            metadata("/principal/", [(CARD + "addressbook-home-set", (DAV + "href", explicit_https.rsplit("book/", 1)[0]))]),
            metadata(explicit_https, [(DAV + "resourcetype", (CARD + "addressbook", None)), (DAV + "displayname", "Demo")]),
        ]
        requests = []
        def dav(method, url, depth, body):
            self.assertEqual(method, "PROPFIND")
            requests.append((url, depth))
            return stages.pop(0)
        self.fake.dav = dav
        self.assertEqual(discover_books("fake", "fake", self.fake), [{"url": BOOK, "name": "Demo"}])
        self.assertEqual(requests, [("https://contacts.icloud.com/", 0),
                                    ("https://contacts.icloud.com/principal/", 0),
                                    (BOOK.rsplit("book/", 1)[0], 1)])
        self.assertEqual(self.adapter(book=explicit_https).scope, self.adapter().scope)
        self.fake.dav = lambda *args: metadata(explicit_https, [(DAV + "resourcetype", (CARD + "addressbook", None))])
        self.client._check_book()

    def test_principal_lookup_falls_back_only_for_unsupported_bootstrap(self):
        for status, expected_calls in ((404, 2), (401, 1), (403, 1)):
            calls = []
            def dav(method, url, depth, body):
                calls.append(url)
                return status, None, b"", None
            self.fake.dav = dav
            with self.subTest(status=status), self.assertRaises(ICloudHTTPError):
                discover_books("fake", "fake", self.fake)
            self.assertEqual(len(calls), expected_calls)
            self.assertEqual(calls[0], "https://contacts.icloud.com/")


if __name__ == "__main__":
    unittest.main()
