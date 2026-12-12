#!/usr/bin/env python3
"""Build the installable skill and desktop plugin ZIPs without publishing them."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import zipfile


REPO = Path(__file__).resolve().parents[1]
SLUG = "apple-contacts-audit"
SKILL_DIR = Path(".agents", "skills", SLUG)
SKILL_FILES = (
    "SKILL.md",
    "agents/openai.yaml",
    "Contacts.command",
    "scripts/local_book.py",
    "assets/merge_review.html",
    "assets/synthetic.vcf",
    "scripts/review_queue.py",
    "scripts/trial_book.py",
    "references/exports.md",
    "references/review-and-apply.md",
    "scripts/audit_vcards.py",
    "scripts/contacts_mcp.py",
    "scripts/icloud_contacts.py",
    "scripts/merge_cards.py",
    "scripts/public_sources.py",
    "scripts/review_fields.py",
    "scripts/review_server.py",
)
DESCRIPTION = "Review vCards locally, merge duplicates in a reversible copy, and export a new address book."
DEFAULT_PUBLISHER = "Apple Contacts Audit contributors"
SEMVER = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


def read_release_file(path):
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"release input must be relative to the repository: {path}")
    current = REPO
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"release input is a symlink: {current.relative_to(REPO)}")
    if not current.is_file():
        raise ValueError(f"release input must be a regular file: {path}")
    return current.read_bytes()


def json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def archive_bytes(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, content in sorted(entries.items()):
            # Fixed metadata and uncompressed entries produce the same bytes across platforms.
            entry = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (0o100755 if path.endswith(".command") else 0o100644) << 16
            archive.writestr(entry, content)
    return buffer.getvalue()


def release_archives(version, publisher=DEFAULT_PUBLISHER):
    if not SEMVER.fullmatch(version):
        raise ValueError("version must have three numeric components, for example 0.1.0")

    publisher = publisher.strip()
    if not publisher or len(publisher) > 80 or not publisher.isprintable():
        raise ValueError("publisher must be a printable display name of 1 to 80 characters")

    skill = {
        f"{SLUG}/{path}": read_release_file(SKILL_DIR / path)
        for path in SKILL_FILES
    }
    skill[f"{SLUG}/LICENSE"] = read_release_file(Path("LICENSE"))
    stamp = re.search(rb'^VERSION = "([0-9.]+)"$', skill[f"{SLUG}/scripts/contacts_mcp.py"], re.M)
    if not stamp or stamp.group(1).decode("ascii") != version:
        raise ValueError("The requested package version must match the MCP server version")
    plugin_skill = {f"skills/{path}": content for path, content in skill.items()}
    base_manifest = {
        "name": SLUG,
        "version": version,
        "description": DESCRIPTION,
        "author": {"name": publisher},
    }

    icon_path = "assets/icon.svg"
    openai_manifest = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        **base_manifest,
        "extensions": {
            "com.openai": {
                "requires_local_executor": True,
                "interface": {
                    "displayName": "Apple Contacts Audit",
                    "shortDescription": "Review and update contact fields",
                    "longDescription": (
                        "Audit vCard exports, choose fields in a three-column merge, review public sources, "
                        "and prepare conditional iCloud saves. Includes a local stdio MCP server."
                    ),
                    "developerName": publisher,
                    "category": "Productivity",
                    "composerIcon": f"./{icon_path}",
                    "logo": f"./{icon_path}",
                    "defaultPrompt": ["Compare two contacts, keep the original name, and preview the incoming address."],
                },
            }
        },
    }
    claude_manifest = {"displayName": "Apple Contacts Audit", **base_manifest}

    return {
        f"{SLUG}-{version}.zip": archive_bytes(skill),
        f"{SLUG}-openai-{version}.zip": archive_bytes({
            **plugin_skill,
            "plugin.json": json_bytes(openai_manifest),
            icon_path: read_release_file(Path("scripts", "release-assets", "icon.svg")),
        }),
        f"{SLUG}-claude-{version}.zip": archive_bytes({
            **plugin_skill,
            ".claude-plugin/plugin.json": json_bytes(claude_manifest),
        }),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="Release version, for example 0.1.0")
    parser.add_argument("--out", required=True, type=Path, help="New directory for the release files")
    parser.add_argument("--publisher", default=DEFAULT_PUBLISHER, help="Public publisher display name")
    args = parser.parse_args()
    try:
        archives = release_archives(args.version, args.publisher)
        args.out.mkdir(parents=True)
        checksums = []
        for name, content in sorted(archives.items()):
            with (args.out / name).open("xb") as archive:
                archive.write(content)
            checksums.append(f"{hashlib.sha256(content).hexdigest()}  {name}\n")
        with (args.out / "SHA256SUMS").open("x", encoding="ascii", newline="\n") as manifest:
            manifest.writelines(checksums)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Release build failed: {error}\n")
    print(f"Built {len(archives)} ZIPs and SHA256SUMS in {args.out}")


if __name__ == "__main__":
    main()
