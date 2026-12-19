"""Tests for MCP 2026-07-28 spec alignment: dual SDK v1/v2, ToolError, stderr logging,
Streamable HTTP transport, parameter schema descriptions, Claude Desktop onboarding,
llms.txt, and reusable Agent Skill."""

import contextlib
import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import simatic_s7_mcp_server as srv
from simatic_s7_mcp.cli_and_agents import generate_client_config, run_doctor
from simatic_s7_mcp.token_optimizer import measure_surface_tokens

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestMCP2026Compliance(unittest.TestCase):
    def test_resolve_mcp_sdk_v2_preferred(self):
        fake_mcp = types.ModuleType("mcp")
        fake_server = types.ModuleType("mcp.server")
        fake_mcpserver = types.ModuleType("mcp.server.mcpserver")
        fake_exc = types.ModuleType("mcp.server.mcpserver.exceptions")

        class FakeV2Server:
            pass

        class FakeV2ToolError(Exception):
            pass

        fake_server.MCPServer = FakeV2Server
        fake_mcpserver.MCPServer = FakeV2Server
        fake_exc.ToolError = FakeV2ToolError

        patched = {
            "mcp": fake_mcp,
            "mcp.server": fake_server,
            "mcp.server.mcpserver": fake_mcpserver,
            "mcp.server.mcpserver.exceptions": fake_exc,
        }
        with mock.patch.dict(sys.modules, patched, clear=False):
            cls, err_cls, avail, fam = srv._resolve_mcp_sdk()
        self.assertIs(cls, FakeV2Server)
        self.assertIs(err_cls, FakeV2ToolError)
        self.assertTrue(avail)
        self.assertEqual(fam, "v2")

    def test_resolve_mcp_sdk_v1_fallback(self):
        fake_mcp = types.ModuleType("mcp")
        fake_server = types.ModuleType("mcp.server")
        fake_fastmcp = types.ModuleType("mcp.server.fastmcp")
        fake_exc = types.ModuleType("mcp.server.fastmcp.exceptions")

        class FakeV1FastMCP:
            pass

        class FakeV1ToolError(Exception):
            pass

        fake_fastmcp.FastMCP = FakeV1FastMCP
        fake_exc.ToolError = FakeV1ToolError

        patched = {
            "mcp": fake_mcp,
            "mcp.server": fake_server,
            "mcp.server.mcpserver": None,
            "mcp.server.mcpserver.exceptions": None,
            "mcp.server.fastmcp": fake_fastmcp,
            "mcp.server.fastmcp.exceptions": fake_exc,
        }
        with mock.patch.dict(sys.modules, patched, clear=False):
            cls, err_cls, avail, fam = srv._resolve_mcp_sdk()
        self.assertIs(cls, FakeV1FastMCP)
        self.assertIs(err_cls, FakeV1ToolError)
        self.assertTrue(avail)
        self.assertEqual(fam, "v1")

    def test_run_mcp_server_stdio_and_streamable_http_dispatch(self):
        calls = []

        class MockV2Server:
            def run(self, transport="stdio", host="127.0.0.1", port=8000, streamable_http_path="/mcp", stateless_http=True):
                calls.append((transport, host, port, streamable_http_path, stateless_http))

        srv.run_mcp_server(MockV2Server(), transport="stdio")
        self.assertEqual(calls[-1][0], "stdio")

        # Streamable HTTP with non-loopback host must emit warning to stderr, never stdout
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            srv.configure_stderr_logging("WARNING")
            srv.run_mcp_server(
                MockV2Server(),
                transport="streamable-http",
                host="0.0.0.0",
                port=8123,
                http_path="custom-mcp",
            )
        self.assertEqual(stdout_buf.getvalue(), "")
        self.assertIn("non-loopback", stderr_buf.getvalue().lower())
        self.assertEqual(calls[-1], ("streamable-http", "0.0.0.0", 8123, "/custom-mcp", True))

        # SDK v1 style server using server.settings
        v1_calls = []

        class MockV1Settings:
            host = ""
            port = 0
            streamable_http_path = ""
            stateless_http = False

        class MockV1Server:
            def __init__(self):
                self.settings = MockV1Settings()

            def run(self, transport="stdio"):
                v1_calls.append(transport)

        s1 = MockV1Server()
        srv.run_mcp_server(s1, transport="streamable-http", host="127.0.0.1", port=9001, http_path="/mcp")
        self.assertEqual(v1_calls, ["streamable-http"])
        self.assertEqual(s1.settings.host, "127.0.0.1")
        self.assertEqual(s1.settings.port, 9001)
        self.assertEqual(s1.settings.streamable_http_path, "/mcp")
        self.assertTrue(s1.settings.stateless_http)

        # Real MCP SDK v2.3.0 signature: run(transport="stdio", **kwargs) -> run_streamable_http_async(*, ...)
        kw_calls = []

        class MockV2KwargsServer:
            async def run_streamable_http_async(
                self,
                *,
                host="127.0.0.1",
                port=8000,
                streamable_http_path="/mcp",
                stateless_http=False,
            ):
                return None

            def run(self, transport="stdio", **kwargs):
                kw_calls.append((transport, kwargs))

        srv.run_mcp_server(MockV2KwargsServer(), transport="streamable-http", host="127.0.0.1", port=49123, http_path="/mcp")
        self.assertEqual(
            kw_calls,
            [("streamable-http", {"host": "127.0.0.1", "port": 49123, "streamable_http_path": "/mcp", "stateless_http": True})],
        )

        with self.assertRaises(ValueError):
            srv.run_mcp_server(MockV2Server(), transport="sse-deprecated")

    @staticmethod
    def _get_registered_tool_fn(server_obj, name: str):
        tool_mgr = getattr(server_obj, "_tool_manager", None)
        if tool_mgr is not None and hasattr(tool_mgr, "list_tools"):
            for tool in tool_mgr.list_tools():
                if tool.name == name:
                    return tool.fn
            raise KeyError(f"Tool '{name}' not found in _tool_manager")
        return server_obj._tools[name]["fn"]

    def test_protocol_tool_error_boundary_and_direct_compat(self):
        gw = srv.create_mcp_server("gateway", enable_code_mode=True)
        registered_call = self._get_registered_tool_fn(gw, "s7_call")
        registered_artifact = self._get_registered_tool_fn(gw, "s7_artifact")
        registered_code_exec = self._get_registered_tool_fn(gw, "s7_code_exec")

        # Direct Python call remains backward-compatible and returns JSON string
        direct_raw = srv.s7_call(tool="s7_nonexistent_tool_xyz", args={})
        self.assertFalse(json.loads(direct_raw)["ok"])

        # Protocol-registered MCP handler raises ToolError carrying the full JSON payload
        with self.assertRaises(srv.ToolError) as ctx:
            registered_call(tool="s7_nonexistent_tool_xyz", args={})
        err_payload = json.loads(str(ctx.exception))
        self.assertFalse(err_payload["ok"])
        self.assertIn("Unknown tool", err_payload["error"])

        with self.assertRaises(srv.ToolError) as ctx2:
            registered_artifact(action="info", artifact_id=None)
        self.assertIn("artifact_id", json.loads(str(ctx2.exception))["error"])

        prev_cm = srv.ACTIVE_CODE_MODE
        try:
            srv.ACTIVE_CODE_MODE = False
            with self.assertRaises(srv.ToolError) as ctx3:
                registered_code_exec(code="result = 1")
            self.assertEqual(json.loads(str(ctx3.exception))["failure_category"], "access_denied")
        finally:
            srv.ACTIVE_CODE_MODE = prev_cm

        # Human-in-the-loop approval pauses stay structured non-error workflow payloads
        for payload in (
            {"ok": False, "status": "APPROVAL_REQUIRED", "change_request_id": "cr_1234567890ab"},
            {"success": False, "status": "HUMAN_APPROVAL_REQUIRED", "failure_category": "approval_required", "error": "Ticket required"},
            {"ok": False, "status": "STAGED_AWAITING_HUMAN_APPROVAL", "change_request_id": "cr_abcdef123456"},
        ):
            self.assertFalse(srv._should_raise_protocol_tool_error(json.dumps(payload)))

        # Malformed transport/port env vars degrade gracefully without crashing CLI
        with mock.patch.dict(srv.os.environ, {"S7_MCP_PORT": "not-an-int", "S7_MCP_TRANSPORT": "bogus"}):
            self.assertEqual(srv._safe_env_int("S7_MCP_PORT", 8000), 8000)
            self.assertEqual(srv._safe_env_transport("stdio"), "stdio")

        # Opt-out flag disables raising ToolError
        prev_pe = srv.ACTIVE_PROTOCOL_ERRORS
        try:
            srv.ACTIVE_PROTOCOL_ERRORS = False
            res = registered_call(tool="s7_nonexistent_tool_xyz", args={})
            self.assertFalse(json.loads(res)["ok"])
        finally:
            srv.ACTIVE_PROTOCOL_ERRORS = prev_pe

        # When real MCP SDK (v1 or v2) is installed, also verify end-to-end async protocol dispatch
        if srv.MCP_SDK_AVAILABLE and hasattr(gw, "call_tool") and hasattr(gw, "read_resource"):
            import asyncio

            async def _verify_protocol():
                with self.assertRaises(srv.ToolError):
                    await gw.call_tool("s7_call", {"tool": "s7_nonexistent_tool_xyz", "args": {}})
                pdf_call = await gw.call_tool(
                    "s7_call",
                    {
                        "tool": "s7_export_documentation_pdf",
                        "args": {
                            "project_name": "ProtocolPDFCheck",
                            "blocks": {"OB1": "NETWORK\nA I 0.0\n= Q 0.0"},
                        },
                    },
                )
                if hasattr(pdf_call, "content"):
                    content_list = pdf_call.content
                elif isinstance(pdf_call, tuple) and pdf_call and isinstance(pdf_call[0], list):
                    content_list = pdf_call[0]
                else:
                    content_list = pdf_call
                pdf_meta = json.loads(content_list[0].text)
                self.assertTrue(pdf_meta["ok"])
                res_items = await gw.read_resource(pdf_meta["resource_uri"])
                raw_pdf = res_items[0].content if hasattr(res_items[0], "content") else res_items[0]
                self.assertIsInstance(raw_pdf, bytes)
                self.assertTrue(raw_pdf.startswith(b"%PDF-1.4\n"))

            asyncio.run(_verify_protocol())

    def test_stdio_stdout_cleanliness_and_stderr_logging(self):
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            log = srv.configure_stderr_logging("DEBUG")
            log.debug("mcp-stdio-stderr-probe")
            _ = srv.s7_discover(query="safety", detail="compact")
        self.assertEqual(stdout_buf.getvalue(), "")
        self.assertIn("mcp-stdio-stderr-probe", stderr_buf.getvalue())
        self.assertFalse(srv.logger.propagate)
        srv.configure_stderr_logging("WARNING")

    def test_gateway_args_docs_on_demand_param_descriptions_and_token_budgets(self):
        for fn in (srv.s7_discover, srv.s7_call, srv.s7_pipeline, srv.s7_artifact, srv.s7_code_exec):
            self.assertIn("Args:", fn.__doc__ or "", f"{fn.__name__} missing Args: section")

        # On-demand schema discovery includes parameter descriptions
        schema_res = json.loads(srv.s7_discover(tools=["s7_plc_read"], detail="schema"))
        props = schema_res["schemas"]["s7_plc_read"]["schema"]["properties"]
        self.assertIn("description", props["host"])
        self.assertIn("description", props["port"])

        # Token budgets remain strictly under limits
        gw_stats = measure_surface_tokens(srv.create_mcp_server("gateway", False), compressed_schema=True)
        cm_stats = measure_surface_tokens(srv.create_mcp_server("gateway", True), compressed_schema=True)
        comm_stats = measure_surface_tokens(srv.create_mcp_server("profile:commissioning", False), compressed_schema=True)
        self.assertLess(gw_stats["est_tokens"], 600)
        self.assertLess(cm_stats["est_tokens"], 700)
        self.assertLess(comm_stats["est_tokens"], 2900)

    def test_claude_desktop_config_and_doctor_transports(self):
        cfg = generate_client_config("claude-desktop", mode="read-only", writes_enabled=False)
        self.assertTrue(cfg["ok"])
        self.assertEqual(cfg["client"], "claude-desktop")
        self.assertEqual(cfg["config"]["mcpServers"]["simatic-s7-classic"]["command"], "uvx")
        self.assertIn("macos", cfg["target_files"])
        self.assertIn("linux", cfg["target_files"])
        self.assertIn("windows", cfg["target_files"])
        self.assertIn("claude_desktop_config.json", cfg["target_files"]["macos"])
        self.assertIn("@modelcontextprotocol/inspector", cfg["inspector_command"])

        all_cfg = generate_client_config("all", mode="read-only")
        self.assertIn("claude-desktop", all_cfg["configs"])

        prev_mode = srv.ACTIVE_ACCESS_MODE.value
        stdout_buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(stdout_buf):
                rc = srv.main(["--mode", "read-only", "init-client", "--client", "claude-desktop"])
        finally:
            srv.set_access_mode(prev_mode)
        self.assertEqual(rc, 0)
        cli_out = json.loads(stdout_buf.getvalue())
        self.assertEqual(cli_out["client"], "claude-desktop")

        doc = run_doctor()
        self.assertIn(doc["mcp_sdk_family"], ("v2", "v1", "fallback"))
        self.assertTrue(doc["stderr_logging_active"])
        self.assertEqual(doc["supported_transports"], ["stdio", "streamable-http"])
        self.assertTrue(doc["capabilities"]["streamable_http_transport"])
        self.assertTrue(doc["capabilities"]["protocol_tool_errors"])

    def test_llms_txt_agent_skill_and_manifests(self):
        llms_txt = (REPO_ROOT / "llms.txt").read_text(encoding="utf-8")
        self.assertIn("simatic-s7-classic-mcp", llms_txt)
        self.assertIn("streamable-http", llms_txt)
        self.assertIn("skills/simatic-s7-plc/SKILL.md", llms_txt)
        self.assertIn("s7_discover", llms_txt)

        skill_md = (REPO_ROOT / "skills" / "simatic-s7-plc" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(skill_md.startswith("---\n"))
        self.assertIn("name: simatic-s7-plc", skill_md)
        self.assertIn("Ed25519", skill_md)
        self.assertIn("PUT/GET", skill_md)

        server_json = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))
        pkg_args = {a["name"] for a in server_json["packages"][0]["packageArguments"]}
        self.assertIn("--transport", pkg_args)

        pyproject_txt = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("mcp>=1.6.0,<3.0.0", pyproject_txt)

        readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for needle in (
            "Claude for Desktop",
            "claude_desktop_config.json",
            "@modelcontextprotocol/inspector",
            "streamable-http",
            "llms.txt",
            "skills/simatic-s7-plc/SKILL.md",
        ):
            self.assertIn(needle, readme_txt, f"README.md missing '{needle}'")

        env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        for var in (
            "S7_MCP_TRANSPORT",
            "S7_MCP_HOST",
            "S7_MCP_PORT",
            "S7_MCP_HTTP_PATH",
            "S7_LOG_LEVEL",
            "S7_MCP_PROTOCOL_ERRORS",
        ):
            self.assertIn(var, env_example, f".env.example missing {var}")


if __name__ == "__main__":
    unittest.main()
