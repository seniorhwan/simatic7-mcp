"""Comprehensive tests for the Industrial OT Safety Gate & Cryptographic Human Sign-Off architecture.

Verifies:
  1. Engineer-owned read-only Plant Safety Policy with SHA-256 pinning and vendor-neutral
     address overlap checks (Siemens STEP 7 Classic + Mitsubishi MELSEC).
  2. Deep Blocking Static Hazard Analyzer (locked F-blocks, locked I/O byte-overlap writes,
     double coils, unguarded/set-dominant latches vs reset-dominant latches, indirect AR1/AR2/BLKMOV,
     unguarded PQW writes, backward jump loops, unguarded division).
  3. Independent Formal Safety Invariant Prover & Adversarial State-Space Fuzzer
     (catching hallucinated E-Stop & Fwd/Rev mutex bugs with minimal counterexamples).
  4. Live Read-Only I/O Shadow Replay over real TCP loopback & recorded traces.
  5. End-to-End Production TCP Commissioning Gate:
       - Unapproved deploy blocked (HUMAN_APPROVAL_REQUIRED)
       - Forged/tampered ticket blocked (APPROVAL_INVALID)
       - Locked safety I/O write blocked (SAFETY_POLICY_BLOCKED)
       - Out-of-band CLI sign-off (`approve-change`) + Human Review Dossier
       - Live Machine-Safe-State Tag Interlock blocks while machine is running (without burning ticket)
       - Once machine is stopped/safe, deploy commits cleanly with approver logged
       - Replay of consumed single-use ticket blocked (ticket_already_consumed)
       - Hash-chained IEC 62443 Audit Ledger verifies clean AND detects tampering
       - Signing secret never exposed through MCP tools and CLI approval is absent from MCP catalog.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import simatic_s7_mcp_server as srv
from simatic_s7_mcp import (
    AuditLogger,
    EnhancedS7LoopbackServer,
    MC7_OP_BE,
    OTSafetyGate,
    PlantSafetyPolicy,
    VirtualS7PLC,
    addresses_overlap,
    analyze_static_hazards,
    build_db_mc7_block,
    build_mc7_block,
    compute_project_fingerprint,
    create_default_plant_policy,
    prove_safety_invariants,
    run_shadow_replay,
)


SAFE_CONVEYOR_OB1 = """ORGANIZATION_BLOCK OB 1
TITLE = Safe E-Stop Interlocked Motor + Mutex Fwd/Rev
BEGIN
NETWORK
TITLE = Safe Seal-In Motor (E-Stop I0.0 NC + Stop I0.2 + Start I0.1)
  A   I 0.1;
  O   Q 0.0;
  A   I 0.0;
  AN  I 0.2;
  =   Q 0.0;
NETWORK
TITLE = Forward Contactor (Interlocked with Reverse & E-Stop)
  A   I 0.3;
  AN  I 0.4;
  AN  Q 0.2;
  A   I 0.0;
  =   Q 0.1;
NETWORK
TITLE = Reverse Contactor (Interlocked with Forward & E-Stop)
  A   I 0.4;
  AN  I 0.3;
  AN  Q 0.1;
  A   I 0.0;
  =   Q 0.2;
END_ORGANIZATION_BLOCK
"""

UNSAFE_MISSING_ESTOP_OB1 = """ORGANIZATION_BLOCK OB 1
TITLE = Hallucinated Motor Missing E-Stop Break
BEGIN
NETWORK
  A   I 0.1;
  O   Q 0.0;
  =   Q 0.0;
END_ORGANIZATION_BLOCK
"""


class TestPolicyIntegrityAndVendorNeutralCore(unittest.TestCase):
    """Verify read-only policy SHA-256 pinning, F-block locks, and Siemens + Mitsubishi address matching."""

    def test_policy_sha256_pinning_passes_and_rejects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "safety_policy.json"
            tpl = create_default_plant_policy(plant_name="LineA", production_host="10.20.30.40")
            raw = json.dumps(tpl, indent=2)
            p.write_text(raw, encoding="utf-8")
            sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()

            loaded = PlantSafetyPolicy.from_file(p, expected_sha256=sha)
            self.assertEqual(loaded.plant_name, "LineA")
            self.assertEqual(loaded.policy_sha256, sha)

            # Tamper with 1 byte -> must raise ValueError!
            p.write_text(raw.replace("LineA", "LineB"), encoding="utf-8")
            with self.assertRaises(ValueError):
                PlantSafetyPolicy.from_file(p, expected_sha256=sha)

    def test_siemens_byte_word_overlap_and_mitsubishi_melsec_vendor_neutral_matching(self) -> None:
        # Siemens byte/word/dword writes MUST be caught as overlapping a locked bit Q0.7!
        self.assertTrue(addresses_overlap("QB0", "Q0.7", vendor="siemens_s7_classic"))
        self.assertTrue(addresses_overlap("QW0", "Q0.7", vendor="siemens_s7_classic"))
        self.assertTrue(addresses_overlap("QD0", "Q3.2", vendor="siemens_s7_classic"))
        self.assertTrue(addresses_overlap("Q 0.7", "Q0.7", vendor="siemens_s7_classic"))
        self.assertFalse(addresses_overlap("Q0.6", "Q0.7", vendor="siemens_s7_classic"))
        self.assertFalse(addresses_overlap("QB1", "Q0.7", vendor="siemens_s7_classic"))

        # Mitsubishi MELSEC vendor-neutral policy core
        melsec_policy = PlantSafetyPolicy(
            {
                "plant_name": "Mitsubishi-Cell-02",
                "vendor": "mitsubishi_melsec",
                "locked_blocks": ["SAFETY_ESTOP"],
                "locked_io_zones": [
                    {"address": "Y00", "label": "MELSEC Safety Relay", "allow_write": False},
                    {"address": "D100", "label": "Safety Speed Limit Register", "allow_write": False},
                ],
            }
        )
        self.assertTrue(melsec_policy.check_address_write_locked("Y00")[0])
        self.assertTrue(melsec_policy.check_address_write_locked("D100")[0])
        self.assertFalse(melsec_policy.check_address_write_locked("Y01")[0])
        self.assertTrue(melsec_policy.is_block_locked("SAFETY_ESTOP")[0])


class TestStaticHazardAnalyzer(unittest.TestCase):
    """Verify every blocking static safety hazard rule independent of LLM claims."""

    def setUp(self) -> None:
        self.policy = PlantSafetyPolicy(create_default_plant_policy())

    def test_safe_conveyor_passes_static_hazards(self) -> None:
        res = analyze_static_hazards({"OB1": SAFE_CONVEYOR_OB1}, self.policy)
        self.assertTrue(res["passed"], res)
        self.assertEqual(res["blocking_count"], 0)

    def test_blocks_all_critical_industrial_hazards(self) -> None:
        bad_blocks = {
            "FB_ESTOP": "FUNCTION_BLOCK FB_ESTOP\nBEGIN\n A I 0.1;\n = Q 0.0;\nEND_FUNCTION_BLOCK\n",
            "OB1": (
                "ORGANIZATION_BLOCK OB 1\nBEGIN\n"
                " A I 0.1;\n = Q 0.0;\n"
                " A I 0.2;\n = Q 0.0;\n"  # Double coil on Q0.0
                " L 0;\n T QB 0;\n"  # Overlaps locked Q0.7!
                " A I 0.3;\n R Q 0.4;\n"
                " A I 0.4;\n S Q 0.4;\n"  # Set-dominant (S after R)!
                " A I 0.5;\n S Q 0.5;\n"  # Unguarded latch (no R)!
                " LAR1 P#Q 0.0;\n"  # Indirect pointer escape
                " T PQW 256;\n"  # Unguarded peripheral output write
                "LP1: A M 0.0;\n JU LP1;\n"  # Backward jump loop
                " L MW 10;\n L MW 12;\n /I;\n"  # Unguarded division by zero
                "END_ORGANIZATION_BLOCK\n"
            ),
        }
        res = analyze_static_hazards(bad_blocks, self.policy)
        self.assertFalse(res["passed"])
        codes = {h["code"] for h in res["blocking_hazards"]}
        self.assertIn("LOCKED_SAFETY_BLOCK_MODIFICATION", codes)
        self.assertIn("LOCKED_SAFETY_IO_WRITE", codes)
        self.assertIn("DOUBLE_COIL_HAZARD", codes)
        self.assertIn("SET_DOMINANT_LATCH_HAZARD", codes)
        self.assertIn("UNGUARDED_LATCH_NO_RESET", codes)
        self.assertIn("UNSAFE_INDIRECT_POINTER_ACCESS", codes)
        self.assertIn("UNGUARDED_PERIPHERAL_WRITE", codes)
        self.assertIn("UNBOUNDED_BACKWARD_JUMP_LOOP", codes)
        self.assertIn("UNGUARDED_DIVISION_BY_ZERO", codes)

    def test_reset_dominant_latch_is_accepted(self) -> None:
        ok_latch = (
            "ORGANIZATION_BLOCK OB 1\nBEGIN\n"
            " A I 0.1;\n S Q 0.4;\n"
            " AN I 0.0;\n R Q 0.4;\n"  # Reset AFTER Set -> Reset-Dominant (ISO 13849 safe)
            "END_ORGANIZATION_BLOCK\n"
        )
        res = analyze_static_hazards({"OB1": ok_latch}, self.policy)
        self.assertTrue(res["passed"], res)


class TestFormalInvariantProverAndShadowReplay(unittest.TestCase):
    """Verify independent formal safety proving, adversarial fuzzing, and read-only shadow replay."""

    def setUp(self) -> None:
        self.policy = PlantSafetyPolicy(create_default_plant_policy())

    def test_formal_prover_proves_safe_logic_and_catches_hallucinated_estop_bug(self) -> None:
        good = prove_safety_invariants({"OB1": SAFE_CONVEYOR_OB1}, self.policy, fuzz_cycles=120)
        self.assertTrue(good["passed"], good)
        self.assertEqual(good["proven_count"], 2)
        self.assertGreater(good["exhaustive_vectors_checked"], 0)
        self.assertEqual(good["fuzz_cycles_checked"], 120)

        bad = prove_safety_invariants({"OB1": UNSAFE_MISSING_ESTOP_OB1}, self.policy, fuzz_cycles=60)
        self.assertFalse(bad["passed"])
        self.assertGreaterEqual(bad["violated_count"], 1)
        ce = bad["counterexamples"][0]
        self.assertEqual(ce["invariant_id"], "INV-ESTOP-CUTS-MOTOR")
        self.assertFalse(ce["inputs"]["I0.0"])
        self.assertTrue(ce["outputs"]["Q0.0"])

    def test_shadow_replay_detects_unexpected_output_energization(self) -> None:
        recorded = [
            {"cycle": 1, "inputs": {"I0.0": True, "I0.1": True, "I0.2": False}, "live_outputs": {"Q0.0": True}},
            {"cycle": 2, "inputs": {"I0.0": False, "I0.1": False, "I0.2": False}, "live_outputs": {"Q0.0": False}},
        ]
        # Safe candidate matches live plant 100%
        rep_ok = run_shadow_replay(candidate_blocks={"OB1": SAFE_CONVEYOR_OB1}, recorded_frames=recorded)
        self.assertTrue(rep_ok["ok"])
        self.assertEqual(rep_ok["divergent_cycles"], 0)
        self.assertEqual(rep_ok["unexpected_energization_count"], 0)

        # Buggy candidate stays ON on cycle 2 when E-Stop drops -> caught as unexpected energization!
        rep_bad = run_shadow_replay(candidate_blocks={"OB1": UNSAFE_MISSING_ESTOP_OB1}, recorded_frames=recorded)
        self.assertTrue(rep_bad["ok"])
        self.assertEqual(rep_bad["divergent_cycles"], 1)
        self.assertEqual(rep_bad["unexpected_energization_count"], 1)
        self.assertEqual(rep_bad["first_divergence"]["cycle"], 2)


class TestProductionTCPHumanSignOffAndSafeStateInterlocks(unittest.TestCase):
    """Full end-to-end TCP proof of zero-trust production commissioning, CLI sign-off, interlocks, and audit chain."""

    SIGNING_KEY = "unit-test-senior-plc-engineer-hmac-key-2026"

    def setUp(self) -> None:
        self._orig_mode = srv.ACTIVE_ACCESS_MODE
        self._orig_writes = os.environ.get("S7_WRITES_ENABLED")
        self._orig_sign = os.environ.get("S7_APPROVAL_SIGNING_KEY")
        self._orig_fat = srv.FAT_GATE_LEDGER
        self._orig_gate = srv.SAFETY_GATE
        self._orig_audit_path = srv.AUDIT_LOGGER.log_path

        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        srv.FAT_GATE_LEDGER = srv.FatGateLedger(tmp_path / "fat_gates")
        srv.AUDIT_LOGGER.set_log_path(tmp_path / "audit.jsonl")

        os.environ["S7_WRITES_ENABLED"] = "true"
        os.environ["S7_APPROVAL_SIGNING_KEY"] = self.SIGNING_KEY
        srv.set_access_mode("full")

        # Spin up live loopback PLC with DB10 holding live machine-safe-state interlock tags!
        self.plc = VirtualS7PLC()
        self.plc.cpu_mode = "RUN"
        self.initial_ob1 = build_mc7_block("OB", 1, b"\x00\x00\x00\x00" + MC7_OP_BE, author="PLANT", symbolic_name="OB1_V1")
        self.plc.mc7_blocks["OB1"] = self.initial_ob1
        raw_db10, _ = build_db_mc7_block(
            db_number=10,
            fields=[
                {"name": "MachineSafeForDownload", "type": "BOOL", "initial": False},
                {"name": "LineSpeed", "type": "REAL", "initial": 15.0},
            ],
        )
        self.plc.mc7_blocks["DB10"] = raw_db10
        self.plc.dbs[10] = bytearray(raw_db10[36:])
        # Initially machine is RUNNING in production (unsafe for download!)
        self.plc.write_address("DB10.DBX0.0", False, data_type="BOOL")
        self.plc.write_address("DB10.DBD2", 15.0, data_type="REAL")

        self.loopback = EnhancedS7LoopbackServer(host="127.0.0.1", port=0, plc=self.plc, max_pdu=240)
        self.port = self.loopback.start()
        srv.runtime_client.pool.close_all()

        # Configure engineer-owned Production Plant Safety Policy bound to this TCP loopback port
        policy_data = create_default_plant_policy(
            plant_name="Production-Packaging-Line-07",
            production_host="127.0.0.1",
            production_port=self.port,
            rack=0,
            slot=2,
        )
        policy = PlantSafetyPolicy(policy_data)
        srv.SAFETY_GATE = OTSafetyGate(tmp_path / "workspace", policy=policy)

    def tearDown(self) -> None:
        srv.runtime_client.pool.close_all()
        self.loopback.stop()
        srv.SAFETY_GATE = self._orig_gate
        srv.FAT_GATE_LEDGER = self._orig_fat
        srv.AUDIT_LOGGER.set_log_path(self._orig_audit_path)
        srv.ACTIVE_ACCESS_MODE = self._orig_mode
        if self._orig_writes is None:
            os.environ.pop("S7_WRITES_ENABLED", None)
        else:
            os.environ["S7_WRITES_ENABLED"] = self._orig_writes
        if self._orig_sign is None:
            os.environ.pop("S7_APPROVAL_SIGNING_KEY", None)
        else:
            os.environ["S7_APPROVAL_SIGNING_KEY"] = self._orig_sign
        self._tmp.cleanup()

    def test_end_to_end_zero_trust_production_gate_cli_signoff_interlock_and_audit_chain(self) -> None:
        cand_ob1_mc7 = build_mc7_block("OB", 1, b"\x00\x00\x00\x00\x00\x00" + MC7_OP_BE, author="AI", symbolic_name="OB1_V2")
        cand_fp = compute_project_fingerprint(mc7_blocks={"OB1": cand_ob1_mc7})

        # Certify FAT so we specifically exercise the human approval + safe-state gates
        srv.s7_verify_load_project(preset_id="conveyor_motor")
        fat = json.loads(srv.s7_verify_run_fat(action="run", project_fingerprint_override=cand_fp))
        self.assertTrue(fat["success"], fat)

        # 1. AI attempts unilateral production deploy with confirm_live_write=True -> HARD BLOCKED!
        no_ticket = json.loads(
            srv.s7_plc_deploy_program(
                host="127.0.0.1",
                port=self.port,
                block_name="OB1",
                mc7_hex=cand_ob1_mc7.hex(),
                confirm_live_write=True,
            )
        )
        self.assertFalse(no_ticket["success"])
        self.assertEqual(no_ticket["status"], "HUMAN_APPROVAL_REQUIRED")
        self.assertEqual(no_ticket["failure_category"], "approval_required")

        # 2. AI attempts to forge an approval ticket -> HARD BLOCKED!
        forged = json.loads(
            srv.s7_plc_deploy_program(
                host="127.0.0.1",
                port=self.port,
                block_name="OB1",
                mc7_hex=cand_ob1_mc7.hex(),
                confirm_live_write=True,
                approval_ticket="s7apv1.eyJmYWtlIjp0cnVlfQ.deadbeef",
            )
        )
        self.assertFalse(forged["success"])
        self.assertEqual(forged["status"], "APPROVAL_INVALID")
        self.assertEqual(forged["failure_category"], "approval_invalid")

        # 3. AI attempts live write to locked safety byte QB0 (overlaps Q0.7) -> HARD BLOCKED!
        locked_wr = json.loads(
            srv.s7_plc_write(
                host="127.0.0.1",
                port=self.port,
                address="QB0",
                value=0,
                data_type="BYTE",
                confirm_live_write=True,
            )
        )
        self.assertFalse(locked_wr["success"])
        self.assertEqual(locked_wr["status"], "SAFETY_POLICY_BLOCKED")
        self.assertEqual(locked_wr["failure_category"], "safety_policy_violation")

        # 4. Live read-only shadow replay against live TCP PLC (zero writes!)
        shadow = json.loads(
            srv.s7_safety_shadow_replay(
                candidate_blocks={"OB1": SAFE_CONVEYOR_OB1},
                host="127.0.0.1",
                port=self.port,
                input_addresses=["I0.0", "I0.1", "I0.2"],
                output_addresses=["Q0.0"],
                capture_cycles=3,
            )
        )
        self.assertTrue(shadow["success"], shadow)
        self.assertTrue(shadow["read_only_verified"])
        self.assertEqual(shadow["cycles_replayed"], 3)

        # 5. AI submits candidate through OT Safety Gate -> passes & mints Change Request + Human Review Dossier
        staged = json.loads(
            srv.s7_safety_evaluate_change(
                project_name="PackagingLine07",
                blocks={"OB1": SAFE_CONVEYOR_OB1},
                baseline_blocks={"OB1": UNSAFE_MISSING_ESTOP_OB1},
                host="127.0.0.1",
                port=self.port,
                mc7_blocks_hex={"OB1": cand_ob1_mc7.hex()},
                shadow_replay_report=shadow,
                fuzz_cycles=60,
            )
        )
        self.assertTrue(staged["success"], staged)
        self.assertEqual(staged["status"], "STAGED_AWAITING_HUMAN_APPROVAL")
        cr_id = staged["change_request_id"]
        dossier_path = Path(staged["dossier_markdown_path"])
        self.assertTrue(dossier_path.is_file())
        dossier_md = dossier_path.read_text(encoding="utf-8")
        self.assertIn("Unified Code Diff", dossier_md)
        self.assertIn("INV-ESTOP-CUTS-MOTOR", dossier_md)
        self.assertIn("approve-change", dossier_md)

        # 6. Out-of-band Senior PLC Engineer signs via local CLI (`approve-change`)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = srv.main(
                [
                    "approve-change",
                    "--request",
                    cr_id,
                    "--approver",
                    "J.Mueller",
                    "--reason",
                    "Verified E-Stop interlock & shadow diff",
                ]
            )
        self.assertEqual(rc, 0, buf.getvalue())
        signed = json.loads(buf.getvalue().strip())
        self.assertTrue(signed["ok"])
        ticket = signed["approval_ticket"]

        # 7. Machine is STILL RUNNING (LineSpeed=15.0, MachineSafeForDownload=False) -> ABORTED BEFORE WRITE!
        busy = json.loads(
            srv.s7_plc_deploy_program(
                host="127.0.0.1",
                port=self.port,
                block_name="OB1",
                mc7_hex=cand_ob1_mc7.hex(),
                confirm_live_write=True,
                approval_ticket=ticket,
                watchdog_samples=1,
                watchdog_interval_s=0.01,
            )
        )
        self.assertFalse(busy["success"])
        self.assertEqual(busy["status"], "SAFE_STATE_INTERLOCK_BLOCKED")
        self.assertEqual(busy["failure_category"], "safe_state_interlock_failed")
        self.assertEqual(busy["safe_state_interlocks"]["failed_count"], 2)
        # Verify PLC OB1 was NOT modified!
        self.assertEqual(self.plc.mc7_blocks["OB1"], self.initial_ob1)

        # 8. Operator puts line into safe maintenance stop -> SAME human ticket NOW SUCCEEDS!
        self.plc.write_address("DB10.DBX0.0", True, data_type="BOOL")
        self.plc.write_address("DB10.DBD2", 0.0, data_type="REAL")

        committed = json.loads(
            srv.s7_plc_deploy_program(
                host="127.0.0.1",
                port=self.port,
                block_name="OB1",
                mc7_hex=cand_ob1_mc7.hex(),
                confirm_live_write=True,
                approval_ticket=ticket,
                watchdog_samples=1,
                watchdog_interval_s=0.01,
            )
        )
        self.assertTrue(committed["success"], committed)
        self.assertEqual(committed["status"], "COMMITTED")
        self.assertEqual(committed["human_approval"]["approver_id"], "J.Mueller")
        self.assertTrue(committed["safe_state_interlocks"]["allowed"])
        self.assertEqual(self.plc.mc7_blocks["OB1"], cand_ob1_mc7)

        # 9. Replay of the already-consumed single-use ticket -> HARD BLOCKED!
        replay = json.loads(
            srv.s7_plc_deploy_program(
                host="127.0.0.1",
                port=self.port,
                block_name="OB1",
                mc7_hex=cand_ob1_mc7.hex(),
                confirm_live_write=True,
                approval_ticket=ticket,
                watchdog_samples=1,
                watchdog_interval_s=0.01,
            )
        )
        self.assertFalse(replay["success"])
        self.assertEqual(replay["status"], "APPROVAL_INVALID")
        self.assertEqual(replay["approval_check"]["reason"], "ticket_already_consumed")

        # 10. Verify signing secret is NEVER leaked via MCP status and approve-change is NOT an MCP tool
        status_raw = srv.s7_safety_policy_status(action="summary")
        self.assertNotIn(self.SIGNING_KEY, status_raw)
        status_obj = json.loads(status_raw)
        self.assertTrue(status_obj["audit_chain_valid"])
        self.assertTrue(status_obj["signing_key_configured"])
        self.assertNotIn("approve-change", srv.TOOL_CATALOG.names)
        self.assertNotIn("approve_change", srv.TOOL_CATALOG.names)

        # 11. Verify hash-chained IEC 62443 Audit Ledger passes clean AND catches 1-char tampering!
        chain_ok = json.loads(srv.s7_safety_policy_status(action="verify_audit_chain"))
        self.assertTrue(chain_ok["success"])
        self.assertTrue(chain_ok["valid"])
        self.assertGreaterEqual(chain_ok["entries_checked"], 5)

        # Tamper with 1 character in audit.jsonl -> verify_chain & CLI audit-verify MUST fail!
        audit_text = srv.AUDIT_LOGGER.log_path.read_text(encoding="utf-8")
        srv.AUDIT_LOGGER.log_path.write_text(audit_text.replace("J.Mueller", "A.Hacker!", 1), encoding="utf-8")
        tampered = AuditLogger.verify_chain(srv.AUDIT_LOGGER.log_path)
        self.assertFalse(tampered["valid"])
        self.assertGreaterEqual(tampered["tampered_count"], 1)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc_tamper = srv.main(["audit-verify", "--log-path", str(srv.AUDIT_LOGGER.log_path)])
        self.assertEqual(rc_tamper, 2)


if __name__ == "__main__":
    unittest.main()
