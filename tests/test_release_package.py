import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

from test_local_book import BookRoundTrip


ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / "scripts" / "build_release.py"
SLUG = "apple-contacts-audit"
VERSION = "0.7.0"
SKILL_FILES = {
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
}
MANUAL = f"{SLUG}-{VERSION}.zip"
OPENAI = f"{SLUG}-openai-{VERSION}.zip"
CLAUDE = f"{SLUG}-claude-{VERSION}.zip"


class ReleasePackageTests(BookRoundTrip, unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)

    def build(self, path, builder=BUILDER, version=VERSION):
        return subprocess.run(
            [sys.executable, str(builder), "--version", version, "--out", str(path)],
            cwd=self.workspace, text=True, capture_output=True, check=False,
        )

    def test_zip_layouts_are_allowlisted_and_derive_from_the_same_skill(self):
        out = self.workspace / "release"
        self.assertEqual(self.build(out).returncode, 0)
        expected_skill = {
            f"{SLUG}/{path}": (ROOT / ".agents" / "skills" / SLUG / path).read_bytes()
            for path in SKILL_FILES
        }
        expected_skill[f"{SLUG}/LICENSE"] = (ROOT / "LICENSE").read_bytes()
        expected_plugin = {f"skills/{path}": data for path, data in expected_skill.items()}

        with zipfile.ZipFile(out / MANUAL) as archive:
            self.assertEqual(set(archive.namelist()), set(expected_skill))
            self.assertEqual(archive.getinfo(f"{SLUG}/Contacts.command").external_attr >> 16, 0o100755)
            self.assertEqual({path: archive.read(path) for path in archive.namelist()}, expected_skill)
        with zipfile.ZipFile(out / OPENAI) as archive:
            self.assertEqual(set(archive.namelist()), set(expected_plugin) | {"plugin.json", "assets/icon.svg"})
            self.assertEqual({path: archive.read(path) for path in expected_plugin}, expected_plugin)
            manifest = json.loads(archive.read("plugin.json"))
            self.assertEqual((manifest["name"], manifest["version"]), (SLUG, VERSION))
            extension = manifest["extensions"]["com.openai"]
            self.assertIs(extension["requires_local_executor"], True)
            for key in ("composerIcon", "logo"):
                self.assertIn(extension["interface"][key].removeprefix("./"), archive.namelist())
        with zipfile.ZipFile(out / CLAUDE) as archive:
            self.assertEqual(set(archive.namelist()), set(expected_plugin) | {".claude-plugin/plugin.json"})
            self.assertEqual({path: archive.read(path) for path in expected_plugin}, expected_plugin)
            manifest = json.loads(archive.read(".claude-plugin/plugin.json"))
            self.assertEqual((manifest["name"], manifest["version"]), (SLUG, VERSION))

    def test_packaged_mcp_initializes_and_lists_review_tools_in_each_layout(self):
        out = self.workspace / "release"
        self.assertEqual(self.build(out).returncode, 0)
        for name in [MANUAL, OPENAI, CLAUDE]:
            dest = self.workspace / name.removesuffix(".zip")
            with zipfile.ZipFile(out / name) as archive:
                archive.extractall(dest)
            script = next(dest.rglob("contacts_mcp.py"))
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "packaging-test", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            ]
            proc = subprocess.run([sys.executable, "-B", script], cwd=dest, timeout=60,
                                  input="".join(json.dumps(msg) + "\n" for msg in messages),
                                  capture_output=True, text=True, check=True)
            init, result = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
            self.assertEqual(init["serverInfo"]["version"], VERSION)
            tools = {t["name"] for t in result["tools"]}
            self.assertTrue({"contacts_book_plan", "contacts_book_apply", "contacts_book_undo",
                             "contacts_book_export", "contacts_draft", "contacts_person", "contacts_cloud_prepare",
                             "contacts_cloud_apply", "contacts_cloud_undo"}.issubset(tools))

    def test_reversible_book_from_each_extracted_package(self):
        out = self.workspace / "release"
        self.assertEqual(self.build(out).returncode, 0)
        for name in (MANUAL, OPENAI, CLAUDE):
            with self.subTest(package=name):
                dest = self.workspace / name.removesuffix(".zip")
                with zipfile.ZipFile(out / name) as archive:
                    archive.extractall(dest)
                scripts = list(dest.rglob("contacts_mcp.py"))
                self.assertEqual(len(scripts), 1)
                self.check_book_round_trip(scripts[0])

    def test_rebuild_is_deterministic_and_refuses_to_reuse_a_directory(self):
        first, second = self.workspace / "first", self.workspace / "second"
        for directory in (first, second):
            self.assertEqual(self.build(directory).returncode, 0)
        hashes = {}
        for line in (first / "SHA256SUMS").read_text().splitlines():
            digest, name = line.split("  ", 1)
            hashes[name] = digest
        self.assertEqual(set(hashes), {MANUAL, OPENAI, CLAUDE})
        for name, digest in hashes.items():
            self.assertEqual(hashlib.sha256((first / name).read_bytes()).hexdigest(), digest)
        snapshot = {path.name: path.read_bytes() for path in first.iterdir()}
        self.assertEqual(snapshot, {path.name: path.read_bytes() for path in second.iterdir()})
        self.assertNotEqual(self.build(first).returncode, 0)
        self.assertEqual(snapshot, {path.name: path.read_bytes() for path in first.iterdir()})

    def test_symlinked_allowlisted_input_is_rejected_before_output(self):
        repo = self.workspace / "repo"
        for folder in ("scripts", ".agents"):
            shutil.copytree(ROOT / folder, repo / folder)
        shutil.copy2(ROOT / "LICENSE", repo)
        private = self.workspace / "private.vcf"
        private.write_text("synthetic sentinel")
        icon_dir = repo / "scripts" / "release-assets"
        icon = icon_dir / "icon.svg"
        icon.unlink()
        icon.symlink_to(private)
        out = self.workspace / "release"
        result = self.build(out, repo / "scripts" / BUILDER.name)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("release input is a symlink", result.stderr)
        self.assertFalse(out.exists())

        icon.unlink()
        icon_dir.rmdir()
        icon_dir.symlink_to(ROOT / "scripts" / "release-assets", target_is_directory=True)
        result = self.build(out, repo / "scripts" / BUILDER.name)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("release input is a symlink", result.stderr)
        self.assertFalse(out.exists())

    def test_mismatched_runtime_version_is_refused(self):
        out = self.workspace / "mismatch"
        self.assertNotEqual(self.build(out, version="0.1.1").returncode, 0)
        self.assertFalse(out.exists())

    def test_version_cannot_supply_a_path_or_partial_release(self):
        out = self.workspace / "release"
        result = self.build(out, version="../0.1")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(out.exists())

    def test_extracted_audit_and_preview_run_from_both_skill_locations(self):
        out = self.workspace / "release"
        self.assertEqual(self.build(out).returncode, 0)
        contacts = self.workspace / "synthetic.vcf"
        contacts.write_bytes(
            b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Synthetic Example\r\nTEL:+1 (202) 555-0100\r\nEND:VCARD\r\n"
        )
        reports, previews = [], []
        for client in (".agents", ".claude"):
            install = self.workspace / client / "skills"
            with zipfile.ZipFile(out / MANUAL) as archive:
                archive.extractall(install)
            report = self.workspace / f"{client[1:]}-report.json"
            preview = self.workspace / f"{client[1:]}-preview.json"
            result = subprocess.run(
                [
                    sys.executable, str(install / SLUG / "scripts" / "audit_vcards.py"),
                    "--source", "sample", str(contacts), "--expected-count", "sample", "1",
                    "--out", str(report), "--preview-tel", "sample:1", "--preview-out", str(preview),
                ],
                cwd=self.workspace, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            reports.append(report.read_bytes())
            previews.append(preview.read_bytes())

        self.assertEqual(*reports)
        self.assertEqual(*previews)
        change = json.loads(previews[0])["change"]
        self.assertEqual((change["before"], change["after"]), ("+1 (202) 555-0100", "+12025550100"))
        self.assertNotIn(b"Synthetic Example", reports[0])
        self.assertNotIn(b"+1 (202) 555-0100", reports[0])
        self.assertEqual(json.loads(reports[0])["scopes"][0]["count_check"], "matched")


if __name__ == "__main__":
    unittest.main()
