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
    ApprovalTicketManager,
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
    ed25519_keygen,
    ed25519_public_key_from_private,
    ed25519_sign,
    ed25519_verify,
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


class TestHardenedEd25519SQLiteBackdoorsAndLoweredIR(unittest.TestCase):
    """P0+P1 production hardening tests: RFC 8032 Ed25519, fail-closed SQLite WAL & audit, 5 closed backdoors, lowered IR."""

    def test_rfc8032_ed25519_official_test_vector_and_malleability_rejection(self) -> None:
        # RFC 8032 Section 7.1 Test Vector 1 (empty message)
        seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        expected_pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        expected_sig = bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        )
        derived_pub = ed25519_public_key_from_private(seed)
        self.assertEqual(derived_pub, expected_pub)
        sig = ed25519_sign(b"", seed)
        self.assertEqual(sig, expected_sig)
        self.assertTrue(ed25519_verify(b"", sig, expected_pub))
        # 1-bit tamper in message or signature MUST fail
        self.assertFalse(ed25519_verify(b"x", sig, expected_pub))
        bad_sig = bytearray(sig)
        bad_sig[0] ^= 0x01
        self.assertFalse(ed25519_verify(b"", bytes(bad_sig), expected_pub))
        # Non-canonical S >= L MUST fail (prevents signature malleability)
        malleable = sig[:32] + ((1 << 252) + 27742317777372353535851937790883648493).to_bytes(32, "little")
        self.assertFalse(ed25519_verify(b"", malleable, expected_pub))

    def test_lowered_ir_static_hazards_catches_opn_db_symbols_and_scl_loops(self) -> None:
        policy = PlantSafetyPolicy(create_default_plant_policy())
        evasion_blocks = {
            "OB1": (
                "ORGANIZATION_BLOCK OB 1\nBEGIN\n"
                "  OPN DB 99;\n"
                "  A I 0.1;\n"
                "  = DBX 0.0;\n"  # Lowered to DB99.DBX0.0 -> overlaps locked DB99.DBB0!
                '  = "SafetyRelay";\n'  # Lowered via symbol table -> Q0.7!
                "END_ORGANIZATION_BLOCK\n"
            ),
            "FC1": (
                "FUNCTION FC 1 : VOID\nBEGIN\n"
                "  WHILE TRUE DO\n"
                "    M0.0 := TRUE;\n"
                "  END_WHILE;\n"
                "END_FUNCTION\n"
            ),
            "FC2": (
                "FUNCTION FC 2 : VOID\nBEGIN\n"
                "  A I 0.1;\n"
                "  = DBX 4.0;\n"  # Bare DB write without OPN DB -> UNQUALIFIED_DB_WRITE!
                "END_FUNCTION\n"
            ),
        }
        symbols = [{"name": "SafetyRelay", "address": "Q0.7", "data_type": "BOOL"}]
        res = analyze_static_hazards(evasion_blocks, policy, symbols=symbols)
        self.assertFalse(res["passed"])
        codes = [h["code"] for h in res["blocking_hazards"]]
        self.assertGreaterEqual(codes.count("LOCKED_SAFETY_IO_WRITE"), 2, res["blocking_hazards"])
        self.assertIn("UNBOUNDED_SCL_LOOP", codes)
        self.assertIn("UNQUALIFIED_DB_WRITE", codes)
        self.assertGreaterEqual(res["symbols_resolved_count"], 1)
        self.assertGreaterEqual(res["opn_db_lowered_count"], 1)

    def test_bounded_invariant_checker_discloses_input_truncation_honestly(self) -> None:
        policy = PlantSafetyPolicy(create_default_plant_policy())
        # 10 boolean inputs -> exceeds 8-input exhaustive cap; MUST disclose truncation honestly!
        wide_ob1 = (
            "ORGANIZATION_BLOCK OB 1\nBEGIN\n"
            "  A I 0.0;\n  A I 0.1;\n  A I 0.2;\n  A I 0.3;\n  A I 0.4;\n"
            "  A I 0.5;\n  A I 0.6;\n  A I 0.7;\n  A I 1.0;\n  A I 1.1;\n"
            "  = Q 0.0;\n"
            "END_ORGANIZATION_BLOCK\n"
        )
        rep = prove_safety_invariants({"OB1": wide_ob1}, policy, max_exhaustive_inputs=8, fuzz_cycles=30)
        self.assertTrue(rep["passed"])
        self.assertEqual(rep["verification_kind"], "bounded_state_space_checker_and_fuzzer")
        self.assertTrue(rep["inputs_truncated"])
        self.assertEqual(len(rep["inputs_swept"]), 8)
        self.assertEqual(len(rep["omitted_inputs"]), 2)
        self.assertIn("not an IEC 61508 SIL-rated", rep["scope_disclaimer"])

    def test_fail_closed_sqlite_wal_corruption_and_audit_write_failure(self) -> None:
        kp = ed25519_keygen()
        orig_priv = os.environ.get("S7_APPROVAL_PRIVATE_KEY")
        orig_pub = os.environ.get("S7_APPROVAL_PUBLIC_KEY")
        orig_hmac = os.environ.get("S7_APPROVAL_SIGNING_KEY")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                mgr = ApprovalTicketManager(tmp_p / "tickets.db")
                # Sign with private key
                os.environ["S7_APPROVAL_PRIVATE_KEY"] = kp["private_key"]
                os.environ.pop("S7_APPROVAL_PUBLIC_KEY", None)
                os.environ.pop("S7_APPROVAL_SIGNING_KEY", None)
                issued = mgr.issue_ticket(
                    change_request_id="cr_aabbccddeeff",
                    project_fingerprint="fp1",
                    target="127.0.0.1:102:r0s2",
                    block_hashes={"*": "*"},
                    approver_id="E.Safety",
                    reason="Routine check",
                )
                self.assertEqual(issued["algorithm"], "Ed25519")
                self.assertTrue(issued["approval_ticket"].startswith("s7edv2."))

                # Switch to public-key-only MCP server mode -> CANNOT sign, CAN verify!
                os.environ.pop("S7_APPROVAL_PRIVATE_KEY", None)
                os.environ["S7_APPROVAL_PUBLIC_KEY"] = kp["public_key"]
                posture = mgr.signing_posture()
                self.assertEqual(posture["mode"], "ed25519_public_only")
                self.assertFalse(posture["can_sign"])
                self.assertTrue(posture["can_verify"])
                with self.assertRaises(RuntimeError):
                    mgr.issue_ticket(
                        change_request_id="cr_aabbccddeeff",
                        project_fingerprint="fp1",
                        target="127.0.0.1:102:r0s2",
                        block_hashes={"*": "*"},
                        approver_id="RogueAI",
                        reason="Attempted forge",
                    )

                # Legacy HMAC ticket MUST be rejected when server enforces Ed25519 public key!
                legacy_reject = mgr.verify_and_consume(
                    "s7apv1.eyJmYWtlIjoxfQ.deadbeef",
                    expected_target="127.0.0.1:102:r0s2",
                )
                self.assertFalse(legacy_reject["allowed"])
                self.assertEqual(legacy_reject["reason"], "legacy_hmac_disabled_ed25519_required")

                # Corrupt SQLite WAL database file -> MUST FAIL CLOSED!
                mgr.db_path.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER_CORRUPT_1234567890")
                corrupt_res = mgr.verify_and_consume(
                    issued["approval_ticket"],
                    expected_target="127.0.0.1:102:r0s2",
                    expected_fingerprint="fp1",
                )
                self.assertFalse(corrupt_res["allowed"])
                self.assertEqual(corrupt_res["reason"], "ticket_ledger_corrupt_fail_closed")

                # Fail-closed AuditLogger raises RuntimeError when target path is unwritable
                blocker_file = tmp_p / "not_a_dir"
                blocker_file.write_text("file", encoding="utf-8")
                bad_audit = AuditLogger(blocker_file / "audit.jsonl")
                with self.assertRaises(RuntimeError):
                    bad_audit.record(
                        tool="s7_plc_deploy_program",
                        action="human_approval_consumed",
                        success=True,
                        status="AUTHORIZED",
                        fail_closed=True,
                    )
        finally:
            for k, v in (
                ("S7_APPROVAL_PRIVATE_KEY", orig_priv),
                ("S7_APPROVAL_PUBLIC_KEY", orig_pub),
                ("S7_APPROVAL_SIGNING_KEY", orig_hmac),
            ):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_all_five_live_plc_backdoors_closed_with_ed25519_public_only_server(self) -> None:
        orig_mode = srv.ACTIVE_ACCESS_MODE
        orig_writes = os.environ.get("S7_WRITES_ENABLED")
        orig_priv = os.environ.get("S7_APPROVAL_PRIVATE_KEY")
        orig_pub = os.environ.get("S7_APPROVAL_PUBLIC_KEY")
        orig_hmac = os.environ.get("S7_APPROVAL_SIGNING_KEY")
        orig_gate = srv.SAFETY_GATE
        orig_audit = srv.AUDIT_LOGGER.log_path

        plc = VirtualS7PLC()
        plc.cpu_mode = "RUN"
        raw_db10, _ = build_db_mc7_block(
            db_number=10,
            fields=[
                {"name": "MachineSafeForDownload", "type": "BOOL", "initial": False},
                {"name": "LineSpeed", "type": "REAL", "initial": 12.5},
            ],
        )
        plc.mc7_blocks["DB10"] = raw_db10
        plc.dbs[10] = bytearray(raw_db10[36:])
        plc.write_address("DB10.DBX0.0", False, data_type="BOOL")
        plc.write_address("DB10.DBD2", 12.5, data_type="REAL")
        plc.mc7_blocks["OB1"] = build_mc7_block("OB", 1, b"\x00\x00" + MC7_OP_BE, author="PLANT", symbolic_name="OB1")

        loopback = EnhancedS7LoopbackServer(host="127.0.0.1", port=0, plc=plc, max_pdu=240)
        port = loopback.start()
        srv.runtime_client.pool.close_all()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                srv.AUDIT_LOGGER.set_log_path(tmp_p / "audit.jsonl")
                os.environ["S7_WRITES_ENABLED"] = "true"
                os.environ.pop("S7_APPROVAL_SIGNING_KEY", None)
                srv.set_access_mode("full")

                policy = PlantSafetyPolicy(
                    create_default_plant_policy(
                        plant_name="Prod-Press-09",
                        production_host="127.0.0.1",
                        production_port=port,
                    )
                )
                srv.SAFETY_GATE = OTSafetyGate(tmp_p / "ws", policy=policy)

                # 1. Generate asymmetric Ed25519 keypair via CLI `safety-keygen`
                kbuf = io.StringIO()
                with redirect_stdout(kbuf):
                    rc_k = srv.main(["safety-keygen"])
                self.assertEqual(rc_k, 0, kbuf.getvalue())
                kp = json.loads(kbuf.getvalue().strip())
                self.assertTrue(kp["ok"])
                self.assertTrue(kp["public_key"].startswith("ed25519_pub:"))
                self.assertTrue(kp["private_key"].startswith("ed25519_priv:"))

                # Configure MCP server with PUBLIC KEY ONLY (zero private key!)
                os.environ["S7_APPROVAL_PUBLIC_KEY"] = kp["public_key"]
                os.environ.pop("S7_APPROVAL_PRIVATE_KEY", None)

                # Backdoor 1: `s7_plc_deploy_program(transport="com")` -> BLOCKED!
                com_locked = json.loads(
                    srv.s7_plc_deploy_program(
                        host="127.0.0.1",
                        port=port,
                        transport="com",
                        blocks=["FB_ESTOP"],
                        confirm_live_write=True,
                    )
                )
                self.assertFalse(com_locked["success"])
                self.assertEqual(com_locked["status"], "SAFETY_POLICY_BLOCKED")

                com_no_tkt = json.loads(
                    srv.s7_plc_deploy_program(
                        host="127.0.0.1",
                        port=port,
                        transport="com",
                        blocks=["OB1"],
                        confirm_live_write=True,
                    )
                )
                self.assertFalse(com_no_tkt["success"])
                self.assertEqual(com_no_tkt["status"], "HUMAN_APPROVAL_REQUIRED")

                # Backdoor 2: `s7_plc_cpu_control(action="STOP")` -> BLOCKED without ticket!
                cpu_no_tkt = json.loads(
                    srv.s7_plc_cpu_control(action="STOP", host="127.0.0.1", port=port, confirm_live_write=True)
                )
                self.assertFalse(cpu_no_tkt["success"])
                self.assertEqual(cpu_no_tkt["status"], "HUMAN_APPROVAL_REQUIRED")
                self.assertEqual(plc.cpu_mode, "RUN")

                # Backdoor 3: `s7_plc_block_ops(action="delete" | "copy_ram_to_rom")` -> BLOCKED!
                del_fblock = json.loads(
                    srv.s7_plc_block_ops(
                        action="delete", block_name="FB_ESTOP", host="127.0.0.1", port=port, confirm_live_write=True
                    )
                )
                self.assertFalse(del_fblock["success"])
                self.assertEqual(del_fblock["status"], "SAFETY_POLICY_BLOCKED")

                del_sdb = json.loads(
                    srv.s7_plc_block_ops(
                        action="delete", block_name="DB99", host="127.0.0.1", port=port, confirm_live_write=True
                    )
                )
                self.assertFalse(del_sdb["success"])
                self.assertEqual(del_sdb["status"], "SAFETY_POLICY_BLOCKED")

                del_ob1 = json.loads(
                    srv.s7_plc_block_ops(
                        action="delete", block_name="OB1", host="127.0.0.1", port=port, confirm_live_write=True
                    )
                )
                self.assertFalse(del_ob1["success"])
                self.assertEqual(del_ob1["status"], "HUMAN_APPROVAL_REQUIRED")

                ram2rom = json.loads(
                    srv.s7_plc_block_ops(
                        action="copy_ram_to_rom", host="127.0.0.1", port=port, confirm_live_write=True
                    )
                )
                self.assertFalse(ram2rom["success"])
                self.assertEqual(ram2rom["status"], "HUMAN_APPROVAL_REQUIRED")

                # Backdoor 4: `s7_plc_snapshot_and_restore_db(action="restore")` -> BLOCKED!
                snap_file = tmp_p / "db_snap.bin"
                snap_file.write_bytes(b"\x01\x02\x03\x04")
                restore_db99 = json.loads(
                    srv.s7_plc_snapshot_and_restore_db(
                        db_number=99,
                        action="restore",
                        host="127.0.0.1",
                        port=port,
                        snapshot_path=str(snap_file),
                        confirm_live_write=True,
                    )
                )
                self.assertFalse(restore_db99["success"])
                self.assertEqual(restore_db99["status"], "SAFETY_POLICY_BLOCKED")

                restore_db10 = json.loads(
                    srv.s7_plc_snapshot_and_restore_db(
                        db_number=10,
                        action="restore",
                        host="127.0.0.1",
                        port=port,
                        snapshot_path=str(snap_file),
                        confirm_live_write=True,
                    )
                )
                self.assertFalse(restore_db10["success"])
                self.assertEqual(restore_db10["status"], "HUMAN_APPROVAL_REQUIRED")

                # Backdoor 5: `s7_plc_rollback(action="rollback")` -> BLOCKED without ticket!
                rb_no_tkt = json.loads(
                    srv.s7_plc_rollback(action="rollback", host="127.0.0.1", port=port, confirm_live_write=True)
                )
                self.assertFalse(rb_no_tkt["success"])
                self.assertEqual(rb_no_tkt["status"], "HUMAN_APPROVAL_REQUIRED")

                # Now stage a safe change request, inspect via CLI `review-change`, and sign Ed25519 `cpu_control` ticket!
                staged = json.loads(
                    srv.s7_safety_evaluate_change(
                        project_name="Press09",
                        blocks={"OB1": SAFE_CONVEYOR_OB1},
                        host="127.0.0.1",
                        port=port,
                        fuzz_cycles=30,
                    )
                )
                self.assertTrue(staged["success"], staged)
                cr_id = staged["change_request_id"]

                # CLI `review-change` renders full Markdown dossier
                rbuf = io.StringIO()
                with redirect_stdout(rbuf):
                    rc_rev = srv.main(["review-change", "--request", cr_id])
                self.assertEqual(rc_rev, 0)
                self.assertIn("OT Change Review Dossier", rbuf.getvalue())
                self.assertIn("Bounded Safety Invariant Verification", rbuf.getvalue())

                # Engineer workstation signs `cpu_control` ticket using PRIVATE key (then clear private key again!)
                os.environ["S7_APPROVAL_PRIVATE_KEY"] = kp["private_key"]
                abuf = io.StringIO()
                with redirect_stdout(abuf):
                    rc_app = srv.main([
                        "approve-change",
                        "--request", cr_id,
                        "--approver", "K.Schmidt",
                        "--reason", "Planned maintenance CPU STOP",
                        "--scope", "cpu_control",
                    ])
                self.assertEqual(rc_app, 0, abuf.getvalue())
                signed = json.loads(abuf.getvalue().strip())
                self.assertEqual(signed["algorithm"], "Ed25519")
                ed_ticket = signed["approval_ticket"]
                self.assertTrue(ed_ticket.startswith("s7edv2."))
                os.environ.pop("S7_APPROVAL_PRIVATE_KEY", None)

                # While machine is RUNNING -> even a valid Ed25519 ticket is BLOCKED by live safe-state interlocks!
                cpu_busy = json.loads(
                    srv.s7_plc_cpu_control(
                        action="STOP",
                        host="127.0.0.1",
                        port=port,
                        confirm_live_write=True,
                        approval_ticket=ed_ticket,
                    )
                )
                self.assertFalse(cpu_busy["success"])
                self.assertEqual(cpu_busy["status"], "SAFE_STATE_INTERLOCK_BLOCKED")
                self.assertEqual(plc.cpu_mode, "RUN")

                # Put machine into safe standstill -> Ed25519 public-key-only MCP server authorizes CPU STOP!
                plc.write_address("DB10.DBX0.0", True, data_type="BOOL")
                plc.write_address("DB10.DBD2", 0.0, data_type="REAL")
                cpu_ok = json.loads(
                    srv.s7_plc_cpu_control(
                        action="STOP",
                        host="127.0.0.1",
                        port=port,
                        confirm_live_write=True,
                        approval_ticket=ed_ticket,
                    )
                )
                self.assertTrue(cpu_ok.get("ok") or cpu_ok.get("success"), cpu_ok)
                self.assertEqual(plc.cpu_mode, "STOP")

                # Verify status reports `ed25519_public_only` and NEVER leaks private key
                status_raw = srv.s7_safety_policy_status(action="summary")
                self.assertNotIn(kp["private_key"], status_raw)
                st_obj = json.loads(status_raw)
                self.assertEqual(st_obj["approval_posture"]["mode"], "ed25519_public_only")
                self.assertFalse(st_obj["approval_posture"]["can_sign"])
                self.assertTrue(st_obj["approval_posture"]["can_verify"])
        finally:
            srv.runtime_client.pool.close_all()
            loopback.stop()
            srv.SAFETY_GATE = orig_gate
            srv.AUDIT_LOGGER.set_log_path(orig_audit)
            srv.ACTIVE_ACCESS_MODE = orig_mode
            for k, v in (
                ("S7_WRITES_ENABLED", orig_writes),
                ("S7_APPROVAL_PRIVATE_KEY", orig_priv),
                ("S7_APPROVAL_PUBLIC_KEY", orig_pub),
                ("S7_APPROVAL_SIGNING_KEY", orig_hmac),
            ):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_cli_safety_policy_init_writes_valid_pinned_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "plant_policy.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = srv.main([
                    "safety-policy-init",
                    "--output", str(out_path),
                    "--plant-name", "CI-Plant",
                    "--host", "10.0.0.5",
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertTrue(out_path.is_file())
            raw_txt = out_path.read_text(encoding="utf-8")
            self.assertEqual(hashlib.sha256(raw_txt.encode("utf-8")).hexdigest(), payload["policy_sha256"])
            doc = json.loads(raw_txt)
            self.assertEqual(doc["plant_name"], "CI-Plant")


if __name__ == "__main__":
    unittest.main()
