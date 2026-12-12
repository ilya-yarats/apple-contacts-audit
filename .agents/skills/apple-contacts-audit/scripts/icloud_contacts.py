"""Scoped iCloud CardDAV writes with private receipts, conditional undo and readback."""

import argparse
import base64
from collections import Counter
from contextlib import closing, contextmanager
import getpass
import warnings

try:
    import fcntl
except ImportError:  # Native Windows can still run all offline review actions.
    fcntl = None
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import threading
import time
import unicodedata
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET
import uuid

from audit_vcards import InvalidExport, display_text, parse_cards


MAX_CARD = 4 * 1024 * 1024
HOST = re.compile(r"(?:p[0-9]{1,4}-)?(?:contacts|carddav)\.icloud\.com", re.ASCII)
RESOURCE = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,179}\.vcf", re.ASCII | re.I)
STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e]{1,250}"')
TOKEN = re.compile(r"[a-f0-9]{32}")
DEFAULT_JOURNAL = Path.home() / ".local" / "state" / "apple-contacts-audit" / "icloud"


class ICloudError(ValueError):
    """An actionable message safe to return to the local client."""


class ICloudSetupError(ICloudError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ICloudHTTPError(ICloudError):
    def __init__(self, status):
        super().__init__(f"iCloud discovery or contact lookup failed (HTTP {status}).")
        self.status = status


class ICloudConnectionError(ICloudError):
    """The TLS or HTTP connection could not be completed."""


def _etag(value):
    if not isinstance(value, str) or not STRONG_ETAG.fullmatch(value):
        raise ICloudError("A strong ETag is required for this operation.")
    return value


def _resource(value):
    if not isinstance(value, str) or not RESOURCE.fullmatch(value):
        raise ICloudError("Use one exact .vcf resource filename from this iCloud address book.")
    return value


def _book_url(value):
    try:
        host, path = _dav_url(value)
        if re.fullmatch(r"(?:/[A-Za-z0-9_.~-]+)+/", path):
            return host, path
    except ICloudError:
        pass
    raise ICloudError("Set CONTACTS_ICLOUD_BOOK_URL to the exact HTTPS iCloud CardDAV collection ending in /.")


def _properties(raw):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_CARD:
        raise ICloudError("A single vCard of at most 4 MiB is required.")
    try:
        (entry,) = parse_cards(raw)
        _, props = entry
    except (InvalidExport, ValueError):
        raise ICloudError("Expected one valid UTF-8 vCard.") from None
    if any(re.search(r"[\x00-\x08\x0a-\x1f\x7f]", p.line) for p in props):
        raise ICloudError("Unsupported control character in vCard.")
    if next(p.value for p in props if p.name == "VERSION") != "3.0":
        raise ICloudError("This iCloud adapter supports vCard 3.0. Export a vCard 3.0 copy first.")
    if any(p.name in {"KIND", "X-ADDRESSBOOKSERVER-KIND"} and p.value.lower() != "individual" for p in props):
        raise ICloudError("Select one individual contact.")
    names = [p.value.strip() for p in props if p.name == "FN"]
    if len(names) != 1 or not names[0]:
        raise ICloudError("A single formatted name is required.")
    return props


def _uid(props):
    values = [p.value for p in props if p.name == "UID"]
    if len(values) != 1 or not values[0].strip():
        raise ICloudError("A unique vCard UID is required for the selected existing contact.")
    return values[0]


def _same_card(left, right):
    # Servers can refold, reorder and restamp revisions. Compare all user and
    # unknown fields, including group names, parameters and multiplicity.
    def fields(raw):
        return Counter(p.line for p in _properties(raw) if p.name not in {"REV", "PRODID"})
    return fields(left) == fields(right)


def _private_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        os.close(fd)
        raise ICloudError("The recovery journal requires private owner-only files.")
    return fd


class AppleTransport:
    def __init__(self, host, path, user, password):
        self.host, self.path = host, path
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")

    def _request(self, host, path, method, headers, body=None):
        # HTTPSConnection uses the system trust store. Redirect policy is explicit.
        connection = http.client.HTTPSConnection(host, timeout=18)
        try:
            connection.request(method, path, body, {**headers, "Authorization": self.auth})
            response = connection.getresponse()
            limit = MAX_CARD if method == "GET" else 256 * 1024
            data = response.read(limit + 1) if response.status in {200, 207} else b""
            if len(data) > limit:
                raise ICloudError("The iCloud response exceeds the configured size limit.")
            return response.status, response.getheader("ETag"), data, response.getheader("Location")
        except (OSError, http.client.HTTPException):
            raise ICloudConnectionError("iCloud could not be reached. Reuse the same receipt to reconcile this operation.") from None
        finally:
            connection.close()

    def __call__(self, method, filename, headers, body=None):
        return self._request(self.host, self.path + _resource(filename), method,
                             {**headers, "Accept": "text/vcard"}, body)[:3]

    def dav(self, method, url, depth, body):
        # Apple discovery may direct us to an account shard. Check the entire
        # destination before forwarding authentication, on every request.
        host, path = _dav_url(url)
        return self._request(host, path, method, {"Depth": str(depth), "Accept": "application/xml",
                             "Content-Type": "application/xml; charset=utf-8"}, body)


DAV = "{DAV:}"
CARD = "{urn:ietf:params:xml:ns:carddav}"


def _dav_url(value):
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (parsed.scheme == "https" and HOST.fullmatch(host)
                and parsed.netloc in (host, f"{host}:443")
                and not parsed.fragment and not parsed.query
                and re.fullmatch(r"/[a-zA-Z0-9./_~-]*", parsed.path)
                and not {".", ".."}.intersection(parsed.path.split("/"))):
            return host, parsed.path
    except (ValueError, TypeError):
        pass
    raise ICloudError("iCloud returned an unsupported discovery address.")


def _canonical_dav_url(value):
    host, path = _dav_url(value)
    return f"https://{host}{path}"


def _dav_response(transport, method, url, depth, request):
    body = ET.tostring(request, encoding="utf-8", xml_declaration=True)
    for _ in range(4):
        url = _canonical_dav_url(url)
        status, _, raw, redirect = transport.dav(method, url, depth, body)
        if method == "PROPFIND" and status in {301, 302, 307, 308} and redirect:
            url = urljoin(url, redirect)
            continue
        if status != 207:
            raise ICloudHTTPError(status)
        if len(raw) > 256 * 1024 or b"<!" in raw or b"\0" in raw:
            raise ICloudError("iCloud returned an unsupported XML response.")
        try:
            result = ET.fromstring(raw)
        except ET.ParseError:
            raise ICloudError("iCloud returned unreadable DAV metadata.") from None
        if result.tag != DAV + "multistatus":
            raise ICloudError("Expected iCloud DAV metadata.")
        return url, result
    raise ICloudError("iCloud discovery redirected too many times.")


def _ok(status):
    return bool(re.fullmatch(r"HTTP/[0-9.]+ 200(?: .*)?", status or ""))


def _props(response):
    for entry in response.findall(DAV + "propstat"):
        if _ok(entry.findtext(DAV + "status")):
            yield from entry.findall(DAV + "prop/*")


def _propfind(transport, url, depth, names):
    request = ET.Element(DAV + "propfind")
    props = ET.SubElement(request, DAV + "prop")
    for name in names:
        ET.SubElement(props, name)
    return _dav_response(transport, "PROPFIND", url, depth, request)


def _discovery_locations(transport, url, name):
    base, result = _propfind(transport, url, 0, [name])
    return {_canonical_dav_url(urljoin(base, href.text)) for response in result.findall(DAV + "response")
            for prop in _props(response) if prop.tag == name
            for href in prop.findall(DAV + "href") if href.text}


def discover_books(user, password, transport=None):
    """Discover collection names/URLs only. Never queries contacts in a collection."""
    if not user or not password:
        raise ICloudError("Configure CONTACTS_ICLOUD_USER and CONTACTS_ICLOUD_APP_PASSWORD for discovery.")
    transport = transport or AppleTransport("contacts.icloud.com", "/", user, password)
    root = "https://contacts.icloud.com/"
    principal_property = DAV + "current-user-principal"
    # The Apple entry point supports discovery at '/'. Some deployments return
    # a 404 propstat (inside a 207 response) from '/.well-known/carddav'.
    try:
        principals = _discovery_locations(transport, root, principal_property)
    except ICloudHTTPError as error:
        if error.status not in {400, 404, 405, 501}:
            raise
        principals = set()
    if not principals:
        principals = _discovery_locations(transport, root + ".well-known/carddav", principal_property)
    if len(principals) != 1:
        raise ICloudError("Could not identify one iCloud principal.")
    homes = _discovery_locations(transport, principals.pop(), CARD + "addressbook-home-set")
    if len(homes) != 1:
        raise ICloudError("Could not identify one iCloud address-book home from discovery.")
    url = homes.pop()
    base, result = _propfind(transport, url, 1, [DAV + "resourcetype", DAV + "displayname"])
    books = []
    for response in result.findall(DAV + "response"):
        props = {p.tag: p for p in _props(response)}
        types = props.get(DAV + "resourcetype")
        if types is None or types.find(CARD + "addressbook") is None:
            continue
        href = response.findtext(DAV + "href")
        if not href:
            continue
        location = _canonical_dav_url(urljoin(base, href)).rstrip("/") + "/"
        _book_url(location)
        display = props.get(DAV + "displayname")
        books.append({"url": location, "name": display.text if display is not None else ""})
    return books


class ICloudContacts:
    def __init__(self, book="", user="", password="", journal=DEFAULT_JOURNAL, transport=None):
        self.host = self.path = self.scope = self.problem = ""
        self.transport = None
        self._book_checked = False
        self.journal = Path(journal)
        if fcntl is None:
            self.problem = "The private iCloud journal requires macOS, Linux or WSL."
            return
        if not (book and user and password):
            self.problem = "Configure CONTACTS_ICLOUD_BOOK_URL, CONTACTS_ICLOUD_USER and CONTACTS_ICLOUD_APP_PASSWORD."
            return
        try:
            self.host, self.path = _book_url(book)
        except ICloudError as exc:
            self.problem = str(exc)
            return
        self.scope = hashlib.sha256((f"https://{self.host}{self.path}\0" + user).encode()).hexdigest()
        self.transport = transport or AppleTransport(self.host, self.path, user, password)

    @classmethod
    def from_env(cls):
        return cls(os.getenv("CONTACTS_ICLOUD_BOOK_URL"), os.getenv("CONTACTS_ICLOUD_USER"),
                   os.getenv("CONTACTS_ICLOUD_APP_PASSWORD"),
                   os.getenv("CONTACTS_ICLOUD_JOURNAL_DIR") or DEFAULT_JOURNAL)

    def status(self):
        return {"configured": self.transport is not None, "book_host": self.host, "book_path": self.path,
                "modes": ["create", "update"], "message": self.problem}

    def _configured(self):
        if self.transport is None:
            raise ICloudError(self.problem)

    def _check_book(self):
        self._configured()
        if self._book_checked:
            return
        url = "https://" + self.host + self.path
        base, result = _propfind(self.transport, url, 0, [DAV + "resourcetype"])
        for response in result.findall(DAV + "response"):
            href = response.findtext(DAV + "href")
            if (href and _canonical_dav_url(urljoin(base, href)).rstrip("/") == url.rstrip("/") and
                    any(prop.tag == DAV + "resourcetype" and prop.find(CARD + "addressbook") is not None
                        for prop in _props(response))):
                self._book_checked = True
                return
        raise ICloudError("The configured URL is not an iCloud address-book collection.")

    def _get(self, resource):
        _resource(resource)
        self._check_book()
        status, tag, raw = self.transport("GET", resource, {})
        if status == 404:
            return None
        if status != 200:
            raise ICloudError(f"iCloud read failed (HTTP {int(status)}). Verify the exact book and account.")
        _uid(_properties(raw))
        return raw, _etag(tag)

    def read(self, resource):
        result = self._get(resource)
        if result is None:
            raise ICloudError("The specified iCloud resource does not exist in this book.")
        return result

    def _find_exact(self, field, value):
        """Issue one bounded REPORT in the selected collection, then read its single match."""
        self._check_book()
        base = "https://" + self.host + self.path
        request = ET.Element(CARD + "addressbook-query")
        ET.SubElement(ET.SubElement(request, DAV + "prop"), DAV + "getetag")
        query = ET.SubElement(ET.SubElement(request, CARD + "filter"), CARD + "prop-filter", name=field)
        ET.SubElement(query, CARD + "text-match", {"match-type": "equals",
                      "collation": "i;unicode-casemap"}).text = value
        ET.SubElement(ET.SubElement(request, CARD + "limit"), CARD + "nresults").text = "2"
        _, result = _dav_response(self.transport, "REPORT", base, 1, request)
        matches = result.findall(DAV + "response")
        if len(matches) != 1:
            raise ICloudError(f"The selected {field} did not resolve to exactly one iCloud contact.")
        href = matches[0].findtext(DAV + "href")
        if not href or not any(p.tag == DAV + "getetag" for p in _props(matches[0])):
            raise ICloudError("iCloud did not return an exact contact resource.")
        host, path = _dav_url(urljoin(base, href))
        if host != self.host or not path.startswith(self.path):
            raise ICloudError("iCloud returned a match outside the selected book.")
        resource = _resource(path[len(self.path):])
        raw, tag = self.read(resource)
        return resource, raw, tag

    def find_contact(self, name):
        """Load one explicitly named live card for review. No export is associated with it."""
        if not isinstance(name, str) or not name.strip() or len(name) > 512 or not name.isprintable():
            raise ICloudError("Enter one exact formatted name to load from iCloud.")
        resource, raw, tag = self._find_exact("FN", name)
        prop = next(p for p in _properties(raw) if p.name == "FN")
        # macOS may store canonically equivalent Unicode in decomposed form.
        # Preserve case, punctuation, order and whitespace. The server's broader
        # case-insensitive collation must never bind a different local name.
        if unicodedata.normalize("NFC", display_text(prop.value)) != unicodedata.normalize("NFC", name):
            raise ICloudError("The live formatted name differs from the requested name.")
        return resource, raw, tag

    def resolve_uid(self, uid):
        """Resolve an exact opaque UID in the configured book, bounded to two replies."""
        if (not isinstance(uid, str) or not uid.strip() or len(uid) > 512 or
                any(ord(c) < 32 or ord(c) == 127 for c in uid)):
            raise ICloudError("A valid UID from the selected left contact is required.")
        resource, raw, _ = self._find_exact("UID", uid)
        if _uid(_properties(raw)) != uid:
            raise ICloudError("The resolved iCloud resource has a different UID.")
        return resource

    @contextmanager
    def _db(self):
        self._configured()
        self.journal.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.journal.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ICloudError("The recovery journal directory must be private (mode 0700).")
        path = self.journal / "receipts.sqlite"
        with os.fdopen(_private_file(self.journal / "operations.lock"), "rb+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            os.close(_private_file(path))
            with closing(sqlite3.connect(path)) as db:
                db.row_factory = sqlite3.Row
                db.execute("""CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, resource TEXT NOT NULL, phase TEXT NOT NULL,
                    wanted BLOB NOT NULL, original BLOB, original_tag TEXT, applied_tag TEXT)""")
                yield db

    def prepare(self, vcard, *, resource=None, expected_etag=None):
        self._configured()
        props = _properties(vcard)
        original = None
        if resource is None:
            if expected_etag is not None or any(p.name in {"UID", "X-ABUID"} for p in props):
                raise ICloudError("Create expects a reviewed card without a provider identity.")
            uid = str(uuid.uuid4())
            resource = uid + ".vcf"
            wanted = vcard.rstrip(b"\r\n").rsplit(b"\n", 1)
            if len(wanted) != 2 or wanted[1].upper() != b"END:VCARD":
                raise ICloudError("Expected a complete reviewed vCard with a closing line.")
            vcard = wanted[0].rstrip(b"\r") + b"\r\nUID:" + uid.encode() + b"\r\nEND:VCARD\r\n"
            _uid(_properties(vcard))
        else:
            _etag(expected_etag)
            original, live_tag = self.read(resource)
            if live_tag != expected_etag or _uid(props) != _uid(_properties(original)):
                raise ICloudError("The target UID or ETag changed. Review the current contact again.")
            if _same_card(original, vcard):
                raise ICloudError("The reviewed contact already matches the iCloud resource.")
        op = uuid.uuid4().hex
        with self._db() as db:
            db.execute("INSERT INTO operations VALUES (?, ?, ?, 'prepared', ?, ?, ?, NULL)",
                       (op, self.scope, resource, vcard, original, expected_etag))
            db.commit()
        return {"id": op, "mode": "update" if original is not None else "create", "resource": resource,
                "sha256": hashlib.sha256(vcard).hexdigest(), "book_host": self.host, "book_path": self.path}

    def _load(self, db, token):
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise ICloudError("Unknown receipt.")
        row = db.execute("SELECT * FROM operations WHERE id=? AND scope=?", (token, self.scope)).fetchone()
        if row is None:
            raise ICloudError("Unknown receipt for this configured account and address book.")
        return row

    @staticmethod
    def _stage(db, row, phase, tag=None):
        db.execute("UPDATE operations SET phase=?, applied_tag=COALESCE(?, applied_tag) WHERE id=?",
                   (phase, tag, row["id"]))
        db.commit()

    def _result(self, row, status, raw=None):
        return {"status": status, "receipt": row["id"], "resource": row["resource"],
                "mode": "create" if row["original"] is None else "update",
                "sha256": hashlib.sha256(raw).hexdigest() if raw is not None else None,
                "book_host": self.host, "iphone_verified": False}

    def _write(self, method, row, headers, body=None):
        status, tag, _ = self.transport(method, row["resource"], headers, body)
        if status == 412:
            raise ICloudError("iCloud rejected the stale precondition. Review the current contact.")
        if status not in {200, 201, 204}:
            raise ICloudError(f"iCloud rejected the operation (HTTP {int(status)}). Keep this receipt.")
        return tag if isinstance(tag, str) and STRONG_ETAG.fullmatch(tag) else None

    def commit(self, token):
        with self._db() as db:
            row = self._load(db, token)
            phase, original = row["phase"], row["original"]
            if phase not in {"prepared", "applying", "verified"}:
                raise ICloudError("This receipt is already in recovery or has been undone.")
            live = self._get(row["resource"])
            match = live is not None and _same_card(live[0], row["wanted"])
            if phase == "verified":
                if not match or row["applied_tag"] != live[1]:
                    raise ICloudError("The previously verified contact has since changed.")
                return self._result(row, "verified", live[0])
            if phase == "applying" and match:
                if row["applied_tag"] and row["applied_tag"] != live[1]:
                    raise ICloudError("The iCloud contact changed during readback.")
                self._stage(db, row, "verified", live[1])
                return self._result(row, "verified", live[0])
            if original is None and live is not None or original is not None and (
                    live is None or live != (original, row["original_tag"])):
                raise ICloudError("The target changed. Keep the receipt and review its current contents.")
            headers = {"If-None-Match": "*"} if original is None else {"If-Match": row["original_tag"]}
            self._stage(db, row, "applying")
            tag = self._write("PUT", row, {**headers, "Content-Type": "text/vcard; charset=utf-8"}, row["wanted"])
            if tag:
                self._stage(db, row, "applying", tag)
            current = self._get(row["resource"])
            if not current or (tag and tag != current[1]) or not _same_card(current[0], row["wanted"]):
                raise ICloudError("The provider readback differs. Keep the receipt for inspection or conditional undo.")
            self._stage(db, row, "verified", current[1])
            return self._result(row, "verified", current[0])

    def rollback(self, token):
        with self._db() as db:
            row = self._load(db, token)
            if row["phase"] not in {"verified", "undoing", "undone", "applying"} or not row["applied_tag"]:
                raise ICloudError("Undo requires a verified provider version. Reconcile the saved receipt first.")
            live = self._get(row["resource"])
            original = row["original"]
            def restored(state):
                return state is None if original is None else bool(state and _same_card(state[0], original))
            if row["phase"] in {"undoing", "undone"} and restored(live):
                self._stage(db, row, "undone")
                return self._result(row, "rolled_back", live[0] if live else None)
            if row["phase"] == "undone" or not live or live[1] != row["applied_tag"]:
                raise ICloudError("Undo stopped because the iCloud contact changed.")
            self._stage(db, row, "undoing")
            headers = {"If-Match": row["applied_tag"]}
            if original is None:
                self._write("DELETE", row, headers)
            else:
                self._write("PUT", row, {**headers, "Content-Type": "text/vcard; charset=utf-8"}, original)
            current = self._get(row["resource"])
            if not restored(current):
                raise ICloudError("Undo could not be verified. Keep the receipt.")
            self._stage(db, row, "undone")
            return self._result(row, "rolled_back", current[0] if current else None)

    def inspect(self, token):
        with self._db() as db:
            row = self._load(db, token)
            return {**self._result(row, row["phase"]), "book_path": self.path}

    def receipts(self):
        """List the most recent local receipts for the configured account and collection."""
        with self._db() as db:
            rows = db.execute("SELECT id, resource, phase, CASE WHEN original IS NULL THEN NULL ELSE 1 END AS original FROM operations WHERE scope=? ORDER BY rowid DESC LIMIT 50",
                              (self.scope,))
            return [self._result(row, row["phase"]) for row in rows]

    def backup(self, token, destination):
        """Recover the pre-update vCard to a fresh private local file."""
        with self._db() as db:
            row = self._load(db, token)
            if row["original"] is None:
                raise ICloudError("A newly created resource had no original vCard.")
            # Publish the completed backup atomically and never replace an existing file.
            import tempfile
            name = None
            try:
                with tempfile.NamedTemporaryFile(dir=Path(destination).parent, delete=False) as out:
                    name = out.name
                    out.write(row["original"])
                    out.flush()
                    os.fsync(out.fileno())
                os.link(name, destination)
            except FileExistsError:
                raise ICloudError("Choose a new file path for the backup.") from None
            finally:
                if name:
                    os.unlink(name)
            return self._result(row, "backup_exported", row["original"])


class CloudConnectionSetup:
    """One short-lived book chooser for a private local review session."""

    TTL_SECONDS = 300

    def __init__(self, adapter_factory=None, discovery=None, clock=time.monotonic):
        self._factory = adapter_factory or self._configured_adapter
        self._discover = discovery or discover_books
        self._clock = clock
        self._lock = threading.Lock()
        self._generation = 0
        self._pending = None
        self._timer = None

    @staticmethod
    def _configured_adapter(book, user, password):
        return ICloudContacts(book, user, password, os.getenv("CONTACTS_ICLOUD_JOURNAL_DIR") or DEFAULT_JOURNAL)

    def _clear(self):
        self._pending = None
        self._generation += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def cancel(self):
        with self._lock:
            self._clear()

    def _expire(self, generation):
        with self._lock:
            if self._generation == generation:
                self._clear()

    def start(self, user, password):
        with self._lock:
            self._clear()
            generation = self._generation
        if fcntl is None:
            raise ICloudError("Start iCloud review on macOS, Linux or WSL.")
        if (not isinstance(user, str) or not 1 <= len(user) <= 320 or not user.isprintable()
                or any(ch.isspace() or ch == ":" for ch in user)
                or not isinstance(password, str) or not 1 <= len(password) <= 256
                or not password.isprintable() or any(ch.isspace() for ch in password)):
            raise ICloudSetupError("bad_input", "Enter the Apple Account and its app-specific password.")
        try:
            books = self._discover(user, password)
        except ICloudHTTPError as error:
            if error.status == 401:
                raise ICloudSetupError("authentication", "Apple rejected the provided sign-in.") from None
            if error.status == 403:
                raise ICloudSetupError("forbidden", "Apple denied access to iCloud Contacts.") from None
            if error.status == 429 or 500 <= error.status <= 599:
                raise ICloudSetupError("provider_unavailable", "iCloud Contacts is temporarily unavailable.") from None
            raise ICloudSetupError("provider_format", "Apple returned an unexpected CardDAV response.") from None
        except ICloudConnectionError:
            raise ICloudSetupError("network", "Could not establish an HTTPS connection to iCloud.") from None
        except ICloudError:
            raise ICloudSetupError("provider_format", "Apple returned unexpected address-book metadata.") from None
        except (OSError, ValueError, http.client.HTTPException):
            # Keep transport diagnostics, credentials and identifiers out of local responses.
            raise ICloudSetupError("provider_unavailable", "iCloud address-book discovery could not be completed.") from None
        if not books:
            raise ICloudSetupError("no_books", "No iCloud address books were found.")
        labels, choices = [], {}
        for book in books:
            _book_url(book["url"])
            key = secrets.token_urlsafe(18)
            name = "".join(c for c in (book.get("name") or "") if c.isprintable())[:150].strip()
            if not name or password in name:
                name = f"Address book {len(labels) + 1}"
            labels.append({"id": key, "name": name})
            choices[key] = book["url"]
        with self._lock:
            if generation != self._generation:
                raise ICloudError("This setup was cancelled or replaced.")
            self._pending = (self._clock() + self.TTL_SECONDS, user, password, choices)
            self._timer = threading.Timer(self.TTL_SECONDS, self._expire, args=(generation,))
            self._timer.daemon = True
            self._timer.start()
        return labels

    def finish(self, book_id):
        with self._lock:
            if self._pending is None or self._pending[0] <= self._clock():
                self._clear()
                raise ICloudError("The book selection has expired. Start iCloud setup again.")
            _, user, password, choices = self._pending
            if not isinstance(book_id, str) or book_id not in choices:
                raise ICloudError("Choose an address book from the active setup.")
            book = choices[book_id]
            self._clear()
        return self._factory(book, user, password)


def terminal_setup():
    if fcntl is None:
        raise ICloudError("Start iCloud review on macOS, Linux or WSL.")
    if not sys.stdin.isatty():
        raise ICloudError("Open a local interactive terminal for private setup.")
    user = os.getenv("CONTACTS_ICLOUD_USER") or input("Apple Account (email): ").strip()
    password = os.getenv("CONTACTS_ICLOUD_APP_PASSWORD")
    if not password:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                password = getpass.getpass("Apple app-specific password (hidden): ")
            except getpass.GetPassWarning:
                raise ICloudError("A terminal with hidden password entry is required.") from None
    book = os.getenv("CONTACTS_ICLOUD_BOOK_URL")
    if book:
        _book_url(book)
    else:
        books = discover_books(user, password)
        if not books:
            raise ICloudError("No iCloud address-book collections were returned.")
        print("Select the address book for this review:")
        for index, item in enumerate(books, 1):
            display = "".join(ch for ch in (item["name"] or "") if ch.isprintable())[:150]
            print(f'{index}. {display} ({item["url"]})')
        choice = input("Book number (Enter to cancel): ").strip()
        if not choice.isascii() or not choice.isdecimal() or not 1 <= len(choice) <= 5:
            raise ICloudError("Setup cancelled. No book was selected.")
        index = int(choice) - 1
        if not 0 <= index < len(books):
            raise ICloudError("Select a listed address book.")
        book = books[index]["url"]
    return book, user, password


def interactive_review():
    book, user, password = terminal_setup()
    # The server and agent clients share from_env(). Scope prompted values to
    # this process and clear them before starting the browser session.
    from review_server import HTML, ReviewServer
    settings = {"CONTACTS_ICLOUD_BOOK_URL": book, "CONTACTS_ICLOUD_USER": user,
                "CONTACTS_ICLOUD_APP_PASSWORD": password}
    previous = {key: os.environ.get(key) for key in settings}
    try:
        os.environ.update(settings)
        server = ReviewServer(0, HTML.read_text(encoding="utf-8"), mode="connected")
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    with server:
        print(f"Open {server.entry_url} in your browser. Press Ctrl+C to close.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("review", "status", "books", "receipts", "backup", "inspect", "commit", "rollback"))
    parser.add_argument("receipt", nargs="?")
    parser.add_argument("--out", help="A new local file path for backup export")
    args = parser.parse_args()
    adapter = ICloudContacts.from_env()
    needs_receipt = args.action in {"backup", "inspect", "commit", "rollback"}
    if bool(args.out) != (args.action == "backup"):
        parser.error("Use --out NEW.vcf only for the backup command.")
    if needs_receipt != bool(args.receipt):
        parser.error("Use an exact receipt for backup, inspect, commit or rollback.")
    try:
        if args.action == "review":
            interactive_review()
            return 0
        if args.action == "receipts":
            answer = adapter.receipts()
        elif args.action == "backup":
            answer = adapter.backup(args.receipt, args.out)
        elif args.action == "books":
            answer = discover_books(os.getenv("CONTACTS_ICLOUD_USER"), os.getenv("CONTACTS_ICLOUD_APP_PASSWORD"))
        elif needs_receipt:
            answer = getattr(adapter, args.action)(args.receipt)
        else:
            answer = adapter.status()
    except (KeyboardInterrupt, EOFError):
        return 1
    except (ICloudError, OSError, sqlite3.Error) as exc:
        print(str(exc) if isinstance(exc, ICloudError) else "The private recovery journal could not be accessed.",
              file=sys.stderr)
        return 1
    print(json.dumps(answer, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
