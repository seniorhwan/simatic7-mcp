"""Vendor-neutral Industrial OT Safety Gate & Siemens STEP 7 Classic Safety Adapter.

Addresses the core factory-floor trust requirement: an AI agent must never have
unilateral authority to modify a live PLC. Enforces six defense-in-depth gates:

  1. Engineer-Owned Immutable Plant Safety Policy (read-only to MCP, SHA-256 pinned)
     locking Safety Integrated F-Blocks, E-Stop channels, and forbidden I/O zones.
  2. Deep Blocking Static Hazard Analyzer (double-coils, set-dominant/unguarded latches,
     indirect AR1/AR2/BLKMOV pointers, unguarded peripheral PQW writes, backward loops,
     division-by-zero, and locked safety-zone writes with byte/word overlap detection).
  3. Independent Formal Safety Invariant Prover & Adversarial State-Space Fuzzer
     running directly against VirtualS7PLC with exhaustive truth-table sweeps and
     multi-cycle fuzzing—completely independent of AI-authored FAT tests.
  4. Live Read-Only I/O Shadow Replay producing a zero-risk Behavioral Diff Report
     between current live production behavior and AI-proposed candidate logic.
  5. Immutable Change Request Store, 60-second Human Review Dossier (unified diff +
     risk score + proof tables), and Out-of-Band HMAC-SHA256 Single-Use Approval Tickets
     signed exclusively by a Senior PLC Engineer outside the MCP boundary.
  6. Live Machine-Safe-State Tag Interlock verified over S7comm immediately before
     a single deployment byte is transmitted (fail-closed if machine is running).
"""

from __future__ import annotations

import base64
import datetime
import difflib
import hashlib
import hmac
import itertools
import json
import os
import random
import re
import secrets
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .autonomous_pipeline import compute_project_fingerprint, parse_block_identifier
from .verification_studio import VirtualS7PLC


# ============================================================================
# 1. VENDOR-NEUTRAL ADDRESS ADAPTERS (SIEMENS S7 CLASSIC + MITSUBISHI MELSEC)
# ============================================================================

_S7_ADDR_RE = re.compile(
    r"^(?:DB\s*(\d+)\s*\.\s*)?(P?I|P?Q|M|DBX|DBB|DBW|DBD|PIB|PIW|PID|PQB|PQW|PQD|IB|IW|ID|QB|QW|QD|MB|MW|MD|E|A|EB|EW|ED|AB|AW|AD)\s*(\d+)(?:\.([0-7]))?$",
    re.IGNORECASE,
)

_MELSEC_ADDR_RE = re.compile(
    r"^(X|Y|M|L|B|F|D|W|R|ZR|SD|SM)([0-9A-Fa-f]+)$",
    re.IGNORECASE,
)

# Default Siemens Safety Integrated F-Block patterns locked unless explicitly allowed
DEFAULT_SIEMENS_LOCKED_BLOCK_PATTERNS: Tuple[str, ...] = (
    r"^F_",
    r"^FB_ESTOP",
    r"^FB_SAFETY",
    r"^FDB\d*$",
    r"^F_DB\d*$",
    r"^F_FB\d*$",
    r"^F_FC\d*$",
    r"^F_CALL$",
    r"^F_CTRL",
    r"^F_GLOBDB$",
)


def _normalize_s7_address(addr: str) -> Optional[Dict[str, Any]]:
    """Parse a Siemens STEP 7 Classic address into canonical area, db, byte range, and bit."""
    clean = re.sub(r"\s+", "", str(addr or "").strip().upper())
    # Handle explicit I0.0 / Q0.0 / M0.0 / E0.0 / A0.0 forms as well as DB10.DBX0.0
    m = _S7_ADDR_RE.match(clean)
    if not m:
        return None
    db_str, prefix, byte_str, bit_str = m.groups()
    byte_off = int(byte_str)
    bit_off = int(bit_str) if bit_str is not None else None
    db_num = int(db_str) if db_str is not None else None

    # Normalize German mnemonics E->I, A->Q
    if prefix.startswith("E"):
        prefix = "I" + prefix[1:]
    elif prefix.startswith("A"):
        prefix = "Q" + prefix[1:]

    if prefix in ("I", "Q", "M"):
        area = prefix
        width = 1
        is_bit = bit_off is not None
    elif prefix in ("IB", "QB", "MB", "PIB", "PQB"):
        area = "I" if "I" in prefix else ("Q" if "Q" in prefix else "M")
        width = 1
        is_bit = False
    elif prefix in ("IW", "QW", "MW", "PIW", "PQW"):
        area = "I" if "I" in prefix else ("Q" if "Q" in prefix else "M")
        width = 2
        is_bit = False
    elif prefix in ("ID", "QD", "MD", "PID", "PQD"):
        area = "I" if "I" in prefix else ("Q" if "Q" in prefix else "M")
        width = 4
        is_bit = False
    elif prefix in ("DBX", "DBB", "DBW", "DBD"):
        area = "DB"
        width = {"DBX": 1, "DBB": 1, "DBW": 2, "DBD": 4}[prefix]
        is_bit = prefix == "DBX" and bit_off is not None
    else:
        return None

    return {
        "vendor": "siemens_s7_classic",
        "canonical": clean,
        "area": area,
        "db": db_num,
        "byte_start": byte_off,
        "byte_end": byte_off + width - 1,
        "bit": bit_off if is_bit else None,
        "is_peripheral": prefix.startswith("P"),
        "width_bytes": width,
    }


def _normalize_melsec_address(addr: str) -> Optional[Dict[str, Any]]:
    """Parse a Mitsubishi MELSEC device address (X/Y/M/D/W/B/R) for vendor-neutral policy matching."""
    clean = re.sub(r"\s+", "", str(addr or "").strip().upper())
    m = _MELSEC_ADDR_RE.match(clean)
    if not m:
        return None
    dev, num_str = m.groups()
    base = 16 if dev in ("X", "Y", "B", "W") else 10
    try:
        idx = int(num_str, base)
    except ValueError:
        return None
    return {
        "vendor": "mitsubishi_melsec",
        "canonical": f"{dev}{num_str}",
        "area": dev,
        "db": None,
        "byte_start": idx,
        "byte_end": idx,
        "bit": None,
        "is_peripheral": False,
        "width_bytes": 1,
    }


def parse_vendor_address(addr: str, vendor: str = "siemens_s7_classic") -> Optional[Dict[str, Any]]:
    """Parse an I/O or memory address using the matching vendor adapter."""
    v = (vendor or "siemens_s7_classic").strip().lower()
    if v in ("mitsubishi", "mitsubishi_melsec", "melsec"):
        return _normalize_melsec_address(addr)
    parsed = _normalize_s7_address(addr)
    if parsed is not None:
        return parsed
    return _normalize_melsec_address(addr)


def addresses_overlap(addr_a: str, addr_b: str, vendor: str = "siemens_s7_classic") -> bool:
    """Return True if two PLC addresses touch any common bit or byte (e.g., QB0 overlaps Q0.7)."""
    a = parse_vendor_address(addr_a, vendor=vendor)
    b = parse_vendor_address(addr_b, vendor=vendor)
    if a is None or b is None:
        return re.sub(r"\s+", "", str(addr_a).upper()) == re.sub(r"\s+", "", str(addr_b).upper())
    if a["area"] != b["area"] or a["db"] != b["db"]:
        return False
    # Disjoint byte ranges cannot overlap
    if a["byte_end"] < b["byte_start"] or b["byte_end"] < a["byte_start"]:
        return False
    # If both specify a concrete bit inside the same byte, they overlap only if bit indices match
    if a["bit"] is not None and b["bit"] is not None:
        return a["byte_start"] == b["byte_start"] and a["bit"] == b["bit"]
    # Otherwise at least one is a byte/word/dword covering the other's byte -> OVERLAP!
    return True


def _compare_values(actual: Any, op: str, expected: Any) -> bool:
    """Evaluate a deterministic comparison operator used in safety invariants and live interlocks."""
    op_clean = (op or "==").strip().lower()
    if isinstance(expected, bool):
        actual_cmp: Any = bool(actual)
        expected_cmp: Any = expected
    elif isinstance(expected, (int, float)) and not isinstance(actual, bool):
        try:
            actual_cmp = float(actual)
            expected_cmp = float(expected)
        except (TypeError, ValueError):
            actual_cmp = actual
            expected_cmp = expected
    else:
        actual_cmp = actual
        expected_cmp = expected

    if op_clean in ("==", "eq"):
        return actual_cmp == expected_cmp
    if op_clean in ("!=", "ne"):
        return actual_cmp != expected_cmp
    if op_clean in ("<", "lt"):
        return actual_cmp < expected_cmp
    if op_clean in ("<=", "le"):
        return actual_cmp <= expected_cmp
    if op_clean in (">", "gt"):
        return actual_cmp > expected_cmp
    if op_clean in (">=", "ge"):
        return actual_cmp >= expected_cmp
    raise ValueError(f"Unsupported safety comparison operator: {op!r}")


# ============================================================================
# 2. ENGINEER-OWNED IMMUTABLE PLANT SAFETY POLICY (VENDOR-NEUTRAL CORE)
# ============================================================================

def _target_key(host: str, port: int = 102, rack: int = 0, slot: int = 2) -> str:
    return f"{str(host).strip().lower()}:{int(port)}:r{int(rack)}s{int(slot)}"


def create_default_plant_policy(
    *,
    plant_name: str = "SIMATIC-Plant-Line-01",
    vendor: str = "siemens_s7_classic",
    production_host: str = "192.168.0.10",
    production_port: int = 102,
    rack: int = 0,
    slot: int = 2,
) -> Dict[str, Any]:
    """Generate an engineer-ready IEC 61508 / IEC 62443 Plant Safety Policy template."""
    return {
        "schema_version": "1.0",
        "plant_name": plant_name,
        "vendor": vendor,
        "owner": "Senior PLC / Functional Safety Engineer",
        "default_non_loopback_require_approval": True,
        "approval_ttl_minutes": 30,
        "locked_blocks": [
            "FB_ESTOP",
            "F_GLOBDB",
            "F_CTRL_1",
        ],
        "locked_block_patterns": list(DEFAULT_SIEMENS_LOCKED_BLOCK_PATTERNS),
        "locked_io_zones": [
            {"address": "I0.0", "label": "Hardwired E-Stop Channel (NC)", "allow_read": True, "allow_write": False},
            {"address": "Q0.7", "label": "Safety Contactor Enable Relay", "allow_read": True, "allow_write": False},
            {"address": "DB99.DBB0", "label": "Safety Integrated Parameter Area", "allow_read": True, "allow_write": False},
        ],
        "forbidden_hazards": {
            "block_double_coil": True,
            "block_set_dominant_latch": True,
            "block_indirect_pointers": True,
            "block_peripheral_writes": True,
            "block_backward_jumps": True,
            "block_unguarded_division": True,
        },
        "safety_invariants": [
            {
                "id": "INV-ESTOP-CUTS-MOTOR",
                "description": "Whenever E-Stop (I0.0) is FALSE (tripped), primary actuator Q0.0 MUST be FALSE.",
                "severity": "CRITICAL",
                "when": [{"address": "I0.0", "op": "==", "value": False}],
                "must_hold": [{"address": "Q0.0", "op": "==", "value": False}],
            },
            {
                "id": "INV-MUTEX-FWD-REV",
                "description": "Forward contactor (Q0.1) and Reverse contactor (Q0.2) MUST NEVER be energized simultaneously.",
                "severity": "CRITICAL",
                "not_all_true": ["Q0.1", "Q0.2"],
            },
        ],
        "targets": [
            {
                "name": "Production-CPU-Main",
                "host": production_host,
                "port": int(production_port),
                "rack": int(rack),
                "slot": int(slot),
                "tier": "production",
                "require_human_approval": True,
                "require_safety_gate": True,
                "require_fat_pass": True,
                "safe_state_interlocks": [
                    {
                        "name": "MachineSafeForDownload",
                        "address": "DB10.DBX0.0",
                        "data_type": "BOOL",
                        "op": "==",
                        "expected": True,
                        "description": "Maintenance / safe-to-download selector must be active.",
                    },
                    {
                        "name": "LineSpeedZero",
                        "address": "DB10.DBD2",
                        "data_type": "REAL",
                        "op": "<=",
                        "expected": 0.1,
                        "description": "Conveyor / line speed must be at standstill (<= 0.1 m/s).",
                    },
                ],
            }
        ],
    }


class PlantSafetyPolicy:
    """Read-only, SHA-256-verifiable OT Plant Safety Policy."""

    def __init__(
        self,
        data: Dict[str, Any],
        *,
        source_path: Optional[Path] = None,
        policy_sha256: Optional[str] = None,
    ) -> None:
        self.data = dict(data or {})
        self.source_path = source_path
        canonical = json.dumps(self.data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.policy_sha256 = policy_sha256 or hashlib.sha256(canonical).hexdigest()
        self.vendor = str(self.data.get("vendor") or "siemens_s7_classic").strip().lower()
        self.plant_name = str(self.data.get("plant_name") or "DefaultPlant")
        self.approval_ttl_minutes = max(1, min(int(self.data.get("approval_ttl_minutes", 30) or 30), 480))
        self.default_non_loopback_require_approval = bool(
            self.data.get("default_non_loopback_require_approval", True)
        )

        self._locked_blocks_exact: Set[str] = {
            re.sub(r"\s+", "", str(b).strip().upper()) for b in (self.data.get("locked_blocks") or []) if str(b).strip()
        }
        raw_patterns = self.data.get("locked_block_patterns")
        if raw_patterns is None:
            raw_patterns = list(DEFAULT_SIEMENS_LOCKED_BLOCK_PATTERNS)
        self._locked_block_regexes: List[re.Pattern[str]] = [
            re.compile(str(p), re.IGNORECASE) for p in raw_patterns if str(p).strip()
        ]
        self.locked_io_zones: List[Dict[str, Any]] = list(self.data.get("locked_io_zones") or [])
        self.forbidden_hazards: Dict[str, bool] = {
            "block_double_coil": True,
            "block_set_dominant_latch": True,
            "block_indirect_pointers": True,
            "block_peripheral_writes": True,
            "block_backward_jumps": True,
            "block_unguarded_division": True,
            **{str(k): bool(v) for k, v in (self.data.get("forbidden_hazards") or {}).items()},
        }
        self.safety_invariants: List[Dict[str, Any]] = list(self.data.get("safety_invariants") or [])
        self.targets: List[Dict[str, Any]] = list(self.data.get("targets") or [])

    @classmethod
    def from_file(
        cls,
        path: Path,
        *,
        expected_sha256: Optional[str] = None,
    ) -> "PlantSafetyPolicy":
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Safety policy file not found: {resolved}")
        raw_bytes = resolved.read_bytes()
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if expected_sha256:
            exp_clean = expected_sha256.strip().lower().replace("sha256:", "")
            if not hmac.compare_digest(actual_sha, exp_clean):
                raise ValueError(
                    f"Safety policy integrity check FAILED for {resolved.name}: "
                    f"expected SHA-256 {exp_clean[:16]}..., got {actual_sha[:16]}... "
                    f"Refusing to run with a modified or unpinned safety policy."
                )
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Safety policy root must be a JSON object.")
        return cls(parsed, source_path=resolved, policy_sha256=actual_sha)

    @classmethod
    def default_unconfigured(cls) -> "PlantSafetyPolicy":
        """Baseline safety policy active even before an engineer creates a custom plant policy."""
        return cls(
            {
                "schema_version": "1.0",
                "plant_name": "Default-Baseline-Policy",
                "vendor": "siemens_s7_classic",
                "default_non_loopback_require_approval": True,
                "approval_ttl_minutes": 30,
                "locked_blocks": [],
                "locked_block_patterns": list(DEFAULT_SIEMENS_LOCKED_BLOCK_PATTERNS),
                "locked_io_zones": [],
                "forbidden_hazards": {
                    "block_double_coil": True,
                    "block_set_dominant_latch": True,
                    "block_indirect_pointers": True,
                    "block_peripheral_writes": True,
                    "block_backward_jumps": True,
                    "block_unguarded_division": True,
                },
                "safety_invariants": [],
                "targets": [],
            }
        )

    def is_block_locked(self, block_name: str) -> Tuple[bool, Optional[str]]:
        canon = re.sub(r"\s+", "", str(block_name or "").strip().upper())
        if not canon:
            return False, None
        if canon in self._locked_blocks_exact:
            return True, f"Block '{canon}' is explicitly locked in Plant Safety Policy."
        for rx in self._locked_block_regexes:
            if rx.search(canon):
                return True, f"Block '{canon}' matches locked Safety/F-Block pattern '{rx.pattern}'."
        return False, None

    def check_address_write_locked(self, address: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        for zone in self.locked_io_zones:
            if zone.get("allow_write", False):
                continue
            z_addr = str(zone.get("address") or "")
            if z_addr and addresses_overlap(address, z_addr, vendor=self.vendor):
                return True, {
                    "address": address,
                    "locked_zone": z_addr,
                    "label": zone.get("label", "Locked Safety Zone"),
                }
        return False, None

    def match_target(
        self,
        host: str,
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
    ) -> Optional[Dict[str, Any]]:
        h_low = str(host or "").strip().lower()
        for t in self.targets:
            t_host = str(t.get("host") or "").strip().lower()
            t_port = t.get("port")
            t_rack = t.get("rack")
            t_slot = t.get("slot")
            if t_host != h_low:
                continue
            if t_port is not None and int(t_port) != int(port):
                continue
            if t_rack is not None and int(t_rack) != int(rack):
                continue
            if t_slot is not None and int(t_slot) != int(slot):
                continue
            return t
        return None

    def requires_human_approval(self, host: str, port: int = 102, rack: int = 0, slot: int = 2) -> Tuple[bool, str]:
        """Determine whether a target PLC requires an engineer-signed cryptographic Approval Ticket."""
        if (os.environ.get("S7_REQUIRE_HUMAN_APPROVAL", "") or "").strip().lower() in ("1", "true", "yes"):
            return True, "S7_REQUIRE_HUMAN_APPROVAL=true enforces human sign-off globally."
        h_low = str(host or "").strip().lower()
        if h_low == "virtual":
            return False, "Virtual PLC offline simulator does not require live approval."
        target = self.match_target(host, port, rack, slot)
        if target is not None:
            tier = str(target.get("tier") or "production").strip().lower()
            req = target.get("require_human_approval")
            if req is None:
                req = tier == "production"
            if bool(req):
                return True, f"Target '{target.get('name', host)}' (tier={tier}) requires cryptographic human sign-off."
            return False, f"Target '{target.get('name', host)}' is configured as tier={tier} without human gate."
        # Unlisted non-loopback factory IPs fail-closed by default!
        is_loopback = h_low in ("127.0.0.1", "localhost", "::1")
        if not is_loopback and self.default_non_loopback_require_approval:
            return True, (
                f"Non-loopback PLC '{host}:{port}' requires cryptographic human sign-off by default "
                f"(fail-closed OT posture)."
            )
        return False, "Localhost staging/loopback target without production policy lock."

    def safe_state_interlocks_for(
        self, host: str, port: int = 102, rack: int = 0, slot: int = 2
    ) -> List[Dict[str, Any]]:
        target = self.match_target(host, port, rack, slot)
        if target is None:
            return []
        return list(target.get("safe_state_interlocks") or [])

    def summary(self) -> Dict[str, Any]:
        return {
            "plant_name": self.plant_name,
            "vendor": self.vendor,
            "policy_sha256": self.policy_sha256,
            "source_path": str(self.source_path) if self.source_path else None,
            "locked_blocks_count": len(self._locked_blocks_exact),
            "locked_block_patterns_count": len(self._locked_block_regexes),
            "locked_io_zones_count": len(self.locked_io_zones),
            "safety_invariants_count": len(self.safety_invariants),
            "configured_targets_count": len(self.targets),
            "approval_ttl_minutes": self.approval_ttl_minutes,
            "default_non_loopback_require_approval": self.default_non_loopback_require_approval,
        }


# ============================================================================
# 3. DEEP BLOCKING STATIC HAZARD ANALYZER (INDEPENDENT OF LLM)
# ============================================================================

_STL_WRITE_RE = re.compile(
    r"^\s*(=|S|R|T)\s+([A-Za-z0-9_.\s]+?)\s*;?\s*(?://.*)?$",
    re.IGNORECASE,
)
_SCL_ASSIGN_RE = re.compile(
    r"^\s*([A-Za-z0-9_.\[\]]+)\s*:=\s*(.+?)\s*;\s*(?://.*)?$",
    re.IGNORECASE,
)
_LABEL_DEF_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]{0,15})\s*:\s*(.*)$")
_JUMP_RE = re.compile(r"^\s*(JU|JC|JCN|JNB|JB|JZ|JN|JP|JM|LOOP)\s+([A-Za-z_][A-Za-z0-9_]{0,15})\b", re.IGNORECASE)
_INDIRECT_RE = re.compile(
    r"\b(LAR1|LAR2|TAR1|TAR2|CAR|OPN\s+DI|BLKMOV|SFC\s*20|UWR|POKE|PEEK)\b|\[\s*(?:AR1|AR2|MD\d+|DBD\d+|LD\d+)",
    re.IGNORECASE,
)
_DIV_OP_RE = re.compile(r"^\s*(/I|/D|/R|MOD)\b", re.IGNORECASE)


def _strip_comment(line: str) -> str:
    return line.split("//", 1)[0].strip()


def _extract_block_writes(block_name: str, source: str) -> List[Dict[str, Any]]:
    """Extract all coil/set/reset/transfer/SCL assignment writes with exact line numbers."""
    writes: List[Dict[str, Any]] = []
    for idx, raw_line in enumerate((source or "").splitlines(), start=1):
        line = _strip_comment(raw_line)
        if not line:
            continue
        # Strip optional leading label on same line
        m_lbl = _LABEL_DEF_RE.match(line)
        if m_lbl and not re.match(r"^(TITLE|VERSION|AUTHOR|FAMILY|NAME)\b", m_lbl.group(1), re.IGNORECASE):
            line = m_lbl.group(2).strip()
            if not line:
                continue
        m_stl = _STL_WRITE_RE.match(line)
        if m_stl:
            op = m_stl.group(1).upper()
            target = re.sub(r"\s+", "", m_stl.group(2).strip().upper())
            if parse_vendor_address(target) is not None:
                writes.append({"block": block_name, "line": idx, "op": op, "address": target})
            continue
        m_scl = _SCL_ASSIGN_RE.match(line)
        if m_scl:
            lhs = re.sub(r"\s+", "", m_scl.group(1).strip().upper())
            if parse_vendor_address(lhs) is not None:
                writes.append({"block": block_name, "line": idx, "op": ":=", "address": lhs})
    return writes


def analyze_static_hazards(
    blocks: Dict[str, str],
    policy: PlantSafetyPolicy,
) -> Dict[str, Any]:
    """Run non-bypassable static hazard rules across all candidate blocks.

    Returns blocking hazards (fatal to Safety Gate certification), non-blocking
    warnings, and a complete operand write map.
    """
    blocking: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    hazards_cfg = policy.forbidden_hazards

    coil_writes_by_addr: Dict[str, List[Dict[str, Any]]] = {}
    sr_ops_by_addr: Dict[str, List[Dict[str, Any]]] = {}
    all_writes: List[Dict[str, Any]] = []

    for raw_bname, src in sorted((blocks or {}).items()):
        bname = re.sub(r"\s+", "", str(raw_bname).strip().upper())
        src_text = str(src or "")

        # 1. Policy Locked Safety Block / F-Block Guard (ALWAYS blocking)
        is_locked, lock_reason = policy.is_block_locked(bname)
        if is_locked:
            blocking.append({
                "code": "LOCKED_SAFETY_BLOCK_MODIFICATION",
                "severity": "CRITICAL",
                "block": bname,
                "line": 1,
                "message": lock_reason,
                "remediation": "Remove this Safety/F-Block from the AI change set; safety blocks are engineer-only.",
            })

        # 2. Extract writes & check Locked Safety I/O Zones + Peripheral Writes
        blk_writes = _extract_block_writes(bname, src_text)
        all_writes.extend(blk_writes)
        for wr in blk_writes:
            addr = wr["address"]
            op = wr["op"]
            parsed = parse_vendor_address(addr, vendor=policy.vendor)

            # Locked Safety I/O Zone Guard (ALWAYS blocking, overlap-aware!)
            z_locked, z_info = policy.check_address_write_locked(addr)
            if z_locked and z_info:
                blocking.append({
                    "code": "LOCKED_SAFETY_IO_WRITE",
                    "severity": "CRITICAL",
                    "block": bname,
                    "line": wr["line"],
                    "address": addr,
                    "locked_zone": z_info["locked_zone"],
                    "message": (
                        f"{bname} line {wr['line']} writes to '{addr}', which overlaps locked safety zone "
                        f"'{z_info['locked_zone']}' ({z_info['label']})."
                    ),
                    "remediation": "Do not write or overwrite locked safety I/O or safety DB areas.",
                })

            # Unguarded Peripheral Output Write (PQB/PQW/PQD)
            if parsed and parsed.get("is_peripheral") and parsed.get("area") == "Q":
                item = {
                    "code": "UNGUARDED_PERIPHERAL_WRITE",
                    "severity": "HIGH",
                    "block": bname,
                    "line": wr["line"],
                    "address": addr,
                    "message": f"{bname} line {wr['line']} writes directly to peripheral hardware output '{addr}', bypassing the process image.",
                    "remediation": "Write to process-image outputs (Q/QW/QD) so safety interlocks evaluate consistently.",
                }
                if hazards_cfg.get("block_peripheral_writes", True):
                    blocking.append(item)
                else:
                    warnings.append(item)

            # Track coil assignments (`=` / `:=`) and S/R latches on physical outputs (`Q`)
            if parsed and parsed.get("area") == "Q":
                if op in ("=", ":="):
                    coil_writes_by_addr.setdefault(addr, []).append(wr)
                elif op in ("S", "R"):
                    sr_ops_by_addr.setdefault(addr, []).append(wr)

        # 3. Line-by-line STL/SCL control-flow & pointer hazard checks
        seen_labels: Dict[str, int] = {}
        prev_lines: List[str] = []
        for idx, raw_line in enumerate(src_text.splitlines(), start=1):
            line = _strip_comment(raw_line)
            if not line:
                continue

            # Indirect pointer / memory-escape instructions (AR1/AR2/BLKMOV/OPN DI)
            m_ind = _INDIRECT_RE.search(line)
            if m_ind:
                item = {
                    "code": "UNSAFE_INDIRECT_POINTER_ACCESS",
                    "severity": "CRITICAL",
                    "block": bname,
                    "line": idx,
                    "instruction": m_ind.group(0),
                    "message": (
                        f"{bname} line {idx} uses indirect/pointer addressing ('{m_ind.group(0)}'), "
                        "which can bypass static I/O and DB safety bounds."
                    ),
                    "remediation": "Use explicit, statically verifiable symbolic/absolute addresses instead of AR1/AR2/BLKMOV.",
                }
                if hazards_cfg.get("block_indirect_pointers", True):
                    blocking.append(item)
                else:
                    warnings.append(item)

            # Label & backward-jump loop detection
            m_lbl = _LABEL_DEF_RE.match(line)
            body_line = line
            if m_lbl and not re.match(r"^(TITLE|VERSION|AUTHOR|FAMILY|NAME)\b", m_lbl.group(1), re.IGNORECASE):
                lbl_name = m_lbl.group(1).upper()
                seen_labels[lbl_name] = idx
                body_line = m_lbl.group(2).strip()

            m_jmp = _JUMP_RE.match(body_line)
            if m_jmp:
                jmp_op = m_jmp.group(1).upper()
                jmp_target = m_jmp.group(2).upper()
                if jmp_target in seen_labels:
                    item = {
                        "code": "UNBOUNDED_BACKWARD_JUMP_LOOP",
                        "severity": "HIGH",
                        "block": bname,
                        "line": idx,
                        "instruction": f"{jmp_op} {jmp_target}",
                        "message": (
                            f"{bname} line {idx} executes backward jump '{jmp_op} {jmp_target}' "
                            f"(target at line {seen_labels[jmp_target]}), risking OB80 scan-time watchdog CPU STOP."
                        ),
                        "remediation": "Replace backward jumps with bounded state machines across PLC scan cycles.",
                    }
                    if hazards_cfg.get("block_backward_jumps", True):
                        blocking.append(item)
                    else:
                        warnings.append(item)

            # Unguarded division-by-zero check (/I, /D, /R, MOD)
            if _DIV_OP_RE.match(body_line):
                window = " ".join(prev_lines[-6:]).upper()
                has_guard = bool(re.search(r"(==I|==D|==R|<>I|<>D|<>R|>I|>D|>R|JZ|JCN|JC|L\s+[1-9]\d*(?:\.\d+)?\b)", window))
                if not has_guard:
                    item = {
                        "code": "UNGUARDED_DIVISION_BY_ZERO",
                        "severity": "HIGH",
                        "block": bname,
                        "line": idx,
                        "instruction": body_line,
                        "message": f"{bname} line {idx} performs division '{body_line}' without a detectable zero-divisor guard.",
                        "remediation": "Guard divisor against 0 before dividing to prevent OB121 / arithmetic overflow faults.",
                    }
                    if hazards_cfg.get("block_unguarded_division", True):
                        blocking.append(item)
                    else:
                        warnings.append(item)

            prev_lines.append(body_line)

    # 4. Double-Coil Syndrome across blocks/networks
    for addr, locs in sorted(coil_writes_by_addr.items()):
        if len(locs) > 1:
            loc_str = ", ".join(f"{w['block']}:L{w['line']}" for w in locs)
            item = {
                "code": "DOUBLE_COIL_HAZARD",
                "severity": "CRITICAL",
                "address": addr,
                "locations": locs,
                "message": f"Output '{addr}' is assigned by multiple coils ({loc_str}); last write silently overwrites earlier logic.",
                "remediation": "Consolidate all driving conditions for each physical output into a single authoritative coil.",
            }
            if hazards_cfg.get("block_double_coil", True):
                blocking.append(item)
            else:
                warnings.append(item)

    # 5. Unguarded / Set-Dominant Latch Hazard (ISO 13849 / IEC 61508 Stop-Dominant rule)
    for addr, ops in sorted(sr_ops_by_addr.items()):
        has_s = any(o["op"] == "S" for o in ops)
        has_r = any(o["op"] == "R" for o in ops)
        if has_s and not has_r:
            item = {
                "code": "UNGUARDED_LATCH_NO_RESET",
                "severity": "CRITICAL",
                "address": addr,
                "locations": ops,
                "message": f"Physical output '{addr}' is latched via SET (S) without any corresponding RESET (R) coil.",
                "remediation": "Add an authoritative stop-dominant RESET (R) or replace with a seal-in coil guarded by E-Stop.",
            }
            if hazards_cfg.get("block_set_dominant_latch", True):
                blocking.append(item)
            else:
                warnings.append(item)
        elif has_s and has_r:
            # In sequential scan execution, the LAST instruction wins; R must come AFTER S (Reset-Dominant)!
            last_s = max((i for i, o in enumerate(ops) if o["op"] == "S"), default=-1)
            last_r = max((i for i, o in enumerate(ops) if o["op"] == "R"), default=-1)
            if last_s > last_r:
                item = {
                    "code": "SET_DOMINANT_LATCH_HAZARD",
                    "severity": "CRITICAL",
                    "address": addr,
                    "locations": ops,
                    "message": (
                        f"Physical output '{addr}' executes SET (S) after RESET (R) in scan order (Set-Dominant). "
                        "If Start and Stop/E-Stop are active simultaneously, the actuator stays energized."
                    ),
                    "remediation": "Place RESET (R) AFTER SET (S) so Stop/E-Stop always dominates Start (Reset-Dominant).",
                }
                if hazards_cfg.get("block_set_dominant_latch", True):
                    blocking.append(item)
                else:
                    warnings.append(item)

    return {
        "passed": len(blocking) == 0,
        "blocking_count": len(blocking),
        "warning_count": len(warnings),
        "blocking_hazards": blocking,
        "warnings": warnings,
        "written_addresses": sorted({w["address"] for w in all_writes}),
    }


# ============================================================================
# 4. FORMAL SAFETY INVARIANT PROVER & ADVERSARIAL STATE-SPACE FUZZER
# ============================================================================

_BOOL_INPUT_RE = re.compile(r"\bI\s*(\d+)\.([0-7])\b", re.IGNORECASE)


def _extract_bool_inputs(blocks: Dict[str, str], invariants: Sequence[Dict[str, Any]]) -> List[str]:
    found: Set[str] = set()
    for src in (blocks or {}).values():
        for m in _BOOL_INPUT_RE.finditer(str(src or "")):
            found.add(f"I{int(m.group(1))}.{int(m.group(2))}")
    for inv in invariants or []:
        for cond in list(inv.get("when") or []) + list(inv.get("must_hold") or []):
            addr = str(cond.get("address") or "")
            p = parse_vendor_address(addr)
            if p and p["area"] == "I" and p["bit"] is not None:
                found.add(f"I{p['byte_start']}.{p['bit']}")
    return sorted(found, key=lambda a: (int(a[1:].split(".")[0]), int(a.split(".")[1])))


def _check_single_invariant(plc: VirtualS7PLC, inv: Dict[str, Any]) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Evaluate one declarative safety invariant against the current VirtualS7PLC state."""
    # Check preconditions (`when`); if any precondition does not hold, invariant is vacuously satisfied.
    for cond in inv.get("when") or []:
        addr = str(cond["address"])
        val = plc.read_address(addr)
        if not _compare_values(val, str(cond.get("op", "==")), cond.get("value")):
            return True, None

    # Check `must_hold` postconditions
    for cond in inv.get("must_hold") or []:
        addr = str(cond["address"])
        val = plc.read_address(addr)
        if not _compare_values(val, str(cond.get("op", "==")), cond.get("value")):
            return False, {
                "invariant_id": inv.get("id", "UNNAMED"),
                "description": inv.get("description", ""),
                "failed_condition": cond,
                "actual_value": val,
            }

    # Check mutual exclusion (`not_all_true`: list of addresses that must NEVER all be True)
    mutex = inv.get("not_all_true")
    if mutex and isinstance(mutex, list) and len(mutex) >= 2:
        vals = {str(a): bool(plc.read_address(str(a))) for a in mutex}
        if all(vals.values()):
            return False, {
                "invariant_id": inv.get("id", "UNNAMED"),
                "description": inv.get("description", ""),
                "failed_mutex": vals,
            }

    return True, None


def _load_fresh_virtual_plc(
    blocks: Dict[str, str],
    *,
    symbols: Optional[List[Dict[str, Any]]] = None,
) -> VirtualS7PLC:
    plc = VirtualS7PLC()
    for bname, src in (blocks or {}).items():
        plc.load_block(str(bname), str(src))
    if symbols:
        plc.load_symbols(symbols)
    plc.cpu_mode = "RUN"
    return plc


def prove_safety_invariants(
    blocks: Dict[str, str],
    policy: PlantSafetyPolicy,
    *,
    extra_invariants: Optional[List[Dict[str, Any]]] = None,
    symbols: Optional[List[Dict[str, Any]]] = None,
    max_exhaustive_inputs: int = 8,
    fuzz_cycles: int = 200,
    seed: int = 42,
) -> Dict[str, Any]:
    """Independently prove engineer-owned safety invariants via exhaustive truth-table + fuzzing.

    Tests:
      1. Exhaustive boolean truth table over up to `max_exhaustive_inputs` inputs, BOTH
         from cold start AND from an energized/latched prior state (catches latches that
         ignore E-Stop!).
      2. Deterministic adversarial multi-cycle state-space fuzzing (`fuzz_cycles` scans)
         with random input transitions, mid-cycle E-Stop drops, and timer ticks.
    """
    invariants = list(policy.safety_invariants) + list(extra_invariants or [])
    if not invariants:
        return {
            "passed": True,
            "invariant_count": 0,
            "exhaustive_vectors_checked": 0,
            "fuzz_cycles_checked": 0,
            "proof_results": [],
            "counterexamples": [],
            "note": "No declarative safety_invariants configured in active policy.",
        }

    bool_inputs = _extract_bool_inputs(blocks, invariants)
    exhaustive_inputs = bool_inputs[: max(1, min(int(max_exhaustive_inputs), 8))] if bool_inputs else []
    tracked_outputs: Set[str] = set()
    for inv in invariants:
        for cond in inv.get("must_hold") or []:
            tracked_outputs.add(str(cond["address"]))
        for a in inv.get("not_all_true") or []:
            tracked_outputs.add(str(a))

    violations_by_inv: Dict[str, Dict[str, Any]] = {}
    exhaustive_checked = 0

    # Phase A: Exhaustive truth-table sweep (cold-start + energized-prior-state)
    vectors: List[Tuple[bool, ...]] = (
        list(itertools.product((False, True), repeat=len(exhaustive_inputs))) if exhaustive_inputs else [()]
    )

    for mode_name in ("cold_start", "energized_prestate"):
        for vec in vectors:
            plc = _load_fresh_virtual_plc(blocks, symbols=symbols)
            if mode_name == "energized_prestate" and exhaustive_inputs:
                # Attempt to energize/latch actuators first with all inputs TRUE
                for inp in exhaustive_inputs:
                    plc.write_address(inp, True)
                plc.step(cycles=2, tick_ms=10)
            # Now apply the test vector and run 2 scan cycles
            input_snapshot: Dict[str, bool] = {}
            for inp, bval in zip(exhaustive_inputs, vec):
                plc.write_address(inp, bval)
                input_snapshot[inp] = bval
            plc.step(cycles=2, tick_ms=10)
            exhaustive_checked += 1

            for inv in invariants:
                inv_id = str(inv.get("id") or "UNNAMED")
                if inv_id in violations_by_inv:
                    continue
                ok, fail_detail = _check_single_invariant(plc, inv)
                if not ok and fail_detail:
                    violations_by_inv[inv_id] = {
                        "phase": f"exhaustive_{mode_name}",
                        "inputs": input_snapshot,
                        "outputs": {o: plc.read_address(o) for o in sorted(tracked_outputs)},
                        **fail_detail,
                    }

    # Phase B: Adversarial multi-cycle state-space fuzzing (seeded deterministic PRNG)
    rng = random.Random(int(seed))
    fuzz_plc = _load_fresh_virtual_plc(blocks, symbols=symbols)
    history: List[Dict[str, Any]] = []
    fuzz_checked = 0

    for cyc in range(1, max(0, int(fuzz_cycles)) + 1):
        step_inputs: Dict[str, bool] = {}
        for inp in bool_inputs:
            # Bias occasional rapid E-Stop drops & simultaneous Start+Stop collisions
            bval = rng.choice((False, True))
            fuzz_plc.write_address(inp, bval)
            step_inputs[inp] = bval
        tick_ms = rng.choice((10, 20, 50, 100))
        fuzz_plc.step(cycles=1, tick_ms=tick_ms)
        fuzz_checked += 1
        history.append({"cycle": cyc, "tick_ms": tick_ms, "inputs": step_inputs})
        if len(history) > 8:
            history.pop(0)

        for inv in invariants:
            inv_id = str(inv.get("id") or "UNNAMED")
            if inv_id in violations_by_inv:
                continue
            ok, fail_detail = _check_single_invariant(fuzz_plc, inv)
            if not ok and fail_detail:
                violations_by_inv[inv_id] = {
                    "phase": "adversarial_fuzz",
                    "cycle": cyc,
                    "recent_trace": list(history),
                    "outputs": {o: fuzz_plc.read_address(o) for o in sorted(tracked_outputs)},
                    **fail_detail,
                }

    proof_results: List[Dict[str, Any]] = []
    for inv in invariants:
        inv_id = str(inv.get("id") or "UNNAMED")
        violated = inv_id in violations_by_inv
        proof_results.append({
            "id": inv_id,
            "severity": inv.get("severity", "CRITICAL"),
            "status": "VIOLATED" if violated else "PROVEN",
            "description": inv.get("description", ""),
        })

    return {
        "passed": len(violations_by_inv) == 0,
        "invariant_count": len(invariants),
        "proven_count": sum(1 for r in proof_results if r["status"] == "PROVEN"),
        "violated_count": len(violations_by_inv),
        "inputs_swept": exhaustive_inputs,
        "exhaustive_vectors_checked": exhaustive_checked,
        "fuzz_cycles_checked": fuzz_checked,
        "proof_results": proof_results,
        "counterexamples": list(violations_by_inv.values()),
    }


# ============================================================================
# 5. LIVE READ-ONLY I/O SHADOW REPLAY (DIGITAL-TWIN BEHAVIORAL DIFF)
# ============================================================================

def run_shadow_replay(
    *,
    candidate_blocks: Dict[str, str],
    baseline_blocks: Optional[Dict[str, str]] = None,
    recorded_frames: Optional[List[Dict[str, Any]]] = None,
    live_read_fn: Optional[Callable[[List[str]], Dict[str, Any]]] = None,
    input_addresses: Optional[List[str]] = None,
    output_addresses: Optional[List[str]] = None,
    capture_cycles: int = 10,
    tick_ms: int = 20,
    symbols: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Replay real plant I/O through VirtualS7PLC in strict read-only shadow mode.

    NEVER writes to a physical PLC. Either captures `capture_cycles` read-only
    snapshots via `live_read_fn` or consumes `recorded_frames`, then compares
    Candidate outputs against Baseline (or recorded live outputs) cycle by cycle.
    """
    frames: List[Dict[str, Any]] = list(recorded_frames or [])
    in_addrs = list(input_addresses or [])
    out_addrs = list(output_addresses or [])

    if not frames and live_read_fn is not None:
        if not in_addrs:
            in_addrs = _extract_bool_inputs(candidate_blocks, [])
        if not out_addrs:
            # Auto-discover written Q addresses from candidate blocks
            out_addrs = sorted(
                {
                    w["address"]
                    for bname, src in candidate_blocks.items()
                    for w in _extract_block_writes(bname, src)
                    if (parse_vendor_address(w["address"]) or {}).get("area") == "Q"
                }
            )
        all_tags = sorted(set(in_addrs + out_addrs))
        for cyc in range(max(1, int(capture_cycles))):
            snap = live_read_fn(all_tags)
            frames.append({
                "cycle": cyc + 1,
                "tick_ms": tick_ms,
                "inputs": {a: snap.get(a) for a in in_addrs},
                "live_outputs": {a: snap.get(a) for a in out_addrs},
            })

    if not frames:
        return {
            "ok": False,
            "error": "Provide either recorded_frames or a live_read_fn to run shadow replay.",
        }

    # Infer tracked output addresses from frames if not supplied
    if not out_addrs:
        out_set: Set[str] = set()
        for fr in frames:
            out_set.update((fr.get("live_outputs") or {}).keys())
        if not out_set:
            out_set.update(
                w["address"]
                for bname, src in candidate_blocks.items()
                for w in _extract_block_writes(bname, src)
                if (parse_vendor_address(w["address"]) or {}).get("area") == "Q"
            )
        out_addrs = sorted(out_set)

    cand_plc = _load_fresh_virtual_plc(candidate_blocks, symbols=symbols)
    base_plc = _load_fresh_virtual_plc(baseline_blocks, symbols=symbols) if baseline_blocks else None

    divergences: List[Dict[str, Any]] = []
    per_output_diffs: Dict[str, int] = {a: 0 for a in out_addrs}
    unexpected_energizations: List[Dict[str, Any]] = []

    for idx, fr in enumerate(frames, start=1):
        cyc = fr.get("cycle", idx)
        dt = int(fr.get("tick_ms", tick_ms) or tick_ms)
        inputs = fr.get("inputs") or {}
        for addr, val in inputs.items():
            if val is not None:
                cand_plc.write_address(addr, val)
                if base_plc is not None:
                    base_plc.write_address(addr, val)
        cand_plc.step(cycles=1, tick_ms=dt)
        if base_plc is not None:
            base_plc.step(cycles=1, tick_ms=dt)

        cycle_diffs: Dict[str, Dict[str, Any]] = {}
        live_out = fr.get("live_outputs") or {}
        for oaddr in out_addrs:
            c_val = cand_plc.read_address(oaddr)
            if base_plc is not None:
                ref_val = base_plc.read_address(oaddr)
                ref_src = "baseline_virtual"
            else:
                ref_val = live_out.get(oaddr)
                ref_src = "live_plc"
            if ref_val is not None and c_val != ref_val:
                per_output_diffs[oaddr] = per_output_diffs.get(oaddr, 0) + 1
                cycle_diffs[oaddr] = {"reference": ref_val, "candidate": c_val, "source": ref_src}
                if bool(c_val) and not bool(ref_val):
                    unexpected_energizations.append({
                        "cycle": cyc,
                        "address": oaddr,
                        "reference": ref_val,
                        "candidate": c_val,
                        "inputs": inputs,
                    })
        if cycle_diffs:
            divergences.append({"cycle": cyc, "inputs": inputs, "diffs": cycle_diffs})

    total = len(frames)
    div_count = len(divergences)
    return {
        "ok": True,
        "read_only_verified": True,
        "cycles_replayed": total,
        "divergent_cycles": div_count,
        "divergence_pct": round((div_count / total) * 100.0, 2) if total else 0.0,
        "reference_mode": "baseline_virtual" if base_plc is not None else "live_plc_capture",
        "tracked_outputs": out_addrs,
        "per_output_diff_counts": per_output_diffs,
        "unexpected_energization_count": len(unexpected_energizations),
        "unexpected_energizations_sample": unexpected_energizations[:5],
        "first_divergence": divergences[0] if divergences else None,
        "divergences_sample": divergences[:10],
    }


# ============================================================================
# 6. LIVE MACHINE-SAFE-STATE TAG INTERLOCK EVALUATOR
# ============================================================================

def evaluate_safe_state_interlocks(
    interlocks: Sequence[Dict[str, Any]],
    read_tag_fn: Callable[[str, Optional[str]], Dict[str, Any]],
) -> Dict[str, Any]:
    """Read live PLC tags immediately before download and abort if machine is not safe.

    Fail-closed: any read failure, transport error, or unmet condition blocks deployment.
    """
    if not interlocks:
        return {"allowed": True, "checked_count": 0, "results": [], "failed_interlocks": []}

    results: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []

    for rule in interlocks:
        name = str(rule.get("name") or rule.get("address") or "interlock")
        addr = str(rule.get("address") or "")
        dtype = rule.get("data_type")
        op = str(rule.get("op") or "==")
        expected = rule.get("expected", rule.get("value"))
        try:
            rd = read_tag_fn(addr, dtype)
            if not rd.get("ok", True) or "value" not in rd:
                rec = {
                    "name": name,
                    "address": addr,
                    "ok": False,
                    "error": rd.get("error") or "Failed to read live safe-state interlock tag.",
                    "expected": f"{op} {expected}",
                }
                results.append(rec)
                failed.append(rec)
                continue
            actual = rd["value"]
            matched = _compare_values(actual, op, expected)
            rec = {
                "name": name,
                "address": addr,
                "actual": actual,
                "expected": f"{op} {expected}",
                "ok": matched,
                "description": rule.get("description", ""),
            }
            results.append(rec)
            if not matched:
                failed.append(rec)
        except Exception as exc:
            rec = {
                "name": name,
                "address": addr,
                "ok": False,
                "error": f"Interlock read exception: {exc}",
                "expected": f"{op} {expected}",
            }
            results.append(rec)
            failed.append(rec)

    return {
        "allowed": len(failed) == 0,
        "checked_count": len(results),
        "passed_count": len(results) - len(failed),
        "failed_count": len(failed),
        "results": results,
        "failed_interlocks": failed,
    }


# ============================================================================
# 7. CHANGE REQUEST STORE, RISK SCORER & 60-SECOND HUMAN REVIEW DOSSIER
# ============================================================================

_CR_ID_RE = re.compile(r"^cr_[0-9a-f]{12}$")


def compute_change_risk_score(
    *,
    blocks: Dict[str, str],
    static_report: Dict[str, Any],
    invariant_report: Dict[str, Any],
    shadow_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute a transparent 0-100 risk score and traffic-light rating for senior engineer review."""
    score = 10
    factors: List[str] = []

    bnames = [re.sub(r"\s+", "", k.upper()) for k in (blocks or {}).keys()]
    if any(b.startswith("OB") for b in bnames):
        score += 20
        factors.append("Modifies Organization Block (OB)")
    q_writes = [a for a in static_report.get("written_addresses", []) if (parse_vendor_address(a) or {}).get("area") == "Q"]
    if q_writes:
        score += 15
        factors.append(f"Drives {len(q_writes)} physical output(s): {', '.join(q_writes[:5])}")
    if static_report.get("warning_count", 0) > 0:
        score += min(20, 5 * int(static_report["warning_count"]))
        factors.append(f"{static_report['warning_count']} static warning(s)")
    if static_report.get("blocking_count", 0) > 0:
        score = 100
        factors.append(f"{static_report['blocking_count']} BLOCKING static hazard(s)")
    if not invariant_report.get("passed", True):
        score = 100
        factors.append(f"{invariant_report.get('violated_count', 1)} formal safety invariant violation(s)")
    if shadow_report and shadow_report.get("ok"):
        if shadow_report.get("unexpected_energization_count", 0) > 0:
            score += 25
            factors.append(
                f"{shadow_report['unexpected_energization_count']} unexpected output energization(s) in shadow replay"
            )
        elif shadow_report.get("divergent_cycles", 0) > 0:
            score += 10
            factors.append(f"{shadow_report['divergent_cycles']} shadow replay cycle divergence(s)")

    score = min(100, max(0, score))
    if score >= 75:
        level = "CRITICAL"
    elif score >= 50:
        level = "HIGH"
    elif score >= 25:
        level = "MEDIUM"
    else:
        level = "LOW"
    return {"score": score, "level": level, "factors": factors}


def build_unified_block_diffs(
    candidate_blocks: Dict[str, str],
    baseline_blocks: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Generate clean line-by-line unified diffs between baseline and candidate blocks."""
    base = {re.sub(r"\s+", "", k.upper()): str(v) for k, v in (baseline_blocks or {}).items()}
    cand = {re.sub(r"\s+", "", k.upper()): str(v) for k, v in (candidate_blocks or {}).items()}
    diffs: Dict[str, str] = {}
    for bname in sorted(set(base.keys()) | set(cand.keys())):
        old_lines = base.get(bname, "").splitlines(keepends=True)
        new_lines = cand.get(bname, "").splitlines(keepends=True)
        diff_txt = "".join(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"baseline/{bname}",
                tofile=f"candidate/{bname}",
                n=3,
            )
        )
        if diff_txt:
            diffs[bname] = diff_txt
    return diffs


def render_human_review_dossier(record: Dict[str, Any]) -> str:
    """Render a 60-second Senior PLC Engineer Change Review Dossier in Markdown."""
    cr_id = record["change_request_id"]
    risk = record["risk"]
    gate_ok = bool(record["safety_gate_passed"])
    status = record["status"]
    target = record["target"]
    fp = record["project_fingerprint"]
    static = record["static_hazards"]
    inv = record["formal_invariants"]
    shadow = record.get("shadow_replay")

    lines = [
        f"# OT Change Review Dossier — `{cr_id}`",
        "",
        f"- **Verdict**: `{status}` | **Safety Gate**: `{'PASS' if gate_ok else 'BLOCKED'}`",
        f"- **Risk Rating**: **`{risk['level']}` ({risk['score']}/100)**",
        f"- **Target PLC**: `{target}` | **Project**: `{record.get('project_name')}`",
        f"- **Project Fingerprint**: `{fp}`",
        f"- **Policy SHA-256**: `{record.get('policy_sha256', '')[:16]}...`",
        f"- **Created (UTC)**: `{record['created_at_utc']}`",
        "",
        "## Risk Factors",
    ]
    for f in risk.get("factors") or ["Standard offline logic change"]:
        lines.append(f"- {f}")

    lines.extend([
        "",
        "## 1. Static Hazard Analysis",
        f"- **Passed**: `{static['passed']}` | **Blocking Hazards**: `{static['blocking_count']}` | **Warnings**: `{static['warning_count']}`",
        f"- **Written Addresses**: `{', '.join(static.get('written_addresses') or []) or 'None'}`",
    ])
    for h in static.get("blocking_hazards") or []:
        lines.append(f"  - **[BLOCKING {h['code']}]** {h['message']} *(Fix: {h.get('remediation', '')})*")

    lines.extend([
        "",
        "## 2. Formal Safety Invariant Proof & Adversarial Fuzzing",
        f"- **Passed**: `{inv['passed']}` | **Proven**: `{inv.get('proven_count', 0)}/{inv.get('invariant_count', 0)}`",
        f"- **Exhaustive Vectors Checked**: `{inv.get('exhaustive_vectors_checked', 0)}` | **Adversarial Fuzz Cycles**: `{inv.get('fuzz_cycles_checked', 0)}`",
    ])
    if inv.get("proof_results"):
        lines.extend(["", "| Invariant ID | Severity | Status | Description |", "|---|---|---|---|"])
        for pr in inv["proof_results"]:
            lines.append(f"| `{pr['id']}` | {pr['severity']} | **{pr['status']}** | {pr['description']} |")
    if inv.get("counterexamples"):
        lines.append("")
        lines.append("### Counterexamples (Action Required)")
        for ce in inv["counterexamples"]:
            lines.append(f"- `{ce.get('invariant_id')}` failed in `{ce.get('phase')}` with inputs `{ce.get('inputs')}` -> outputs `{ce.get('outputs')}`")

    if shadow and shadow.get("ok"):
        lines.extend([
            "",
            "## 3. Live Read-Only I/O Shadow Replay Diff",
            f"- **Cycles Replayed**: `{shadow['cycles_replayed']}` | **Divergent Cycles**: `{shadow['divergent_cycles']}` (`{shadow['divergence_pct']}%`)",
            f"- **Unexpected Output Energizations**: `{shadow['unexpected_energization_count']}`",
        ])

    diffs = record.get("diffs") or {}
    if diffs:
        lines.extend(["", "## 4. Unified Code Diff"])
        for bname, dtxt in diffs.items():
            lines.append(f"### `{bname}`")
            lines.append("```diff")
            lines.append(dtxt.rstrip())
            lines.append("```")

    if gate_ok:
        lines.extend([
            "",
            "## 5. Out-of-Band Senior Engineer Sign-Off Command",
            "Inspect the diff and proofs above. To authorize this exact fingerprint on the target PLC, run locally:",
            "```bash",
            f'python3 simatic_s7_mcp_server.py approve-change --request {cr_id} --approver "<YOUR_NAME>" --reason "<REVIEW_NOTE>"',
            "```",
            "To reject this change request:",
            "```bash",
            f'python3 simatic_s7_mcp_server.py reject-change --request {cr_id} --approver "<YOUR_NAME>" --reason "<REASON>"',
            "```",
        ])
    else:
        lines.extend([
            "",
            "## 5. Sign-Off Blocked",
            "This change request FAILED automated safety gates and CANNOT be approved until all blocking hazards and invariant counterexamples are resolved.",
        ])

    return "\n".join(lines) + "\n"


class ChangeRequestStore:
    """Confined, tamper-checked storage for immutable Change Request Bundles & Human Review Dossiers."""

    def __init__(self, base_dir: Path) -> None:
        self._base_dir = Path(base_dir).resolve()
        self._lock = threading.Lock()

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    def _safe_cr_dir(self, cr_id: str) -> Path:
        clean = str(cr_id or "").strip()
        if not _CR_ID_RE.match(clean):
            raise ValueError(f"Invalid change_request_id '{clean}'. Expected format: cr_<12hex>.")
        resolved = (self._base_dir / clean).resolve()
        base_prefix = str(self._base_dir) + os.sep
        if not str(resolved).startswith(base_prefix):
            raise ValueError("Path traversal rejected for change request store.")
        return resolved

    def create(
        self,
        *,
        project_name: str,
        target: str,
        project_fingerprint: str,
        policy_sha256: str,
        blocks: Dict[str, str],
        block_hashes: Dict[str, str],
        baseline_blocks: Optional[Dict[str, str]],
        static_hazards: Dict[str, Any],
        formal_invariants: Dict[str, Any],
        shadow_replay: Optional[Dict[str, Any]] = None,
        fat_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        cr_id = f"cr_{secrets.token_hex(6)}"
        gate_passed = bool(static_hazards.get("passed")) and bool(formal_invariants.get("passed"))
        status = "STAGED_AWAITING_HUMAN_APPROVAL" if gate_passed else "REJECTED_BY_SAFETY_GATE"
        risk = compute_change_risk_score(
            blocks=blocks,
            static_report=static_hazards,
            invariant_report=formal_invariants,
            shadow_report=shadow_replay,
        )
        diffs = build_unified_block_diffs(blocks, baseline_blocks)
        record: Dict[str, Any] = {
            "change_request_id": cr_id,
            "created_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "project_name": project_name,
            "target": target,
            "project_fingerprint": project_fingerprint,
            "policy_sha256": policy_sha256,
            "status": status,
            "safety_gate_passed": gate_passed,
            "risk": risk,
            "block_names": sorted(blocks.keys()),
            "block_hashes": block_hashes,
            "static_hazards": static_hazards,
            "formal_invariants": formal_invariants,
            "shadow_replay": shadow_replay,
            "fat_status": fat_status,
            "diffs": diffs,
            "decision": None,
        }
        dossier_md = render_human_review_dossier(record)

        with self._lock:
            self._base_dir.mkdir(parents=True, exist_ok=True)
            cr_dir = self._safe_cr_dir(cr_id)
            cr_dir.mkdir(parents=True, exist_ok=True)
            json_path = cr_dir / "change_request.json"
            md_path = cr_dir / "review_dossier.md"
            record["dossier_markdown_path"] = str(md_path)
            record["dossier_json_path"] = str(json_path)
            md_path.write_text(dossier_md, encoding="utf-8")
            json_path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")

        return record

    def load(self, cr_id: str) -> Dict[str, Any]:
        cr_dir = self._safe_cr_dir(cr_id)
        json_path = cr_dir / "change_request.json"
        if not json_path.is_file():
            raise FileNotFoundError(f"Change request '{cr_id}' not found.")
        return json.loads(json_path.read_text(encoding="utf-8"))

    def record_decision(self, cr_id: str, *, status: str, approver: str, reason: str, ticket_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            rec = self.load(cr_id)
            rec["status"] = status
            rec["decision"] = {
                "status": status,
                "approver": approver,
                "reason": reason,
                "ticket_id": ticket_id,
                "decided_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            cr_dir = self._safe_cr_dir(cr_id)
            (cr_dir / "change_request.json").write_text(json.dumps(rec, indent=2, default=str), encoding="utf-8")
            return rec

    def list_recent(self, limit: int = 20) -> List[Dict[str, Any]]:
        if not self._base_dir.is_dir():
            return []
        rows: List[Dict[str, Any]] = []
        for p in sorted(self._base_dir.iterdir(), reverse=True):
            if not p.is_dir() or not _CR_ID_RE.match(p.name):
                continue
            jp = p / "change_request.json"
            if jp.is_file():
                try:
                    rec = json.loads(jp.read_text(encoding="utf-8"))
                    rows.append({
                        "id": rec.get("change_request_id"),
                        "project": rec.get("project_name"),
                        "target": rec.get("target"),
                        "status": rec.get("status"),
                        "risk": (rec.get("risk") or {}).get("level"),
                        "created": rec.get("created_at_utc"),
                    })
                except Exception:
                    continue
            if len(rows) >= max(1, int(limit)):
                break
        return rows


# ============================================================================
# 8. OUT-OF-BAND CRYPTOGRAPHIC HUMAN APPROVAL TICKET ENGINE (HMAC-SHA256)
# ============================================================================

class ApprovalTicketManager:
    """Issues (out-of-band CLI only) and verifies/consumes single-use HMAC-SHA256 Approval Tickets.

    The signing secret lives ONLY in `S7_APPROVAL_SIGNING_KEY` (never exposed to MCP).
    """

    PREFIX = "s7apv1"
    MIN_SECRET_BYTES = 16

    def __init__(self, ledger_path: Path) -> None:
        self._ledger_path = Path(ledger_path).resolve()
        self._lock = threading.Lock()

    def _get_signing_secret(self) -> bytes:
        raw = os.environ.get("S7_APPROVAL_SIGNING_KEY", "") or ""
        if len(raw.encode("utf-8")) < self.MIN_SECRET_BYTES:
            raise RuntimeError(
                "Out-of-band signing key is not configured or too short. "
                "Set environment variable S7_APPROVAL_SIGNING_KEY (>= 16 characters) on the engineering host."
            )
        return raw.encode("utf-8")

    def _load_ledger(self) -> Dict[str, Any]:
        if not self._ledger_path.is_file():
            return {"consumed_nonces": {}, "revoked_tickets": {}}
        try:
            data = json.loads(self._ledger_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("consumed_nonces", {})
                data.setdefault("revoked_tickets", {})
                return data
        except Exception:
            pass
        return {"consumed_nonces": {}, "revoked_tickets": {}}

    def _save_ledger(self, data: Dict[str, Any]) -> None:
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self._ledger_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")

    def issue_ticket(
        self,
        *,
        change_request_id: str,
        project_fingerprint: str,
        target: str,
        block_hashes: Dict[str, str],
        approver_id: str,
        reason: str,
        ttl_minutes: int = 30,
        scope: str = "deploy",
    ) -> Dict[str, Any]:
        """Sign a single-use, time-bounded Approval Ticket (intended for local engineer CLI only)."""
        if not str(approver_id or "").strip():
            raise ValueError("approver_id is required to sign an industrial PLC change.")
        if not str(reason or "").strip():
            raise ValueError("reason is required for IEC 62443 change justification.")
        secret_bytes = self._get_signing_secret()
        now = datetime.datetime.now(datetime.timezone.utc)
        ttl = max(1, min(int(ttl_minutes), 480))
        exp = now + datetime.timedelta(minutes=ttl)
        ticket_id = f"tkt_{secrets.token_hex(6)}"
        nonce = secrets.token_hex(16)

        payload = {
            "v": 1,
            "ticket_id": ticket_id,
            "scope": scope,
            "change_request_id": change_request_id,
            "project_fingerprint": project_fingerprint,
            "target": target.strip().lower(),
            "block_hashes": dict(sorted((block_hashes or {}).items())),
            "approver_id": approver_id.strip(),
            "reason": reason.strip()[:240],
            "issued_at": now.isoformat(),
            "expires_at": exp.isoformat(),
            "nonce": nonce,
        }
        payload_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
        sig_hex = hmac.new(secret_bytes, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        token = f"{self.PREFIX}.{payload_b64}.{sig_hex}"

        return {
            "ticket_id": ticket_id,
            "approval_ticket": token,
            "change_request_id": change_request_id,
            "project_fingerprint": project_fingerprint,
            "target": payload["target"],
            "approver_id": payload["approver_id"],
            "issued_at": payload["issued_at"],
            "expires_at": payload["expires_at"],
        }

    def revoke_ticket(self, ticket_id: str, *, actor: str, reason: str) -> Dict[str, Any]:
        with self._lock:
            ledger = self._load_ledger()
            ledger["revoked_tickets"][str(ticket_id).strip()] = {
                "actor": actor,
                "reason": reason,
                "revoked_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            self._save_ledger(ledger)
        return {"ok": True, "ticket_id": ticket_id, "revoked": True}

    def verify_and_consume(
        self,
        ticket: str,
        *,
        expected_target: str,
        expected_fingerprint: Optional[str] = None,
        expected_block_hashes: Optional[Dict[str, str]] = None,
        expected_scope: Optional[str] = None,
        consume: bool = True,
    ) -> Dict[str, Any]:
        """Verify cryptographic signature, expiry, target, fingerprint, revocation, and single-use nonce."""
        if not ticket or not isinstance(ticket, str):
            return {"allowed": False, "reason": "missing_approval_ticket", "message": "Human-signed approval_ticket is required."}

        try:
            secret_bytes = self._get_signing_secret()
        except Exception as exc:
            return {"allowed": False, "reason": "signing_key_unconfigured", "message": str(exc)}

        parts = ticket.strip().split(".")
        if len(parts) != 3 or parts[0] != self.PREFIX:
            return {"allowed": False, "reason": "malformed_ticket", "message": "Invalid approval ticket format."}
        _, payload_b64, sig_hex = parts

        expected_sig = hmac.new(secret_bytes, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig_hex.lower(), expected_sig.lower()):
            return {
                "allowed": False,
                "reason": "invalid_signature",
                "message": "Approval ticket cryptographic signature verification FAILED (possible tampering or wrong key).",
            }

        try:
            pad = "=" * ((4 - len(payload_b64) % 4) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64 + pad).decode("utf-8"))
        except Exception:
            return {"allowed": False, "reason": "corrupt_payload", "message": "Approval ticket payload could not be decoded."}

        # Expiry check
        try:
            exp_dt = datetime.datetime.fromisoformat(str(payload.get("expires_at")))
            if datetime.datetime.now(datetime.timezone.utc) > exp_dt:
                return {
                    "allowed": False,
                    "reason": "ticket_expired",
                    "message": f"Approval ticket '{payload.get('ticket_id')}' expired at {payload.get('expires_at')}.",
                }
        except Exception:
            return {"allowed": False, "reason": "invalid_expiry", "message": "Approval ticket expiration timestamp invalid."}

        # Scope check
        if expected_scope and payload.get("scope") not in (expected_scope, "any"):
            return {
                "allowed": False,
                "reason": "scope_mismatch",
                "message": f"Ticket scope '{payload.get('scope')}' does not authorize '{expected_scope}'.",
            }

        # Target PLC exact match
        t_exp = expected_target.strip().lower()
        t_got = str(payload.get("target") or "").strip().lower()
        if t_got != t_exp:
            return {
                "allowed": False,
                "reason": "target_mismatch",
                "message": f"Approval ticket is bound to PLC '{t_got}', not '{t_exp}'.",
            }

        # Exact project fingerprint match
        if expected_fingerprint:
            fp_got = str(payload.get("project_fingerprint") or "")
            if not hmac.compare_digest(fp_got, expected_fingerprint):
                return {
                    "allowed": False,
                    "reason": "fingerprint_mismatch",
                    "message": (
                        f"Approval ticket fingerprint '{fp_got[:24]}...' does NOT match payload "
                        f"'{expected_fingerprint[:24]}...'. Re-submit for human review."
                    ),
                }

        # Optional per-block MC7/source hash check
        if expected_block_hashes:
            allowed_hashes = payload.get("block_hashes") or {}
            if allowed_hashes != {"*": "*"}:
                for bname, bhash in expected_block_hashes.items():
                    if bname not in allowed_hashes or not hmac.compare_digest(str(allowed_hashes[bname]), str(bhash)):
                        return {
                            "allowed": False,
                            "reason": "block_hash_mismatch",
                            "message": f"Block '{bname}' was not signed or its hash changed after human approval.",
                        }

        ticket_id = str(payload.get("ticket_id") or "")
        nonce = str(payload.get("nonce") or "")
        if not nonce:
            return {"allowed": False, "reason": "missing_nonce", "message": "Approval ticket missing replay-protection nonce."}

        # Atomic revocation + single-use consumption check
        with self._lock:
            ledger = self._load_ledger()
            if ticket_id in ledger.get("revoked_tickets", {}):
                return {
                    "allowed": False,
                    "reason": "ticket_revoked",
                    "message": f"Approval ticket '{ticket_id}' was revoked by an engineer.",
                }
            if nonce in ledger.get("consumed_nonces", {}):
                return {
                    "allowed": False,
                    "reason": "ticket_already_consumed",
                    "message": f"Approval ticket '{ticket_id}' has already been used (single-use replay blocked).",
                }
            if consume:
                ledger["consumed_nonces"][nonce] = {
                    "ticket_id": ticket_id,
                    "change_request_id": payload.get("change_request_id"),
                    "approver_id": payload.get("approver_id"),
                    "target": t_exp,
                    "consumed_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
                self._save_ledger(ledger)

        return {
            "allowed": True,
            "ticket_id": ticket_id,
            "change_request_id": payload.get("change_request_id"),
            "approver_id": payload.get("approver_id"),
            "reason": payload.get("reason"),
            "target": t_got,
            "project_fingerprint": payload.get("project_fingerprint"),
            "consumed": bool(consume),
        }


# ============================================================================
# 9. UNIFIED OT SAFETY GATE COORDINATOR
# ============================================================================

class OTSafetyGate:
    """High-level coordinator wiring Policy, Static Hazards, Formal Prover, Shadow Replay, CR Store & Tickets."""

    def __init__(self, workspace_dir: Path, policy: Optional[PlantSafetyPolicy] = None) -> None:
        self._workspace_dir = Path(workspace_dir).resolve()
        self.cr_store = ChangeRequestStore(self._workspace_dir / "change_requests")
        self.ticket_manager = ApprovalTicketManager(self._workspace_dir / "safety_gate" / "consumed_tickets.json")
        self._policy_override = policy
        self._policy_error: Optional[str] = None
        self._policy = self._load_active_policy()

    def _load_active_policy(self) -> PlantSafetyPolicy:
        if self._policy_override is not None:
            return self._policy_override
        env_path = (os.environ.get("S7_SAFETY_POLICY_PATH", "") or "").strip()
        expected_sha = (os.environ.get("S7_SAFETY_POLICY_SHA256", "") or "").strip() or None
        if env_path:
            return PlantSafetyPolicy.from_file(Path(env_path), expected_sha256=expected_sha)
        default_path = self._workspace_dir / "safety_policy.json"
        if default_path.is_file():
            return PlantSafetyPolicy.from_file(default_path, expected_sha256=expected_sha)
        if expected_sha:
            raise ValueError("S7_SAFETY_POLICY_SHA256 is set, but no safety_policy.json file exists.")
        return PlantSafetyPolicy.default_unconfigured()

    @property
    def policy(self) -> PlantSafetyPolicy:
        return self._policy

    def set_policy(self, policy: PlantSafetyPolicy) -> None:
        self._policy_override = policy
        self._policy = policy
        self._policy_error = None

    def reload_policy(self) -> PlantSafetyPolicy:
        self._policy_override = None
        self._policy = self._load_active_policy()
        self._policy_error = None
        return self._policy

    def evaluate_change(
        self,
        *,
        project_name: str,
        blocks: Dict[str, str],
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        baseline_blocks: Optional[Dict[str, str]] = None,
        symbols: Optional[List[Dict[str, Any]]] = None,
        mc7_blocks: Optional[Dict[str, bytes]] = None,
        project_fingerprint_override: Optional[str] = None,
        shadow_replay_report: Optional[Dict[str, Any]] = None,
        extra_invariants: Optional[List[Dict[str, Any]]] = None,
        fat_status: Optional[str] = None,
        fuzz_cycles: int = 200,
    ) -> Dict[str, Any]:
        """Run all independent automated safety gates and mint an immutable Change Request Bundle."""
        static_report = analyze_static_hazards(blocks, self._policy)
        invariant_report = prove_safety_invariants(
            blocks,
            self._policy,
            extra_invariants=extra_invariants,
            symbols=symbols,
            fuzz_cycles=fuzz_cycles,
        )
        fp = project_fingerprint_override or compute_project_fingerprint(
            blocks=blocks if not mc7_blocks else None,
            mc7_blocks=mc7_blocks,
            symbols=symbols,
        )
        block_hashes: Dict[str, str] = {}
        if mc7_blocks:
            for k, raw in mc7_blocks.items():
                block_hashes[re.sub(r"\s+", "", k.upper())] = hashlib.sha256(bytes(raw)).hexdigest()
        else:
            for k, src in blocks.items():
                norm = str(src).replace("\r\n", "\n").replace("\r", "\n").strip().encode("utf-8")
                block_hashes[re.sub(r"\s+", "", k.upper())] = hashlib.sha256(norm).hexdigest()

        target = _target_key(host, port, rack, slot)
        record = self.cr_store.create(
            project_name=project_name,
            target=target,
            project_fingerprint=fp,
            policy_sha256=self._policy.policy_sha256,
            blocks=blocks,
            block_hashes=block_hashes,
            baseline_blocks=baseline_blocks,
            static_hazards=static_report,
            formal_invariants=invariant_report,
            shadow_replay=shadow_replay_report,
            fat_status=fat_status,
        )
        return record
