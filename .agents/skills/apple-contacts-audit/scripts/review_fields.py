"""Compose selected evidence and apply only the reviewed fields to a live snapshot."""

import base64
import json
from hashlib import sha256

from audit_vcards import display_text, email_key, parse_cards, phone_key
from merge_cards import (
    _card, _companion, _fold_line,
    _group, _right_group_names, _supports_groups,
)


def one_card(raw):
    entries = list(parse_cards(raw))
    if len(entries) != 1:
        raise ValueError("Select exactly one contact.")
    return _card("target", "target", entries[0][1])


def uid(card):
    values = [prop.value for prop in card.properties if prop.name == "UID"]
    if len(values) != 1 or not values[0].strip():
        raise ValueError("The left card needs its original unique UID to update an existing contact.")
    return values[0]


def field_properties(card, field):
    primary = card.fields.get(field, ())
    groups = {_group(prop) for prop in primary} - {""}
    members = {id(prop) for prop in primary}
    return [prop for prop in card.properties if id(prop) in members or
            (_companion(prop) and _group(prop) in groups)]


def field_signature(card, field):
    return [prop.line for prop in field_properties(card, field)]


def _text(value):
    if not isinstance(value, str) or not value or not value.isprintable():
        raise ValueError("The public source contains unsupported text.")
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")


def _bytes(lines):
    return b"\r\n".join(_fold_line(line) for line in lines) + b"\r\n"


def apply_facts(raw, facts, fetch_photo):
    if not facts:
        return raw
    card = one_card(raw)
    replacements = {}
    used_groups = set(card.groups)
    for fact in facts:
        field = fact["field"]
        if field not in {"TITLE", "ROLE", "ORG", "PHOTO"} or not fact.get("eligible"):
            raise ValueError("This suggestion cannot be applied.")
        if field in replacements or not _supports_groups(card, field):
            raise ValueError("Choose one value per field, without shared group metadata.")
        group = "source1"
        number = 1
        while group in used_groups:
            number += 1
            group = f"source{number}"
        used_groups.add(group)
        if field == "PHOTO":
            mime, data = fetch_photo(fact["value"])
            encoded = base64.b64encode(data).decode("ascii")
            if card.version == "3.0":
                line = f"PHOTO;ENCODING=b;TYPE={mime.split('/')[1].upper()}:{encoded}"
            else:
                line = f"PHOTO:data:{mime};base64,{encoded}"
        else:
            line = f"{field}:{_text(fact['value'])}"
        evidence = {key: fact[key] for key in (
            "source_url", "statement_url", "checked_at", "author", "license", "license_url"
        ) if fact.get(key)}
        replacements[field] = [
            f"{group}.{line}",
            f"{group}.X-CONTACTS-SOURCE:{_text(json.dumps(evidence, ensure_ascii=False))}",
        ]
    remove = {id(prop) for field in replacements for prop in field_properties(card, field)}
    lines = ["BEGIN:VCARD", *(p.line for p in card.properties if id(p) not in remove)]
    for selected in replacements.values():
        lines.extend(selected)
    return _bytes([*lines, "END:VCARD"])


def check_imported_target(left, target):
    """Reject contradictory identity hints. A file UID is not a book binding."""
    if not left.name.strip() or left.name != target.name:
        raise ValueError("The target name does not match the imported contact.")

    def values(card, field, normalize):
        return {normalize(p.value) or p.value.strip()
                for p in card.fields.get(field, ()) if p.value.strip()}

    for field, normalize in (("TEL", phone_key), ("EMAIL", email_key)):
        source = values(left, field, normalize)
        live = values(target, field, normalize)
        if source and live and source.isdisjoint(live):
            raise ValueError("The target phone or email conflicts with the imported contact.")


def reviewed_update(left, current_raw, draft, fields):
    """Preserve live-only fields and provider IDs. Reject stale or mixed target fields."""
    live, result = one_card(current_raw), one_card(draft)
    if live.version != left.version or live.version != result.version or uid(live) != uid(left):
        raise ValueError("The live contact's UID or version differs from the selected source.")
    if any(p.name in {"KIND", "X-ADDRESSBOOKSERVER-KIND"} and p.value.strip().lower() != "individual"
           for p in live.properties):
        raise ValueError("The live target is a group. Choose an individual contact.")
    if not fields:
        raise ValueError("Choose at least one change to the existing contact.")
    if any(p.name == "CLIENTPIDMAP" or "PID" in p.params for p in live.properties):
        raise ValueError("The live card contains unsupported provider property identifiers.")
    for field in fields:
        if (field_signature(left, field) != field_signature(live, field)
                or not _supports_groups(live, field) or not _supports_groups(result, field)):
            raise ValueError(f"{field} changed or shares metadata. Refresh and review the current card.")
    removed = {id(prop) for field in fields for prop in field_properties(live, field)}
    added = {id(prop) for field in fields for prop in field_properties(result, field)}
    selected = [prop for prop in result.properties if id(prop) in added]
    rename = _right_group_names(live, result, selected)
    lines = ["BEGIN:VCARD", *(p.line for p in live.properties if id(p) not in removed)]
    for prop in selected:
        group = rename.get(_group(prop))
        lines.append(f"{group}.{prop.line.partition('.')[2]}" if group else prop.line)
    return _bytes([*lines, "END:VCARD"])


def visible_values(card, field):
    if card is None:
        return []
    values = []
    for prop in card.fields.get(field, ()):
        if field == "PHOTO":
            fingerprint = sha256(prop.value.encode()).hexdigest()[:12]
            values.append(f"Photo · {fingerprint}")
        else:
            label = ", ".join(display_text(p.value) for p in card.groups.get(_group(prop), ())
                              if p.name == "X-ABLABEL")
            values.append(f"{prop.header}: {display_text(prop.value)}" + (f" ({label})" if label else ""))
    return values


def diff(before, after):
    fields = dict.fromkeys([*(before.fields if before else ()), *after.fields])
    return [{"field": field, "before": visible_values(before, field), "after": visible_values(after, field)}
            for field in fields if field_signature(after, field) !=
            (field_signature(before, field) if before else [])]
