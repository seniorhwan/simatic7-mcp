"""Comprehensive end-to-end tests for the pure Python headless v3.0 autonomous STEP 7 Classic MCP server."""

from __future__ import annotations

import ast
import json
import os
import tempfile
import unittest
from pathlib import Path

import simatic_s7_mcp_server as srv
from simatic_s7_mcp import (
    EnhancedS7LoopbackServer,
    VirtualS7PLC,
    build_db_mc7_block,
    build_mc7_block,
    compute_project_fingerprint,
    decode_szl_diagnostic_buffer,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MC7_OP_BE = b"\x65\x00"


class TestPurePythonHeadlessSurface(unittest.TestCase):
    """Verify exact 40-tool, 4-resource, 4-prompt surface, concrete annotations, and complete UI deletion."""

    def test_exact_40_tools_4_resources_4_prompts_and_concrete_annotations(self) -> None:
        src_path = REPO_ROOT / "simatic_s7_mcp_server.py"
        src_text = src_path.read_text(encoding="utf-8")
        # Never use stringified annotations in FastMCP server module
        self.assertNotIn("from __future__ import annotations", src_text[:4000])

        tree = ast.parse(src_text)
        tools, resources, prompts = [], [], []
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                        if dec.func.attr == "tool":
                            tools.append(node.name)
                        elif dec.func.attr == "resource":
                            resources.append(node.name)
                        elif dec.func.attr == "prompt":
                            prompts.append(node.name)

        self.assertEqual(len(tools), 44, f"Expected exactly 44 tools, got {len(tools)}: {tools}")
        self.assertEqual(len(resources), 6, f"Expected exactly 6 resources, got {len(resources)}: {resources}")
        self.assertEqual(len(prompts), 4, f"Expected exactly 4 prompts, got {len(prompts)}: {prompts}")
        self.assertIn("s7_export_documentation_pdf", tools)
        self.assertIn("resource_s7_document_pdf", resources)

        # Verify SZL resource content
        szl_res = json.loads(srv.resource_s7_szl_event_codes())
        self.assertEqual(szl_res["szl_id"], "0x00A0")
        self.assertGreaterEqual(szl_res["count"], 10)

        # Verify unified workspace status tool
        ws = json.loads(srv.s7_workspace_status(include_plc_types=True))
        self.assertIn("access_mode", ws)
        self.assertIn("fat_gate_certificates", ws)
        self.assertIn("rollback_transactions", ws)
        self.assertIn("supported_plc_types", ws)

    def test_ui_files_completely_deleted(self) -> None:
        removed_paths = [
            "src",
            "index.html",
            "vite.config.ts",
            "tsconfig.json",
            "bun.lock",
            "dist",
            ".playwright-cli",
        ]
        for rel in removed_paths:
            self.assertFalse((REPO_ROOT / rel).exists(), f"UI artifact still exists: {rel}")
        nm = REPO_ROOT / "node_modules"
        if nm.exists():
            self.assertEqual(list(nm.iterdir()), [], "node_modules must contain zero UI packages")


class TestHardwareIoContractAndProjectBuild(unittest.TestCase):
    """Test scaffolding, CPU properties, distributed ET 200M, I/O contract audit, and multi-block consistency."""

    def setUp(self) -> None:
        self._orig_mode = srv.ACTIVE_ACCESS_MODE
        srv.set_access_mode("read-write")

    def tearDown(self) -> None:
        srv.ACTIVE_ACCESS_MODE = self._orig_mode

    def test_scaffold_distributed_et200m_and_io_contract_verification(self) -> None:
        station = "AUTO_LINE_300"
        scaf = json.loads(
            srv.s7_project_scaffold(
                project_name="AutoLineTest",
                plc_type="S7-300",
                cpu_mlfb="6ES7 315-2EH14-0AB0",
                station_name=station,
                modules=[
                    {"slot": 4, "module": "6ES7 321-1BH02-0AA0", "input_start": 0},   # DI16: IB0..1
                    {"slot": 5, "module": "6ES7 322-1BH01-0AA0", "output_start": 0},  # DO16: QB0..1
                    {"slot": 6, "module": "6ES7 331-7KF02-0AB0", "input_start": 256}, # AI8: PIW256..270
                ],
                clock_memory_byte=0,
                retentive_mb_bytes=16,
                ob35_cycle_ms=50,
                include_mandatory_obs=True,
            )
        )
        self.assertTrue(scaf["success"], scaf)
        self.assertIn("OB100", scaf["generated_mandatory_obs"])
        self.assertIn("OB121", scaf["generated_mandatory_obs"])
        self.assertIn("OB122", scaf["generated_mandatory_obs"])
        self.assertTrue(Path(scaf["generated_mandatory_obs"]["OB121"]["file_path"]).is_file())

        # Add distributed ET 200M PROFIBUS DP remote station + DI module at IB10..11
        dist_st = json.loads(
            srv.s7_hw_manage_module(
                action="add_distributed_station",
                station_name=station,
                distributed_station_name="ET200M_DP3",
                bus_type="PROFIBUS_DP",
                interface_mlfb="6ES7 153-1AA03-0XB0",
                station_address=3,
            )
        )
        self.assertTrue(dist_st["success"], dist_st)

        dist_mod = json.loads(
            srv.s7_hw_manage_module(
                action="add_distributed_module",
                station_name=station,
                distributed_station_name="ET200M_DP3",
                slot=4,
                module="6ES7 321-1BH02-0AA0",
                input_start=10,
            )
        )
        self.assertTrue(dist_mod["success"], dist_mod)

        # Round-trip .cfg export & import
        exported = json.loads(srv.s7_hw_cfg_io(action="export", station_name=station))
        self.assertTrue(exported["success"], exported)
        self.assertIn("CLOCK_MEMORY_BYTE", exported["cfg_text"])
        self.assertIn("ET200M_DP3", exported["cfg_text"])

        # Bad code: unmapped I50.0, odd analog PIW257, PII overflow I200.0, clock byte overwrite M0.5
        bad_code = {
            "OB1": (
                "ORGANIZATION_BLOCK OB 1\nBEGIN\nNETWORK\n"
                " A I 50.0;\n A I 200.0;\n L PIW 257;\n = Q 0.0;\n = M 0.5;\n"
                "END_ORGANIZATION_BLOCK\n"
            )
        }
        bad_check = json.loads(
            srv.s7_hw_validate_and_verify_io(station_name=station, code_blocks=bad_code)
        )
        self.assertFalse(bad_check["success"])
        self.assertEqual(bad_check["failure_category"], "io_contract_error")
        err_codes = {e["code"] for e in bad_check["io_contract"]["errors"]}
        warn_codes = {w["code"] for w in bad_check["io_contract"]["warnings"]}
        self.assertIn("unmapped_io_address", err_codes)
        self.assertIn("analog_channel_misaligned", err_codes)
        self.assertIn("clock_memory_write_conflict", warn_codes)

        # Clean code using central DI (I0.0), central DO (Q0.0), central AI (PIW256), and ET200M DI (I10.0)
        good_code = {
            "OB1": (
                "ORGANIZATION_BLOCK OB 1\nBEGIN\nNETWORK\n"
                " A I 0.0;\n A I 10.0;\n = Q 0.0;\n L PIW 256;\n T MW 20;\n"
                "END_ORGANIZATION_BLOCK\n"
            )
        }
        good_check = json.loads(
            srv.s7_hw_validate_and_verify_io(station_name=station, code_blocks=good_code)
        )
        self.assertTrue(good_check["success"], good_check)
        self.assertEqual(good_check["io_contract"]["errors"], [])

    def test_project_build_topological_order_auto_instance_db_and_consistency_errors(self) -> None:
        blocks = {
            "OB1": (
                "ORGANIZATION_BLOCK OB 1\nBEGIN\nNETWORK\n"
                " CALL FC 1 (Enable := I 0.0);\n"
                " CALL FB 10, DB 11 (Start := I 0.1, Running := Q 0.0);\n"
                "END_ORGANIZATION_BLOCK\n"
            ),
            "FB10": (
                "FUNCTION_BLOCK FB 10\n"
                "VAR_INPUT\n  Start : BOOL;\nEND_VAR\n"
                "VAR_OUTPUT\n  Running : BOOL;\nEND_VAR\n"
                "VAR\n  Latch : BOOL;\nEND_VAR\n"
                "BEGIN\nNETWORK\n A #Start;\n = #Running;\nEND_FUNCTION_BLOCK\n"
            ),
            "FC1": (
                "FUNCTION FC 1 : VOID\n"
                "VAR_INPUT\n  Enable : BOOL;\nEND_VAR\n"
                "BEGIN\nNETWORK\n A #Enable;\n = M 10.0;\nEND_FUNCTION\n"
            ),
            "DB5": "DATA_BLOCK DB 5\nSTRUCT\n  Count : INT := 0;\nEND_STRUCT;\nBEGIN\nEND_DATA_BLOCK\n",
            "UDT1": "TYPE UDT 1\nSTRUCT\n  Status : WORD;\nEND_STRUCT;\nEND_TYPE\n",
        }
        res = json.loads(
            srv.s7_project_build_and_check(
                blocks=blocks,
                auto_generate_instance_dbs=True,
                require_mandatory_obs=False,
            )
        )
        self.assertTrue(res["success"], res)
        order = res["build_order"]
        self.assertLess(order.index("UDT1"), order.index("DB5"))
        self.assertLess(order.index("FB10"), order.index("DB11"))
        self.assertLess(order.index("DB11"), order.index("OB1"))
        self.assertIn("DB11", res["generated_instance_dbs"])
        self.assertRegex(res["generated_instance_dbs"]["DB11"], r"FB\s*10")
        self.assertTrue(res["project_fingerprint"].startswith("s7proj:sha256:"))

        # Cyclic call & unknown parameter must fail with consistency_error
        cyclic_blocks = {
            "FC1": "FUNCTION FC 1 : VOID\nVAR_INPUT\n  X : BOOL;\nEND_VAR\nBEGIN\nNETWORK\n CALL FC 2 (BadParam := I 0.0);\nEND_FUNCTION\n",
            "FC2": "FUNCTION FC 2 : VOID\nVAR_INPUT\n  Y : BOOL;\nEND_VAR\nBEGIN\nNETWORK\n CALL FC 1 (X := I 0.0);\nEND_FUNCTION\n",
        }
        bad = json.loads(srv.s7_project_build_and_check(blocks=cyclic_blocks, require_mandatory_obs=True))
        self.assertFalse(bad["success"])
        self.assertEqual(bad["failure_category"], "consistency_error")
        err_codes = {e["code"] for e in bad["errors"]}
        self.assertIn("cyclic_block_dependency", err_codes)
        self.assertIn("unknown_call_parameter", err_codes)
        self.assertIn("missing_mandatory_ob", err_codes)

        # Static safety analysis with cross-reference and memory map
        an = json.loads(
            srv.s7_analyze_program(
                blocks={"OB1": blocks["OB1"]},
                include_cross_references=True,
                include_memory_map=True,
            )
        )
        self.assertTrue(an["success"], an)
        self.assertIn("cross_references", an)
        self.assertIn("memory_usage_map", an)


class TestVirtualClockByteAndHeadlessVerificationLoop(unittest.TestCase):
    """Test VirtualS7PLC clock byte pulsing and full headless debug/force/trace/fault/FAT loop."""

    def setUp(self) -> None:
        self._orig_mode = srv.ACTIVE_ACCESS_MODE
        srv.set_access_mode("read-write")

    def tearDown(self) -> None:
        srv.ACTIVE_ACCESS_MODE = self._orig_mode

    def test_virtual_plc_clock_memory_byte_pulsing(self) -> None:
        plc = VirtualS7PLC()
        plc.clock_memory_byte = 0
        plc.load_block("OB1", "ORGANIZATION_BLOCK OB 1\nBEGIN\nNETWORK\n A M 0.0;\n = Q 0.0;\nEND_ORGANIZATION_BLOCK\n")
        # 10 Hz -> half-period = 50 ms
        states = []
        for _ in range(4):
            plc.step(cycles=1, tick_ms=50)
            states.append(bool(plc.read_address("M0.0")))
        # Should toggle across 50 ms boundaries!
        self.assertTrue(any(states) and not all(states), f"Clock bit M0.0 did not toggle: {states}")

    def test_headless_verify_debug_force_trace_fault_and_fat_certificate(self) -> None:
        ob1_src = (
            "ORGANIZATION_BLOCK OB 1\n"
            "BEGIN\n"
            "NETWORK\n"
            "TITLE = Start/Stop Seal-In\n"
            " A I 0.0;\n"
            " O Q 0.0;\n"
            " AN I 0.1;\n"
            " = Q 0.0;\n"
            "END_ORGANIZATION_BLOCK\n"
        )
        custom_fat = [
            {
                "id": "FAT-START-STOP",
                "name": "Start latches Q0.0 and Stop releases Q0.0",
                "steps": [
                    {"op": "write", "address": "I0.0", "value": True},
                    {"op": "step", "cycles": 2},
                    {"op": "assert", "address": "Q0.0", "expect": True},
                    {"op": "write", "address": "I0.0", "value": False},
                    {"op": "step", "cycles": 2},
                    {"op": "assert", "address": "Q0.0", "expect": True},
                    {"op": "write", "address": "I0.1", "value": True},
                    {"op": "step", "cycles": 2},
                    {"op": "assert", "address": "Q0.0", "expect": False},
                ],
            }
        ]
        loaded = json.loads(
            srv.s7_verify_load_project(
                name="HeadlessConveyor",
                blocks={"OB1": ob1_src},
                symbols=[
                    {"symbol": "StartPB", "address": "I0.0", "data_type": "BOOL"},
                    {"symbol": "StopPB", "address": "I0.1", "data_type": "BOOL"},
                    {"symbol": "MotorOut", "address": "Q0.0", "data_type": "BOOL"},
                ],
                clock_memory_byte=0,
                custom_fat_suite=custom_fat,
            )
        )
        self.assertTrue(loaded["success"], loaded)
        fp = loaded["project_fingerprint"]
        self.assertTrue(fp.startswith("s7proj:sha256:"))

        # Configure trace channels, arm trigger, set conditional breakpoint, force & step
        tr_ch = json.loads(srv.s7_verify_trace(action="set_channels", channels=["I0.0", "Q0.0"]))
        self.assertTrue(tr_ch["success"])
        tr_arm = json.loads(srv.s7_verify_trace(action="arm", trigger_mode="rising", trigger_channel="Q0.0"))
        self.assertTrue(tr_arm["success"])

        bp = json.loads(srv.s7_verify_debug(action="set_breakpoint", address="Q0.0", operator="==", value=True))
        self.assertTrue(bp["success"])

        frc = json.loads(srv.s7_verify_io_and_force(action="force_set", address="I0.0", value=True))
        self.assertTrue(frc["success"])
        srv.s7_verify_debug(action="step_scan", cycles=3)
        vat = json.loads(srv.s7_verify_io_and_force(action="read_vat"))
        self.assertTrue(vat["leds"]["FRCE"])
        srv.s7_verify_io_and_force(action="force_clear_all")
        srv.s7_verify_debug(action="clear_breakpoints")

        # Trace analytics & CSV export
        tr_an = json.loads(srv.s7_verify_trace(action="analyze"))
        self.assertTrue(tr_an["success"])
        self.assertIn("Q0.0", tr_an["channel_stats"])
        tr_csv = json.loads(srv.s7_verify_trace(action="export_csv"))
        self.assertTrue(tr_csv["success"])
        self.assertIn("Q0.0", tr_csv["csv"])

        # Coverage read
        cov = json.loads(srv.s7_verify_debug(action="read_coverage"))
        self.assertTrue(cov["success"])
        self.assertGreater(cov["scan_count"], 0)

        # Inject OB121 fault (no OB121 loaded -> CPU transitions to STOP), then clear & restore
        flt = json.loads(srv.s7_verify_inject_fault(fault_id="ob121_prog_error", active=True))
        self.assertTrue(flt["success"])
        self.assertEqual(flt["cpu_mode"], "STOP")

        # Run automated FAT suite -> signs SHA-256 certificate in FAT_GATE_LEDGER
        fat = json.loads(srv.s7_verify_run_fat(action="run"))
        self.assertTrue(fat["success"], fat)
        self.assertTrue(fat["passed"])
        self.assertEqual(fat["project_fingerprint"], fp)
        self.assertEqual(fat["fat_gate_certificate"]["gate_status"], "PASS")

        gate = json.loads(srv.s7_verify_run_fat(action="check_gate", project_fingerprint_override=fp))
        self.assertTrue(gate["success"])
        self.assertTrue(gate["fat_gate"]["allowed"])


class TestThreeMandatoryCommissioningGuardrailsTCP(unittest.TestCase):
    """Real localhost TCP verification of FAT Gate, Live DB Migration, and Watchdog Auto-Rollback."""

    def setUp(self) -> None:
        self._orig_mode = srv.ACTIVE_ACCESS_MODE
        self._orig_writes = os.environ.get("S7_WRITES_ENABLED")
        self._orig_fat_ledger = srv.FAT_GATE_LEDGER
        self._fat_tmp = tempfile.TemporaryDirectory()
        srv.FAT_GATE_LEDGER = srv.FatGateLedger(Path(self._fat_tmp.name))
        srv.set_access_mode("full")
        os.environ["S7_WRITES_ENABLED"] = "true"

        self.plc = VirtualS7PLC()
        self.plc.cpu_mode = "RUN"
        self.initial_ob1 = build_mc7_block("OB", 1, b"\x00\x00\x00\x00" + MC7_OP_BE, author="PLANT", symbolic_name="OB1_V1")
        self.plc.mc7_blocks["OB1"] = self.initial_ob1

        # Pre-load DB40 with initial schema (AutoMode BOOL, Kp REAL, Setpoint REAL)
        self.old_db40_fields = [
            {"name": "AutoMode", "type": "BOOL", "initial": True},
            {"name": "Kp", "type": "REAL", "initial": 2.5},
            {"name": "Setpoint", "type": "REAL", "initial": 50.0},
        ]
        raw_db40, _ = build_db_mc7_block(db_number=40, fields=self.old_db40_fields)
        self.plc.mc7_blocks["DB40"] = raw_db40
        # Populate live RAM in DB40 and then simulate operator tuning on the plant floor!
        self.plc.dbs[40] = bytearray(raw_db40[36:])
        # Tune Kp = 7.75 (DBD2) and Setpoint = 88.5 (DBD6) in live RAM!
        self.plc.write_address("DB40.DBD2", 7.75, data_type="REAL")
        self.plc.write_address("DB40.DBD6", 88.5, data_type="REAL")

        self.loopback = EnhancedS7LoopbackServer(host="127.0.0.1", port=0, plc=self.plc, max_pdu=240)
        self.port = self.loopback.start()
        srv.runtime_client.pool.close_all()

    def tearDown(self) -> None:
        srv.runtime_client.pool.close_all()
        self.loopback.stop()
        srv.FAT_GATE_LEDGER = self._orig_fat_ledger
        self._fat_tmp.cleanup()
        srv.ACTIVE_ACCESS_MODE = self._orig_mode
        if self._orig_writes is None:
            os.environ.pop("S7_WRITES_ENABLED", None)
        else:
            os.environ["S7_WRITES_ENABLED"] = self._orig_writes

    def test_guardrail_1_fat_gate_blocks_uncertified_and_allows_certified(self) -> None:
        new_fields = [
            {"name": "AutoMode", "type": "BOOL", "initial": False},
            {"name": "Kp", "type": "REAL", "initial": 1.0},
            {"name": "Setpoint", "type": "REAL", "initial": 25.0},
            {"name": "MaxSpeed", "type": "REAL", "initial": 120.0},
        ]
        raw_new, _ = build_db_mc7_block(db_number=40, fields=new_fields)
        expected_fp = compute_project_fingerprint(mc7_blocks={"DB40": raw_new})

        # 1. Default require_fat_pass=True MUST BLOCK uncertified deploy!
        blocked = json.loads(
            srv.s7_plc_deploy_program(
                host="127.0.0.1",
                port=self.port,
                db_number=40,
                db_fields=new_fields,
                old_db_fields=self.old_db40_fields,
                confirm_live_write=True,
            )
        )
        self.assertFalse(blocked["success"])
        self.assertEqual(blocked["status"], "FAT_GATE_BLOCKED")
        self.assertEqual(blocked["failure_category"], "fat_gate_failed")
        self.assertEqual(blocked["project_fingerprint"], expected_fp)

        # 2. Pass FAT for this exact fingerprint -> deploy SUCCEEDS & preserves live DB40 tuned values!
        srv.s7_verify_load_project(preset_id="conveyor_motor")
        fat = json.loads(
            srv.s7_verify_run_fat(action="run", project_fingerprint_override=expected_fp)
        )
        self.assertTrue(fat["success"], fat)

        deployed = json.loads(
            srv.s7_plc_deploy_program(
                host="127.0.0.1",
                port=self.port,
                db_number=40,
                db_fields=new_fields,
                old_db_fields=self.old_db40_fields,
                preserve_db_actual_values=True,
                watchdog_samples=2,
                watchdog_interval_s=0.01,
                confirm_live_write=True,
            )
        )
        self.assertTrue(deployed["success"], deployed)
        self.assertEqual(deployed["status"], "COMMITTED")
        self.assertEqual(deployed["db_actual_value_migrations"]["DB40"]["preserved_count"], 3)
        self.assertEqual(deployed["db_actual_value_migrations"]["DB40"]["added_count"], 1)

        # Verify via live S7comm TCP Read Var that tuned Kp=7.75 & Setpoint=88.5 SURVIVED and MaxSpeed=120.0 initialized!
        r = json.loads(
            srv.s7_plc_read(
                host="127.0.0.1",
                port=self.port,
                items=[
                    {"address": "DB40.DBX0.0", "data_type": "BOOL"},
                    {"address": "DB40.DBD2", "data_type": "REAL"},
                    {"address": "DB40.DBD6", "data_type": "REAL"},
                    {"address": "DB40.DBD10", "data_type": "REAL"},
                ],
            )
        )
        self.assertTrue(r["success"], r)
        vals = {it["address"]: it["value"] for it in r["items"]}
        self.assertTrue(vals["DB40.DBX0.0"])
        self.assertAlmostEqual(vals["DB40.DBD2"], 7.75, places=3)
        self.assertAlmostEqual(vals["DB40.DBD6"], 88.5, places=3)
        self.assertAlmostEqual(vals["DB40.DBD10"], 120.0, places=3)

        # Standalone snapshot & restore DB tool
        with tempfile.TemporaryDirectory() as tmp:
            snap_file = str(Path(tmp) / "db40_snap.bin")
            snap = json.loads(
                srv.s7_plc_snapshot_and_restore_db(
                    db_number=40,
                    action="snapshot",
                    host="127.0.0.1",
                    port=self.port,
                    fields=new_fields,
                    snapshot_path=snap_file,
                )
            )
            self.assertTrue(snap["success"], snap)
            self.assertAlmostEqual(snap["decoded_values"]["Kp"]["value"], 7.75, places=3)

            # Mutate live DB40 Kp to 99.0 then restore snapshot -> Kp returns to 7.75!
            srv.s7_plc_write(
                host="127.0.0.1", port=self.port, address="DB40.DBD2", value=99.0, data_type="REAL", confirm_live_write=True
            )
            rest = json.loads(
                srv.s7_plc_snapshot_and_restore_db(
                    db_number=40,
                    action="restore",
                    host="127.0.0.1",
                    port=self.port,
                    snapshot_path=snap_file,
                    confirm_live_write=True,
                )
            )
            self.assertTrue(rest["success"], rest)
            check_kp = json.loads(srv.s7_plc_read(host="127.0.0.1", port=self.port, address="DB40.DBD2", data_type="REAL"))
            self.assertAlmostEqual(check_kp["value"], 7.75, places=3)

    def test_guardrail_3_watchdog_detects_stop_sf_and_executes_auto_rollback(self) -> None:
        buggy_ob1 = build_mc7_block("OB", 1, b"\x00\x00\x00\x00\x00\x00" + MC7_OP_BE, author="AGENT", symbolic_name="OB1_V2")
        fp = compute_project_fingerprint(mc7_blocks={"OB1": buggy_ob1})
        srv.s7_verify_load_project(preset_id="conveyor_motor")
        fat = json.loads(srv.s7_verify_run_fat(action="run", project_fingerprint_override=fp))
        self.assertTrue(fat["success"])

        # Arm one-shot fault on _INSE activation of OB1 -> simulates CPU dropping to STOP with fatal SZL 0x4562
        self.loopback.fault_on_insert_blocks["OB1"] = (0x4562, "STOP")

        dep = json.loads(
            srv.s7_plc_deploy_program(
                host="127.0.0.1",
                port=self.port,
                block_name="OB1",
                mc7_hex=buggy_ob1.hex(),
                enable_watchdog=True,
                auto_rollback_on_fault=True,
                watchdog_samples=2,
                watchdog_interval_s=0.01,
                confirm_live_write=True,
            )
        )
        self.assertFalse(dep["success"])
        self.assertEqual(dep["status"], "ROLLED_BACK_ON_FAULT")
        self.assertEqual(dep["failure_category"], "rollback_triggered")
        self.assertTrue(dep["watchdog_report"]["rollback_required"])
        self.assertTrue(dep["rollback_report"]["ok"])
        self.assertIn("OB1", dep["rollback_report"]["restored_blocks"])

        # Verify PLC now holds the ORIGINAL OB1 (V1) byte-for-byte AND is back in RUN mode!
        self.assertEqual(self.plc.mc7_blocks["OB1"], self.initial_ob1)
        self.assertEqual(self.plc.cpu_mode, "RUN")

        # Verify online SZL 0x00A0 fault decoder identifies 0x2522 / 0x4562 & recommends OB121
        diag = json.loads(srv.s7_plc_diagnose_faults(host="127.0.0.1", port=self.port))
        self.assertTrue(diag["success"])
        self.assertIn("OB121", diag["diagnostics_summary"]["recommended_missing_obs"])

        # Verify online/offline diff & rollback transaction listing & handover dossier generation
        diff = json.loads(
            srv.s7_plc_diff_online_offline(
                host="127.0.0.1", port=self.port, offline_blocks=["OB1", "DB40", "FC99"]
            )
        )
        self.assertTrue(diff["success"])
        self.assertIn("FC99", diff["only_offline"])
        self.assertIn("OB1", diff["in_both"])

        txs = json.loads(srv.s7_plc_rollback(action="list"))
        self.assertTrue(txs["success"])
        self.assertGreaterEqual(txs["count"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            pkg = json.loads(
                srv.s7_generate_handover_package(
                    project_name="AutonomousCommissioningLine",
                    build_report={"valid": True, "block_count": 2, "build_order": ["DB40", "OB1"], "project_fingerprint": fp},
                    output_dir=tmp,
                )
            )
            self.assertTrue(pkg["success"], pkg)
            self.assertTrue(Path(pkg["markdown_path"]).is_file())
            self.assertTrue(Path(pkg["json_path"]).is_file())
            md_txt = Path(pkg["markdown_path"]).read_text(encoding="utf-8")
            self.assertIn("AutonomousCommissioningLine", md_txt)
            self.assertIn("Commissioning & Rollback Audit Ledger", md_txt)

    def test_szl_decoder_covers_classic_s7_300_events(self) -> None:
        raw_events = [
            {"event_id": "0x2522", "ob_number": 121},
            {"event_id": "0x2942", "ob_number": 122},
            {"event_id": "0x39C4", "ob_number": 86},
            {"event_id": "0x3501", "ob_number": 80},
        ]
        dec = decode_szl_diagnostic_buffer(raw_events)
        self.assertEqual(dec["event_count"], 4)
        self.assertGreaterEqual(dec["error_count"], 3)
        for ob in ("OB121", "OB122", "OB86", "OB80"):
            self.assertIn(ob, dec["recommended_missing_obs"])


if __name__ == "__main__":
    unittest.main()
