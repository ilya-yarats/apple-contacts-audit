from hashlib import sha256
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit/scripts/audit_vcards.py"


def card(*fields, version="3.0"):
    return "\r\n".join(("BEGIN:VCARD", f"VERSION:{version}", *fields, "END:VCARD", "")).encode()


class AuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def export(self, name, data):
        path = self.root / f"{name}.vcf"
        path.write_bytes(data)
        return path

    def run_audit(self, *args, output="report.json"):
        path = self.root / output
        run = subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args), "--out", str(path)],
            capture_output=True, text=True, check=False,
        )
        return run, path

    def read_report(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def evidence(self, report, kind):
        return [row["cards"] for row in report["evidence"] if row["kind"] == kind]

    def test_separate_scopes_keep_independent_counts_and_cross_scope_matches(self):
        home = self.export("home", card("FN:Алекс Андер", "EMAIL:alex@example.test"))
        work = self.export("work", card("FN:Alex Ander", "EMAIL:alex@EXAMPLE.TEST"))
        result, out = self.run_audit("--source", "icloud", home, "--source", "work", work,
                                     "--expected-count", "icloud", 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.read_report(out)
        self.assertEqual([s["count_check"] for s in report["scopes"]], ["matched", "unverified"])
        self.assertEqual(self.evidence(report, "email"), [["icloud:1", "work:1"]])
        self.assertEqual(self.evidence(report, "name"), [])

    def test_count_mismatch_writes_a_diagnostic_report(self):
        source = self.export("home", card("FN:Sample"))
        result, out = self.run_audit("--source", "icloud", source, "--expected-count", "icloud", 2)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.read_report(out)["scopes"][0]["count_check"], "mismatch")

    def test_byte_identical_independent_files_are_flagged(self):
        data = card("FN:Sample", "NOTE:Example")
        first = self.export("one", data)
        second = self.export("two", data)
        result, out = self.run_audit("--source", "one", first, "--source", "two", second)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_report(out)["identical_exports"], [["one", "two"]])

    def test_same_input_alias_is_rejected(self):
        source = self.export("home", card("FN:Sample"))
        alias = self.root / "alias.vcf"
        alias.symlink_to(source)
        result, out = self.run_audit("--source", "one", source, "--source", "two", alias)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(out.exists())

    def test_no_guessed_country_code_and_extensions_remain_distinct(self):
        data = b"".join(card(f"FN:Sample {i}", f"TEL:{number}") for i, number in enumerate([
            "+1 (202) 555-0100", "2025550100", "+12025550100;ext=7",
            "+12025550100;ext=8", "tel:+1-202-555-0100;ext=7", "+12025550100",
            "tel:2025550100;phone-context=+1", "002025550100",
        ], 1))
        result, out = self.run_audit("--source", "home", self.export("home", data))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.evidence(self.read_report(out), "international_phone"),
                         [["home:1", "home:6"], ["home:3", "home:5"]])

    def test_shared_household_and_inbox_signals_do_not_create_transitive_clusters(self):
        data = (
            card("FN:One Person", "TEL:+12025550100")
            + card("FN:Another Person", "TEL:+12025550100", "EMAIL:shared@example.test")
            + card("FN:Third Person", "EMAIL:shared@example.test")
        )
        result, out = self.run_audit("--source", "home", self.export("home", data))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.read_report(out)
        self.assertEqual(self.evidence(report, "international_phone"), [["home:1", "home:2"]])
        self.assertEqual(self.evidence(report, "email"), [["home:2", "home:3"]])
        self.assertEqual(self.evidence(report, "same_payload"), [])

    def test_email_plus_tags_and_local_case_are_distinct(self):
        data = b"".join(card("FN:Sample", f"EMAIL:{value}") for value in [
            "x+y@example.test", "x@example.test", "X+y@example.test", "x+y@Example.Test",
        ])
        result, out = self.run_audit("--source", "home", self.export("home", data))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.evidence(self.read_report(out), "email"), [["home:1", "home:4"]])

    def test_payload_includes_custom_fields_and_labels_but_ignores_metadata(self):
        details = ("FN:Sample", "item1.EMAIL:s@example.test", "item1.X-ABLabel:Home", "X-EXAMPLE:v")
        data = (
            card("UID:a", *details)
            + card("UID:b", "REV:20260101T000000Z", *reversed(details))
            + card("UID:c", *details[:2], "item1.X-ABLabel:Work", details[3])
            + card("UID:d", *details[:3], "X-EXAMPLE:w")
        )
        result, out = self.run_audit("--source", "home", self.export("home", data))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.evidence(self.read_report(out), "same_payload"), [["home:1", "home:2"]])

    def test_empty_and_unnamed_are_distinct(self):
        data = (
            card("FN:", "N:;;;;", "ORG:;", "ADR:;;;;;;", "UID:1")
            + card("N:;;;;", "NOTE:Useful detail", 'ADR;LABEL="Suite: 1; East":;;123 Example St;;;;')
            + card("FN:Sample")
            + card("X-PROVIDER-CUSTOM:nonempty")
        )
        result, out = self.run_audit("--source", "home", self.export("home", data))
        self.assertEqual(result.returncode, 0, result.stderr)
        flags = [row["flags"] for row in self.read_report(out)["cards"]]
        self.assertEqual([row[0] for row in flags],
                         ["no_name_or_details", "unnamed_with_data", "name_only", "unnamed_with_data"])

    def test_folded_utf8_and_photo_payloads(self):
        data = (
            card("FN:Лена", "PHOTO;ENCODING=b;TYPE=JPEG:/9j/\r\n\tAA==")
            + card("FN:Лена", "PHOTO:data:image/png;base64,not*$base64", version="4.0")
            + card("FN:Other", "PHOTO:https://example.test/photo")
            + card("FN:Other", "PHOTO;ENCODING=b:bm90IGFuIGltYWdl")
            + card("FN:Other", "PHOTO:", "PHOTO:data:image/gif;base64,R0lGODlh", version="4.0")
            + card("FN:Other")
        ).replace(b"\xd0\x9b", b"\xd0\r\n \x9b", 1)
        result, out = self.run_audit("--source", "home", self.export("home", b"\xef\xbb\xbf" + data))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.read_report(out)
        self.assertIn(["home:1", "home:2"], self.evidence(report, "name"))
        self.assertEqual([row["photos"] for row in report["cards"]], [
            {"image_header_detected": 1}, {"invalid_base64": 1}, {"reference": 1},
            {"unknown_image_format": 1}, {"empty": 1, "image_header_detected": 1}, {},
        ])

    def test_report_is_private_deterministic_and_input_is_unchanged(self):
        data = card("FN:Secret Person", "EMAIL:secret@example.test", "NOTE:Private note",
                    "TEL:+12025550100", "PHOTO;ENCODING=b:/9j/AA==")
        source = self.export("private-name", data)
        result, out = self.run_audit("--source", "home", source)
        rerun, out2 = self.run_audit("--source", "home", source, output="second.json")
        self.assertEqual((result.returncode, rerun.returncode), (0, 0), result.stderr)
        self.assertEqual(out.read_bytes(), out2.read_bytes())
        self.assertEqual(source.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode) & 0o077, 0)
        for value in ("Secret Person", "secret@example.test", "Private note",
                      "+12025550100", "/9j/AA==", source.name):
            self.assertNotIn(value, out.read_text() + result.stdout + result.stderr)

    def test_report_cannot_overwrite_the_input_or_an_existing_symlink(self):
        data = card("FN:Sample")
        source = self.export("home", data)
        report_path = self.root / "report.json"
        report_path.symlink_to(source)
        for path in (source, report_path):
            with self.subTest(path=path.name):
                result, _ = self.run_audit("--source", "home", source, output=path)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(source.read_bytes(), data)
        self.assertTrue(report_path.is_symlink())

    def test_parse_error_discards_partial_audit_without_echoing_input_values(self):
        for invalid in (
            b"",
            b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Secret Person\r\n",
            card("FN:Secret Person", version="2.1"),
            card('FN;TYPE="unterminated:Secret Person'),
            card("FN;:Secret Person"),
            card("FN;ENCODING=QUOTED-PRINTABLE:Secret Person"),
            card("FN:Secret Person").replace(b"Secret", b"\xffSecret"),
            b"no vCard here with Secret Person",
        ):
            with self.subTest(invalid=invalid):
                source = self.export("malformed", invalid)
                good_source = self.export("valid", card("FN:Sample"))
                result, out = self.run_audit("--source", "home", good_source,
                                             "--source", "second", source)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(out.exists())
                self.assertNotIn("Secret Person", result.stderr)

    def test_large_shared_signal_group_has_linear_output_size(self):
        data = b"".join(card(f"FN:Person {i}", "TEL:+12025550100") for i in range(1250))
        result, out = self.run_audit("--source", "home", self.export("home", data),
                                     "--expected-count", "home", 1250)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.read_report(out)
        self.assertEqual(len(report["cards"]), 1250)
        self.assertEqual(len(report["evidence"]), 1)
        self.assertEqual(len(report["evidence"][0]["cards"]), 1250)

    def test_private_tel_preview_targets_exact_snapshot_and_field(self):
        first = card("FN:First Person", "TEL:+440000000000")
        before = r"+1 (202) 555-0100\;ext=007"
        after = r"+12025550100\;ext=007"
        header = 'item1.TEL;TYPE="VOICE,HOME"'
        folded = before.replace(" 555", "\r\n  555")
        second = card("FN:Private Person", f"{header}:{folded}",
                      "item1.X-ABLabel:Private label", "NOTE:Do not include this")
        source = self.export("home", first + second)
        work = self.export("work", card("FN:Other Person", "TEL:+440000000001"))
        args = ["--source", "home", source, "--source", "work", work, "--expected-count", "home", 2]
        baseline, baseline_path = self.run_audit(*args, output="baseline.json")
        preview_path = self.root / "preview.json"
        result, out = self.run_audit(*args, "--preview-tel", "home:2", "--preview-out", preview_path)

        self.assertEqual((baseline.returncode, result.returncode), (0, 0), result.stderr)
        self.assertEqual(out.read_bytes(), baseline_path.read_bytes())
        self.assertEqual(source.read_bytes(), first + second)
        self.assertEqual(stat.S_IMODE(preview_path.stat().st_mode) & 0o077, 0)
        preview = self.read_report(preview_path)
        self.assertEqual({key: preview[key] for key in ("schema_version", "scope", "card_id",
                                                        "sha256", "count_check", "status", "reason")}, {
            "schema_version": 1, "scope": "home", "card_id": "home:2",
            "sha256": sha256(first + second).hexdigest(), "count_check": "matched",
            "status": "proposed", "reason": "international_phone_visual_separators",
        })
        change = preview["change"]
        self.assertRegex(change.pop("id"), r"^[0-9a-f]{64}$")
        self.assertEqual(change, {
            "property": "TEL", "occurrence": 1, "source_line": 9, "header": header,
            "before": before, "after": after,
        })
        for value in ("Private Person", "Private label", "Do not include this"):
            self.assertNotIn(value, preview_path.read_text())
        for value in (before, after, header):
            self.assertNotIn(value, out.read_text() + result.stdout + result.stderr)

    def test_tel_uri_preview_preserves_extension_scheme_and_determinism(self):
        field = "item2.TEL;TYPE=cell;VALUE=uri"
        before = "TeL:+1-(202)-555-0101;ExT=007"
        source = self.export("home", card("FN:Person", f"{field}:{before}", version="4.0"))
        snapshots = []
        for i in range(2):
            path = self.root / f"preview{i}.json"
            result, _ = self.run_audit("--source", "home", source, "--preview-tel", "home:1",
                                       "--preview-out", path, output=f"report{i}.json")
            self.assertEqual(result.returncode, 0, result.stderr)
            snapshots.append(path.read_bytes())
        self.assertEqual(snapshots[0], snapshots[1])
        preview = json.loads(snapshots[0])
        self.assertEqual(preview["count_check"], "unverified")
        self.assertEqual(preview["change"]["before"], before)
        self.assertEqual(preview["change"]["after"], "TeL:+12025550101;ExT=007")
        self.assertEqual(preview["change"]["header"], field)

    def test_tel_preview_preserves_audit_status_and_blocks_incomplete_selected_scope(self):
        source = self.export("home", card("FN:Person", "TEL:+1 (202) 555-0102"))
        path = self.root / "preview.json"
        result, out = self.run_audit("--source", "home", source, "--expected-count", "home", 2,
                                     "--preview-tel", "home:1", "--preview-out", path)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.read_report(out)["scopes"][0]["count_check"], "mismatch")
        preview = self.read_report(path)
        self.assertEqual((preview["status"], preview["reason"], preview["change"]),
                         ("blocked", "source_count_mismatch", None))

    def test_tel_preview_blocks_identical_exports(self):
        data = card("FN:Person", "TEL:+1 (202) 555-0102")
        one, two = self.export("one", data), self.export("two", data)
        path = self.root / "preview.json"
        result, _ = self.run_audit("--source", "one", one, "--source", "two", two,
                                   "--preview-tel", "one:1", "--preview-out", path)
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = self.read_report(path)
        self.assertEqual((preview["status"], preview["reason"], preview["change"]),
                         ("blocked", "identical_exports", None))

    def test_tel_preview_leaves_ambiguous_unsupported_and_compact_values_unchanged(self):
        cases = [
            ("home:1", (), "blocked", "missing_tel"),
            ("home:1", ("TEL:+12025550100", "TEL:+1 (202) 555-0101"), "blocked", "ambiguous_tel"),
            ("home:1", ("TEL:2025550100",), "blocked", "unsupported_phone_format"),
            ("home:1", ("TEL:tel:+1-202-555-0100;isub=1",), "blocked", "unsupported_phone_format"),
            ("home:1", ("TEL:+44 (0) 123 555 0100",), "blocked", "unsupported_phone_format"),
            ("home:1", ("TEL:+1 ((202) 555-0100",), "blocked", "unsupported_phone_format"),
            ("home:1", ("TEL;VALUE=URI:+1 (202) 555-0100",), "blocked", "unsupported_phone_format"),
            ("home:1", ("TEL;VALUE=URI;VALUE=TEXT:+1 (202) 555-0100",),
             "blocked", "unsupported_phone_format"),
            ("home:1", ("TEL;VALUE=URI:tel:+1 (202) 555-0100",), "blocked", "unsupported_phone_format"),
            ("home:1", ("TEL:+12025550100",), "unchanged", "already_compact"),
            ("home:2", ("TEL:+1 (202) 555-0100",), "blocked", "card_not_found"),
        ]
        for i, (card_id, fields, status, reason) in enumerate(cases):
            with self.subTest(fields=fields, card=card_id):
                source = self.export("home", card("FN:Example", *fields))
                path = self.root / f"preview{i}.json"
                result, _ = self.run_audit("--source", "home", source, "--preview-tel", card_id,
                                           "--preview-out", path, output=f"report{i}.json")
                self.assertEqual(result.returncode, 0, result.stderr)
                preview = self.read_report(path)
                self.assertEqual((preview["status"], preview["reason"], preview["change"]),
                                 (status, reason, None))

    def test_tel_preview_rejects_missing_option_or_invalid_card_id_before_writing(self):
        source = self.export("home", card("FN:Person", "TEL:+1 (202) 555-0100"))
        path = self.root / "preview.json"
        for options in (
            ("--preview-tel", "home:1"),
            ("--preview-out", path),
            ("--preview-tel", "home:0", "--preview-out", path),
            ("--preview-tel", "unknown:1", "--preview-out", path),
        ):
            with self.subTest(options=options):
                result, out = self.run_audit("--source", "home", source, *options)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(out.exists())
                self.assertFalse(path.exists())

    def test_tel_preview_rejects_overlapping_or_existing_paths(self):
        data = card("FN:Person", "TEL:+1 (202) 555-0100")
        source = self.export("home", data)
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        existing = self.root / "existing-preview.json"
        existing.write_bytes(b"Existing data")
        dangling = self.root / "dangling-preview.json"
        dangling.symlink_to(self.root / "missing")
        out = self.root / "report.json"
        for path in (out, alias / "report.json", source, existing, dangling):
            with self.subTest(path=path):
                result, _ = self.run_audit("--source", "home", source, "--preview-tel", "home:1",
                                           "--preview-out", path)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse(out.exists())
                self.assertEqual(source.read_bytes(), data)
                self.assertEqual(existing.read_bytes(), b"Existing data")
                self.assertTrue(dangling.is_symlink())
        out.write_bytes(b"Existing report")
        new_preview = self.root / "new-preview.json"
        result, _ = self.run_audit("--source", "home", source, "--preview-tel", "home:1",
                                   "--preview-out", new_preview)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(out.read_bytes(), b"Existing report")
        self.assertFalse(new_preview.exists())


if __name__ == "__main__":
    unittest.main()
