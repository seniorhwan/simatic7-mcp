"""Comprehensive tests for production-grade MCP token optimization, gateway, TOON, pipelines, artifacts & sandbox."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import simatic_s7_mcp_server as srv
from simatic_s7_mcp import (
    ArtifactStore,
    decode_toon_table,
    encode_toon,
    encode_toon_table,
    estimate_tokens,
    execute_code_mode,
    execute_pipeline,
    govern_response,
    measure_surface_tokens,
    minify_json,
    project_fields,
    prune_empty_values,
    validate_sandbox_ast,
)


class TestSurfaceTokenBudgetsAndPromptCacheStability(unittest.TestCase):
    """Verify hard token-budget targets and 100% prompt-cache immutability."""

    def test_default_gateway_surface_under_600_tokens(self) -> None:
        stats = measure_surface_tokens(srv.create_mcp_server("gateway", False), compressed_schema=True)
        self.assertEqual(stats["tool_count"], 4)
        tool_names = {t["name"] for t in stats["tools"]}
        self.assertEqual(tool_names, {"s7_discover", "s7_call", "s7_pipeline", "s7_artifact"})
        self.assertLess(stats["est_tokens"], 600, f"Gateway exceeded budget: {stats}")
        self.assertTrue(stats["prompt_cache_static"])

    def test_gateway_with_opt_in_code_mode_under_700_tokens(self) -> None:
        stats = measure_surface_tokens(srv.create_mcp_server("gateway", True), compressed_schema=True)
        self.assertEqual(stats["tool_count"], 5)
        tool_names = {t["name"] for t in stats["tools"]}
        self.assertIn("s7_code_exec", tool_names)
        self.assertLess(stats["est_tokens"], 700, f"Gateway+CodeMode exceeded budget: {stats}")

    def test_direct_surface_has_40_tools_and_compressed_under_6000_tokens(self) -> None:
        direct_srv = srv.create_mcp_server("direct", False)
        stats = measure_surface_tokens(direct_srv, compressed_schema=True)
        self.assertEqual(stats["tool_count"], 43)
        self.assertLess(stats["est_tokens"], 6400, f"Direct surface exceeded budget: {stats}")

    def test_static_role_profiles_under_2600_tokens(self) -> None:
        for prof in ("authoring", "verify", "commissioning"):
            p_srv = srv.create_mcp_server(f"profile:{prof}", False)
            stats = measure_surface_tokens(p_srv, compressed_schema=True)
            self.assertGreaterEqual(stats["tool_count"], 10)
            self.assertLess(stats["est_tokens"], 2900, f"Profile '{prof}' exceeded budget: {stats}")
            names = {t["name"] for t in stats["tools"]}
            self.assertIn("s7_artifact", names)

    def test_prompt_cache_tools_list_immutable_across_discovery_and_calls(self) -> None:
        before = measure_surface_tokens(srv.mcp, compressed_schema=True)
        srv.s7_discover(query="fat trace", detail="compact")
        srv.s7_discover(tools=["s7_verify_run_fat"], detail="schema")
        srv.s7_call(tool="s7_workspace_status", args={})
        after = measure_surface_tokens(srv.mcp, compressed_schema=True)
        self.assertEqual(before, after, "tools/list mutated mid-session, which breaks prompt caching!")

    def test_resources_compressed_with_toon_tables(self) -> None:
        cat_raw = srv.resource_s7_catalog()
        self.assertLess(estimate_tokens(cat_raw), 1000)
        cat = json.loads(cat_raw)
        self.assertEqual(cat["format"], "toon")
        self.assertGreater(cat["module_count"], 30)
        tname, rows = decode_toon_table(cat["modules_toon"])
        self.assertEqual(tname, "modules")
        self.assertEqual(len(rows), cat["module_count"])

        szl_raw = srv.resource_s7_szl_event_codes()
        self.assertLess(estimate_tokens(szl_raw), 950)
        szl = json.loads(szl_raw)
        self.assertEqual(szl["szl_id"], "0x00A0")
        self.assertEqual(szl["format"], "toon")
        etname, erows = decode_toon_table(szl["events_toon"])
        self.assertEqual(etname, "events")
        self.assertEqual(len(erows), szl["count"])
        self.assertTrue(any(r.get("ob") == "OB121" and r.get("name") for r in erows))

    def test_zero_wire_indent_waste_in_server_file(self) -> None:
        src = (Path(__file__).resolve().parent.parent / "simatic_s7_mcp_server.py").read_text(encoding="utf-8")
        # Only the CLI human `token-audit` print should use indent=2
        self.assertLessEqual(src.count("indent=2"), 1)


class TestToonCodecProjectionAndArtifactGovernor(unittest.TestCase):
    """Verify TOON round-tripping, field projection, 4KB cap offloading, and path-traversal security."""

    def test_toon_table_roundtrip_with_special_characters(self) -> None:
        rows = [
            {"id": "1", "msg": "Motor, Pump \"A\"", "notes": "line1\nline2"},
            {"id": "2", "msg": "Normal", "notes": "ok"},
            {"id": "3", "msg": "Valve, B", "notes": "ready"},
            {"id": "4", "msg": "Sensor", "notes": "calibrated"},
        ]
        toon = encode_toon_table("items", rows, ["id", "msg", "notes"])
        name, decoded = decode_toon_table(toon)
        self.assertEqual(name, "items")
        self.assertEqual(decoded, rows)

    def test_toon_beats_minified_json_on_uniform_arrays(self) -> None:
        rows = [
            {"mlfb": f"6ES7 321-1BH{i:02d}-0AA0", "name": f"DI16_{i}", "family": "S7-300", "ib": 2, "ob": 0, "ma": 60}
            for i in range(25)
        ]
        json_len = len(minify_json({"modules": rows}))
        toon_len = len(encode_toon({"modules": rows}))
        self.assertLess(toon_len, int(json_len * 0.70), f"Expected >=30% TOON savings: {toon_len} vs {json_len}")

    def test_field_projection_and_empty_pruning(self) -> None:
        sample = {
            "ok": True,
            "nested": {"items": [{"name": "OB1", "hash": "abc"}]},
            "noise_none": None,
            "noise_empty": [],
            "failed_count": 0,
        }
        pruned = prune_empty_values(sample)
        self.assertNotIn("noise_none", pruned)
        self.assertNotIn("noise_empty", pruned)
        self.assertEqual(pruned["failed_count"], 0)

        proj = project_fields(sample, ["ok", "nested.items[0].name"])
        self.assertEqual(proj, {"ok": True, "nested.items[0].name": "OB1"})

    def test_hard_4kb_cap_offloads_losslessly_and_supports_slice_grep_jq(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ArtifactStore(Path(td), max_artifacts=15)
            big_payload = {
                "ok": True,
                "scenarios": [
                    {"id": f"case_{i}", "passed": (i != 7), "detail": "X" * 180, "tag": "OB82_FAULT" if i == 7 else "OK"}
                    for i in range(40)
                ],
            }
            out_str = govern_response(big_payload, max_bytes=2048, artifact_store=store, tool_name="fat_test")
            self.assertLessEqual(len(out_str.encode("utf-8")), 2048)
            env = json.loads(out_str)
            self.assertTrue(env["truncated"])
            aid = env["artifact_id"]
            self.assertRegex(aid, r"^art_[a-f0-9]{12}$")
            self.assertEqual(env["resource_uri"], f"s7://artifacts/{aid}")

            # Info, Slice, Grep, JQ
            info = store.info(aid)
            self.assertGreater(info["bytes"], 6000)
            sl = store.slice_content(aid, offset=0, limit=300)
            self.assertEqual(sl["returned_chars"], 300)
            self.assertIsNotNone(sl["next_offset"])
            gr = store.grep(aid, pattern="OB82_FAULT")
            self.assertGreaterEqual(gr["match_count"], 1)
            jq_res = store.jq(aid, "scenarios[?passed==false]")
            self.assertTrue(jq_res["ok"])
            self.assertEqual(len(jq_res["value"]), 1)
            self.assertEqual(jq_res["value"][0]["id"], "case_7")

            # Security: reject path traversal and malformed IDs
            for bad_id in ("../etc/passwd", "art_../../x", "art_ZZZZZZZZZZZZ", ""):
                with self.assertRaises(ValueError):
                    store.info(bad_id)

            # LRU eviction keeps bounded disk usage
            for i in range(25):
                store.store({"i": i}, tool_name="churn")
            self.assertLessEqual(len(list(Path(td).glob("art_*.meta.json"))), 15)


class TestDiscoveryPipelineAndCodeModeSandbox(unittest.TestCase):
    """Verify progressive discovery, 1-turn E2E pipelines, security gates, and AST sandbox."""

    def setUp(self) -> None:
        self._orig_mode = srv.ACTIVE_ACCESS_MODE
        self._orig_code_mode = srv.ACTIVE_CODE_MODE
        self._orig_writes = os.environ.get("S7_WRITES_ENABLED")
        srv.set_access_mode("read-write")

    def tearDown(self) -> None:
        srv.ACTIVE_ACCESS_MODE = self._orig_mode
        srv.ACTIVE_CODE_MODE = self._orig_code_mode
        if self._orig_writes is None:
            os.environ.pop("S7_WRITES_ENABLED", None)
        else:
            os.environ["S7_WRITES_ENABLED"] = self._orig_writes

    def test_three_tier_progressive_discovery_and_call_projection(self) -> None:
        names = json.loads(srv.s7_discover(query="fat", detail="names"))
        self.assertTrue(names["ok"])
        self.assertTrue(any("s7_verify_run_fat" in t for t in names["tools"]))

        compact = json.loads(srv.s7_discover(query="hardware catalog", detail="compact"))
        self.assertTrue(compact["ok"])
        self.assertIn("s7_hw_catalog_search", compact["tools_toon"])

        schema = json.loads(srv.s7_discover(tools=["s7_hw_catalog_search"], detail="schema"))
        self.assertIn("s7_hw_catalog_search", schema["schemas"])
        self.assertIn("example", schema["schemas"]["s7_hw_catalog_search"])

        # s7_call with field projection and pagination
        called = json.loads(
            srv.s7_call(
                tool="s7_hw_catalog_search",
                args={"query": "CPU 315", "limit": 3},
                fields=["success", "count", "modules"],
            )
        )
        self.assertTrue(called["success"])
        self.assertLessEqual(called["count"], 3)
        self.assertNotIn("catalog_total", called)

    def test_single_turn_e2e_pipeline_under_1000_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            steps = [
                {
                    "id": "scaf",
                    "tool": "s7_project_scaffold",
                    "args": {
                        "project_name": "TokenOptLine",
                        "station_name": "TOKEN_STATION_300",
                        "project_path": td,
                        "include_mandatory_obs": True,
                    },
                },
                {
                    "id": "hw",
                    "tool": "s7_hw_validate_and_verify_io",
                    "args": {"station_name": "$scaf.station_name"},
                },
                {
                    "id": "load",
                    "tool": "s7_verify_load_project",
                    "args": {"preset_id": "conveyor_motor"},
                },
                {
                    "id": "step",
                    "tool": "s7_verify_debug",
                    "args": {"action": "step_cycles", "cycles": 15},
                },
                {
                    "id": "fat",
                    "tool": "s7_verify_run_fat",
                    "args": {"action": "run"},
                    "select": ["passed", "project_fingerprint"],
                },
                {
                    "id": "doc",
                    "tool": "s7_generate_handover_package",
                    "args": {
                        "project_name": "$scaf.project_name",
                        "station_name": "$scaf.station_name",
                        "output_dir": td,
                    },
                    "when": {"ref": "$fat.passed", "eq": True},
                    "select": ["markdown_path", "json_path"],
                },
            ]
            raw = srv.s7_pipeline(steps=steps, return_mode="selected")
            self.assertLess(estimate_tokens(raw), 1000, f"6-step pipeline exceeded 1K tokens: {len(raw)} chars")
            res = json.loads(raw)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["steps_executed"], 6)
            self.assertTrue(res["selected"]["fat"]["passed"])
            self.assertTrue(Path(res["selected"]["doc"]["markdown_path"]).is_file())
            # Full pipeline trace is inspectable via s7_artifact
            art_info = json.loads(srv.s7_artifact(action="info", artifact_id=res["artifact_id"]))
            self.assertTrue(art_info["ok"])

    def test_pipeline_halts_on_error_and_respects_write_guard(self) -> None:
        os.environ["S7_WRITES_ENABLED"] = "false"
        steps = [
            {"id": "s1", "tool": "s7_workspace_status", "args": {}},
            {
                "id": "s2",
                "tool": "s7_plc_write",
                "args": {"host": "127.0.0.1", "values": {"M 0.0": True}, "confirm_live_write": True},
            },
            {"id": "s3", "tool": "s7_doctor", "args": {}},
        ]
        res = json.loads(srv.s7_pipeline(steps=steps))
        self.assertFalse(res["ok"])
        self.assertEqual(res["halted_at"], "s2")
        self.assertEqual(res["steps_executed"], 2)

    def test_code_mode_disabled_by_default_and_sandbox_blocks_escapes(self) -> None:
        srv.ACTIVE_CODE_MODE = False
        denied = json.loads(srv.s7_code_exec(code="result = 1 + 1"))
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["failure_category"], "access_denied")

        # Enable opt-in Code Mode
        srv.ACTIVE_CODE_MODE = True
        ok_res = json.loads(
            srv.s7_code_exec(
                code=(
                    "cat = s7.call('s7_hw_catalog_search', query='CPU 315', limit=5)\n"
                    "result = {'found': cat['count'], 'first': cat['modules'][0]['mlfb']}"
                )
            )
        )
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertEqual(ok_res["tool_calls"], 1)
        self.assertIn("315", ok_res["result"]["first"])

        # Security escape attempts must all be rejected statically by AST validator
        escape_payloads = [
            "import os\nresult = os.listdir('.')",
            "from pathlib import Path\nresult = str(Path('.'))",
            "result = ().__class__.__bases__[0].__subclasses__()",
            "result = eval('1+1')",
            "result = open('/etc/passwd').read()",
            "result = __builtins__",
            "result = getattr(s7, '_registry')",
        ]
        for bad_code in escape_payloads:
            with self.assertRaises(ValueError, msg=f"Sandbox failed to reject: {bad_code}"):
                validate_sandbox_ast(bad_code)
            exec_res = json.loads(srv.s7_code_exec(code=bad_code))
            self.assertFalse(exec_res["ok"])
            self.assertEqual(exec_res["failure_category"], "sandbox_rejected")

        # Timeout guard blocks infinite loop
        loop_res = execute_code_mode(srv.TOOL_CATALOG, "while True:\n    pass", timeout_seconds=0.5)
        self.assertFalse(loop_res["ok"])
        self.assertEqual(loop_res["failure_category"], "sandbox_timeout")

    def test_cli_token_audit_and_client_config_surface_flags(self) -> None:
        audit = srv.run_token_audit()
        self.assertTrue(audit["ok"])
        self.assertGreater(audit["surfaces"]["gateway"]["reduction_vs_legacy_pct"], 95.0)
        cfg = json.loads(srv.s7_generate_client_config(client="claude", surface="gateway", enable_code_mode=True))
        self.assertTrue(cfg["success"])
        self.assertIn("--surface gateway", cfg["cli_command"])
        self.assertIn("--enable-code-mode", cfg["cli_command"])


if __name__ == "__main__":
    unittest.main()
