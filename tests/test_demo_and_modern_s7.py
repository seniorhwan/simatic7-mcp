"""Tests for S7-1200/S7-1500 S7comm PUT/GET support, 60-second zero-hardware CLI demo, and launch manifests."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import simatic_s7_mcp_server as srv
from simatic_s7_mcp import (
    EnhancedS7LoopbackServer,
    S7ConnectionPool,
    VirtualS7PLC,
    describe_s7_item_return_code,
    resolve_plc_profile,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestModernS7PutGetAndZeroHardwareDemo(unittest.TestCase):
    """Verify S7-1200/1500 S7comm PUT/GET support, CLI demo, and repository launch hygiene."""

    def test_resolve_plc_profile_for_s7_300_400_1200_1500(self) -> None:
        p300 = resolve_plc_profile("S7-300")
        self.assertEqual((p300["rack"], p300["slot"]), (0, 2))
        self.assertEqual(p300["tsap_order"][0], "PG")
        self.assertTrue(p300["supports_classic_mc7_blocks"])

        p400 = resolve_plc_profile("S7-400")
        self.assertEqual((p400["rack"], p400["slot"]), (0, 3))

        p1200 = resolve_plc_profile("S7-1200")
        self.assertEqual((p1200["rack"], p1200["slot"]), (0, 1))
        self.assertEqual(p1200["tsap_order"][0], "S7_BASIC")
        self.assertEqual(p1200["max_pdu"], 960)
        self.assertTrue(p1200["supports_put_get_tags"])
        self.assertFalse(p1200["supports_classic_mc7_blocks"])

        p1500 = resolve_plc_profile("1500")
        self.assertEqual((p1500["rack"], p1500["slot"]), (0, 1))
        self.assertEqual(p1500["tsap_order"][0], "S7_BASIC")

        inferred = resolve_plc_profile(rack=0, slot=1)
        self.assertEqual(inferred["tsap_order"][0], "S7_BASIC")

    def test_describe_s7_item_return_code_put_get_and_optimized_db_hints(self) -> None:
        self.assertEqual(describe_s7_item_return_code(0xFF), "OK")
        self.assertIn("PUT/GET", describe_s7_item_return_code(0x03))
        self.assertIn("Optimized block access", describe_s7_item_return_code(0x05))
        self.assertIn("Optimized block access", describe_s7_item_return_code(0x0A))

    def test_s7_1500_put_get_loopback_auto_discovery_and_tag_read_write(self) -> None:
        plc = VirtualS7PLC()
        plc.write_address("DB10.DBD0", 42.5, data_type="REAL")
        plc.write_address("M0.0", True, data_type="BOOL")

        loopback = EnhancedS7LoopbackServer(
            host="127.0.0.1",
            port=0,
            plc=plc,
            max_pdu=960,
            allowed_connection_types=["S7_BASIC"],
            allowed_rack_slots=[(0, 1)],
            put_get_only=True,
        )
        port = loopback.start()
        pool = S7ConnectionPool(idle_ttl_s=10.0, default_timeout_s=2.0)
        try:
            # 1. Probing classic slot=2 auto-discovers S7-1200/1500 on rack=0, slot=1 with 960B PDU
            wrong_slot = pool.diagnose_connectivity(
                host="127.0.0.1",
                port=port,
                rack=0,
                slot=2,
                probe_count=1,
                auto_probe_slots=True,
            )
            self.assertFalse(wrong_slot["ok"])
            disc = wrong_slot.get("discovered_rack_slot")
            self.assertIsNotNone(disc)
            self.assertEqual((disc["rack"], disc["slot"]), (0, 1))
            self.assertEqual(disc["connection_type"], "S7_BASIC")
            self.assertEqual(disc["negotiated_pdu"], 960)
            self.assertEqual(disc["likely_plc_family"], "S7-1200/S7-1500")

            # 2. Direct rack=0, slot=1 diagnosis succeeds for PUT/GET reads while honestly flagging classic block download unsupported
            diag = json.loads(
                srv.s7_plc_diagnose_connectivity(
                    host="127.0.0.1",
                    port=port,
                    rack=0,
                    slot=1,
                    probe_count=1,
                )
            )
            self.assertTrue(diag["read_ready"], diag)
            self.assertTrue(diag["put_get_tag_access_supported"])
            self.assertFalse(diag["classic_block_transfer_supported"])
            self.assertFalse(diag["upload_ready"])
            self.assertEqual(diag["negotiated_pdu"], 960)
            self.assertIn("S7-1200/S7-1500", diag["plc_family_hint"])

            # 3. Live S7comm Read/Write Var works cleanly on slot=1 with S7_BASIC & 960B PDU
            rd = pool.batch_read(
                host="127.0.0.1",
                items=[
                    {"address": "DB10.DBD0", "data_type": "REAL"},
                    {"address": "M0.0", "data_type": "BOOL"},
                ],
                port=port,
                rack=0,
                slot=1,
            )
            self.assertTrue(rd["ok"], rd)
            self.assertEqual(rd["connection_type"], "S7_BASIC")
            self.assertEqual(rd["negotiated_pdu"], 960)
            self.assertAlmostEqual(rd["items"][0]["value"], 42.5, places=3)
            self.assertTrue(rd["items"][1]["value"])

            wr = pool.batch_write(
                host="127.0.0.1",
                items=[{"address": "DB10.DBD0", "data_type": "REAL", "value": 99.25}],
                port=port,
                rack=0,
                slot=1,
            )
            self.assertTrue(wr["ok"], wr)
            self.assertAlmostEqual(plc.read_address("DB10.DBD0", data_type="REAL"), 99.25, places=3)
        finally:
            pool.close_all()
            srv.runtime_client.pool.close_all()
            loopback.stop()

    def test_zero_hardware_demo_cli_all_6_stages_pass(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = srv.main(["demo", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"], payload)
        self.assertTrue(payload["zero_hardware"])
        self.assertEqual(payload["stages_passed"], 6)
        self.assertEqual(payload["stages_total"], 6)

        by_id = {s["id"]: s for s in payload["stages"]}
        self.assertIn("LOCKED_SAFETY_IO_WRITE", by_id["unsafe_ai_blocked"]["hazards_detected"])
        self.assertIn("UNBOUNDED_SCL_LOOP", by_id["unsafe_ai_blocked"]["hazards_detected"])
        self.assertTrue(by_id["ed25519_and_safe_state_interlock"]["blocked_while_running"])
        self.assertTrue(by_id["ed25519_and_safe_state_interlock"]["authorized_at_standstill"])
        self.assertTrue(by_id["iec62443_audit_chain"]["tamper_detected"])

    def test_repo_launch_manifests_and_hygiene(self) -> None:
        self.assertFalse((REPO_ROOT / "COMPARISON_PLAN.md").exists(), "Private comparison scratch file must remain deleted")
        for rel in (
            "README.md",
            "SECURITY.md",
            "CHANGELOG.md",
            "CONTRIBUTING.md",
            "LAUNCH_CHECKLIST.md",
            "server.json",
            "smithery.yaml",
            ".github/workflows/ci.yml",
            ".github/workflows/release.yml",
            ".github/ISSUE_TEMPLATE/bug_report.md",
            ".github/ISSUE_TEMPLATE/plc_compatibility.md",
        ):
            p = REPO_ROOT / rel
            self.assertTrue(p.is_file() and p.stat().st_size > 0, f"Missing or empty launch asset: {rel}")

        manifest = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "3.2.0")
        self.assertEqual(manifest["packages"][0]["identifier"], "simatic-s7-classic-mcp")
        pyproject_txt = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = "3.2.0"', pyproject_txt)
        self.assertIn('simatic-s7-classic-mcp = "simatic_s7_mcp_server:main"', pyproject_txt)


if __name__ == "__main__":
    unittest.main()
