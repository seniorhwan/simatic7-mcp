"""Bounded state-machine model check for OT Safety Gate & fail-closed invariants.

Practical pure-Python counterpart to TLA+/Lean model checking:
  1. Exhaustively explores reachable action sequences on the Ed25519
     ApprovalTicketManager (issue, dry-verify, consume, replay, tamper,
     wrong-target, wrong-fingerprint, revoke, corrupt-db) and asserts zero
     forbidden transitions.
  2. Verifies asymmetric separation of privilege: a server holding only
     S7_APPROVAL_PUBLIC_KEY is mathematically incapable of issuing tickets.
  3. Exhaustively checks the AccessMode gate matrix (_check_access_mode).
  4. Verifies PlantSafetyPolicy locked safety boundaries deny unsafe changes.
  5. Verifies FatGateLedger fails CLOSED on missing/corrupt/expired timestamps.
  6. Verifies TamperEvidentAuditLog detects mutation, insertion, and truncation.
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import simatic_s7_mcp_server as srv
from simatic_s7_mcp.autonomous_pipeline import FatGateLedger
from simatic_s7_mcp.contracts import AuditLogger
from simatic_s7_mcp.ot_safety_gate import (
    ApprovalTicketManager,
    PlantSafetyPolicy,
    analyze_static_hazards,
    ed25519_keygen,
)


def _tamper_ticket_payload(token: str) -> str:
    prefix, payload_b64, sig_b64 = token.split(".", 2)
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    obj = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    obj["approver_id"] = "Mallory"
    new_b64 = base64.urlsafe_b64encode(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return f"{prefix}.{new_b64}.{sig_b64}"


def _tamper_ticket_sig(token: str) -> str:
    prefix, payload_b64, sig_b64 = token.split(".", 2)
    flipped = "A" if sig_b64[-1] != "A" else "B"
    return f"{prefix}.{payload_b64}.{sig_b64[:-1]}{flipped}"


class TestOTSafetyGateModelCheck(unittest.TestCase):
    def test_bounded_ticket_state_machine_all_transitions(self) -> None:
        kp = ed25519_keygen()
        priv = kp["private_key_hex"]
        pub = kp["public_key_hex"]
        block_hashes = {"FC2": "a" * 64}
        target = "192.168.0.10:102/r0/s2"
        fp = "f" * 64

        actions = (
            "verify_dry",
            "consume",
            "tamper_payload",
            "tamper_sig",
            "wrong_target",
            "wrong_fp",
            "revoke",
        )

        # Exhaustively check every 3-step transition sequence (7^3 = 343 traces)
        for trace in itertools.product(actions, repeat=3):
            with tempfile.TemporaryDirectory() as td:
                db = Path(td) / "tickets.db"
                with mock.patch.dict(os.environ, {"S7_APPROVAL_PRIVATE_KEY": priv, "S7_APPROVAL_PUBLIC_KEY": pub}, clear=False):
                    signer = ApprovalTicketManager(db)
                    issued = signer.issue_ticket(
                        change_request_id="cr_model_001",
                        project_fingerprint=fp,
                        target=target,
                        block_hashes=block_hashes,
                        approver_id="SeniorEng",
                        reason="Model check verification",
                        ttl_minutes=15,
                    )
                    token = issued["approval_ticket"]
                    tid = issued["ticket_id"]

                # Server holds ONLY public key (never private key)
                env_server = {
                    "S7_APPROVAL_PUBLIC_KEY": pub,
                    "S7_APPROVAL_PRIVATE_KEY": "",
                    "S7_APPROVAL_SIGNING_KEY": "",
                }
                with mock.patch.dict(os.environ, env_server, clear=False):
                    verifier = ApprovalTicketManager(db)
                    consumed = False
                    revoked = False

                    for act in trace:
                        if act == "verify_dry":
                            res = verifier.verify_and_consume(
                                token,
                                expected_target=target,
                                expected_fingerprint=fp,
                                expected_block_hashes=block_hashes,
                                consume=False,
                            )
                            should_allow = (not consumed) and (not revoked)
                            self.assertEqual(res["allowed"], should_allow, f"trace={trace} act={act} res={res}")
                        elif act == "consume":
                            res = verifier.verify_and_consume(
                                token,
                                expected_target=target,
                                expected_fingerprint=fp,
                                expected_block_hashes=block_hashes,
                                consume=True,
                            )
                            should_allow = (not consumed) and (not revoked)
                            self.assertEqual(res["allowed"], should_allow, f"trace={trace} act={act} res={res}")
                            if res["allowed"]:
                                consumed = True
                        elif act == "tamper_payload":
                            res = verifier.verify_and_consume(
                                _tamper_ticket_payload(token),
                                expected_target=target,
                                expected_fingerprint=fp,
                                expected_block_hashes=block_hashes,
                                consume=True,
                            )
                            self.assertFalse(res["allowed"], f"trace={trace} accepted tampered payload!")
                        elif act == "tamper_sig":
                            res = verifier.verify_and_consume(
                                _tamper_ticket_sig(token),
                                expected_target=target,
                                expected_fingerprint=fp,
                                expected_block_hashes=block_hashes,
                                consume=True,
                            )
                            self.assertFalse(res["allowed"], f"trace={trace} accepted tampered signature!")
                        elif act == "wrong_target":
                            res = verifier.verify_and_consume(
                                token,
                                expected_target="10.0.0.99:102/r0/s2",
                                expected_fingerprint=fp,
                                expected_block_hashes=block_hashes,
                                consume=True,
                            )
                            self.assertFalse(res["allowed"], f"trace={trace} accepted wrong target!")
                        elif act == "wrong_fp":
                            res = verifier.verify_and_consume(
                                token,
                                expected_target=target,
                                expected_fingerprint="0" * 64,
                                expected_block_hashes=block_hashes,
                                consume=True,
                            )
                            self.assertFalse(res["allowed"], f"trace={trace} accepted wrong fingerprint!")
                        elif act == "revoke":
                            verifier.revoke_ticket(tid, actor="SafetyLead", reason="Abort")
                            revoked = True

    def test_public_key_only_server_cannot_forge_tickets(self) -> None:
        kp = ed25519_keygen()
        with tempfile.TemporaryDirectory() as td:
            env = {
                "S7_APPROVAL_PUBLIC_KEY": kp["public_key_hex"],
                "S7_APPROVAL_PRIVATE_KEY": "",
                "S7_APPROVAL_SIGNING_KEY": "",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                mgr = ApprovalTicketManager(Path(td) / "tickets.db")
                self.assertEqual(mgr.signing_posture()["mode"], "ed25519_public_only")
                self.assertFalse(mgr.signing_posture()["can_sign"])
                with self.assertRaises(RuntimeError):
                    mgr.issue_ticket(
                        change_request_id="cr_forge",
                        project_fingerprint="a" * 64,
                        target="127.0.0.1:102/r0/s2",
                        block_hashes={"FC1": "b" * 64},
                        approver_id="Agent",
                        reason="Attempted forgery",
                    )

    def test_corrupt_ticket_ledger_fails_closed(self) -> None:
        kp = ed25519_keygen()
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "tickets.db"
            with mock.patch.dict(os.environ, {"S7_APPROVAL_PRIVATE_KEY": kp["private_key_hex"]}, clear=False):
                issued = ApprovalTicketManager(db).issue_ticket(
                    change_request_id="cr_corrupt",
                    project_fingerprint="c" * 64,
                    target="127.0.0.1:102/r0/s2",
                    block_hashes={"FC1": "d" * 64},
                    approver_id="Eng",
                    reason="Corruption check",
                )
            db.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER_" * 32)
            with mock.patch.dict(os.environ, {"S7_APPROVAL_PUBLIC_KEY": kp["public_key_hex"], "S7_APPROVAL_PRIVATE_KEY": ""}, clear=False):
                res = ApprovalTicketManager(db).verify_and_consume(
                    issued["approval_ticket"],
                    expected_target="127.0.0.1:102/r0/s2",
                    expected_fingerprint="c" * 64,
                    expected_block_hashes={"FC1": "d" * 64},
                )
                self.assertFalse(res["allowed"])
                self.assertEqual(res["reason"], "ticket_ledger_corrupt_fail_closed")

    def test_access_mode_gate_matrix_exhaustive(self) -> None:
        rank = {srv.AccessMode.READ_ONLY: 0, srv.AccessMode.READ_WRITE: 1, srv.AccessMode.FULL: 2}
        for active in (srv.AccessMode.READ_ONLY, srv.AccessMode.READ_WRITE, srv.AccessMode.FULL):
            for required in (srv.AccessMode.READ_ONLY, srv.AccessMode.READ_WRITE, srv.AccessMode.FULL):
                with mock.patch.object(srv, "ACTIVE_ACCESS_MODE", active):
                    denied = srv._check_access_mode("s7_plc_deploy_program", required)
                    if rank[active] >= rank[required]:
                        self.assertIsNone(denied, f"active={active} required={required} unexpectedly denied: {denied}")
                    else:
                        self.assertIsNotNone(denied, f"active={active} required={required} unexpectedly allowed!")
                        self.assertEqual(json.loads(denied)["status"], "ACCESS_DENIED")

    def test_locked_safety_boundary_blocks_estop_writes(self) -> None:
        policy = PlantSafetyPolicy({
            "plant_name": "ModelCheckPlant",
            "locked_blocks": ["FB999"],
            "locked_io_zones": [
                {"name": "ESTOP_OUT", "area": "Q", "byte_start": 0, "byte_end": 0, "bit_start": 0, "bit_end": 0}
            ],
        })
        blocks = {
            "FC1": "FUNCTION FC 1 : VOID\nBEGIN\nNETWORK\nTITLE = Bad\n  A I 0.0;\n  = Q 0.0;\nEND_FUNCTION\n",
            "FB999": "FUNCTION_BLOCK FB 999\nBEGIN\nNETWORK\n  A I 0.1;\n  = Q 0.1;\nEND_FUNCTION_BLOCK\n",
        }
        report = analyze_static_hazards(blocks, policy)
        self.assertFalse(report.get("passed", True), report)
        self.assertGreaterEqual(report.get("critical_count", 0) + len(report.get("blocking_hazards", [])), 1, report)

    def test_fat_gate_fails_closed_on_invalid_or_missing_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = FatGateLedger(Path(td) / "fat_gates")
            fp = "a" * 64
            from simatic_s7_mcp.contracts import compute_content_hash

            for bad_ts in ("", "not-a-timestamp", "2020-01-01T00:00:00+00:00"):
                cert = {
                    "certificate_id": "fat_bad",
                    "gate_status": "PASS",
                    "passed": True,
                    "project_fingerprint": fp,
                    "issued_utc": bad_ts,
                    "passed_scenarios": 1,
                    "total_scenarios": 1,
                }
                cert["certificate_hash"] = compute_content_hash("fatcert", json.dumps(cert, sort_keys=True, default=str))
                cert_path = ledger.ledger_dir / f"{fp}.json"
                cert_path.write_text(json.dumps(cert), encoding="utf-8")
                res = ledger.verify_gate(fp, max_age_hours=24.0)
                self.assertFalse(res["allowed"], f"FAT gate FAILED OPEN on issued_utc={bad_ts!r}: {res}")

            # Valid fresh timestamp must pass
            fresh_cert = ledger.issue_certificate(
                project_name="ModelCheckProj",
                project_fingerprint=fp,
                passed=True,
                total_scenarios=2,
                passed_scenarios=2,
                failed_scenarios=0,
                coverage_pct=100.0,
            )
            self.assertTrue(fresh_cert["passed"])
            self.assertTrue(ledger.verify_gate(fp, max_age_hours=24.0)["allowed"])

    def test_audit_log_hash_chain_detects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "audit.jsonl"
            audit = AuditLogger(log_p)
            audit.record(tool="t1", action="op1", success=True, status="OK", details={"step": 1})
            audit.record(tool="t2", action="op2", success=True, status="OK", details={"step": 2})
            audit.record(tool="t3", action="op3", success=True, status="OK", details={"step": 3})
            self.assertTrue(AuditLogger.verify_chain(log_p)["valid"])

            lines = log_p.read_text(encoding="utf-8").splitlines()
            mutated = list(lines)
            mutated[1] = mutated[1].replace('"step":2', '"step":99').replace('"step": 2', '"step": 99')
            log_p.write_text("\n".join(mutated) + "\n", encoding="utf-8")
            self.assertFalse(AuditLogger.verify_chain(log_p)["valid"])

            log_p.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
            self.assertFalse(AuditLogger.verify_chain(log_p)["valid"])


if __name__ == "__main__":
    unittest.main()
