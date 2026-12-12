#!/usr/bin/env python3
"""Inventory UTF-8 vCard exports and report potential duplicates locally."""

import argparse
import base64
import binascii
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import unicodedata


CONTENT_LINE = re.compile(r'((?:[^":]|"[^"]*")*):(.*)')
PROPERTY = re.compile(r"(?:[a-z0-9-]+\.)?([a-z0-9-]+)", re.I | re.ASCII)
LABEL = re.compile(r"[a-z][a-z0-9-]{0,39}", re.ASCII)
INTERNATIONAL_PHONE = re.compile(r"\+([1-9](?:[0-9]|[ ().-])*)(?:;ext=([0-9]+))?", re.I)
PREVIEW_PHONE = re.compile(r"(tel:)?\+([1-9][0-9 ().-]*)(\\?;ext=[0-9]+)?", re.I | re.ASCII)
EMAIL = re.compile(r"([^@\s<>]+)@([^@\s<>.]+(?:\.[^@\s<>.]+)+)")
IMAGE_DATA = re.compile(r"data:image/[a-z0-9.+-]+(?:;[^;,]+)*;base64,(.*)", re.I)
METADATA = {"VERSION", "UID", "REV", "PRODID", "X-ABUID"}
STRUCTURED = {"N", "ADR", "ORG", "GENDER"}
NAME_FIELDS = {"FN", "N", "KIND"}
ESCAPES = {"n": "\n", "\\": "\\", ",": ",", ";": ";"}


class InvalidExport(ValueError):
    """An input error whose message can be displayed without card values."""


@dataclass(frozen=True)
class Property:
    name: str
    params: dict
    value: str
    line: str
    header: str
    source_line: int
    repeated_value_parameter: bool


def unfold(data):
    physical_lines = data.removeprefix(b"\xef\xbb\xbf").splitlines()
    parts = []
    start = 0
    for line_number, line in enumerate(physical_lines, 1):
        if line.startswith((b" ", b"\t")):
            if not parts or not parts[0]:
                raise InvalidExport(f"line {line_number}: orphan folded line")
            parts.append(line[1:])
            continue
        if parts:
            yield start, b"".join(parts)
        start, parts = line_number, [line]
    if parts:
        yield start, b"".join(parts)


def parse_cards(data):
    start = 0
    properties = []
    for line_number, raw in unfold(data):
        if not raw:
            continue
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidExport(f"line {line_number}: expected UTF-8") from None
        if line.upper() == "BEGIN:VCARD":
            if start:
                raise InvalidExport(f"line {line_number}: nested vCard")
            start = line_number
        elif not start:
            raise InvalidExport(f"line {line_number}: content outside a vCard")
        elif line.upper() == "END:VCARD":
            versions = [item.value for item in properties if item.name == "VERSION"]
            if versions not in (["3.0"], ["4.0"]):
                raise InvalidExport(f"line {start}: expected one VERSION of 3.0 or 4.0")
            yield start, properties
            start, properties = 0, []
        else:
            properties.append(parse_property(line, line_number))
    if start:
        raise InvalidExport(f"line {start}: vCard has no END:VCARD")


def parse_property(line, line_number):
    match = CONTENT_LINE.fullmatch(line)
    if match is None or "\x00" in line:
        raise InvalidExport(f"line {line_number}: malformed property")
    header, value = match.groups()
    token = header.partition(";")[0]
    parameters = re.findall(r';((?:[^;"]|"[^"]*")*)', header[len(token):])
    property_match = PROPERTY.fullmatch(token)
    if property_match is None:
        raise InvalidExport(f"line {line_number}: invalid property name")
    name = property_match[1].upper()
    if name in {"BEGIN", "END"}:
        raise InvalidExport(f"line {line_number}: unsupported vCard boundary")
    params = {}
    repeated_value_parameter = False
    for parameter in parameters:
        key, separator, setting = parameter.partition("=")
        if not separator or not re.fullmatch(r"[A-Za-z0-9-]+", key):
            raise InvalidExport(f"line {line_number}: unsupported property parameter")
        key = key.upper()
        if key in params and key in {"ENCODING", "CHARSET"}:
            raise InvalidExport(f"line {line_number}: repeated encoding or charset")
        if key == "VALUE" and key in params:
            repeated_value_parameter = True
        params[key] = setting.strip('"').upper()
    if params.get("CHARSET") not in (None, "UTF-8", "UTF8"):
        raise InvalidExport(f"line {line_number}: unsupported charset")
    if params.get("ENCODING") not in (None, "B", "BASE64"):
        raise InvalidExport(f"line {line_number}: unsupported property encoding")
    if params.get("ENCODING") and name in {"VERSION", "FN", "N", "EMAIL", "TEL"}:
        raise InvalidExport(f"line {line_number}: unsupported encoding for text or identifier")
    return Property(name, params, value, line, header, line_number, repeated_value_parameter)


def display_text(value, structured=False):
    pattern = r"\\[nN\\,;]|[;,]" if structured else r"\\[nN\\,;]"
    return re.sub(pattern, lambda m: ESCAPES[m[0][-1].lower()] if len(m[0]) == 2 else " ", value)


def name_key(value):
    return " ".join(unicodedata.normalize("NFC", value).lower().split())


def email_key(value):
    match = EMAIL.fullmatch(value.strip())
    if match:
        return f"{match[1]}@{match[2].lower()}"
    return None


def phone_key(value):
    value = value.strip()
    if value[:4].lower() == "tel:":
        value = value[4:]
    match = INTERNATIONAL_PHONE.fullmatch(value)
    if not match:
        return None
    digits = re.sub(r"[^0-9]", "", match[1])
    if 2 <= len(digits) <= 15:
        return digits, match[2] or ""
    return None


def compact_phone_value(item):
    match = PREVIEW_PHONE.fullmatch(item.value)
    if not match or item.repeated_value_parameter:
        return None
    scheme, display, extension = match.groups()
    value_kind = item.params.get("VALUE")
    if value_kind not in (None, "URI" if scheme else "TEXT"):
        return None
    if scheme and (" " in display or (extension or "").startswith("\\")):
        return None

    # Parenthesized digits may be visual grouping. An optional trunk prefix
    # such as "(0)" is ambiguous and requires review.
    outside_groups = re.sub(r"\([1-9][0-9]*\)", "", display)
    if "(" in outside_groups or ")" in outside_groups or display[-1] in " .-":
        return None
    digits = re.sub(r"[^0-9]", "", display)
    if 2 <= len(digits) <= 15:
        return f"{scheme or ''}+{digits}{extension or ''}"
    return None


def tel_preview(report, card_id, phone_fields):
    scope = card_id.split(":", 1)[0]
    source = next(source for source in report["scopes"] if source["scope"] == scope)
    preview = {
        "schema_version": 1,
        "scope": scope,
        "card_id": card_id,
        "sha256": source["sha256"],
        "count_check": source["count_check"],
        "change": None,
    }
    status = "blocked"
    if source["count_check"] == "mismatch":
        reason = "source_count_mismatch"
    elif any(scope in group for group in report["identical_exports"]):
        reason = "identical_exports"
    elif phone_fields is None:
        reason = "card_not_found"
    elif not phone_fields:
        reason = "missing_tel"
    elif len(phone_fields) != 1:
        reason = "ambiguous_tel"
    else:
        phone = phone_fields[0]
        after = compact_phone_value(phone)
        if after is None:
            reason = "unsupported_phone_format"
        elif after == phone.value:
            status, reason = "unchanged", "already_compact"
        else:
            status, reason = "proposed", "international_phone_visual_separators"
            change = {
                "property": "TEL",
                "occurrence": 1,
                "source_line": phone.source_line,
                "header": phone.header,
                "before": phone.value,
                "after": after,
            }
            encoded = json.dumps([source["sha256"], card_id, change], sort_keys=True)
            change["id"] = sha256(encoded.encode("utf-8")).hexdigest()
            preview["change"] = change

    preview["status"] = status
    preview["reason"] = reason
    return preview


def photo_status(item):
    value = item.value.strip()
    if not value:
        return "empty"
    data = IMAGE_DATA.fullmatch(value)
    if data:
        payload = data[1]
    elif item.params.get("ENCODING") in {"B", "BASE64"}:
        payload = value
    elif re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", value) and not value.lower().startswith("data:"):
        return "reference"
    else:
        return "unrecognized"
    try:
        image = base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error):
        return "invalid_base64"
    headers = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")
    if image.startswith(headers) or (image.startswith(b"RIFF") and image[8:12] == b"WEBP"):
        return "image_header_detected"
    return "unknown_image_format"


def summarize(scope, index, line, properties):
    fields = Counter(item.name for item in properties)
    values = defaultdict(list)
    for item in properties:
        if item.name not in METADATA:
            values[item.name].append(item)
    names = {
        name_key(display_text(item.value, structured=field == "N"))
        for field in ("FN", "N")
        for item in values[field]
    } - {""}
    emails = {email_key(display_text(item.value)) for item in values["EMAIL"]} - {None}
    phones = {phone_key(item.value) for item in values["TEL"]} - {None}
    has_details = any(
        display_text(item.value, structured=item.name in STRUCTURED).strip()
        for items in values.values()
        for item in items
        if item.name not in NAME_FIELDS
    )
    flags = []
    if not names:
        flags.append("unnamed_with_data" if has_details else "no_name_or_details")
    elif not has_details:
        flags.append("name_only")
    if not any(item.value.strip() for key in ("TEL", "EMAIL") for item in values[key]):
        flags.append("no_phone_or_email")
    kind = next((item.value.lower() for item in values["KIND"]), "individual")
    if kind != "individual":
        flags.append("non_individual_kind")
    photos = Counter(photo_status(item) for item in values["PHOTO"])
    if set(photos) - {"image_header_detected"}:
        flags.append("photo_needs_review")

    card = {
        "id": f"{scope}:{index}",
        "scope": scope,
        "start_line": line,
        "fields": dict(sorted(fields.items())),
        "flags": flags,
        "photos": dict(sorted(photos.items())),
    }
    signals = {"name": names, "email": emails, "international_phone": phones}
    if has_details:
        payload = "\n".join(sorted(item.line for item in properties if item.name not in METADATA))
        signals["same_payload"] = {sha256(payload.encode("utf-8")).digest()}
    return card, signals


def audit(sources, expected):
    report, _ = build_audit(sources, expected)
    return report


def build_audit(sources, expected, preview_card_id=None):
    report = {"schema_version": 1, "scopes": [], "cards": [], "evidence": []}
    index = defaultdict(list)
    export_hashes = defaultdict(list)
    files_seen = set()
    phone_fields = None
    for scope, path in sources:
        try:
            if not path.is_file():
                raise InvalidExport("expected a regular vCard file")
            with path.open("rb") as stream:
                file = os.fstat(stream.fileno())
                if not stat.S_ISREG(file.st_mode):
                    raise InvalidExport("expected a regular vCard file")
                identity = file.st_dev, file.st_ino
                if identity in files_seen:
                    raise InvalidExport("the same input file was already assigned to another scope")
                files_seen.add(identity)
                data = stream.read()
        except OSError as error:
            raise InvalidExport(f"{scope}: unable to read input ({error.strerror})") from None
        except InvalidExport as error:
            raise InvalidExport(f"{scope}: {error}") from None
        digest = sha256(data).hexdigest()
        export_hashes[digest].append(scope)
        count = 0
        try:
            for count, (line, properties) in enumerate(parse_cards(data), 1):
                card, signals = summarize(scope, count, line, properties)
                report["cards"].append(card)
                if card["id"] == preview_card_id:
                    phone_fields = [item for item in properties if item.name == "TEL"]
                for kind, keys in signals.items():
                    for key in keys:
                        index[kind, key].append(card["id"])
        except InvalidExport as error:
            raise InvalidExport(f"{scope}: {error}") from None
        if count == 0:
            raise InvalidExport(f"{scope}: no vCards found")

        target = expected.get(scope)
        status = "unverified" if target is None else ("matched" if count == target else "mismatch")
        report["scopes"].append({
            "scope": scope,
            "sha256": digest,
            "cards_parsed": count,
            "expected_count": target,
            "count_check": status,
        })

    for (kind, _), members in index.items():
        if len(members) > 1:
            report["evidence"].append({"kind": kind, "cards": members})
    report["evidence"].sort(key=lambda item: (item["kind"], item["cards"]))
    report["identical_exports"] = [scopes for scopes in export_hashes.values() if len(scopes) > 1]
    preview = tel_preview(report, preview_card_id, phone_fields) if preview_card_id else None
    return report, preview


def write_report(path, report):
    # Publish the complete private file without overwriting an existing path.
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.link(stream.name, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", nargs=2, action="append", required=True, metavar=("SCOPE", "VCF"))
    parser.add_argument("--expected-count", nargs=2, action="append", default=[], metavar=("SCOPE", "N"))
    parser.add_argument("--out", type=Path, required=True, help="New report path in an existing directory")
    parser.add_argument("--preview-tel", metavar="SCOPE:CARD",
                        help="Preview a formatting change for the only TEL on a selected card")
    parser.add_argument("--preview-out", type=Path, help="New private JSON path for the TEL preview")
    args = parser.parse_args()

    scopes = [scope for scope, _ in args.source]
    if len(scopes) != len(set(scopes)) or any(not LABEL.fullmatch(scope) for scope in scopes):
        parser.error("source labels must be unique short lowercase labels (e.g. icloud)")
    expected = {}
    for scope, count in args.expected_count:
        if scope not in scopes or scope in expected or not re.fullmatch(r"[0-9]{1,12}", count):
            parser.error("each expected count needs a declared scope and a non-negative whole number")
        expected[scope] = int(count)
    if (args.preview_tel is None) != (args.preview_out is None):
        parser.error("--preview-tel and --preview-out must be supplied together")
    if args.preview_tel is not None:
        scope, _, card_number = args.preview_tel.partition(":")
        if scope not in scopes or not re.fullmatch(r"[1-9][0-9]{0,11}", card_number):
            parser.error("--preview-tel requires a declared scope and a 1-based card ID (e.g. icloud:1)")

    try:
        if args.preview_out is not None:
            audit_path = args.out.parent.resolve(strict=True) / args.out.name
            preview_path = args.preview_out.parent.resolve(strict=True) / args.preview_out.name
            if audit_path == preview_path:
                raise InvalidExport("report and preview paths must be different")
            if os.path.lexists(args.preview_out):
                raise InvalidExport("preview path already exists")
        sources = [(scope, Path(path)) for scope, path in args.source]
        report, preview = build_audit(sources, expected, args.preview_tel)
        write_report(args.out, report)
    except InvalidExport as error:
        print(f"Audit failed: {error}", file=sys.stderr)
        return 1
    except FileExistsError:
        print("Audit failed: report path already exists", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Audit failed: unable to create report ({error.strerror})", file=sys.stderr)
        return 1

    if preview is not None:
        try:
            write_report(args.preview_out, preview)
        except FileExistsError:
            print("Audit report written, but preview failed: preview path already exists", file=sys.stderr)
            return 1
        except OSError as error:
            print(f"Audit report written, but preview failed: {error.strerror}", file=sys.stderr)
            return 1
        print(f"TEL preview: {preview['status']}")

    for source in report["scopes"]:
        print(f"{source['scope']}: {source['cards_parsed']} cards, count check {source['count_check']}")
    print(f"{len(report['evidence'])} evidence groups written")
    return 2 if any(scope["count_check"] == "mismatch" for scope in report["scopes"]) else 0


if __name__ == "__main__":
    sys.exit(main())
