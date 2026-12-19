"""Live subprocess E2E tests for real MCP stdio & Streamable HTTP transports.

Unlike mocked in-process unit tests, this suite boots the real server binary,
speaks real JSON-RPC 2.0 / HTTP MCP protocol frames, validates stdout cleanliness,
verifies binary PDF resource downloads over `s7://documents/{doc_id}.pdf`, tests
real protocol `ToolError` (`isError: true`) responses, and cleans up every child
process cleanly.
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent


def _has_real_mcp_sdk() -> bool:
    try:
        import mcp  # noqa: F401
        return True
    except ImportError:
        return False


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _send_stdio_rpc(proc: subprocess.Popen[str], msg: Dict[str, Any]) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(msg, separators=(",", ":")) + "\n")
    proc.stdin.flush()


def _read_stdio_rpc(proc: subprocess.Popen[str], expected_id: int, timeout: float = 20.0) -> Tuple[Dict[str, Any], List[str]]:
    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    notifications: List[str] = []
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            stderr_tail = proc.stderr.read() if proc.stderr else ""
            raise AssertionError(f"stdio EOF while waiting for id={expected_id}. stderr={stderr_tail!r}")
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise AssertionError(f"STDOUT POLLUTION (non-JSON line on stdio transport): {stripped!r} ({exc})") from exc
        if payload.get("id") == expected_id:
            return payload, notifications
        notifications.append(stripped)
    raise AssertionError(f"Timed out waiting for JSON-RPC response id={expected_id}")


def _http_mcp_post(
    url: str,
    payload: Dict[str, Any],
    session_id: Optional[str] = None,
    timeout: float = 15.0,
) -> Tuple[int, Optional[str], Dict[str, Any]]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            new_sid = resp.headers.get("Mcp-Session-Id") or session_id
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise AssertionError(f"HTTP {exc.code} from {url}: {raw[:500]}") from exc

    if "text/event-stream" in ctype:
        data_lines = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
        parsed = json.loads(data_lines[-1]) if data_lines else {}
    else:
        parsed = json.loads(raw) if raw.strip() else {}
    return status, new_sid, parsed


@unittest.skipUnless(_has_real_mcp_sdk(), "Real `mcp` SDK not installed; live transport E2E skipped in stdlib fallback mode")
class TestLiveMcpTransportsE2E(unittest.TestCase):
    def test_live_stdio_full_protocol_and_binary_pdf_download(self) -> None:
        with tempfile.TemporaryDirectory(prefix="s7_stdio_e2e_") as td:
            env = {
                **os.environ,
                "S7_MCP_WORKSPACE": td,
                "S7_LOG_LEVEL": "WARNING",
                "S7_MCP_PROTOCOL_ERRORS": "true",
                "PYTHONUNBUFFERED": "1",
            }
            proc = subprocess.Popen(
                [sys.executable, str(REPO_ROOT / "simatic_s7_mcp_server.py"), "--mode", "read-only", "--transport", "stdio"],
                cwd=str(REPO_ROOT),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            try:
                # 1. Initialize handshake
                _send_stdio_rpc(proc, {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "s7-e2e-verifier", "version": "1.0.0"},
                    },
                })
                init_res, _ = _read_stdio_rpc(proc, 1)
                self.assertIn("result", init_res, init_res)
                self.assertIn("capabilities", init_res["result"])
                _send_stdio_rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

                # 2. tools/list must expose the static 4-tool gateway
                _send_stdio_rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                list_res, _ = _read_stdio_rpc(proc, 2)
                tool_names = {t["name"] for t in list_res["result"]["tools"]}
                self.assertEqual(tool_names, {"s7_discover", "s7_call", "s7_pipeline", "s7_artifact"})

                # 3. tools/call s7_call(s7_doctor)
                _send_stdio_rpc(proc, {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "s7_call", "arguments": {"tool": "s7_doctor", "args": {}}},
                })
                doc_res, _ = _read_stdio_rpc(proc, 3)
                self.assertFalse(doc_res["result"].get("isError", False), doc_res)
                doc_text = doc_res["result"]["content"][0]["text"]
                self.assertIn("ok", doc_text)

                # 4. Intentional error MUST return MCP protocol isError=True (ToolError)
                _send_stdio_rpc(proc, {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "s7_call", "arguments": {"tool": "s7_does_not_exist_xyz", "args": {}}},
                })
                err_res, _ = _read_stdio_rpc(proc, 4)
                self.assertTrue(err_res["result"].get("isError", False), f"Expected isError=True: {err_res}")

                # 5. Generate real vector PDF via live stdio tool call and download binary resource!
                sample_fc = (
                    "FUNCTION FC 2 : VOID\nTITLE = \"E2E\"\nBEGIN\nNETWORK\nTITLE = Start\n"
                    "      A     I 0.0;\n      =     Q 0.0;\nEND_FUNCTION\n"
                )
                _send_stdio_rpc(proc, {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "s7_call",
                        "arguments": {
                            "tool": "s7_export_documentation_pdf",
                            "args": {
                                "project_name": "LiveStdioE2E",
                                "blocks": {"FC2": sample_fc},
                                "symbols": [{"symbol": "START_PB", "address": "I 0.0", "data_type": "BOOL", "comment": "Start"}],
                                "include_virtual_plc": False,
                            },
                        },
                    },
                })
                pdf_call_res, _ = _read_stdio_rpc(proc, 5)
                self.assertFalse(pdf_call_res["result"].get("isError", False), pdf_call_res)
                pdf_meta = json.loads(pdf_call_res["result"]["content"][0]["text"])
                self.assertTrue(pdf_meta["ok"], pdf_meta)
                self.assertTrue(pdf_meta["verification_summary"]["text_verification_passed"], pdf_meta)
                self.assertEqual(pdf_meta["verification_summary"]["lad_render_ratio_pct"], 100.0)
                uri = pdf_meta["resource_uri"]
                self.assertRegex(uri, r"^s7://documents/doc_[a-f0-9]{12}\.pdf$")

                # 6. Read binary PDF directly over MCP resources/read
                _send_stdio_rpc(proc, {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "resources/read",
                    "params": {"uri": uri},
                })
                rr_res, _ = _read_stdio_rpc(proc, 6)
                self.assertIn("result", rr_res, rr_res)
                contents = rr_res["result"]["contents"]
                self.assertGreaterEqual(len(contents), 1)
                blob_b64 = contents[0].get("blob")
                self.assertIsNotNone(blob_b64, f"Expected binary blob in resource response: {contents}")
                pdf_bytes = base64.b64decode(blob_b64)
                self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4\n"))
                self.assertTrue(pdf_bytes.rstrip().endswith(b"%%EOF"))
                self.assertIsNotNone(re.search(rb"startxref\n(\d+)\n%%EOF", pdf_bytes))
            finally:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

    def test_live_streamable_http_session_and_clean_shutdown(self) -> None:
        port = _free_local_port()
        url = f"http://127.0.0.1:{port}/mcp"
        with tempfile.TemporaryDirectory(prefix="s7_http_e2e_") as td:
            env = {
                **os.environ,
                "S7_MCP_WORKSPACE": td,
                "S7_LOG_LEVEL": "WARNING",
                "PYTHONUNBUFFERED": "1",
            }
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(REPO_ROOT / "simatic_s7_mcp_server.py"),
                    "--mode", "read-only",
                    "--transport", "streamable-http",
                    "--host", "127.0.0.1",
                    "--port", str(port),
                    "--http-path", "/mcp",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                # Wait for ephemeral port to accept TCP connections
                ready = False
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        stderr_out = proc.stderr.read() if proc.stderr else ""
                        raise AssertionError(f"HTTP server exited early ({proc.returncode}): {stderr_out}")
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                            ready = True
                            break
                    except OSError:
                        time.sleep(0.1)
                self.assertTrue(ready, f"Streamable HTTP server did not bind to 127.0.0.1:{port}")

                # 1. Initialize HTTP MCP session
                status, sid, init_body = _http_mcp_post(url, {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "s7-http-e2e", "version": "1.0.0"},
                    },
                })
                self.assertEqual(status, 200)
                self.assertIn("result", init_body, init_body)

                # 2. Send tools/list over Streamable HTTP
                status_l, _, list_body = _http_mcp_post(
                    url,
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                    session_id=sid,
                )
                self.assertEqual(status_l, 200)
                names = {t["name"] for t in list_body["result"]["tools"]}
                self.assertEqual(names, {"s7_discover", "s7_call", "s7_pipeline", "s7_artifact"})

                # 3. Call s7_discover over Streamable HTTP
                status_c, _, call_body = _http_mcp_post(
                    url,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "s7_discover", "arguments": {"query": "pdf", "detail": "names"}},
                    },
                    session_id=sid,
                )
                self.assertEqual(status_c, 200)
                self.assertFalse(call_body["result"].get("isError", False), call_body)
                self.assertIn("s7_export_documentation_pdf", call_body["result"]["content"][0]["text"])
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
