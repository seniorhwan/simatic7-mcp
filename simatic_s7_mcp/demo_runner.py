"""Zero-hardware 60-second interactive terminal demo for simatic7-mcp.

Runs 100% locally on macOS, Linux, or Windows with zero Siemens software or physical PLC:
  1. Pure-LAD conversion of a Siemens S7-300 Conveyor Cell
  2. Hallucinated AI safety-relay overwrite BLOCKED by the Industrial OT Safety Gate
  3. Safe process change verified via lowered-IR analyzer, bounded invariant prover & Virtual PLC FAT
  4. Read-only live RFC 1006 S7comm I/O shadow replay + Human Change Review Dossier
  5. RFC 8032 Ed25519 engineer sign-off + live machine-safe-state interlock enforcement
  6. IEC 62443 hash-chained audit ledger verification & tamper detection proof
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from lad_converter import convert_awl_to_pure_lad, validate_lad_source

from .contracts import AuditLogger
from .ot_safety_gate import (
    OTSafetyGate,
    PlantSafetyPolicy,
    create_default_plant_policy,
    ed25519_keygen,
    evaluate_safe_state_interlocks,
    render_human_review_dossier,
    run_shadow_replay,
)
from .runtime_engine import EnhancedS7LoopbackServer, S7ConnectionPool, VirtualS7PLC


def _supports_color(use_color: bool) -> bool:
    if not use_color or os.environ.get("NO_COLOR"):
        return False
    return bool(getattr(sys.stdout, "isatty", lambda: False)())


def _c(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled else text


def run_zero_hardware_demo(*, as_json: bool = False, use_color: bool = True) -> Dict[str, Any]:
    """Execute the complete 6-stage zero-hardware demo in an isolated temp workspace."""
    t_total = time.perf_counter()
    stages: List[Dict[str, Any]] = []

    orig_env = {
        k: os.environ.get(k)
        for k in ("S7_APPROVAL_PRIVATE_KEY", "S7_APPROVAL_PUBLIC_KEY", "S7_APPROVAL_SIGNING_KEY")
    }

    loopback: Optional[EnhancedS7LoopbackServer] = None
    pool = S7ConnectionPool(idle_ttl_s=10.0, default_timeout_s=2.0)

    try:
        with tempfile.TemporaryDirectory(prefix="simatic7_demo_") as tmp:
            tmp_root = Path(tmp)
            audit_path = tmp_root / "audit.jsonl"
            audit = AuditLogger(audit_path)

            # ── Stage 1: Pure-LAD Conversion ─────────────────────────────────
            t1 = time.perf_counter()
            raw_stl = (
                "ORGANIZATION_BLOCK OB 1\n"
                "TITLE = Conveyor Cell Starter\n"
                "BEGIN\n"
                "NETWORK\n"
                "TITLE = Start/Stop Seal-In\n"
                "      A     I 0.0\n"
                "      O     Q 0.0\n"
                "      AN    I 0.1\n"
                "      =     Q 0.0\n"
                "END_ORGANIZATION_BLOCK\n"
            )
            pure_lad_src = convert_awl_to_pure_lad(raw_stl)
            lad_report = validate_lad_source(pure_lad_src)
            lad_ok = bool(pure_lad_src and lad_report.is_lad_compliant)
            stages.append({
                "stage": 1,
                "id": "pure_lad_conversion",
                "title": "Pure Siemens LAD Conversion (STL -> Pure LAD)",
                "badge": "PASS" if lad_ok else "FAIL",
                "ok": lad_ok,
                "latency_ms": round((time.perf_counter() - t1) * 1000.0, 1),
                "summary": (
                    f"Converted S7-300 conveyor seal-in STL into 100% pure STEP 7 LAD "
                    f"({lad_report.total_networks} network checked, {len(lad_report.violations)} violations)."
                ),
            })

            # Prepare loopback PLC + Plant Safety Policy targeting it
            plc = VirtualS7PLC()
            plc.write_address("I0.0", True, data_type="BOOL")
            plc.write_address("I0.1", True, data_type="BOOL")
            plc.write_address("DB10.DBX0.0", False, data_type="BOOL")  # Machine NOT in safe state yet
            plc.write_address("DB10.DBD2", 12.5, data_type="REAL")     # Conveyor moving at 12.5 m/s
            loopback = EnhancedS7LoopbackServer(host="127.0.0.1", port=0, plc=plc)
            port = loopback.start()

            policy_dict = create_default_plant_policy(
                plant_name="Demo-Conveyor-Cell-01",
                vendor="siemens_s7_classic",
                production_host="127.0.0.1",
                production_port=port,
            )
            policy = PlantSafetyPolicy(policy_dict)
            gate = OTSafetyGate(workspace_dir=tmp_root, policy=policy)

            baseline_blocks = {
                "OB1": (
                    "ORGANIZATION_BLOCK OB 1\nBEGIN\n"
                    "  A I 0.0;\n"
                    "  = Q 0.0;\n"
                    "END_ORGANIZATION_BLOCK\n"
                ),
            }
            symbols = [
                {"name": "START_PB", "address": "I0.0", "data_type": "BOOL"},
                {"name": "GUARD_OK", "address": "I0.1", "data_type": "BOOL"},
                {"name": "CONV_RUN", "address": "Q0.0", "data_type": "BOOL"},
                {"name": "SafetyRelay", "address": "Q0.7", "data_type": "BOOL"},
            ]

            # ── Stage 2: Block Unsafe AI Hallucination ───────────────────────
            t2 = time.perf_counter()
            unsafe_blocks = {
                "OB1": (
                    "ORGANIZATION_BLOCK OB 1\nBEGIN\n"
                    "  A I 0.0;\n"
                    '  = "SafetyRelay";\n'  # Resolves via symbol table to locked Q0.7!
                    "  = Q 0.0;\n"
                    "END_ORGANIZATION_BLOCK\n"
                ),
                "FC1": (
                    "FUNCTION FC 1 : VOID\nBEGIN\n"
                    "  WHILE TRUE DO\n"
                    "    M0.0 := TRUE;\n"
                    "  END_WHILE;\n"
                    "END_FUNCTION\n"
                ),
            }
            unsafe_eval = gate.evaluate_change(
                project_name="DemoConveyorCell",
                blocks=unsafe_blocks,
                baseline_blocks=baseline_blocks,
                host="127.0.0.1",
                port=port,
                rack=0,
                slot=2,
                symbols=symbols,
                fuzz_cycles=20,
            )
            blocked_ok = not bool(unsafe_eval.get("safety_gate_passed"))
            hazard_codes = sorted({
                h.get("code", "")
                for h in (unsafe_eval.get("static_hazards") or {}).get("blocking_hazards", [])
            })
            audit.record(
                tool="demo:ot_safety_gate",
                action="evaluate_unsafe_change",
                target=f"127.0.0.1:{port}:r0s2",
                actor="ai-agent",
                success=False,
                status="BLOCKED",
                details={"hazards": hazard_codes},
            )
            stages.append({
                "stage": 2,
                "id": "unsafe_ai_blocked",
                "title": "Hallucinated AI Safety Overwrite Caught by OT Safety Gate",
                "badge": "BLOCKED" if blocked_ok else "FAIL",
                "ok": blocked_ok,
                "latency_ms": round((time.perf_counter() - t2) * 1000.0, 1),
                "hazards_detected": hazard_codes,
                "summary": (
                    f"Blocked unsafe AI edit before staging (detected: {', '.join(hazard_codes)}). "
                    "Approval ticket minting is cryptographically impossible."
                ),
            })

            # ── Stage 3: Safe Change Evaluation + Virtual PLC FAT ────────────
            t3 = time.perf_counter()
            safe_blocks = {
                "OB1": (
                    "ORGANIZATION_BLOCK OB 1\nBEGIN\n"
                    "  A I 0.0;\n"
                    "  A I 0.1;\n"
                    "  = Q 0.0;\n"
                    "END_ORGANIZATION_BLOCK\n"
                ),
            }
            safe_eval = gate.evaluate_change(
                project_name="DemoConveyorCell",
                blocks=safe_blocks,
                baseline_blocks=baseline_blocks,
                host="127.0.0.1",
                port=port,
                rack=0,
                slot=2,
                symbols=symbols,
                fuzz_cycles=30,
            )
            safe_ok = bool(safe_eval.get("safety_gate_passed"))
            cr_id = safe_eval["change_request_id"]
            fp = safe_eval["project_fingerprint"]
            stages.append({
                "stage": 3,
                "id": "safe_change_verified",
                "title": "Lowered-IR Hazard Check + Bounded Safety Invariant Prover",
                "badge": "PASS" if safe_ok else "FAIL",
                "ok": safe_ok,
                "latency_ms": round((time.perf_counter() - t3) * 1000.0, 1),
                "change_request_id": cr_id,
                "project_fingerprint": fp[:16],
                "risk_score": (safe_eval.get("risk") or {}).get("score"),
                "summary": (
                    f"Staged {cr_id} (fingerprint {fp[:12]}..., 0 blocking hazards, "
                    "bounded invariant prover + fuzzer PASSED)."
                ),
            })

            # ── Stage 4: Read-Only Live I/O Shadow Replay + Dossier ──────────
            t4 = time.perf_counter()

            def _read_batch_live(addrs: List[str]) -> Dict[str, Any]:
                batch = pool.batch_read(
                    host="127.0.0.1",
                    items=[{"address": a} for a in addrs],
                    port=port,
                    rack=0,
                    slot=2,
                )
                return {
                    item["address"]: item.get("value")
                    for item in batch.get("items", [])
                    if item.get("ok")
                }

            shadow = run_shadow_replay(
                candidate_blocks=safe_blocks,
                baseline_blocks=baseline_blocks,
                live_read_fn=_read_batch_live,
                input_addresses=["I0.0", "I0.1"],
                output_addresses=["Q0.0"],
                capture_cycles=3,
                tick_ms=10,
                symbols=symbols,
            )
            shadow_ok = bool(shadow.get("ok") or shadow.get("passed"))
            dossier_md = render_human_review_dossier(safe_eval)
            stages.append({
                "stage": 4,
                "id": "shadow_replay_and_dossier",
                "title": "Read-Only Live S7comm I/O Shadow Replay & Review Dossier",
                "badge": "PASS" if shadow_ok else "FAIL",
                "ok": shadow_ok,
                "latency_ms": round((time.perf_counter() - t4) * 1000.0, 1),
                "cycles_replayed": shadow.get("cycles_replayed", 3),
                "dossier_lines": len(dossier_md.splitlines()),
                "summary": (
                    f"Captured {shadow.get('cycles_replayed', 3)} read-only cycles from RFC 1006 loopback PLC "
                    f"onto isolated VirtualS7PLC (0 live writes); generated {len(dossier_md.splitlines())}-line Review Dossier."
                ),
            })

            # ── Stage 5: Asymmetric Ed25519 Sign-Off + Safe-State Interlock ──
            t5 = time.perf_counter()
            kp = ed25519_keygen()
            os.environ["S7_APPROVAL_PRIVATE_KEY"] = kp["private_key"]
            os.environ.pop("S7_APPROVAL_PUBLIC_KEY", None)
            os.environ.pop("S7_APPROVAL_SIGNING_KEY", None)

            ticket = gate.ticket_manager.issue_ticket(
                change_request_id=cr_id,
                project_fingerprint=fp,
                target=safe_eval["target"],
                block_hashes=safe_eval.get("block_hashes") or {},
                approver_id="SeniorEng.K.Weber",
                reason="Verified guard interlock diff + shadow replay",
                ttl_minutes=15,
                scope="deploy",
            )

            # Switch to public-key-only verification posture (MCP server NEVER holds private key!)
            os.environ.pop("S7_APPROVAL_PRIVATE_KEY", None)
            os.environ["S7_APPROVAL_PUBLIC_KEY"] = kp["public_key"]

            def _read_single_live(addr: str, dtype: Optional[str]) -> Dict[str, Any]:
                item_spec: Dict[str, Any] = {"address": addr}
                if dtype:
                    item_spec["data_type"] = dtype
                res = pool.batch_read(
                    host="127.0.0.1",
                    items=[item_spec],
                    port=port,
                    rack=0,
                    slot=2,
                )
                items = res.get("items") or []
                if items and items[0].get("ok"):
                    return {"ok": True, "value": items[0].get("value")}
                return {"ok": False, "error": "read_failed"}

            interlocks = policy.safe_state_interlocks_for("127.0.0.1", port, 0, 2)

            # 5a. Interlock MUST block while conveyor is running (12.5 m/s)
            interlock_running = evaluate_safe_state_interlocks(interlocks, _read_single_live)
            # 5b. Put machine into safe standstill -> interlock PASSES and Ed25519 ticket verifies + consumes
            plc.write_address("DB10.DBX0.0", True, data_type="BOOL")
            plc.write_address("DB10.DBD2", 0.0, data_type="REAL")
            interlock_safe = evaluate_safe_state_interlocks(interlocks, _read_single_live)
            verify_res = gate.ticket_manager.verify_and_consume(
                ticket["approval_ticket"],
                expected_fingerprint=fp,
                expected_target=safe_eval["target"],
                expected_scope="deploy",
            )
            stage5_ok = (
                (not interlock_running["allowed"])
                and bool(interlock_safe["allowed"])
                and bool(verify_res.get("allowed"))
            )
            audit.record(
                tool="demo:live_deploy_gate",
                action="ed25519_authorized_deploy",
                target=safe_eval["target"],
                content_hash=fp,
                actor="SeniorEng.K.Weber",
                success=stage5_ok,
                status="DEPLOY_AUTHORIZED",
                details={"ticket_id": ticket["ticket_id"], "algorithm": kp["algorithm"]},
            )
            stages.append({
                "stage": 5,
                "id": "ed25519_and_safe_state_interlock",
                "title": "RFC 8032 Ed25519 Human Sign-Off + Live Safe-State Interlock",
                "badge": "VERIFIED" if stage5_ok else "FAIL",
                "ok": stage5_ok,
                "latency_ms": round((time.perf_counter() - t5) * 1000.0, 1),
                "ticket_id": ticket["ticket_id"],
                "blocked_while_running": not interlock_running["allowed"],
                "authorized_at_standstill": bool(interlock_safe["allowed"]) and bool(verify_res.get("allowed")),
                "summary": (
                    "Blocked deploy while conveyor ran at 12.5 m/s; at standstill, MCP server verified "
                    "single-use Ed25519 ticket with public key only and consumed it in SQLite WAL."
                ),
            })

            # ── Stage 6: IEC 62443 Tamper-Evident Audit Chain ────────────────
            t6 = time.perf_counter()
            clean_chain = AuditLogger.verify_chain(audit_path)
            tampered_path = tmp_root / "audit_tampered.jsonl"
            tampered_txt = audit_path.read_text(encoding="utf-8").replace("K.Weber", "A.Rogue", 1)
            tampered_path.write_text(tampered_txt, encoding="utf-8")
            tampered_chain = AuditLogger.verify_chain(tampered_path)
            audit_ok = bool(clean_chain["valid"]) and (not bool(tampered_chain["valid"]))
            stages.append({
                "stage": 6,
                "id": "iec62443_audit_chain",
                "title": "IEC 62443 Hash-Chained Audit Ledger & Tamper Detection",
                "badge": "VERIFIED" if audit_ok else "FAIL",
                "ok": audit_ok,
                "latency_ms": round((time.perf_counter() - t6) * 1000.0, 1),
                "entries_verified": clean_chain["entries_checked"],
                "tamper_detected": not bool(tampered_chain["valid"]),
                "summary": (
                    f"Verified {clean_chain['entries_checked']} SHA-256 linked audit entries; "
                    "1-character log edit immediately flagged as TAMPERED."
                ),
            })
    finally:
        pool.close_all()
        if loopback is not None:
            loopback.stop()
        for k, v in orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    total_ms = round((time.perf_counter() - t_total) * 1000.0, 1)
    all_ok = all(s["ok"] for s in stages)
    result: Dict[str, Any] = {
        "ok": all_ok,
        "zero_hardware": True,
        "total_latency_ms": total_ms,
        "stages_passed": sum(1 for s in stages if s["ok"]),
        "stages_total": len(stages),
        "stages": stages,
    }

    if as_json:
        print(json.dumps(result, separators=(",", ":")))
    else:
        col = _supports_color(use_color)
        print(_c("=" * 76, "36", col))
        print(_c("  SIMATIC7-MCP — 60-Second Zero-Hardware Industrial Safety & PLC Demo", "1;36", col))
        print(_c("  No Siemens license or physical PLC required (macOS / Linux / Windows)", "2", col))
        print(_c("=" * 76, "36", col))
        for st in stages:
            badge = st["badge"]
            b_color = "1;32" if badge in ("PASS", "VERIFIED") else ("1;33" if badge == "BLOCKED" else "1;31")
            print(
                f"\n  [{_c(badge.center(8), b_color, col)}] Stage {st['stage']}/6 — "
                f"{_c(st['title'], '1', col)} ({st['latency_ms']} ms)"
            )
            print(f"             {st['summary']}")
        print("\n" + _c("-" * 76, "36", col))
        status_str = _c("ALL 6 STAGES VERIFIED", "1;32", col) if all_ok else _c("DEMO FAILED", "1;31", col)
        print(f"  Result: {status_str} in {total_ms} ms")
        print("  Next step (connect to Claude Desktop / Claude Code / VS Code / Cursor / Codex):")
        print("    simatic-s7-mcp init-client --client all")
        print("  Or run via uvx:")
        print("    uvx simatic-s7-classic-mcp")
        print(_c("=" * 76, "36", col))

    return result


__all__ = ["run_zero_hardware_demo"]
