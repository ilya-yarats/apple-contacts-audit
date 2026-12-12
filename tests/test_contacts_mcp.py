import http.cookiejar
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from unittest.mock import Mock

SCRIPTS = Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit/scripts"
sys.path.insert(0, str(SCRIPTS))
import contacts_mcp as mcp


class StdioClient:
    def start_client(self, script):
        proc = subprocess.Popen([sys.executable, "-B", str(script)], cwd=script.parent,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.proc = proc
        self.addCleanup(self.stop, proc)
        self.seq = 1
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        self.source = self.dir / "input.vcf"
        self.source.write_bytes((Path(__file__).resolve().parents[1] / "public/examples/contacts.vcf").read_bytes())

    def stop(self, proc):
        proc.stdin.close()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            self.fail("MCP failed to exit on EOF")
        proc.stdout.close()
        messages = proc.stderr.read()
        proc.stderr.close()
        self.assertEqual(messages, b"")
        self.assertEqual(proc.returncode, 0)

    def rpc(self, method, **params):
        self.seq += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.seq,
                                          "method": method, "params": params}).encode() + b"\n")
        self.proc.stdin.flush()
        response = json.loads(self.proc.stdout.readline())
        self.assertEqual(response["id"], self.seq)
        return response

    def initialize(self):
        value = self.rpc("initialize", protocolVersion="2025-06-18", clientInfo={"name": "fixture", "version": "1"},
                         capabilities={})
        self.assertEqual(value["result"]["protocolVersion"], "2025-06-18")
        self.proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        self.proc.stdin.flush()

    def call(self, name, args, expect_error=False):
        result = self.rpc("tools/call", name=name, arguments=args)["result"]
        self.assertEqual(result["isError"], expect_error, result)
        text = result["content"][0]["text"]
        return text if expect_error else json.loads(text)


class StdioTests(StdioClient, unittest.TestCase):
    def setUp(self):
        self.start_client(SCRIPTS / "contacts_mcp.py")

    def load(self):
        return self.call("contacts_open", {"sources": [{"scope": "sample", "path": str(self.source),
                                                        "expected_count": 4}]})

    def test_stdio_session_export_and_browser_review(self):
        self.initialize()
        names = {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(names, set(mcp.SCHEMAS))
        loaded = self.load()
        self.assertNotIn("cards", loaded)
        self.assertEqual(loaded["scopes"][0]["cards_parsed"], 4)
        snapshot = {"snapshot_id": loaded["snapshot_id"]}
        inventory = self.call("contacts_inventory", {**snapshot, "limit": 1})
        self.assertEqual(inventory["cards"], [{"id": "sample:1", "scope": "sample"}])
        named = self.call("contacts_inventory", {**snapshot, "limit": 1, "offset": 2, "include_names": True})
        self.assertIn("name", named["cards"][0])
        self.assertEqual(named["next_offset"], 3)
        pair = {**snapshot, "left_id": "sample:1", "right_id": "sample:3"}
        result = self.call("contacts_compare", pair)
        self.assertTrue(result["can_export"])
        draft_args = {**pair, "choices": {"NAME": "left", "ADR": "right"}}
        draft = self.call("contacts_draft", draft_args)
        self.assertEqual([field["field"] for field in draft["changes"]], ["ADR"])
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        with browser.open(loaded["review_url"], timeout=2) as response:
            self.assertEqual(response.status, 200)
            origin = response.geturl().rstrip("/")
        req = urllib.request.Request(origin + "/api/resume", data=b"{}", headers={
            "Content-Type": "application/json", "Origin": origin})
        with browser.open(req, timeout=2) as response:
            resumed = json.load(response)
        self.assertEqual(resumed["selection"], draft["selection"])
        self.assertEqual(resumed["snapshot"]["snapshot_id"], snapshot["snapshot_id"])
        self.assertTrue(self.call("contacts_compare", {**snapshot, "left_id": "sample:1"})["can_export"])
        merged = self.dir / "merged.vcf"
        args = {**pair, "choices": {"NAME": "left", "ADR": "right"}, "path": str(merged)}
        self.call("contacts_export", args)
        original = merged.read_bytes()
        self.assertIn(b"100 Example Street", original)
        self.assertEqual(stat.S_IMODE(merged.stat().st_mode), 0o600)
        self.call("contacts_export", args, expect_error=True)
        self.assertEqual(merged.read_bytes(), original)
        self.load()
        self.call("contacts_compare", pair, expect_error=True)

    def test_protocol_errors_and_oversize_recovery(self):
        self.assertEqual(self.rpc("tools/list")["error"]["code"], -32002)
        current = self.rpc("initialize", protocolVersion="unknown")["result"]
        self.assertEqual(current["protocolVersion"], mcp.VERSIONS[0])
        self.proc.stdin.write(b"x" * (mcp.MAX_LINE + 1) + b"\n")
        self.proc.stdin.flush()
        self.assertEqual(json.loads(self.proc.stdout.readline())["error"]["code"], -32600)
        self.assertEqual(self.rpc("ping")["result"], {})
        self.assertEqual(self.rpc("unknown")["error"]["code"], -32601)
        self.assertEqual(self.rpc("tools/call", name="missing")["error"]["code"], -32602)

    def test_refuse_symlinks_fifo_and_nonvcard(self):
        self.initialize()
        link = self.dir / "link.vcf"
        link.symlink_to(self.source)
        fifo = self.dir / "pipe.vcf"
        os.mkfifo(fifo)
        folder = self.dir / "symlink"
        folder.symlink_to(self.dir)
        for path in [link, fifo, folder / "input.vcf", self.dir / "unrelated.txt"]:
            with self.subTest(path=path):
                self.call("contacts_open", {"sources": [{"scope": "home", "path": str(path)}]}, expect_error=True)

    def test_cloud_write_requires_confirmation_and_exact_token(self):
        tools = object.__new__(mcp.ContactTools)
        tools.server = Mock(origin="http://127.0.0.1:42")
        tools.server.dispatch.return_value = {"status": "verified"}
        for name, key in (("contacts_cloud_apply", "plan_id"), ("contacts_cloud_undo", "receipt_id")):
            args = {"snapshot_id": "snap", key: "test-id"}
            for extra in [{}, {"confirmed": False}, {"confirmed": 1}]:
                with self.assertRaises(ValueError):
                    tools.call(name, {**args, **extra})
            self.assertEqual(tools.call(name, {**args, "confirmed": True})["status"], "verified")
            tools.server.dispatch.assert_called_with(mcp.ROUTES[name], args)

    def test_cloud_load_returns_snapshot_and_target_without_private_fields(self):
        tools = object.__new__(mcp.ContactTools)
        tools.server = Mock(entry_url="http://127.0.0.1:42/open/private")
        tools.server.dispatch.return_value = {
            "snapshot_id": "snap", "live_card_id": "icloud:1", "scopes": [],
            "cards": [{"name": "A contact", "id": "icloud:1"}],
        }
        result = tools.call("contacts_cloud_load", {"name": "A contact", "incoming_path": str(self.source)})
        self.assertEqual(result["left_id"], "icloud:1")
        self.assertNotIn("cards", result)
        path, payload = tools.server.dispatch.call_args.args
        self.assertEqual(path, "/api/cloud/load")
        self.assertEqual(payload["name"], "A contact")
        self.assertEqual(payload["incoming"]["scope"], "incoming")
