"""Review two vCards and construct a third, independent card."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import re

from audit_vcards import (
    InvalidExport, LABEL, compact_phone_value, display_text, parse_cards, phone_key, summarize,
)


IDENTITY_FIELDS = {"VERSION", "UID", "REV", "X-ABUID", "PRODID", "SOURCE"}
GROUP_COMPANIONS = {"X-ABLABEL", "X-ABADR", "X-CONTACTS-SOURCE"}
REPEATABLE_FIELDS = {"ADR", "EMAIL", "IMPP", "TEL", "URL", "CATEGORIES"}
CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


@dataclass(frozen=True)
class Card:
    id: str
    scope: str
    name: str
    version: str
    properties: list
    fields: dict
    groups: dict


@dataclass(frozen=True)
class Books:
    scopes: dict
    cards: dict
    evidence: list


def _group(prop):
    return prop.header.split(";", 1)[0].rpartition(".")[0].lower()


def _field(prop):
    if prop.name in {"FN", "N"}:
        return "NAME"
    return "PROPERTY:NAME" if prop.name == "NAME" else prop.name


def _companion(prop):
    return prop.name in GROUP_COMPANIONS and bool(_group(prop))


def _card(card_id, scope, properties):
    fields = defaultdict(list)
    groups = defaultdict(list)
    for prop in properties:
        group = _group(prop)
        if group:
            groups[group].append(prop)
        if prop.name not in IDENTITY_FIELDS and not _companion(prop):
            fields[_field(prop)].append(prop)

    name = next((display_text(prop.value) for prop in fields["NAME"]
                 if prop.name == "FN" and prop.value.strip()), "")
    if not name:
        name = next((display_text(prop.value, structured=True).strip() for prop in fields["NAME"]
                     if prop.name == "N" and prop.value.strip("; ")), "")
    version = next(prop.value for prop in properties if prop.name == "VERSION")
    return Card(card_id, scope, name, version, properties, dict(fields), dict(groups))


def load_books(sources):
    """Parse scoped exports while retaining snapshot identities and group metadata."""
    scopes, cards = {}, {}
    evidence_index = defaultdict(list)
    for scope, raw, expected in sources:
        if not isinstance(scope, str) or not LABEL.fullmatch(scope) or scope in scopes:
            raise InvalidExport("Expected distinct lowercase source labels")
        if expected is not None and (type(expected) is not int or expected < 0):
            raise InvalidExport(f"{scope}: expected count must be a non-negative integer")
        count = 0
        try:
            for count, (line, properties) in enumerate(parse_cards(raw), 1):
                summary, signals = summarize(scope, count, line, properties)
                card_id = summary["id"]
                cards[card_id] = _card(card_id, scope, properties)
                for kind, keys in signals.items():
                    for key in keys:
                        evidence_index[kind, key].append(card_id)
        except InvalidExport as error:
            raise InvalidExport(f"{scope}: {error}") from None
        if not count:
            raise InvalidExport(f"{scope}: no vCards found")

        status = "unverified" if expected is None else ("matched" if expected == count else "mismatch")
        scopes[scope] = {
            "scope": scope,
            "sha256": sha256(raw).hexdigest(),
            "cards_parsed": count,
            "count_check": status,
        }
    if not scopes:
        raise InvalidExport("Expected at least one vCard source")

    evidence = [{"kind": kind, "cards": members} for (kind, _), members in evidence_index.items()
                if len(members) > 1]
    evidence.sort(key=lambda item: (item["kind"], item["cards"]))
    return Books(scopes, cards, evidence)


def _card_info(card):
    return {"id": card.id, "scope": card.scope, "name": card.name}


def inventory(books):
    """Return card names and compact groups of matching signals."""
    return {
        "scopes": [dict(source) for source in books.scopes.values()],
        "cards": [_card_info(card) for card in books.cards.values()],
        "evidence": [{"kind": group["kind"], "cards": list(group["cards"])}
                     for group in books.evidence],
    }


def _pair(books, left_id, right_id):
    if not right_id and left_id in books.cards:
        left = books.cards[left_id]
        return left, Card("", left.scope, "Открытые источники", left.version, [], {}, {})
    if left_id == right_id:
        raise InvalidExport("Choose two different cards")
    try:
        return books.cards[left_id], books.cards[right_id]
    except KeyError:
        raise InvalidExport("Card not found in these snapshots") from None


def _supports_groups(card, field):
    for group in {_group(prop) for prop in card.fields.get(field, ())} - {""}:
        for prop in card.groups[group]:
            if prop.name == "X-ABADR" and field != "ADR":
                return False
            if not _companion(prop) and (prop.name in IDENTITY_FIELDS or _field(prop) != field):
                return False
    return True


def _has_formatted_name(card):
    names = [display_text(prop.value).strip() for prop in card.fields.get("NAME", ()) if prop.name == "FN"]
    structured_count = sum(prop.name == "N" for prop in card.fields.get("NAME", ()))
    return bool(names and all(names)
                and (card.version != "3.0" or (len(names) == 1 and structured_count <= 1)))


def _field_options(left, right, field):
    if not right.fields.get(field) or not _supports_groups(right, field):
        return ["left"]
    if field == "NAME" and not _has_formatted_name(right):
        return ["left"]
    options = ["left"]
    if _supports_groups(left, field):
        options.append("right")
    if field in REPEATABLE_FIELDS and left.fields.get(field):
        options.append("both")
    if field == "NOTE" and left.fields.get(field) and all(
            p.header.upper() == "NOTE" and not _dangling_escape(p.value)
            for card in (left, right) for p in card.fields[field]):
        options.append("both")
    return options


def _dangling_escape(value):
    return (len(value) - len(value.rstrip("\\"))) % 2


def _note(left, right):
    # Keep encoded text intact. Only collapse whole identical notes, never substrings.
    separator = r"\n\n"
    notes = list(dict.fromkeys(p.value for p in left.fields["NOTE"]))
    # Test boundaries in decoded text so a literal backslash-n cannot mimic a newline.
    originals = "\n\n" + display_text(separator.join(notes)) + "\n\n"
    for value in dict.fromkeys(p.value for p in right.fields["NOTE"]):
        if "\n\n" + display_text(value) + "\n\n" not in originals:
            notes.append(value)
    return separator.join(notes)


def _unit_key(card, prop):
    """Only drop a redundant value if all parameters and attached labels agree."""
    group = _group(prop)
    members = card.groups.get(group, ())
    if group and any(p is not prop and not _companion(p) for p in members):
        return None
    header = prop.header.split(".", 1)[1] if group else prop.header
    companions = tuple(sorted(p.line.split(".", 1)[1] for p in members if p is not prop))
    value = prop.value
    if prop.name == "TEL" and compact_phone_value(prop):
        value = phone_key(display_text(value)) or value
    return header, value, companions


def _unique_right(left, right, selected, choices):
    union = {field for field, side in choices.items() if side == "both" and field in REPEATABLE_FIELDS}
    present = {_unit_key(left, p) for field in union for p in left.fields[field]}
    present.discard(None)
    skipped, groups = set(), set()
    for p in selected:
        if _field(p) in union and not _companion(p):
            key = _unit_key(right, p)
            if key in present:
                skipped.add(id(p))
                if _group(p):
                    groups.add(_group(p))
            elif key is not None:
                present.add(key)
    return [p for p in selected if id(p) not in skipped and _group(p) not in groups]


def _field_values(card, field):
    values = []
    for prop in card.fields.get(field, ()):
        item = {"value": prop.value, "header": prop.header}
        labels = [display_text(detail.value) for detail in card.groups.get(_group(prop), ())
                  if detail.name == "X-ABLABEL"]
        if labels:
            item["label"] = ", ".join(labels)
        metadata = [detail.line for detail in card.groups.get(_group(prop), ())
                    if _companion(detail) and detail.name != "X-ABLABEL"]
        if metadata:
            item["metadata"] = metadata
        values.append(item)
    return values


def _blockers(books, left, right):
    reasons = []
    if left.version != right.version:
        reasons.append("Cards use different vCard versions. Export both in the same format.")
    if any(books.scopes[card.scope]["count_check"] == "mismatch" for card in (left, right)):
        reasons.append("A selected source has an unmatched card count.")
    if (left.scope != right.scope
            and books.scopes[left.scope]["sha256"] == books.scopes[right.scope]["sha256"]):
        reasons.append("The selected sources are copies of the same export.")
    for card in (left, right):
        if any(prop.name in {"KIND", "X-ADDRESSBOOKSERVER-KIND"}
               and prop.value.strip().lower() != "individual" for prop in card.properties):
            reasons.append("Only individual contact cards can be exported from this review.")
            break
    if any(CONTROL_CHARACTERS.search(prop.line) for card in (left, right) for prop in card.properties):
        reasons.append("A selected card contains unsupported control characters.")
    if any(prop.name == "CLIENTPIDMAP" or "PID" in prop.params
           for card in (left, right) for prop in card.properties):
        reasons.append("A selected card contains provider-specific property identifiers.")
    # A companion without a primary on B has no selectable field. Never
    # discard it silently or attach it to a coincidentally named group on A.
    primary_groups = {_group(p) for props in right.fields.values() for p in props}
    if any(_companion(p) and _group(p) not in primary_groups for p in right.properties):
        reasons.append("The right card contains unattached grouped metadata.")
    allowed_name = _has_formatted_name(left) or "right" in _field_options(left, right, "NAME")
    if not allowed_name:
        reasons.append("A formatted name is required in the exported card.")
    return reasons


def compare(books, left_id, right_id):
    """Return field choices and eligibility for constructing a new card."""
    left, right = _pair(books, left_id, right_id)
    warnings = _blockers(books, left, right)
    can_export = not warnings
    if left.scope != right.scope:
        warnings.append("The cards belong to different source scopes. Export creates a separate file.")
    if any(books.scopes[card.scope]["count_check"] == "unverified" for card in (left, right)):
        warnings.append("The card count was not independently checked for a selected source.")
    if can_export and not _has_formatted_name(left):
        warnings.append("Select the right card's name before exporting.")

    fields = []
    for field in dict.fromkeys(["NAME", *left.fields, *right.fields]):
        left_values = _field_values(left, field)
        right_values = _field_values(right, field)
        if not left_values and not right_values:
            continue
        options = _field_options(left, right, field)
        if (right_values and options == ["left"]
                and not (_supports_groups(left, field) and _supports_groups(right, field))):
            warnings.append(f"{field} shares grouped metadata with another property. Only the left choice is available.")
        row = {"id": field, "left": left_values, "right": right_values,
               "options": options, "default": "left"}
        if "both" in options:
            chosen = _unique_right(left, right, list(right.fields[field]), {field: "both"})
            if field == "NOTE":
                row["both"] = [{"header": "NOTE", "value": _note(left, right)}]
            else:
                keep = {id(p) for p in chosen}
                row["both"] = left_values + [value for p, value in zip(right.fields[field], right_values)
                                              if id(p) in keep]
        fields.append(row)
    return {"left": _card_info(left), "right": _card_info(right), "fields": fields,
            "warnings": warnings, "can_export": can_export}


def _selected_properties(card, choices, side):
    primaries = [prop for prop in card.properties
                 if prop.name not in IDENTITY_FIELDS and not _companion(prop)]
    all_primary_groups = {_group(prop) for prop in primaries}
    chosen_groups = {_group(prop) for prop in primaries
                     if choices.get(_field(prop), "left") in (side, "both")}
    for prop in card.properties:
        if prop.name in IDENTITY_FIELDS:
            continue
        if _companion(prop):
            group = _group(prop)
            if group in chosen_groups or (side == "left" and group not in all_primary_groups):
                yield prop
        elif choices.get(_field(prop), "left") in (side, "both"):
            yield prop


def _right_group_names(left, right, chosen):
    # Reserve groups on either input, including those removed by a field choice.
    used = set(left.groups) | set(right.groups)
    collisions = {_group(prop) for prop in chosen} & set(left.groups)
    remapped = {}
    number = 1
    for group in sorted(collisions):
        while f"item{number}" in used:
            number += 1
        fresh = f"item{number}"
        remapped[group] = fresh
        used.add(fresh)
    return remapped


def _fold_line(line):
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return encoded
    parts = []
    part = bytearray()
    for char in line:
        point = char.encode("utf-8")
        if len(part) + len(point) > 75:
            parts.append(bytes(part))
            part = bytearray(b" ")
        part.extend(point)
    parts.append(bytes(part))
    return b"\r\n".join(parts)


def merge_vcard(books, left_id, right_id, choices):
    """Export one newly composed card. The supplied snapshots are never modified."""
    if not isinstance(choices, dict) or not choices:
        raise InvalidExport("Choose at least one field before exporting")
    left, right = _pair(books, left_id, right_id)
    blockers = _blockers(books, left, right)
    if blockers:
        raise InvalidExport(blockers[0])

    for field, option in choices.items():
        if (field not in left.fields and field not in right.fields
                or not isinstance(option, str) or option not in _field_options(left, right, field)):
            raise InvalidExport("Unsupported field selection")
    if not _has_formatted_name(right if choices.get("NAME") == "right" else left):
        raise InvalidExport("Select a card with a formatted name before exporting")

    selected_left = list(_selected_properties(left, choices, "left"))
    selected_right = list(_selected_properties(right, choices, "right"))
    selected_right = _unique_right(left, right, selected_right, choices)
    if choices.get("NOTE") == "both":
        selected_left = [p for p in selected_left if p.name != "NOTE"]
        selected_right = [p for p in selected_right if p.name != "NOTE"]
    remapped = _right_group_names(left, right, selected_right)
    lines = ["BEGIN:VCARD", f"VERSION:{left.version}"]
    lines.extend(prop.line for prop in selected_left)
    for prop in selected_right:
        group = remapped.get(_group(prop))
        lines.append(f"{group}.{prop.line.partition('.')[2]}" if group else prop.line)

    if left.version == "3.0" and not any(prop.name == "N" for prop in selected_left + selected_right):
        lines.append("N:;;;;")
    if choices.get("NOTE") == "both":
        lines.append("NOTE:" + _note(left, right))
    lines.append("END:VCARD")
    return b"\r\n".join(_fold_line(line) for line in lines) + b"\r\n"
