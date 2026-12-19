"""
End-to-End Autonomous Siemens STEP 7 Classic Engineering Pipeline Core.

Provides pure, deterministic, agent-native engines for:
  1. Siemens SZL 0x00A0 Diagnostic Buffer Event ID decoding & root-cause triage
  2. Deterministic SHA-256 Project Fingerprinting & FAT Verification Gate Ledger
  3. Topological Project Builder, Automatic Instance DB Generator & Interface Consistency Checker
  4. Schema-Aware Live DB Actual-Value Snapshot, Diff & Migration
  5. Transactional Physical PLC Commissioning Watchdog & Automatic Rollback Manager
  6. Deterministic Engineering Handover Package Generator (Markdown + JSON)
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import re
import struct
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from simatic_s7_mcp.contracts import compute_content_hash
from simatic_s7_mcp.s7_mc7 import (
    _parse_data_block_source,
    build_db_mc7_block,
    parse_block_identifier,
)

# ---------------------------------------------------------------------------
# 1. Siemens S7-300/400 SZL 0x00A0 Diagnostic Buffer Event ID Decoder
# ---------------------------------------------------------------------------

SZL_EVENT_CATALOG: Dict[int, Dict[str, Any]] = {
    0x2522: {
        "severity": "ERROR",
        "category": "programming_error",
        "title": "Area length error when reading",
        "missing_ob": "OB121",
        "root_cause": "Instruction attempted to read beyond the length of a DB, M, I, Q, or L memory area.",
        "remediation": "Check DB length, array/pointer offset bounds, and ensure OB121 is loaded for graceful handling.",
    },
    0x2523: {
        "severity": "ERROR",
        "category": "programming_error",
        "title": "Area length error when writing",
        "missing_ob": "OB121",
        "root_cause": "Instruction attempted to write past the end of a DB, M, Q, or L memory area.",
        "remediation": "Verify DB size and indirect addressing bounds; regenerate Instance DB if FB STAT grew.",
    },
    0x2524: {
        "severity": "ERROR",
        "category": "programming_error",
        "title": "Area error when reading",
        "missing_ob": "OB121",
        "root_cause": "Pointer or operand referenced a nonexistent memory area or invalid ANY pointer.",
        "remediation": "Inspect AR1/AR2 pointer initialization and ANY pointer area codes.",
    },
    0x2525: {
        "severity": "ERROR",
        "category": "programming_error",
        "title": "Area error when writing",
        "missing_ob": "OB121",
        "root_cause": "Write instruction targeted an invalid or read-only memory area.",
        "remediation": "Verify target operand area and pointer syntax.",
    },
    0x2530: {
        "severity": "ERROR",
        "category": "programming_error",
        "title": "Write error in Data Block (DB)",
        "missing_ob": "OB121",
        "root_cause": "Attempted to write to a write-protected or unlinked Data Block.",
        "remediation": "Verify DB is not marked READ_ONLY / UNLINKED and is loaded in work memory.",
    },
    0x253A: {
        "severity": "ERROR",
        "category": "missing_block",
        "title": "DB not loaded",
        "missing_ob": "OB121",
        "root_cause": "Program accessed a Global or Instance DB that does not exist on the CPU.",
        "remediation": "Compile and download the missing DB before calling blocks that reference it.",
    },
    0x253C: {
        "severity": "ERROR",
        "category": "missing_block",
        "title": "FC not loaded",
        "missing_ob": "OB121",
        "root_cause": "Program executed CALL FCx, but FCx is missing from CPU work memory.",
        "remediation": "Download the missing FC (dependency order: DB -> FC -> FB -> OB).",
    },
    0x253D: {
        "severity": "ERROR",
        "category": "missing_block",
        "title": "FB not loaded",
        "missing_ob": "OB121",
        "root_cause": "Program executed CALL FBx, but FBx is missing from CPU work memory.",
        "remediation": "Download FBx and its associated Instance DB before OB1/OB35.",
    },
    0x2942: {
        "severity": "ERROR",
        "category": "io_access_error",
        "title": "I/O access error, reading",
        "missing_ob": "OB122",
        "root_cause": "Code read a peripheral address (PIW/PIB/PID) with no responding hardware module or faulty channel.",
        "remediation": "Verify HW Config I/O addresses via s7_hw_validate_and_verify_io and ensure OB122 is loaded.",
    },
    0x2943: {
        "severity": "ERROR",
        "category": "io_access_error",
        "title": "I/O access error, writing",
        "missing_ob": "OB122",
        "root_cause": "Code wrote to a peripheral output (PQW/PQB/PQD) not backed by an active hardware module.",
        "remediation": "Verify DO/AO module address ranges and distributed I/O station health; load OB122.",
    },
    0x3501: {
        "severity": "ERROR",
        "category": "cycle_time_error",
        "title": "Cycle time exceeded",
        "missing_ob": "OB80",
        "root_cause": "OB1 scan duration exceeded CPU cycle monitoring time (infinite loop or excessive work).",
        "remediation": "Inspect loops/jumps in OB1/FC/FB, check cycle_monitor_ms in CPU properties, and load OB80.",
    },
    0x3502: {
        "severity": "WARNING",
        "category": "cycle_time_error",
        "title": "OB request error (cyclic interrupt overrun)",
        "missing_ob": "OB80",
        "root_cause": "OB35 cyclic interrupt was triggered again before its previous execution finished.",
        "remediation": "Increase OB35 period or reduce OB35 execution time.",
    },
    0x3842: {
        "severity": "INFO",
        "category": "hardware_diag",
        "title": "Module OK (diagnostic interrupt cleared)",
        "missing_ob": "OB82",
        "root_cause": "Previously faulted signal module returned to healthy state.",
        "remediation": "No action required; confirm process interlocks reset safely.",
    },
    0x3942: {
        "severity": "ERROR",
        "category": "hardware_diag",
        "title": "Module problem / maintenance demanded (diagnostic interrupt)",
        "missing_ob": "OB82",
        "root_cause": "Signal module reported wire break, short circuit, overrange, or power loss.",
        "remediation": "Inspect sensor wiring, 24V load power, and OB82 diagnostic fault flags.",
    },
    0x38C4: {
        "severity": "INFO",
        "category": "distributed_io",
        "title": "Distributed I/O station return",
        "missing_ob": "OB86",
        "root_cause": "PROFIBUS DP slave or PROFINET IO device reconnected.",
        "remediation": "Verify distributed I/O channels recover cleanly.",
    },
    0x39C4: {
        "severity": "ERROR",
        "category": "distributed_io",
        "title": "Distributed I/O station failure",
        "missing_ob": "OB86",
        "root_cause": "PROFIBUS DP slave (ET 200M) or PROFINET IO device lost bus communication.",
        "remediation": "Check bus cable, DP/PN address, power supply, and ensure OB86 drives affected outputs safe.",
    },
    0x3961: {
        "severity": "ERROR",
        "category": "hardware_diag",
        "title": "Module removed or not responding",
        "missing_ob": "OB83",
        "root_cause": "Hardware module physically removed or backplane bus connector faulted.",
        "remediation": "Reseat module and verify backplane connector and 5V power budget.",
    },
    0x4300: {
        "severity": "INFO",
        "category": "mode_transition",
        "title": "Power-on backed up (startup initialized)",
        "missing_ob": None,
        "root_cause": "CPU completed power-on self-test and entered startup sequence.",
        "remediation": "Normal operational event.",
    },
    0x4302: {
        "severity": "INFO",
        "category": "mode_transition",
        "title": "Mode transition from STARTUP to RUN",
        "missing_ob": None,
        "root_cause": "OB100 completed cleanly and cyclic OB1 execution began.",
        "remediation": "Normal operational event.",
    },
    0x4304: {
        "severity": "WARNING",
        "category": "mode_transition",
        "title": "STOP caused by PG/PC stop command or mode selector switch",
        "missing_ob": None,
        "root_cause": "CPU switched to STOP via operator keyswitch or engineering station command.",
        "remediation": "Confirm intentional stop before returning to RUN.",
    },
    0x430E: {
        "severity": "INFO",
        "category": "mode_transition",
        "title": "Memory reset executed",
        "missing_ob": None,
        "root_cause": "CPU MRES cleared work memory.",
        "remediation": "Re-download SDBs and user blocks.",
    },
    0x4541: {
        "severity": "FATAL",
        "category": "cpu_stop_fault",
        "title": "STOP caused by priority class / time error (missing OB80)",
        "missing_ob": "OB80",
        "root_cause": "CPU entered STOP because a cycle-time error occurred and OB80 is not loaded.",
        "remediation": "Fix scan overrun / infinite loop and load OB80.",
    },
    0x4550: {
        "severity": "FATAL",
        "category": "cpu_stop_fault",
        "title": "STOP caused by DEFECT / internal hardware fault",
        "missing_ob": None,
        "root_cause": "Severe internal CPU or MMC fault.",
        "remediation": "Inspect CPU hardware LEDs, MMC card seating, and power supply.",
    },
    0x4562: {
        "severity": "FATAL",
        "category": "cpu_stop_fault",
        "title": "STOP caused by programming error (OB not loaded or not possible)",
        "missing_ob": "OB121",
        "root_cause": "CPU stopped because a programming error (e.g. missing DB/FC/FB or area length error) occurred without OB121.",
        "remediation": "Fix the preceding 0x25xx programming error in the diagnostic buffer and deploy OB121.",
    },
    0x4563: {
        "severity": "FATAL",
        "category": "cpu_stop_fault",
        "title": "STOP caused by I/O access error (OB122 not loaded)",
        "missing_ob": "OB122",
        "root_cause": "CPU stopped because code accessed an unmapped/faulted I/O address and OB122 is missing.",
        "remediation": "Fix unmapped I/O address from preceding 0x2942/0x2943 event and deploy OB122.",
    },
    0x4567: {
        "severity": "FATAL",
        "category": "cpu_stop_fault",
        "title": "STOP caused by diagnostic interrupt (OB82 not loaded)",
        "missing_ob": "OB82",
        "root_cause": "CPU stopped because a hardware module raised a diagnostic interrupt without OB82.",
        "remediation": "Deploy OB82 to handle hardware diagnostics safely without halting CPU.",
    },
    0x4568: {
        "severity": "FATAL",
        "category": "cpu_stop_fault",
        "title": "STOP caused by rack / distributed I/O station failure (OB86 not loaded)",
        "missing_ob": "OB86",
        "root_cause": "CPU stopped because an ET 200M PROFIBUS/PROFINET station dropped out without OB86.",
        "remediation": "Deploy OB86 to place affected outputs in safe state without halting the entire CPU.",
    },
}


def decode_szl_diagnostic_event(raw_event: Any) -> Dict[str, Any]:
    """Decodes a single Siemens SZL 0x00A0 diagnostic buffer entry (dict or 20-byte raw record)."""
    event_id = 0
    info1 = 0
    info2 = 0
    raw_hex = ""
    timestamp = None

    if isinstance(raw_event, (bytes, bytearray)) and len(raw_event) >= 2:
        raw_bytes = bytes(raw_event)
        raw_hex = raw_bytes.hex().upper()
        event_id = struct.unpack(">H", raw_bytes[0:2])[0]
        if len(raw_bytes) >= 6:
            info1 = struct.unpack(">H", raw_bytes[4:6])[0]
        if len(raw_bytes) >= 10:
            info2 = struct.unpack(">I", raw_bytes[6:10])[0]
    elif isinstance(raw_event, dict):
        ev_raw = raw_event.get("event_id", raw_event.get("id", 0))
        if isinstance(ev_raw, str):
            s = ev_raw.strip().upper().replace("16#", "").replace("0X", "")
            try:
                event_id = int(s, 16)
            except ValueError:
                event_id = 0
        else:
            event_id = int(ev_raw or 0)
        def _parse_int_auto(val: Any) -> int:
            if val is None or val == "":
                return 0
            if isinstance(val, int):
                return val
            txt = str(val).strip()
            try:
                return int(txt, 0)
            except ValueError:
                try:
                    return int(txt.upper().replace("16#", "").replace("0X", ""), 16)
                except ValueError:
                    return 0

        raw_hex = str(raw_event.get("raw_hex", "")).upper()
        info1 = _parse_int_auto(raw_event.get("info1", 0))
        info2 = _parse_int_auto(raw_event.get("info2", 0))
        if not info1 and len(raw_hex) >= 12:
            try:
                info1 = int(raw_hex[8:12], 16)
                if len(raw_hex) >= 20:
                    info2 = int(raw_hex[12:20], 16)
            except ValueError:
                pass
        timestamp = raw_event.get("timestamp")

    meta = SZL_EVENT_CATALOG.get(event_id)
    if meta is None:
        hi = (event_id >> 8) & 0xFF
        if hi == 0x25:
            meta = {
                "severity": "ERROR",
                "category": "programming_error",
                "title": f"S7 Programming Error (0x{event_id:04X})",
                "missing_ob": "OB121",
                "root_cause": "Runtime programming fault in user block execution.",
                "remediation": "Inspect block bounds, DB existence, and ensure OB121 is loaded.",
            }
        elif hi == 0x29:
            meta = {
                "severity": "ERROR",
                "category": "io_access_error",
                "title": f"S7 Peripheral I/O Access Error (0x{event_id:04X})",
                "missing_ob": "OB122",
                "root_cause": "Attempted access to unmapped or faulted hardware I/O address.",
                "remediation": "Verify hardware I/O mapping and load OB122.",
            }
        elif hi == 0x35:
            meta = {
                "severity": "ERROR",
                "category": "cycle_time_error",
                "title": f"S7 Cycle / Time Fault (0x{event_id:04X})",
                "missing_ob": "OB80",
                "root_cause": "CPU scan time or interrupt scheduling limit exceeded.",
                "remediation": "Check loops/interrupt periods and load OB80.",
            }
        elif hi == 0x39:
            meta = {
                "severity": "ERROR",
                "category": "hardware_diag",
                "title": f"S7 Incoming Hardware / Bus Fault (0x{event_id:04X})",
                "missing_ob": "OB82",
                "root_cause": "Incoming hardware or fieldbus diagnostic fault.",
                "remediation": "Inspect module LEDs, field wiring, and OB82/OB86 handlers.",
            }
        elif hi == 0x45:
            meta = {
                "severity": "FATAL",
                "category": "cpu_stop_fault",
                "title": f"CPU STOP Triggered by Fault (0x{event_id:04X})",
                "missing_ob": None,
                "root_cause": "CPU entered STOP state due to an unhandled fault.",
                "remediation": "Inspect preceding diagnostic buffer entries and add required fault OB.",
            }
        else:
            meta = {
                "severity": "INFO",
                "category": "system_event",
                "title": f"SIMATIC Diagnostic Event 0x{event_id:04X}",
                "missing_ob": None,
                "root_cause": "Standard SIMATIC system diagnostic record.",
                "remediation": "Review raw event info words if troubleshooting.",
            }

    return {
        "event_id_hex": f"0x{event_id:04X}",
        "event_id": event_id,
        "severity": meta["severity"],
        "is_fatal_fault": meta["severity"] in ("FATAL", "ERROR"),
        "category": meta["category"],
        "title": meta["title"],
        "missing_ob": meta["missing_ob"],
        "root_cause": meta["root_cause"],
        "remediation": meta["remediation"],
        "info1_hex": f"0x{info1:04X}",
        "info2_hex": f"0x{info2:08X}",
        "timestamp": timestamp,
        "raw_hex": raw_hex,
    }


def decode_szl_diagnostic_buffer(raw_events: List[Any]) -> Dict[str, Any]:
    """Decodes an entire diagnostic buffer and summarizes fatal faults, missing OBs, and root causes."""
    decoded = [decode_szl_diagnostic_event(ev) for ev in (raw_events or [])]
    fatal_events = [e for e in decoded if e["severity"] == "FATAL"]
    error_events = [e for e in decoded if e["severity"] == "ERROR"]
    missing_obs = sorted({e["missing_ob"] for e in decoded if e["missing_ob"] and e["is_fatal_fault"]})
    recommended_actions: List[str] = []
    seen_rem: set[str] = set()
    for e in fatal_events + error_events:
        if e["remediation"] not in seen_rem:
            seen_rem.add(e["remediation"])
            recommended_actions.append(f"[{e['event_id_hex']} {e['title']}] {e['remediation']}")

    health = "HEALTHY"
    if fatal_events:
        health = "CRITICAL_STOP_FAULT"
    elif error_events:
        health = "FAULTED_RUNNING"

    warning_events = [e for e in decoded if e["severity"] == "WARNING"]
    return {
        "health": health,
        "total_events": len(decoded),
        "event_count": len(decoded),
        "fatal_count": len(fatal_events),
        "error_count": len(error_events),
        "warning_count": len(warning_events),
        "missing_obs_implicated": missing_obs,
        "recommended_missing_obs": missing_obs,
        "recommended_actions": recommended_actions,
        "events": decoded,
        "decoded_events": decoded,
    }


# ---------------------------------------------------------------------------
# 2. Canonical Project Fingerprinting & FAT Verification Gate Ledger
# ---------------------------------------------------------------------------

def compute_project_fingerprint(
    *,
    blocks: Optional[Dict[str, str]] = None,
    mc7_blocks: Optional[Dict[str, bytes]] = None,
    symbols: Optional[List[Dict[str, Any]]] = None,
    hw_cfg: Optional[str] = None,
) -> str:
    """Computes a deterministic SHA-256 fingerprint binding code, MC7 payloads, symbols, and HW config."""
    h = hashlib.sha256()
    if blocks:
        for k in sorted(blocks.keys(), key=lambda x: x.upper()):
            norm = str(blocks[k]).replace("\r\n", "\n").replace("\r", "\n").strip()
            h.update(f"SRC:{k.upper()}\n".encode("utf-8"))
            h.update(norm.encode("utf-8"))
            h.update(b"\n---\n")
    if mc7_blocks:
        for k in sorted(mc7_blocks.keys(), key=lambda x: x.upper()):
            h.update(f"MC7:{k.upper()}\n".encode("utf-8"))
            raw = bytearray(bytes(mc7_blocks[k]))
            # Normalize volatile 12-byte Siemens MC7 code/interface timestamps (bytes 16..28)
            if len(raw) >= 36 and raw[0:2] == b"\x70\x70":
                raw[16:28] = b"\x00" * 12
            h.update(bytes(raw))
            h.update(b"\n---\n")
    if symbols:
        norm_syms = sorted(
            [
                (
                    str(s.get("symbol", "")).strip(),
                    re.sub(r"\s+", "", str(s.get("address", "")).strip().upper()),
                    str(s.get("data_type", "")).strip().upper(),
                )
                for s in symbols
            ]
        )
        h.update(b"SYMS:\n")
        h.update(json.dumps(norm_syms, sort_keys=True).encode("utf-8"))
    if hw_cfg:
        h.update(b"HWCFG:\n")
        h.update(hw_cfg.replace("\r\n", "\n").strip().encode("utf-8"))
    return f"s7proj:sha256:{h.hexdigest()}"


class FatGateLedger:
    """Persists SHA-256-bound FAT Verification Gate Certificates and enforces deploy gating."""

    def __init__(self, ledger_dir: Optional[Path] = None) -> None:
        self._ledger_dir = ledger_dir or (Path.home() / "Documents" / "Codex-Simatic7" / "fat_gates")

    @property
    def ledger_dir(self) -> Path:
        self._ledger_dir.mkdir(parents=True, exist_ok=True)
        return self._ledger_dir

    def _cert_path(self, project_fingerprint: str) -> Path:
        safe = re.sub(r"[^a-zA-Z0-9_\-]", "_", project_fingerprint)
        return self.ledger_dir / f"{safe}.json"

    def issue_certificate(
        self,
        *,
        project_name: str,
        project_fingerprint: str,
        passed: bool,
        total_scenarios: int,
        passed_scenarios: int,
        failed_scenarios: int,
        coverage_pct: float,
        blocking_audit_errors: int = 0,
        scenario_results: Optional[List[Dict[str, Any]]] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        gate_passed = bool(passed and failed_scenarios == 0 and total_scenarios > 0 and blocking_audit_errors == 0)
        cert_id = f"FAT-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8].upper()}"
        cert = {
            "certificate_id": cert_id,
            "issued_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "project_name": project_name,
            "project_fingerprint": project_fingerprint,
            "gate_status": "PASS" if gate_passed else "FAIL",
            "passed": gate_passed,
            "total_scenarios": int(total_scenarios),
            "passed_scenarios": int(passed_scenarios),
            "failed_scenarios": int(failed_scenarios),
            "coverage_pct": round(float(coverage_pct), 2),
            "blocking_audit_errors": int(blocking_audit_errors),
            "scenario_results": scenario_results or [],
            "extra": extra or {},
        }
        cert["certificate_hash"] = compute_content_hash("fatcert", json.dumps(cert, sort_keys=True, default=str))
        self._cert_path(project_fingerprint).write_text(json.dumps(cert, indent=2, default=str), encoding="utf-8")
        # Also write latest pointer
        (self.ledger_dir / "latest.json").write_text(json.dumps(cert, indent=2, default=str), encoding="utf-8")
        return cert

    def list_certificates(self, limit: int = 25) -> List[Dict[str, Any]]:
        certs: List[Dict[str, Any]] = []
        if not self._ledger_dir.is_dir():
            return certs
        for fp in sorted(self._ledger_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            if fp.name == "latest.json":
                continue
            try:
                certs.append(json.loads(fp.read_text(encoding="utf-8")))
            except Exception:
                continue
            if len(certs) >= max(1, int(limit)):
                break
        return certs

    def get_certificate(self, project_fingerprint: str) -> Optional[Dict[str, Any]]:
        p = self._cert_path(project_fingerprint)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def get_latest_certificate(self) -> Optional[Dict[str, Any]]:
        p = self.ledger_dir / "latest.json"
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def verify_gate(self, project_fingerprint: str, *, max_age_hours: float = 168.0) -> Dict[str, Any]:
        cert = self.get_certificate(project_fingerprint)
        if cert is None:
            latest = self.get_latest_certificate()
            if latest and latest.get("project_fingerprint") != project_fingerprint:
                return {
                    "allowed": False,
                    "reason": "fingerprint_mismatch",
                    "message": (
                        "Project blocks/HW changed since the last FAT run. "
                        f"Expected fingerprint '{project_fingerprint}', latest certified was '{latest.get('project_fingerprint')}'. "
                        "Re-run s7_verify_run_fat before physical deployment."
                    ),
                    "expected_fingerprint": project_fingerprint,
                    "latest_certified_fingerprint": latest.get("project_fingerprint"),
                }
            return {
                "allowed": False,
                "reason": "missing_fat_certificate",
                "message": (
                    f"No FAT Verification Gate certificate found for fingerprint '{project_fingerprint}'. "
                    "Load the project with s7_verify_load_project and pass s7_verify_run_fat before physical deployment."
                ),
                "expected_fingerprint": project_fingerprint,
            }

        if not cert.get("passed") or cert.get("gate_status") != "PASS":
            return {
                "allowed": False,
                "reason": "fat_failed",
                "message": (
                    f"FAT certificate '{cert.get('certificate_id')}' status is FAIL "
                    f"({cert.get('failed_scenarios')} failed scenarios, {cert.get('blocking_audit_errors')} blocking audit errors)."
                ),
                "certificate": cert,
            }

        # Verify cryptographic SHA-256 certificate_hash binding so edited JSON cannot bypass FAT gate
        recorded_hash = str(cert.get("certificate_hash") or "").strip()
        if not recorded_hash:
            return {
                "allowed": False,
                "reason": "certificate_hash_missing",
                "message": "FAT certificate is missing its SHA-256 certificate_hash; refusing deploy gate (fail-closed).",
                "certificate": cert,
            }
        cert_body = {k: v for k, v in cert.items() if k != "certificate_hash"}
        expected_hash = compute_content_hash("fatcert", json.dumps(cert_body, sort_keys=True, default=str))
        if not hmac.compare_digest(recorded_hash, expected_hash):
            return {
                "allowed": False,
                "reason": "certificate_hash_mismatch",
                "message": "FAT certificate hash verification FAILED (possible tampering or corruption); refusing deploy gate.",
                "certificate": cert,
            }

        try:
            raw_ts = str(cert.get("issued_utc") or "").strip()
            if not raw_ts:
                raise ValueError("missing issued_utc")
            issued_dt = datetime.datetime.fromisoformat(raw_ts)
            if issued_dt.tzinfo is None:
                issued_dt = issued_dt.replace(tzinfo=datetime.timezone.utc)
            age_h = (datetime.datetime.now(datetime.timezone.utc) - issued_dt).total_seconds() / 3600.0
            if age_h > max_age_hours:
                return {
                    "allowed": False,
                    "reason": "certificate_expired",
                    "message": f"FAT certificate is {age_h:.1f}h old (limit {max_age_hours}h). Re-run s7_verify_run_fat.",
                    "certificate": cert,
                }
        except (ValueError, TypeError, OverflowError) as exc:
            return {
                "allowed": False,
                "reason": "certificate_timestamp_invalid",
                "message": f"FAT certificate timestamp is missing or invalid ({exc}); refusing deploy gate (fail-closed).",
                "certificate": cert,
            }

        return {
            "allowed": True,
            "reason": "verified",
            "message": f"FAT Verification Gate PASSED ({cert.get('certificate_id')}, {cert.get('passed_scenarios')}/{cert.get('total_scenarios')} scenarios).",
            "certificate": cert,
        }


# ---------------------------------------------------------------------------
# 3. Topological Project Builder, Auto Instance DB & Consistency Checker
# ---------------------------------------------------------------------------

MANDATORY_ERROR_AND_STARTUP_OBS: Dict[str, str] = {
    "OB100": "Warm Restart Startup OB (initializes safe states & latches on power-up)",
    "OB80": "Time / Cycle Monitoring Error OB (prevents STOP on scan overrun)",
    "OB82": "Diagnostic Interrupt OB (handles module wire-break/overrange without STOP)",
    "OB86": "Rack / Distributed I/O Station Failure OB (handles ET200M DP/PN drop without STOP)",
    "OB121": "Programming Error OB (prevents STOP on area/DB access errors & latches fault flag)",
    "OB122": "I/O Access Error OB (prevents STOP on peripheral read/write fault & latches fault flag)",
}


def generate_mandatory_ob_skeleton(ob_name: str) -> str:
    """Generates an authentic, compile-ready Siemens STEP 7 Classic AWL skeleton for mandatory OBs."""
    ob = ob_name.strip().upper()
    desc = MANDATORY_ERROR_AND_STARTUP_OBS.get(ob, "System Organization Block")
    fault_bit = {
        "OB100": ("M 250.0", "Warm_Restart_Pulse"),
        "OB80": ("M 250.1", "Fault_OB80_CycleOverrun"),
        "OB82": ("M 250.2", "Fault_OB82_ModuleDiag"),
        "OB86": ("M 250.3", "Fault_OB86_RackDPDrop"),
        "OB121": ("M 250.4", "Fault_OB121_ProgError"),
        "OB122": ("M 250.5", "Fault_OB122_IOAccessError"),
    }.get(ob, ("M 250.7", f"Event_{ob}"))
    return "\n".join([
        f'ORGANIZATION_BLOCK "{ob}"',
        f"TITLE = {desc}",
        "VERSION : 0.1",
        "VAR_TEMP",
        f"  {ob}_EV_CLASS : BYTE ;",
        f"  {ob}_FLT_ID : BYTE ;",
        f"  {ob}_PRIORITY : BYTE ;",
        f"  {ob}_OB_NUMBR : BYTE ;",
        "END_VAR",
        "BEGIN",
        "NETWORK",
        f"TITLE = Latch {fault_bit[1]} on {ob} execution",
        "      SET   ;",
        f"      S     {fault_bit[0]} ; // {fault_bit[1]}",
        "END_ORGANIZATION_BLOCK",
        "",
    ])


def parse_block_interface(block_name: str, source: str) -> Dict[str, Any]:
    """Extracts block kind, VAR_INPUT/VAR_OUTPUT/VAR_IN_OUT/VAR/STRUCT fields, and outbound calls."""
    m_udt = re.match(r"^UDT\s*(\d+)$", (block_name or "").strip().upper())
    if m_udt:
        btype, bnum = "UDT", int(m_udt.group(1))
    else:
        btype, bnum = parse_block_identifier(block_name)
    sections: Dict[str, List[Dict[str, Any]]] = {
        "VAR_INPUT": [],
        "VAR_OUTPUT": [],
        "VAR_IN_OUT": [],
        "VAR": [],
        "VAR_TEMP": [],
        "STRUCT": [],
    }
    cur_sec: Optional[str] = None
    instance_of_fb: Optional[str] = None

    for raw_line in (source or "").splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        up = line.upper()
        if btype == "DB":
            m_inst = re.match(r'^"?(FB\s*\d+)"?(?:\s|$)', up)
            if m_inst and cur_sec is None:
                instance_of_fb = re.sub(r"\s+", "", m_inst.group(1))
        if up in ("VAR_INPUT", "VAR_OUTPUT", "VAR_IN_OUT", "VAR", "VAR_TEMP", "STRUCT"):
            cur_sec = up
            continue
        if up in ("END_VAR", "END_STRUCT", "BEGIN"):
            cur_sec = None
            continue
        if cur_sec:
            m_decl = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([A-Za-z0-9_]+)\s*(?::=\s*([^;]+))?\s*;", line)
            if m_decl:
                sections[cur_sec].append({
                    "name": m_decl.group(1),
                    "data_type": m_decl.group(2).upper(),
                    "initial_value": m_decl.group(3).strip() if m_decl.group(3) else None,
                })

    # Extract outbound CALL statements (AWL `CALL FB10, DB10` / `CALL FC5` / `UC FC5` / SCL `FB10.DB10(...)`)
    calls: List[Dict[str, Any]] = []
    lines = (source or "").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].split("//", 1)[0].strip()
        m_call = re.match(
            r'^(?:CALL|UC|CC)\s+"?(FB|FC|SFB|SFC)\s*(\d+)"?(?:\s*,\s*"?(DB\s*\d+)"?)?',
            line,
            re.IGNORECASE,
        )
        if m_call:
            callee = f"{m_call.group(1).upper()}{int(m_call.group(2))}"
            inst_db = re.sub(r"\s+", "", m_call.group(3).upper()) if m_call.group(3) else None
            passed_params: List[str] = []
            # Collect AWL call parameter block `( Param := Val, ... );`
            if "(" in line or (i + 1 < len(lines) and lines[i + 1].strip().startswith("(")):
                buf = line[line.find("("):] if "(" in line else ""
                j = i + 1
                while ")" not in buf and j < len(lines):
                    buf += " " + lines[j].split("//", 1)[0].strip()
                    j += 1
                for pm in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*:=", buf):
                    passed_params.append(pm.group(1))
            calls.append({
                "callee": callee,
                "instance_db": inst_db,
                "params": passed_params,
                "line": i + 1,
            })
        else:
            # SCL style `FB10.DB10(Start := I0.0)`
            for m_scl in re.finditer(r"\b(FB\d+)\.(DB\d+)\s*\(([^)]*)\)", line, re.IGNORECASE):
                passed = re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*:=", m_scl.group(3))
                calls.append({
                    "callee": m_scl.group(1).upper(),
                    "instance_db": m_scl.group(2).upper(),
                    "params": passed,
                    "line": i + 1,
                })
        i += 1

    # Extract DB & UDT references
    udt_refs = sorted({m.group(0).upper() for m in re.finditer(r"\bUDT\s*\d+\b", source or "", re.IGNORECASE)})
    udt_refs = [re.sub(r"\s+", "", u) for u in udt_refs if re.sub(r"\s+", "", u) != f"{btype}{bnum}"]
    db_refs = sorted({
        re.sub(r"\s+", "", m.group(1).upper())
        for m in re.finditer(r"\b(DB\s*\d+)\.(?:DB[XBWD]|[A-Za-z_])", source or "", re.IGNORECASE)
    })

    return {
        "block": f"{btype}{bnum}",
        "block_type": btype,
        "block_number": bnum,
        "instance_of_fb": instance_of_fb,
        "sections": sections,
        "calls": calls,
        "udt_refs": udt_refs,
        "db_refs": db_refs,
    }


def generate_instance_db_source(db_name: str, fb_name: str, fb_interface: Dict[str, Any]) -> str:
    """Generates a STEP 7 Classic Instance DB AWL source synchronized to its parent FB interface."""
    db_canon = re.sub(r"\s+", "", db_name.strip().upper())
    fb_canon = re.sub(r"\s+", "", fb_name.strip().upper())
    sections = fb_interface.get("sections", {})
    init_assignments: List[str] = []
    for sec_key in ("VAR_INPUT", "VAR_OUTPUT", "VAR_IN_OUT", "VAR"):
        for fld in sections.get(sec_key, []):
            if fld.get("initial_value") is not None:
                init_assignments.append(f"   {fld['name']} := {fld['initial_value']};")

    lines = [
        f'DATA_BLOCK "{db_canon}"',
        f"TITLE = Auto-generated Instance DB for {fb_canon}",
        "VERSION : 0.1",
        f'  "{fb_canon}"',
        "BEGIN",
    ]
    if init_assignments:
        lines.extend(init_assignments)
    else:
        lines.append("   // Synchronized with parent FB default initial values")
    lines.append("END_DATA_BLOCK")
    lines.append("")
    return "\n".join(lines)


def build_and_check_project(
    blocks: Dict[str, str],
    *,
    symbols: Optional[List[Dict[str, Any]]] = None,
    hw_cfg: Optional[str] = None,
    auto_generate_instance_dbs: bool = True,
    require_mandatory_obs: bool = True,
) -> Dict[str, Any]:
    """
    Performs full STEP 7 Classic topological dependency resolution, automatic Instance DB generation,
    cross-block call interface consistency checking, and mandatory error/startup OB auditing.
    """
    working_blocks: Dict[str, str] = {}
    for raw_k, src in (blocks or {}).items():
        k_up = re.sub(r"\s+", "", str(raw_k).strip().upper())
        m_udt = re.match(r"^UDT(\d+)$", k_up)
        if m_udt:
            working_blocks[f"UDT{int(m_udt.group(1))}"] = str(src)
        else:
            bt, bn = parse_block_identifier(raw_k)
            working_blocks[f"{bt}{bn}"] = str(src)

    interfaces: Dict[str, Dict[str, Any]] = {
        k: parse_block_interface(k, src) for k, src in working_blocks.items()
    }

    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    generated_instance_dbs: Dict[str, str] = {}

    # 1. Inspect every CALL statement for missing callees, parameter mismatches, and Instance DB consistency
    for blk, info in list(interfaces.items()):
        for call in info["calls"]:
            callee = call["callee"]
            inst_db = call["instance_db"]
            is_stdlib = callee.startswith("SFB") or callee.startswith("SFC") or callee in ("FB41", "FC105", "FC106")
            if not is_stdlib and callee not in interfaces:
                errors.append({
                    "code": "missing_callee_block",
                    "block": blk,
                    "line": call["line"],
                    "callee": callee,
                    "message": f"Block '{blk}' calls '{callee}', which is not present in the project.",
                    "suggested_fix": f"Create/write block '{callee}' before compiling '{blk}'.",
                })
                continue

            if callee.startswith("FB") and not inst_db:
                errors.append({
                    "code": "missing_instance_db_in_call",
                    "block": blk,
                    "line": call["line"],
                    "callee": callee,
                    "message": f"Call to Function Block '{callee}' in '{blk}' requires an Instance DB (e.g., CALL {callee}, DB10).",
                    "suggested_fix": f"Provide an Instance DB in CALL {callee}, DB<n>.",
                })
            elif callee.startswith("FB") and inst_db:
                parent_iface = interfaces.get(callee)
                if inst_db not in working_blocks:
                    if auto_generate_instance_dbs and parent_iface is not None:
                        db_src = generate_instance_db_source(inst_db, callee, parent_iface)
                        working_blocks[inst_db] = db_src
                        generated_instance_dbs[inst_db] = db_src
                        interfaces[inst_db] = parse_block_interface(inst_db, db_src)
                    else:
                        errors.append({
                            "code": "missing_instance_db",
                            "block": blk,
                            "line": call["line"],
                            "callee": callee,
                            "instance_db": inst_db,
                            "message": f"Instance DB '{inst_db}' required by CALL {callee}, {inst_db} does not exist.",
                            "suggested_fix": f"Generate Instance DB '{inst_db}' for '{callee}' (or set auto_generate_instance_dbs=True).",
                        })
                else:
                    existing_fb = interfaces[inst_db].get("instance_of_fb")
                    if existing_fb and existing_fb != callee:
                        errors.append({
                            "code": "instance_db_fb_mismatch",
                            "block": blk,
                            "line": call["line"],
                            "callee": callee,
                            "instance_db": inst_db,
                            "message": f"Timestamp/Interface conflict: '{inst_db}' is an Instance DB of '{existing_fb}', not '{callee}'.",
                            "suggested_fix": f"Assign a dedicated Instance DB to '{callee}' or regenerate '{inst_db}'.",
                        })

            # Formal parameter check against declared FB/FC interface
            if callee in interfaces and call["params"]:
                c_sec = interfaces[callee]["sections"]
                declared = {
                    f["name"].lower()
                    for sec in ("VAR_INPUT", "VAR_OUTPUT", "VAR_IN_OUT")
                    for f in c_sec.get(sec, [])
                }
                if declared:
                    for p_name in call["params"]:
                        if p_name.lower() not in declared:
                            errors.append({
                                "code": "unknown_call_parameter",
                                "block": blk,
                                "line": call["line"],
                                "callee": callee,
                                "parameter": p_name,
                                "message": f"Call to '{callee}' in '{blk}' passes unknown formal parameter '{p_name}'.",
                                "suggested_fix": f"Use declared {callee} parameters: {sorted(declared)}.",
                            })

        # Check Global DB references
        for db_ref in info["db_refs"]:
            if db_ref not in working_blocks:
                errors.append({
                    "code": "missing_referenced_db",
                    "block": blk,
                    "db": db_ref,
                    "message": f"Block '{blk}' references '{db_ref}', which is not defined in the project.",
                    "suggested_fix": f"Create Data Block '{db_ref}' via s7_block_write.",
                })

    # 2. Mandatory Error & Startup OBs audit
    missing_obs = [ob for ob in MANDATORY_ERROR_AND_STARTUP_OBS if ob not in working_blocks]
    if missing_obs:
        for ob in missing_obs:
            item = {
                "code": "missing_mandatory_ob",
                "block": ob,
                "message": f"Missing {ob}: {MANDATORY_ERROR_AND_STARTUP_OBS[ob]}.",
                "suggested_fix": f"Add {ob} via s7_project_scaffold or s7_block_write to prevent unplanned CPU STOP.",
            }
            if require_mandatory_obs:
                errors.append(item)
            else:
                warnings.append(item)

    # 3. Compute strict Siemens STEP 7 topological build order:
    #    Phase 0: UDT -> Phase 1: Global DB -> Phase 2: FC/FB (leaf-first) -> Phase 3: Instance DB -> Phase 4: OB
    deps: Dict[str, set[str]] = {k: set() for k in working_blocks}
    for blk, info in interfaces.items():
        for u in info["udt_refs"]:
            if u in working_blocks and u != blk:
                deps[blk].add(u)
        for d in info["db_refs"]:
            if d in working_blocks and d != blk and interfaces[d].get("instance_of_fb") is None:
                deps[blk].add(d)
        if info["block_type"] == "DB" and info.get("instance_of_fb"):
            fb_parent = info["instance_of_fb"]
            if fb_parent in working_blocks:
                deps[blk].add(fb_parent)
        for call in info["calls"]:
            if call["callee"] in working_blocks and call["callee"] != blk:
                deps[blk].add(call["callee"])
            if call["instance_db"] and call["instance_db"] in working_blocks and call["instance_db"] != blk:
                deps[blk].add(call["instance_db"])

    phase_rank = {"UDT": 0, "DB": 1, "FC": 2, "FB": 2, "OB": 4}

    def _sort_key(b: str) -> Tuple[int, int, str]:
        inf = interfaces[b]
        r = 3 if (inf["block_type"] == "DB" and inf.get("instance_of_fb")) else phase_rank.get(inf["block_type"], 5)
        return (r, inf["block_number"], b)

    in_deg = {b: len(deps[b]) for b in working_blocks}
    rev_adj: Dict[str, List[str]] = {b: [] for b in working_blocks}
    for b, dset in deps.items():
        for d in dset:
            rev_adj[d].append(b)

    ready = sorted([b for b, deg in in_deg.items() if deg == 0], key=_sort_key)
    build_order: List[str] = []
    q = deque(ready)
    while q:
        cur = q.popleft()
        build_order.append(cur)
        newly_ready: List[str] = []
        for nxt in rev_adj[cur]:
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                newly_ready.append(nxt)
        if newly_ready:
            combined = sorted(list(q) + newly_ready, key=_sort_key)
            q = deque(combined)

    cyclic_blocks = sorted(set(working_blocks.keys()) - set(build_order))
    if cyclic_blocks:
        errors.append({
            "code": "cyclic_block_dependency",
            "blocks": cyclic_blocks,
            "message": f"Circular dependency detected among blocks: {cyclic_blocks}.",
            "suggested_fix": "Break recursive CALL cycles between FC/FB blocks.",
        })
        build_order.extend(cyclic_blocks)

    fingerprint = compute_project_fingerprint(blocks=working_blocks, symbols=symbols, hw_cfg=hw_cfg)

    return {
        "ok": len(errors) == 0,
        "valid": len(errors) == 0,
        "block_count": len(working_blocks),
        "build_order": build_order,
        "generated_instance_dbs": generated_instance_dbs,
        "missing_mandatory_obs": missing_obs,
        "errors": errors,
        "warnings": warnings,
        "project_fingerprint": fingerprint,
        "resolved_blocks": working_blocks,
    }


# ---------------------------------------------------------------------------
# 4. Schema-Aware Live DB Actual-Value Snapshot & Migration
# ---------------------------------------------------------------------------

def _s7_field_layout(fields: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """Computes authentic S7 DB byte/bit offsets for a list of field dicts."""
    layout: List[Dict[str, Any]] = []
    byte_off = 0
    bit_off = 0

    for idx, f in enumerate(fields):
        name = str(f.get("name") or f"Field_{idx}")
        dtype = str(f.get("data_type") or f.get("type") or "INT").strip().upper()
        init_val = f.get("initial_value", f.get("initial", 0))
        if dtype == "BOOL":
            layout.append({
                "name": name,
                "data_type": "BOOL",
                "byte_offset": byte_off,
                "bit_offset": bit_off,
                "size_bytes": 1,
                "initial_value": init_val,
            })
            bit_off += 1
            if bit_off == 8:
                bit_off = 0
                byte_off += 1
        else:
            if bit_off > 0:
                byte_off += 1
                bit_off = 0
            size_map = {
                "BYTE": 1,
                "CHAR": 1,
                "WORD": 2,
                "INT": 2,
                "S5TIME": 2,
                "DATE": 2,
                "DWORD": 4,
                "DINT": 4,
                "REAL": 4,
                "TIME": 4,
                "TOD": 4,
            }
            size = size_map.get(dtype, 2)
            if size >= 2 and (byte_off % 2) != 0:
                byte_off += 1
            layout.append({
                "name": name,
                "data_type": dtype,
                "byte_offset": byte_off,
                "bit_offset": None,
                "size_bytes": size,
                "initial_value": init_val,
            })
            byte_off += size

    if bit_off > 0:
        byte_off += 1
    if byte_off % 2 != 0:
        byte_off += 1
    return layout, max(2, byte_off)


def decode_db_bytes_by_schema(
    raw_bytes: bytes,
    fields: Optional[List[Dict[str, Any]]] = None,
    db_source: Optional[str] = None,
) -> Dict[str, Any]:
    """Decodes raw online S7 DB bytes into symbolic typed values using the DB field schema."""
    eff_fields = fields
    if eff_fields is None and db_source:
        _, parsed_fields, parsed_inits = _parse_data_block_source(db_source)
        eff_fields = [
            {
                "name": f["name"],
                "data_type": f["type"],
                "initial_value": parsed_inits.get(f["name"], f.get("initial")),
            }
            for f in parsed_fields
        ]
    layout, total_size = _s7_field_layout(eff_fields or [])
    buf = bytes(raw_bytes)
    values: Dict[str, Any] = {}
    for item in layout:
        off = item["byte_offset"]
        dt = item["data_type"]
        sz = item["size_bytes"]
        if off + sz > len(buf):
            values[item["name"]] = item["initial_value"]
            continue
        if dt == "BOOL":
            bit_i = int(item["bit_offset"] or 0)
            values[item["name"]] = bool((buf[off] >> bit_i) & 1)
        elif dt == "BYTE":
            values[item["name"]] = buf[off]
        elif dt == "CHAR":
            values[item["name"]] = chr(buf[off]) if 32 <= buf[off] <= 126 else buf[off]
        elif dt == "WORD":
            values[item["name"]] = struct.unpack(">H", buf[off : off + 2])[0]
        elif dt in ("INT", "S5TIME", "DATE"):
            values[item["name"]] = struct.unpack(">h", buf[off : off + 2])[0]
        elif dt == "DWORD":
            values[item["name"]] = struct.unpack(">I", buf[off : off + 4])[0]
        elif dt in ("DINT", "TIME", "TOD"):
            values[item["name"]] = struct.unpack(">i", buf[off : off + 4])[0]
        elif dt == "REAL":
            values[item["name"]] = round(struct.unpack(">f", buf[off : off + 4])[0], 6)
        else:
            values[item["name"]] = struct.unpack(">H", buf[off : off + 2])[0]
    return {
        "total_bytes": total_size,
        "raw_length": len(buf),
        "layout": layout,
        "values": values,
    }


def migrate_db_actual_values(
    *,
    db_number: int,
    online_raw_bytes: bytes,
    new_fields: Optional[List[Dict[str, Any]]] = None,
    new_db_source: Optional[str] = None,
    old_fields: Optional[List[Dict[str, Any]]] = None,
    old_db_source: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Preserves live online DB actual values when deploying an updated DB schema:
      - Unchanged layout: preserves every live field value byte-for-byte.
      - Evolved layout: migrates every field with matching (name, data_type), initializes new fields
        to their declared defaults, and reports type-changed/removed fields explicitly.
    """
    if new_fields is None and new_db_source:
        _, parsed_fields, parsed_inits = _parse_data_block_source(new_db_source)
        new_fields = [
            {
                "name": f["name"],
                "data_type": f["type"],
                "initial_value": parsed_inits.get(f["name"], f.get("initial")),
            }
            for f in parsed_fields
        ]
    if not new_fields:
        raise ValueError("new_fields or new_db_source is required for DB actual-value migration.")

    if old_fields is None:
        if old_db_source:
            _, p_old, p_inits = _parse_data_block_source(old_db_source)
            old_fields = [
                {
                    "name": f["name"],
                    "data_type": f["type"],
                    "initial_value": p_inits.get(f["name"], f.get("initial")),
                }
                for f in p_old
            ]
        else:
            old_fields = list(new_fields)

    old_decoded = decode_db_bytes_by_schema(online_raw_bytes, old_fields)
    old_types = {
        str(f.get("name")): str(f.get("data_type") or f.get("type") or "INT").strip().upper()
        for f in old_fields
    }
    old_vals = old_decoded["values"]

    merged_fields: List[Dict[str, Any]] = []
    preserved: List[Dict[str, Any]] = []
    added: List[Dict[str, Any]] = []
    type_changed: List[Dict[str, Any]] = []
    new_names: set[str] = set()

    for f in new_fields:
        name = str(f.get("name"))
        dtype = str(f.get("data_type") or f.get("type") or "INT").strip().upper()
        init_val = f.get("initial_value", f.get("initial", 0))
        new_names.add(name)

        if name in old_types:
            if old_types[name] == dtype:
                live_val = old_vals.get(name, init_val)
                merged_fields.append({"name": name, "type": dtype, "initial": live_val})
                preserved.append({"name": name, "data_type": dtype, "preserved_value": live_val})
            else:
                merged_fields.append({"name": name, "type": dtype, "initial": init_val})
                type_changed.append({
                    "name": name,
                    "old_type": old_types[name],
                    "new_type": dtype,
                    "reset_to_initial": init_val,
                })
        else:
            merged_fields.append({"name": name, "type": dtype, "initial": init_val})
            added.append({"name": name, "data_type": dtype, "initial_value": init_val})

    removed = [
        {"name": n, "old_type": t, "previous_live_value": old_vals.get(n)}
        for n, t in old_types.items()
        if n not in new_names
    ]

    mc7_bytes, mc7_meta = build_db_mc7_block(
        db_number=db_number,
        fields=merged_fields,
    )
    # Extract merged raw DB data bytes from MC7 body (starts at byte 36)
    data_len = int(mc7_meta.get("data_length_bytes", 0))
    merged_raw_bytes = mc7_bytes[36 : 36 + data_len] if data_len > 0 else b""

    return {
        "db_number": db_number,
        "preserved_count": len(preserved),
        "added_count": len(added),
        "type_changed_count": len(type_changed),
        "removed_count": len(removed),
        "preserved_fields": preserved,
        "added_fields": added,
        "type_changed_fields": type_changed,
        "removed_fields": removed,
        "merged_mc7_bytes": mc7_bytes,
        "merged_raw_bytes": merged_raw_bytes,
        "mc7_meta": mc7_meta,
    }


# ---------------------------------------------------------------------------
# 5. Transactional Commissioning Watchdog & Auto-Rollback Manager
# ---------------------------------------------------------------------------

class DeployTransactionManager:
    """Manages transactional physical PLC deployments, pre-deploy backups, watchdog monitoring, and auto-rollback."""

    def __init__(self, root_dir: Optional[Path] = None) -> None:
        self._root_dir = root_dir or (Path.home() / "Documents" / "Codex-Simatic7" / "Transactions")

    @property
    def root_dir(self) -> Path:
        self._root_dir.mkdir(parents=True, exist_ok=True)
        return self._root_dir

    def create_transaction(self, *, host: str, rack: int, slot: int, project_fingerprint: str) -> Tuple[str, Path]:
        tx_id = f"TX-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6].upper()}"
        tx_dir = self.root_dir / tx_id
        (tx_dir / "backup_mc7").mkdir(parents=True, exist_ok=True)
        (tx_dir / "db_snapshots").mkdir(parents=True, exist_ok=True)
        manifest = {
            "transaction_id": tx_id,
            "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "host": host,
            "rack": rack,
            "slot": slot,
            "project_fingerprint": project_fingerprint,
            "status": "STARTED",
            "backed_up_blocks": [],
            "newly_added_blocks": [],
            "db_snapshots": [],
        }
        (tx_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return tx_id, tx_dir

    def load_manifest(self, tx_id: str) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
        tx_dir = self.root_dir / tx_id
        mp = tx_dir / "manifest.json"
        if not mp.exists():
            return None, None
        return tx_dir, json.loads(mp.read_text(encoding="utf-8"))

    def save_manifest(self, tx_dir: Path, manifest: Dict[str, Any]) -> None:
        (tx_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")

    def save_block_backup(self, tx_dir: Path, block_id: str, mc7_bytes: bytes) -> Path:
        out = tx_dir / "backup_mc7" / f"{block_id.upper()}.mc7"
        out.write_bytes(mc7_bytes)
        return out

    def save_db_snapshot(self, tx_dir: Path, db_number: int, raw_bytes: bytes, meta: Optional[Dict[str, Any]] = None) -> Path:
        raw_path = tx_dir / "db_snapshots" / f"DB{db_number}.bin"
        raw_path.write_bytes(raw_bytes)
        if meta is not None:
            meta_path = tx_dir / "db_snapshots" / f"DB{db_number}.json"
            meta_path.write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8")
        return raw_path

    def list_transactions(self, limit: int = 20) -> List[Dict[str, Any]]:
        if not self.root_dir.exists():
            return []
        out: List[Dict[str, Any]] = []
        for p in sorted(self.root_dir.iterdir(), reverse=True):
            mp = p / "manifest.json"
            if mp.exists():
                try:
                    out.append(json.loads(mp.read_text(encoding="utf-8")))
                except Exception:
                    pass
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def evaluate_watchdog_health(
        *,
        pre_cpu_mode: str,
        pre_diag_events: List[Any],
        post_cpu_mode: str,
        post_diag_events: List[Any],
    ) -> Dict[str, Any]:
        """Determines whether post-deploy CPU state degraded into STOP, SF, or new fatal diagnostic events."""
        pre_norm = str(pre_cpu_mode or "UNKNOWN").upper()
        post_norm = str(post_cpu_mode or "UNKNOWN").upper()

        pre_decoded = decode_szl_diagnostic_buffer(pre_diag_events)
        post_decoded = decode_szl_diagnostic_buffer(post_diag_events)

        pre_sig_count = len(pre_decoded["events"])
        pre_hex_set = [e["raw_hex"] or e["event_id_hex"] for e in pre_decoded["events"]]

        # Identify newly arrived events (extra count or new head event IDs)
        new_events: List[Dict[str, Any]] = []
        if len(post_decoded["events"]) > pre_sig_count:
            new_events = post_decoded["events"][: len(post_decoded["events"]) - pre_sig_count]
        else:
            for idx, ev in enumerate(post_decoded["events"]):
                sig = ev["raw_hex"] or ev["event_id_hex"]
                if idx >= len(pre_hex_set) or sig != pre_hex_set[idx]:
                    new_events.append(ev)

        new_fatal_events = [e for e in new_events if e["is_fatal_fault"]]
        dropped_to_stop = ("RUN" in pre_norm) and ("STOP" in post_norm)
        sf_or_stop_fault = any(e["severity"] == "FATAL" for e in new_events) or ("DEFECT" in post_norm)

        triggers: List[str] = []
        if dropped_to_stop:
            triggers.append(f"CPU dropped from {pre_norm} to {post_norm} after deployment.")
        if sf_or_stop_fault:
            triggers.append("CPU diagnostic buffer logged a FATAL STOP/SF fault event after deployment.")
        if new_fatal_events:
            ids = ", ".join(f"{e['event_id_hex']} ({e['title']})" for e in new_fatal_events[:3])
            triggers.append(f"New fault event(s) detected in SZL 0x00A0: {ids}")

        healthy = len(triggers) == 0
        return {
            "healthy": healthy,
            "rollback_required": not healthy,
            "pre_cpu_mode": pre_norm,
            "post_cpu_mode": post_norm,
            "dropped_to_stop": dropped_to_stop,
            "triggers": triggers,
            "new_events": new_events,
            "post_diagnostic_summary": post_decoded,
        }

    def run_watchdog(
        self,
        *,
        read_diag_fn: Callable[[], Dict[str, Any]],
        pre_cpu_mode: str,
        pre_diag_events: List[Any],
        samples: int = 3,
        interval_sec: float = 0.25,
    ) -> Dict[str, Any]:
        """Polls CPU status & SZL 0x00A0 over multiple samples after deployment."""
        last_eval: Dict[str, Any] = {"healthy": True, "rollback_required": False, "triggers": []}
        sample_history: List[Dict[str, Any]] = []
        for idx in range(max(1, int(samples))):
            if idx > 0 and interval_sec > 0:
                time.sleep(interval_sec)
            diag = read_diag_fn()
            post_mode = str(diag.get("cpu_mode") or diag.get("mode") or "UNKNOWN")
            post_events = (
                diag.get("diagnostics_buffer")
                or diag.get("diagnostic_buffer")
                or diag.get("events")
                or []
            )
            ev = self.evaluate_watchdog_health(
                pre_cpu_mode=pre_cpu_mode,
                pre_diag_events=pre_diag_events,
                post_cpu_mode=post_mode,
                post_diag_events=post_events,
            )
            sample_history.append({
                "sample": idx + 1,
                "cpu_mode": ev["post_cpu_mode"],
                "healthy": ev["healthy"],
                "triggers": ev["triggers"],
            })
            last_eval = ev
            if ev["rollback_required"]:
                break
        last_eval["samples_checked"] = len(sample_history)
        last_eval["sample_history"] = sample_history
        return last_eval

    def execute_rollback(
        self,
        *,
        tx_id: str,
        download_block_fn: Callable[[bytes], Dict[str, Any]],
        delete_block_fn: Callable[[str, int], Dict[str, Any]],
        write_db_bytes_fn: Callable[[int, bytes], Dict[str, Any]],
        cpu_control_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Restores all pre-deploy backed-up .mc7 blocks and live DB actual values for a transaction."""
        tx_dir, manifest = self.load_manifest(tx_id)
        if tx_dir is None or manifest is None:
            return {"ok": False, "error": f"Transaction '{tx_id}' not found."}

        restored_blocks: List[str] = []
        deleted_new_blocks: List[str] = []
        restored_dbs: List[int] = []
        errors: List[str] = []

        # 1. Re-download backed-up MC7 blocks in dependency order (SDB -> DB -> FC -> FB -> OB)
        order_rank = {"SDB": 0, "DB": 1, "FC": 2, "FB": 3, "OB": 4}
        backed_up = list(manifest.get("backed_up_blocks", []))
        backed_up.sort(key=lambda b: (order_rank.get(parse_block_identifier(b)[0], 9), parse_block_identifier(b)[1]))

        for blk_id in backed_up:
            mc7_path = tx_dir / "backup_mc7" / f"{blk_id.upper()}.mc7"
            if not mc7_path.exists():
                errors.append(f"Backup MC7 file missing for {blk_id}.")
                continue
            res = download_block_fn(mc7_path.read_bytes())
            if res.get("ok"):
                restored_blocks.append(blk_id.upper())
            else:
                errors.append(f"Failed to restore {blk_id}: {res.get('error')}")

        # 2. Delete blocks that did NOT exist on the PLC prior to the failed deploy
        for blk_id in manifest.get("newly_added_blocks", []):
            bt, bn = parse_block_identifier(blk_id)
            res = delete_block_fn(bt, bn)
            if res.get("ok"):
                deleted_new_blocks.append(blk_id.upper())
            else:
                errors.append(f"Failed to delete newly added {blk_id}: {res.get('error')}")

        # 3. Restore snapshotted live DB actual values
        for db_num in manifest.get("db_snapshots", []):
            raw_path = tx_dir / "db_snapshots" / f"DB{int(db_num)}.bin"
            if raw_path.exists():
                res = write_db_bytes_fn(int(db_num), raw_path.read_bytes())
                if res.get("ok"):
                    restored_dbs.append(int(db_num))
                else:
                    errors.append(f"Failed to restore live DB{db_num} actual values: {res.get('error')}")

        # 4. If PLC was RUN before deploy and dropped to STOP, optionally request warm RUN
        cpu_restore = None
        if cpu_control_fn and "RUN" in str(manifest.get("pre_cpu_mode", "")).upper():
            cpu_restore = cpu_control_fn("run")

        manifest["status"] = "ROLLED_BACK" if not errors else "ROLLBACK_PARTIAL"
        manifest["rolled_back_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        manifest["rollback_result"] = {
            "restored_blocks": restored_blocks,
            "deleted_new_blocks": deleted_new_blocks,
            "restored_dbs": restored_dbs,
            "cpu_restore": cpu_restore,
            "errors": errors,
        }
        self.save_manifest(tx_dir, manifest)

        return {
            "ok": len(errors) == 0,
            "transaction_id": tx_id,
            "status": manifest["status"],
            "restored_blocks": restored_blocks,
            "deleted_new_blocks": deleted_new_blocks,
            "restored_dbs": restored_dbs,
            "cpu_restore": cpu_restore,
            "errors": errors,
        }


# ---------------------------------------------------------------------------
# 6. Engineering Handover Package Generator (Markdown + JSON)
# ---------------------------------------------------------------------------

def generate_handover_package(
    *,
    project_name: str,
    build_report: Dict[str, Any],
    hw_validation: Optional[Dict[str, Any]] = None,
    io_contract: Optional[Dict[str, Any]] = None,
    static_audit: Optional[Dict[str, Any]] = None,
    fat_certificate: Optional[Dict[str, Any]] = None,
    online_diff: Optional[Dict[str, Any]] = None,
    transactions: Optional[List[Dict[str, Any]]] = None,
    output_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Generates an audit-ready Siemens STEP 7 Classic commissioning & handover package (Markdown + JSON)."""
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    package = {
        "generated_utc": ts,
        "project_name": project_name,
        "project_fingerprint": build_report.get("project_fingerprint"),
        "build_report": {
            "valid": build_report.get("valid"),
            "block_count": build_report.get("block_count"),
            "build_order": build_report.get("build_order", []),
            "generated_instance_dbs": sorted((build_report.get("generated_instance_dbs") or {}).keys()),
            "missing_mandatory_obs": build_report.get("missing_mandatory_obs", []),
            "errors": build_report.get("errors", []),
            "warnings": build_report.get("warnings", []),
        },
        "hardware_validation": hw_validation,
        "io_contract": io_contract,
        "static_audit": static_audit,
        "fat_certificate": fat_certificate,
        "online_diff": online_diff,
        "transactions": transactions or [],
    }

    md_lines = [
        f"# Siemens SIMATIC STEP 7 Classic Commissioning Handover — {project_name}",
        "",
        f"- **Generated (UTC)**: `{ts}`",
        f"- **Project Fingerprint**: `{package['project_fingerprint']}`",
        f"- **Build Consistency**: `{'PASS' if build_report.get('valid') else 'FAIL'}` ({build_report.get('block_count', 0)} blocks)",
        f"- **FAT Verification Gate**: `{(fat_certificate or {}).get('gate_status', 'NOT_CERTIFIED')}`",
        "",
        "## 1. Topological Build & Dependency Order",
        f"`{' -> '.join(build_report.get('build_order', [])) or 'N/A'}`",
        "",
    ]

    if hw_validation:
        md_lines.extend([
            "## 2. Hardware Configuration & Power Budget",
            f"- **Station**: `{hw_validation.get('station_name')}` (`{hw_validation.get('plc_family')}`)",
            f"- **HW Valid**: `{hw_validation.get('valid')}` | Modules: `{hw_validation.get('module_count')}` | Distributed I/O: `{hw_validation.get('distributed_station_count', 0)}`",
            f"- **CPU Properties**: `{json.dumps(hw_validation.get('cpu_properties', {}))}`",
            f"- **Power Summary**: `{json.dumps(hw_validation.get('power_summary', {}))}`",
            "",
        ])
        io_rows = hw_validation.get("io_address_map") or []
        if io_rows:
            md_lines.extend(["| Location | Module | MLFB | Inputs | Outputs |", "|---|---|---|---|---|"])
            for row in io_rows:
                loc = row.get("location") or f"R{row.get('rack')}S{row.get('slot')}"
                md_lines.append(
                    f"| {loc} | {row.get('module')} | {row.get('mlfb')} | {row.get('input_range', '-')} | {row.get('output_range', '-')} |"
                )
            md_lines.append("")

    if io_contract:
        md_lines.extend([
            "## 3. Hardware-to-Software I/O Contract Audit",
            f"- **Valid**: `{io_contract.get('valid')}` | Checked Operands: `{io_contract.get('checked_operand_count', 0)}`",
            f"- **Errors**: `{len(io_contract.get('errors', []))}` | **Warnings**: `{len(io_contract.get('warnings', []))}`",
            "",
        ])

    if fat_certificate:
        md_lines.extend([
            "## 4. Factory Acceptance Test (FAT) Verification Certificate",
            f"- **Certificate ID**: `{fat_certificate.get('certificate_id')}`",
            f"- **Verdict**: `{fat_certificate.get('gate_status')}` ({fat_certificate.get('passed_scenarios')}/{fat_certificate.get('total_scenarios')} scenarios passed)",
            f"- **Network Coverage**: `{fat_certificate.get('coverage_pct')}%`",
            f"- **Certificate Hash**: `{fat_certificate.get('certificate_hash')}`",
            "",
        ])

    if transactions:
        md_lines.extend(["## 5. Commissioning & Rollback Audit Ledger", ""])
        for tx in transactions[:10]:
            md_lines.append(
                f"- `{tx.get('transaction_id')}` | `{tx.get('host')}` | Status: `{tx.get('status')}` | Backed up: `{tx.get('backed_up_blocks', [])}`"
            )
        md_lines.append("")

    markdown = "\n".join(md_lines)
    written_files: Dict[str, str] = {}
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^a-zA-Z0-9_\-]", "_", project_name).strip("_") or "simatic_project"
        md_path = output_dir / f"{safe_name}_handover.md"
        json_path = output_dir / f"{safe_name}_handover.json"
        md_path.write_text(markdown, encoding="utf-8")
        json_path.write_text(json.dumps(package, indent=2, default=str), encoding="utf-8")
        written_files = {"markdown_path": str(md_path), "json_path": str(json_path)}

    return {
        "ok": True,
        "project_name": project_name,
        "project_fingerprint": package["project_fingerprint"],
        "written_files": written_files,
        "markdown": markdown,
        "package": package,
    }
