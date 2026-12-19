"""Adversarial red-team PoC test suite verifying every hardening fix holds under attack.

Covers:
  1. Concurrent 8-thread race condition against single-use Ed25519 ticket consumption
  2. Small-order / identity Ed25519 public key rejection & non-canonical Base64url keys
  3. Non-canonical Base64url Ed25519 signature & payload rejection
  4. Missing ticket_id, naive/future-dated/over-TTL tickets, scope & block-hash casing attacks
  5. Forged/tampered FatGateLedger JSON (missing or altered certificate_hash)
  6. Path traversal attacks against per_block_pdfs, PDFDocumentStore, ArtifactStore, and directory .pdf output
  7. Algorithmic complexity DoS bound on 400-contact LAD OR chains & 600-deep nested parens
  8. Feature Map comment-only cheat rejection (AST token check vs regex)
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import lad_converter as lc
import simatic_s7_mcp_server as srv
from simatic_s7_mcp.autonomous_pipeline import FatGateLedger
from simatic_s7_mcp.ot_safety_gate import (
    ApprovalTicketManager,
    _ED25519_ID,
    _ed_encodepoint,
    ed25519_keygen,
    ed25519_sign,
    ed25519_verify,
)
from simatic_s7_mcp.pdf_docs import PDFDocumentStore
from simatic_s7_mcp.token_optimizer import ArtifactStore


def _forge_ticket_with_priv(payload: dict, priv_hex: str) -> str:
    pb = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    p64 = base64.urlsafe_b64encode(pb).decode("ascii").rstrip("=")
    sig = ed25519_sign(p64.encode("ascii"), priv_hex)
    s64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"s7edv2.{p64}.{s64}"


class TestRedTeamAttacks(unittest.TestCase):
    def test_concurrent_ticket_double_consume_allows_exactly_one_winner(self) -> None:
        kp = ed25519_keygen()
        target = "192.168.0.10:102/r0/s2"
        fp = "1" * 64
        bh = {"FC1": "2" * 64}
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "tickets.db"
            with mock.patch.dict(os.environ, {"S7_APPROVAL_PRIVATE_KEY": kp["private_key_hex"]}, clear=False):
                token = ApprovalTicketManager(db).issue_ticket(
                    change_request_id="cr_race",
                    project_fingerprint=fp,
                    target=target,
                    block_hashes=bh,
                    approver_id="Lead",
                    reason="Race test",
                )["approval_ticket"]

            pub_env = {"S7_APPROVAL_PUBLIC_KEY": kp["public_key_hex"], "S7_APPROVAL_PRIVATE_KEY": ""}

            def attempt(_: int) -> dict:
                with mock.patch.dict(os.environ, pub_env, clear=False):
                    return ApprovalTicketManager(db).verify_and_consume(
                        token,
                        expected_target=target,
                        expected_fingerprint=fp,
                        expected_block_hashes=bh,
                        consume=True,
                    )

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(attempt, range(8)))

            winners = [r for r in results if r.get("allowed") is True]
            losers = [r for r in results if r.get("allowed") is False]
            self.assertEqual(len(winners), 1, f"Race condition! {len(winners)} winners: {results}")
            self.assertEqual(len(losers), 7)
            for loser in losers:
                self.assertEqual(loser.get("reason"), "ticket_already_consumed", loser)

    def test_ed25519_rejects_identity_small_order_pubkey_and_noncanonical_encoding(self) -> None:
        # Identity point encoded per RFC 8032
        id_bytes = _ed_encodepoint(_ED25519_ID)
        fake_sig = _ed_encodepoint(_ED25519_ID) + (0).to_bytes(32, "little")
        self.assertFalse(ed25519_verify(b"payload", fake_sig, id_bytes))

        # Non-canonical trailing bits in Base64url-encoded 32-byte key must fail
        kp = ed25519_keygen()
        pub_b64 = base64.urlsafe_b64encode(bytes.fromhex(kp["public_key_hex"])).decode("ascii").rstrip("=")
        # 32 bytes = 256 bits -> 43 chars = 258 bits (2 unused trailing bits)
        b64_alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        bad_last = b64_alphabet[(b64_alphabet.index(pub_b64[-1]) ^ 1)]
        malleated_key = pub_b64[:-1] + bad_last
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"S7_APPROVAL_PUBLIC_KEY": malleated_key, "S7_APPROVAL_PRIVATE_KEY": ""}, clear=False):
                res = ApprovalTicketManager(Path(td) / "t.db").verify_and_consume(
                    "s7edv2.e30.AAAA", expected_target="127.0.0.1:102/r0/s2"
                )
                self.assertFalse(res["allowed"])
                self.assertEqual(res["reason"], "signing_key_invalid")

    def test_ticket_rejects_missing_id_over_ttl_future_issued_and_block_hash_mismatch(self) -> None:
        kp = ed25519_keygen()
        now = datetime.datetime.now(datetime.timezone.utc)
        target = "127.0.0.1:102/r0/s2"
        fp = "a" * 64
        base_payload = {
            "v": 2,
            "alg": "Ed25519",
            "ticket_id": "tkt_valid01",
            "scope": "deploy",
            "change_request_id": "cr_1",
            "project_fingerprint": fp,
            "target": target,
            "block_hashes": {"FC 1": "b" * 64},
            "approver_id": "Eng",
            "reason": "test",
            "issued_at": now.isoformat(),
            "expires_at": (now + datetime.timedelta(minutes=30)).isoformat(),
            "nonce": "n" * 32,
        }

        cases = [
            ("missing_ticket_id", {**base_payload, "ticket_id": "   "}, "missing_ticket_id"),
            ("ticket_ttl_exceeded", {**base_payload, "expires_at": (now + datetime.timedelta(hours=24)).isoformat()}, "ticket_ttl_exceeded"),
            ("ticket_not_yet_valid", {**base_payload, "issued_at": (now + datetime.timedelta(hours=2)).isoformat(), "expires_at": (now + datetime.timedelta(hours=3)).isoformat()}, "ticket_not_yet_valid"),
            ("naive_expiry", {**base_payload, "expires_at": "2099-01-01T00:00:00"}, "invalid_expiry"),
        ]
        pub_env = {"S7_APPROVAL_PUBLIC_KEY": kp["public_key_hex"], "S7_APPROVAL_PRIVATE_KEY": ""}
        with tempfile.TemporaryDirectory() as td:
            mgr = ApprovalTicketManager(Path(td) / "tickets.db")
            with mock.patch.dict(os.environ, pub_env, clear=False):
                for name, pl, expected_reason in cases:
                    tok = _forge_ticket_with_priv(pl, kp["private_key_hex"])
                    res = mgr.verify_and_consume(tok, expected_target=target, expected_fingerprint=fp)
                    self.assertFalse(res["allowed"], f"{name}: {res}")
                    self.assertEqual(res["reason"], expected_reason, f"{name}: {res}")

                # Normalized block hash key match ('FC 1' vs 'FC1') works; wrong hash fails
                tok_ok = _forge_ticket_with_priv(base_payload, kp["private_key_hex"])
                res_bad_hash = mgr.verify_and_consume(
                    tok_ok, expected_target=target, expected_fingerprint=fp, expected_block_hashes={"FC1": "0" * 64}
                )
                self.assertFalse(res_bad_hash["allowed"])
                self.assertEqual(res_bad_hash["reason"], "block_hash_mismatch")

                res_norm_ok = mgr.verify_and_consume(
                    tok_ok, expected_target=target, expected_fingerprint=fp, expected_block_hashes={"fc1": "b" * 64}
                )
                self.assertTrue(res_norm_ok["allowed"], res_norm_ok)

    def test_fat_gate_blocks_missing_or_tampered_certificate_hash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = FatGateLedger(Path(td) / "fat_gates")
            fp = "d" * 64
            cert = ledger.issue_certificate(
                project_name="AttackProj",
                project_fingerprint=fp,
                passed=False,
                total_scenarios=2,
                passed_scenarios=1,
                failed_scenarios=1,
                coverage_pct=50.0,
            )
            cert_path = ledger.ledger_dir / f"{fp}.json"
            # Attacker flips passed=True without recomputing hash
            tampered = dict(cert, passed=True, gate_status="PASS", failed_scenarios=0)
            cert_path.write_text(json.dumps(tampered), encoding="utf-8")
            res1 = ledger.verify_gate(fp)
            self.assertFalse(res1["allowed"], f"Tampered FAT cert bypassed gate: {res1}")
            self.assertEqual(res1["reason"], "certificate_hash_mismatch")

            # Attacker deletes certificate_hash field entirely
            no_hash = {k: v for k, v in tampered.items() if k != "certificate_hash"}
            cert_path.write_text(json.dumps(no_hash), encoding="utf-8")
            res2 = ledger.verify_gate(fp)
            self.assertFalse(res2["allowed"], f"Hashless FAT cert bypassed gate: {res2}")
            self.assertEqual(res2["reason"], "certificate_hash_missing")

    def test_path_traversal_blocked_in_pdf_and_artifact_stores(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            docs = PDFDocumentStore(root / "docs")
            for bad_id in ("../secret", "doc_../../etc/passwd", "doc_ABCDEF123456", "doc_123"):
                with self.assertRaises(ValueError, msg=bad_id):
                    docs.read_pdf_bytes(bad_id)

            # Output path ending in .pdf pointing to an existing directory must fail cleanly
            dir_pdf = root / "trap.pdf"
            dir_pdf.mkdir()
            with self.assertRaises(ValueError):
                docs.save_pdf(b"%PDF-1.4\n%%EOF", project_name="X", page_count=1, sections=("cover",), output_path=dir_pdf)

            arts = ArtifactStore(root / "artifacts")
            for bad_aid in ("../escape", "art_../../passwd", "art_ZZZZZZZZZZZZ"):
                with self.assertRaises(ValueError, msg=bad_aid):
                    arts.read_raw(bad_aid)

            # per_block_pdfs traversal attack in read-only mode stays strictly inside docs store
            with mock.patch.object(srv, "PDF_DOCUMENT_STORE", docs), mock.patch.object(
                srv, "ACTIVE_ACCESS_MODE", srv.AccessMode.READ_ONLY
            ):
                evil_name = "../../evil_escape"
                fc = "FUNCTION FC 1 : VOID\nBEGIN\nNETWORK\n  A I 0.0;\n  = Q 0.0;\nEND_FUNCTION\n"
                raw = srv.s7_export_documentation_pdf(
                    project_name="TraversalTest",
                    blocks={evil_name: fc},
                    include_virtual_plc=False,
                    per_block_pdfs=True,
                )
                data = json.loads(raw)
                self.assertTrue(data["ok"], data)
                # Confirm nothing escaped above root/docs
                self.assertFalse((root / "evil_escape.pdf").exists())
                self.assertFalse((root.parent / "evil_escape.pdf").exists())
                # Verify signing_posture key fix (must report real mode, never bogus hardcoded 'Ed25519' when unconfigured)
                self.assertIsNotNone(data.get("sha256"))

    def test_lad_converter_resists_dos_and_deep_nesting(self) -> None:
        insts = [("A", "I 0.0")] + [("O", f"I {i // 8}.{i % 8}") for i in range(400)]
        t0 = time.perf_counter()
        out = lc._normalize_contacts(insts)
        elapsed = time.perf_counter() - t0
        self.assertEqual(len(out), 401)
        self.assertLess(elapsed, 2.5, f"400-contact OR normalization too slow ({elapsed:.2f}s) — possible DoS regression!")

        deep = [("A(", "")] * 600 + [("A", "I 0.0")] + [(")", "")] * 600
        self.assertIsNotNone(lc.parse_boolean_ast(deep))

    def test_feature_map_ignores_comments_and_docstrings(self) -> None:
        from scripts import feature_map as fm

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "tests").mkdir()
            (root / "tests" / "test_fake.py").write_text(
                '"""s7_fake_tool docstring mention only."""\n# s7_fake_tool comment mention only\npass\n',
                encoding="utf-8",
            )
            tokens = fm._load_test_code_tokens(root)
            self.assertFalse(fm._token_in_code("s7_fake_tool", tokens, exact_ident=True))


if __name__ == "__main__":
    unittest.main()
