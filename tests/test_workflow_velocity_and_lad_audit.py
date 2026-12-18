import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lad_converter
import simatic_s7_mcp_server as srv
from simatic_s7_mcp.pdf_docs import (
    PDFDocumentStore,
    generate_plc_documentation_pdf,
    parse_block_for_lad_diagrams,
)


PURE_LAD_FC2 = """FUNCTION FC 2 : VOID
TITLE = "Conveyor Interlock"
VERSION : 0.1
BEGIN
NETWORK
TITLE = Start Conveyor
      A     I 0.0;
      AN    I 0.1;
      =     Q 0.0;

NETWORK
TITLE = Delay Timer
      A     Q 0.0;
      L     S5T#5S;
      SD    T 1;
      NOP   0;
      NOP   0;
      NOP   0;
      NOP   0;

NETWORK
TITLE = Single Add Box
      A     T 1;
      JNB   m001;
      L     MW 10;
      L     1;
      +I    ;
      T     MW 10;
m001: NOP   0;
END_FUNCTION
"""

STL_FALLBACK_FC3 = """FUNCTION FC 3 : VOID
TITLE = "STL Patterns That Break LAD"
VERSION : 0.1
BEGIN
NETWORK
TITLE = Indirect DB Open and Pointer
      OPN   DB 10;
      LAR1  P#0.0;
      A     DBX 0.0;
      =     Q 0.1;

NETWORK
TITLE = Chained Math Inside One Box
      A     I 0.0;
      JNB   m001;
      L     MW 10;
      L     MW 12;
      +I    ;
      L     2;
      *I    ;
      T     MW 14;
m001: NOP   0;

NETWORK
TITLE = Unpadded S5 Timer
      A     I 0.2;
      L     S5T#3S;
      SD    T 2;
END_FUNCTION
"""

SAMPLE_UDT1 = """TYPE UDT 1
VERSION : 0.1
  STRUCT
    RunCmd : BOOL ;
    SpeedSP : INT ;
  END_STRUCT ;
END_TYPE
"""

SAMPLE_DB10 = """DATA_BLOCK DB 10
VERSION : 0.1
  STRUCT
    MotorCmd : BOOL := FALSE;
    CounterVal : INT := 0;
  END_STRUCT ;
BEGIN
END_DATA_BLOCK
"""

PURE_LAD_OB1 = """ORGANIZATION_BLOCK OB 1
TITLE = "Main Cycle"
VERSION : 0.1
BEGIN
NETWORK
TITLE = Call FC2
      CALL  FC 2;
END_ORGANIZATION_BLOCK
"""


class _FakeWindow:
    def __init__(self, title: str, handle: int = 1001) -> None:
        self._title = title
        self.handle = handle
        self.closed = False

    def window_text(self) -> str:
        return self._title

    def close(self) -> None:
        self.closed = True


class _FakeComBridge:
    def __init__(self, blocks=None, available: bool = True) -> None:
        self._available = available
        self._blocks = blocks or []
        self.export_calls = []
        self.compile_calls = []
        self.open_calls = []
        self.symbol_export_calls = 0

    def is_available(self) -> bool:
        return self._available

    def open_block(self, block_name: str, project_name=None):
        self.open_calls.append((block_name, project_name))
        return True, f"Opened {block_name} via COM."

    def list_blocks(self, project_name=None):
        return True, list(self._blocks), f"Listed {len(self._blocks)} blocks."

    def export_block_to_awl(self, block_name: str, output_path: Path, project_name=None):
        self.export_calls.append((block_name, project_name))
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        for b in self._blocks:
            if b.get("name", "").upper() == block_name.upper() and b.get("source"):
                p.write_text(b["source"], encoding="utf-8")
                return True, str(p)
        p.write_text(PURE_LAD_FC2, encoding="utf-8")
        return True, str(p)

    def import_and_compile_awl(
        self,
        awl_path: Path,
        block_name: str,
        project_name=None,
        set_lad_language=None,
        target_language=None,
    ):
        self.compile_calls.append((block_name, target_language, set_lad_language))
        return True, f"Compiled {block_name}", {
            "project_name": project_name or "TEST",
            "block_language": target_language or ("LAD" if set_lad_language else "STL"),
            "compile_code": 0,
            "dbf_lad_records_updated": 1,
        }

    def export_symbols(self, output_path: Path, project_name=None):
        self.symbol_export_calls += 1
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('"START_PB","I 0.0","BOOL","Start pushbutton"\n', encoding="utf-8")
        return True, str(p)


class TestWorkflowVelocityAndLadAudit(unittest.TestCase):
    def test_strict_lad_rules_and_renderability_audit(self) -> None:
        pure_audit = lad_converter.audit_lad_renderability(PURE_LAD_FC2, block_name="FC2")
        self.assertTrue(pure_audit["is_100_percent_lad"])
        self.assertEqual(pure_audit["total_networks"], 3)
        self.assertEqual(pure_audit["pure_lad_networks"], 3)
        self.assertEqual(pure_audit["stl_fallback_networks"], 0)
        self.assertEqual(pure_audit["lad_render_ratio_pct"], 100.0)
        self.assertEqual(pure_audit["fallback_details"], [])

        bad_audit = lad_converter.audit_lad_renderability(STL_FALLBACK_FC3, block_name="FC3")
        self.assertFalse(bad_audit["is_100_percent_lad"])
        self.assertEqual(bad_audit["total_networks"], 3)
        self.assertEqual(bad_audit["stl_fallback_networks"], 3)
        self.assertEqual(bad_audit["lad_render_ratio_pct"], 0.0)

        rules_by_net = {d["network_index"]: set(d["rules"]) for d in bad_audit["fallback_details"]}
        self.assertIn("STL_Only_Opcode_Rule", rules_by_net[1])
        self.assertIn("Chained_Math_Box_Rule", rules_by_net[2])
        self.assertIn("Timer_NOP_Padding_Rule", rules_by_net[3])

        # Also verify indirect address-register pointer syntax [AR1,P#0.0] is caught
        ptr_audit = lad_converter.audit_lad_renderability(
            "FUNCTION FC 4 : VOID\nBEGIN\nNETWORK\nTITLE = Ptr\n      A     I [AR1,P#0.0];\n      =     Q 0.0;\nEND_FUNCTION\n",
            block_name="FC4",
        )
        self.assertFalse(ptr_audit["is_100_percent_lad"])
        self.assertIn("STL_Only_Opcode_Rule", ptr_audit["fallback_details"][0]["rules"])

        # Validate that s7_validate_lad_compliance surfaces the renderability audit fields
        res = json.loads(srv.s7_validate_lad_compliance(source_code=STL_FALLBACK_FC3))
        self.assertTrue(res["success"])
        self.assertEqual(res["stl_fallback_networks"], 3)
        self.assertEqual(res["lad_render_ratio_pct"], 0.0)
        self.assertEqual(len(res["fallback_details"]), 3)

    def test_empty_editor_window_detection_and_open_block_recovery(self) -> None:
        self.assertTrue(srv._is_empty_editor_window_title("LAD/STL/FBD - Programming S7 Blocks"))
        self.assertTrue(srv._is_empty_editor_window_title("KOP/FUP/AWL - S7-Bausteine programmieren"))
        self.assertFalse(srv._is_empty_editor_window_title("LAD/STL/FBD - [FC2 -- TEST\\SIMATIC 300(1)\\CPU 315\\Blocks]"))
        self.assertFalse(srv._is_empty_editor_window_title("SIMATIC Manager - [TEST]"))

        ctrl = srv.SimaticManagerController()
        fake_mgr = _FakeWindow("SIMATIC Manager - [TEST]", handle=100)
        fake_empty_ed = _FakeWindow("LAD/STL/FBD - Programming S7 Blocks", handle=200)
        ctrl.mgr_win = fake_mgr
        ctrl.editor_win = fake_empty_ed
        ctrl.main_win = fake_empty_ed
        ctrl.project_name = "TEST"
        fake_bridge = _FakeComBridge(available=True)
        ctrl.com_bridge = fake_bridge

        with (
            mock.patch.object(ctrl, "connect", return_value=(True, fake_mgr.window_text())),
            mock.patch.object(ctrl, "is_block_editor_active", side_effect=[(False, ""), (True, "LAD/STL/FBD - [FC2]")]),
            mock.patch.object(ctrl, "_is_offline_workspace_project", return_value=False),
            mock.patch.object(srv.time, "sleep", return_value=None),
        ):
            ok, msg, meta = ctrl.open_block("FC2", project_name="TEST")

        self.assertTrue(ok, msg)
        self.assertTrue(fake_empty_ed.closed)
        self.assertIsNone(ctrl.editor_win)
        self.assertIs(ctrl.main_win, fake_mgr)
        self.assertGreaterEqual(meta["closed_empty_editors"], 1)
        self.assertEqual(meta["mode"], "com_gui")
        self.assertEqual(fake_bridge.open_calls, [("FC2", "TEST")])

    def test_compile_only_require_pure_lad_and_skip_readback(self) -> None:
        fake_bridge = _FakeComBridge(available=True)

        # 1. compile_only works even in READ_ONLY mode with ZERO COM calls
        with (
            mock.patch.object(srv, "ACTIVE_ACCESS_MODE", srv.AccessMode.READ_ONLY),
            mock.patch.object(srv.controller, "com_bridge", fake_bridge),
        ):
            pass_res = json.loads(
                srv.s7_block_write(
                    block_name="FC2",
                    language="LAD",
                    backend="com",
                    source_code=PURE_LAD_FC2,
                    compile_only=True,
                    require_pure_lad=True,
                )
            )
            self.assertTrue(pass_res["success"])
            self.assertEqual(pass_res["status"], "COMPILE_CHECK_PASSED")
            self.assertEqual(pass_res["lad_render_ratio_pct"], 100.0)
            self.assertEqual(fake_bridge.export_calls, [])
            self.assertEqual(fake_bridge.compile_calls, [])

            # Strict pure-LAD gate rejects STL-fallback block BEFORE any COM call
            fail_res = json.loads(
                srv.s7_block_write(
                    block_name="FC3",
                    language="LAD",
                    backend="com",
                    source_code=STL_FALLBACK_FC3,
                    convert_to_lad=False,
                    compile_only=True,
                    require_pure_lad=True,
                )
            )
            self.assertFalse(fail_res["success"])
            self.assertEqual(fail_res["status"], "LAD_RENDER_FALLBACK_DETECTED")
            self.assertGreater(fail_res["stl_fallback_networks"], 0)
            self.assertEqual(fake_bridge.compile_calls, [])

        # 2. skip_readback=True runs backup + compile and SKIPS the 2nd verify export_block_to_awl call
        with (
            mock.patch.object(srv, "ACTIVE_ACCESS_MODE", srv.AccessMode.READ_WRITE),
            mock.patch.object(srv.controller, "com_bridge", fake_bridge),
        ):
            fast_res = json.loads(
                srv.s7_com_write_block(
                    block_name="FC2",
                    source_code=PURE_LAD_FC2,
                    project_name="TEST",
                    convert_to_lad=False,
                    skip_readback=True,
                    require_pure_lad=True,
                )
            )
            self.assertTrue(fast_res["success"], fast_res)
            self.assertEqual(fast_res["mode"], "native_com_fast")
            self.assertTrue(fast_res["readback_skipped"])
            self.assertIsNone(fast_res["artifacts"]["verify_awl"])
            self.assertEqual(len(fake_bridge.export_calls), 1)  # only pre-write backup, NO 2nd verify readback
            self.assertEqual(len(fake_bridge.compile_calls), 1)

    def test_batch_block_write_atomic_preflight_and_dependency_order(self) -> None:
        fake_bridge = _FakeComBridge(available=True)

        # Atomic preflight rejection: if FC3 fails require_pure_lad, ZERO blocks are written
        with (
            mock.patch.object(srv, "ACTIVE_ACCESS_MODE", srv.AccessMode.READ_WRITE),
            mock.patch.object(srv.controller, "com_bridge", fake_bridge),
        ):
            bad_batch = json.loads(
                srv.s7_block_write(
                    language="LAD",
                    backend="com",
                    blocks={"OB1": PURE_LAD_OB1, "FC3": STL_FALLBACK_FC3, "DB10": SAMPLE_DB10},
                    convert_to_lad=False,
                    require_pure_lad=True,
                    skip_readback=True,
                )
            )
            self.assertFalse(bad_batch["success"])
            self.assertEqual(bad_batch["status"], "BATCH_PREFLIGHT_FAILED")
            self.assertEqual(bad_batch["blocks_written"], 0)
            self.assertEqual(fake_bridge.compile_calls, [])

            # Valid batch compiles in strict dependency order: UDT1 -> DB10 -> FC2 -> OB1
            ok_batch = json.loads(
                srv.s7_block_write(
                    language="LAD",
                    backend="com",
                    blocks={
                        "OB1": PURE_LAD_OB1,
                        "FC2": PURE_LAD_FC2,
                        "DB10": SAMPLE_DB10,
                        "UDT1": SAMPLE_UDT1,
                    },
                    project_name="TEST",
                    convert_to_lad=False,
                    require_pure_lad=True,
                    skip_readback=True,
                )
            )
            self.assertTrue(ok_batch["success"], ok_batch)
            self.assertEqual(ok_batch["status"], "BATCH_WRITE_SUCCESS")
            self.assertEqual(ok_batch["block_order"], ["UDT1", "DB10", "FC2", "OB1"])
            self.assertEqual([c[0] for c in fake_bridge.compile_calls], ["UDT1", "DB10", "FC2", "OB1"])
            self.assertTrue(ok_batch["readback_skipped"])

    def test_pdf_bugfix_verification_summary_per_block_and_com_batch_export(self) -> None:
        # 1. Verify pdf_docs.py:696 convert_awl_to_pure_lad bug is fixed
        models = parse_block_for_lad_diagrams("FC2", PURE_LAD_FC2)
        self.assertEqual(len(models), 3)
        self.assertTrue(all(m.converted_pure_lad for m in models))

        # 2. Verify programmatic JSON verification_summary on pure LAD vs STL-fallback blocks
        with tempfile.TemporaryDirectory() as td:
            store = PDFDocumentStore(Path(td) / "docs")
            clean_res = generate_plc_documentation_pdf(
                project_name="CleanLine",
                blocks={"OB1": PURE_LAD_OB1, "FC2": PURE_LAD_FC2, "DB10": SAMPLE_DB10},
                symbols=[{"symbol": "START_PB", "address": "I 0.0", "data_type": "BOOL", "comment": "Start"}],
                document_store=store,
            )
            vs = clean_res["verification_summary"]
            self.assertTrue(vs["text_verification_passed"])
            self.assertEqual(vs["lad_render_ratio_pct"], 100.0)
            self.assertEqual(vs["stl_fallback_networks"], 0)
            self.assertEqual(vs["stl_fallback_blocks"], [])
            self.assertEqual(vs["data_blocks_count"], 1)
            self.assertEqual(vs["double_coil_alerts"], 0)

            bad_res = generate_plc_documentation_pdf(
                project_name="MixedLine",
                blocks={"FC2": PURE_LAD_FC2, "FC3": STL_FALLBACK_FC3},
                document_store=store,
            )
            vs_bad = bad_res["verification_summary"]
            self.assertFalse(vs_bad["text_verification_passed"])
            self.assertEqual(vs_bad["stl_fallback_networks"], 3)
            self.assertEqual(vs_bad["pure_lad_networks"], 3)
            self.assertEqual(vs_bad["lad_render_ratio_pct"], 50.0)
            self.assertEqual(len(vs_bad["stl_fallback_blocks"]), 1)
            self.assertEqual(vs_bad["stl_fallback_blocks"][0]["block"], "FC3")

        # 3. Verify headless live-COM batch export + per_block_pdfs=True via s7_export_documentation_pdf
        com_blocks = [
            {"name": "SDB1", "language": "SDB"},
            {"name": "DB10", "language": "DB", "source": SAMPLE_DB10},
            {"name": "FC2", "language": "LAD", "source": PURE_LAD_FC2},
            {"name": "OB1", "language": "LAD", "source": PURE_LAD_OB1},
        ]
        fake_bridge = _FakeComBridge(blocks=com_blocks, available=True)
        with tempfile.TemporaryDirectory() as td:
            docs_store = PDFDocumentStore(Path(td) / "docs")
            with (
                mock.patch.object(srv, "PDF_DOCUMENT_STORE", docs_store),
                mock.patch.object(srv.controller, "com_bridge", fake_bridge),
            ):
                raw_out = srv.s7_export_documentation_pdf(
                    project_name="LiveComPlant",
                    include_virtual_plc=False,
                    per_block_pdfs=True,
                )
            parsed = json.loads(raw_out)
            self.assertTrue(parsed["success"], parsed)
            # SDB1 skipped; DB10, FC2, OB1 all exported via COM with zero GUI calls
            exported_names = [c[0] for c in fake_bridge.export_calls]
            self.assertEqual(exported_names, ["DB10", "FC2", "OB1"])
            self.assertEqual(fake_bridge.symbol_export_calls, 1)
            self.assertTrue(parsed["verification_summary"]["text_verification_passed"])
            self.assertEqual(parsed["verification_summary"]["lad_render_ratio_pct"], 100.0)
            self.assertEqual(len(parsed["per_block_exports"]), 3)
            for item in parsed["per_block_exports"]:
                p_file = Path(item["pdf_path"])
                self.assertTrue(p_file.is_file())
                self.assertTrue(p_file.read_bytes().startswith(b"%PDF-1.4"))


if __name__ == "__main__":
    unittest.main()
