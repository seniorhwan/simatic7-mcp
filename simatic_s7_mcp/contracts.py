"""
Core safety contracts, access modes, optimistic concurrency hashing,
standardized failure taxonomy, deterministic canonical JSON, and JSONL audit logging.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import threading
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows fallback
    _fcntl = None  # type: ignore[assignment]


class AccessMode(str, Enum):
    """Access posture for the MCP server (precedence: CLI > ENV > default)."""

    READ_ONLY = "read-only"
    READ_WRITE = "read-write"
    FULL = "full"


class FailureCategory(str, Enum):
    """Closed machine-readable failure taxonomy inspired by Czarnak/tia-portal-mcp."""

    VALIDATION_ERROR = "validation_error"
    STATE_CHANGED = "state_changed"
    WRITE_GUARDRAIL_BLOCKED = "write_guardrail_blocked"
    ACCESS_DENIED = "access_denied"
    TARGET_NOT_FOUND = "target_not_found"
    ALREADY_EXISTS = "already_exists"
    COMPILE_FAILED = "compile_failed"
    READBACK_MISMATCH = "readback_mismatch"
    BACKUP_FAILED = "backup_failed"
    COM_UNAVAILABLE = "com_unavailable"
    COM_TIMEOUT = "com_timeout"
    TRANSPORT_ERROR = "transport_error"
    PLCSIM_UNAVAILABLE = "plcsim_unavailable"
    HW_CONFIG_ERROR = "hw_config_error"
    IO_CONTRACT_ERROR = "io_contract_error"
    CONSISTENCY_ERROR = "consistency_error"
    FAT_GATE_FAILED = "fat_gate_failed"
    ROLLBACK_TRIGGERED = "rollback_triggered"
    SAFETY_POLICY_VIOLATION = "safety_policy_violation"
    STATIC_HAZARD_BLOCKED = "static_hazard_blocked"
    INVARIANT_VIOLATION = "invariant_violation"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_INVALID = "approval_invalid"
    SAFE_STATE_INTERLOCK_FAILED = "safe_state_interlock_failed"
    POLICY_INTEGRITY_ERROR = "policy_integrity_error"
    AUDIT_WRITE_FAILED = "audit_write_failed"
    GUI_MODAL_BLOCKED = "gui_modal_blocked"
    INTERNAL_ERROR = "internal_error"


def resolve_access_mode(cli_mode: Optional[str] = None) -> AccessMode:
    """
    Resolves effective server access mode using precedence:
    CLI argument > S7_ACCESS_MODE > S7_MCP_MODE > default (READ_WRITE).
    """
    raw = (
        cli_mode
        or os.environ.get("S7_ACCESS_MODE")
        or os.environ.get("S7_MCP_MODE")
        or AccessMode.READ_WRITE.value
    ).strip().lower()
    normalized = raw.replace("_", "-")
    aliases = {
        "ro": AccessMode.READ_ONLY,
        "readonly": AccessMode.READ_ONLY,
        "read-only": AccessMode.READ_ONLY,
        "rw": AccessMode.READ_WRITE,
        "readwrite": AccessMode.READ_WRITE,
        "read-write": AccessMode.READ_WRITE,
        "full": AccessMode.FULL,
    }
    return aliases.get(normalized, AccessMode.READ_WRITE)


def compute_content_hash(format_prefix: str, content: Union[str, bytes]) -> str:
    """
    Computes a canonical SHA-256 content hash for optimistic concurrency control.
    Normalizes CRLF to LF for text payloads so cross-platform line endings remain stable.
    """
    if isinstance(content, str):
        normalized = content.replace("\r\n", "\n").replace("\r", "\n")
        raw_bytes = normalized.encode("utf-8")
    else:
        raw_bytes = bytes(content)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    prefix = (format_prefix or "raw").strip().lower()
    return f"{prefix}:sha256:{digest}"


def canonical_json(payload: Dict[str, Any], indent: Optional[int] = 2) -> str:
    """Serializes tool responses deterministically as UTF-8 JSON."""
    return json.dumps(payload, indent=indent, ensure_ascii=False, sort_keys=False, default=str)


def make_tool_annotations(
    *,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
    open_world: bool = False,
    title: Optional[str] = None,
) -> Any:
    """
    Constructs official MCP ToolAnnotations when the mcp SDK supports it,
    or returns a plain metadata dictionary when running under older/fallback shims.
    """
    data: Dict[str, Any] = {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": open_world,
    }
    if title:
        data["title"] = title
    try:
        from mcp.types import ToolAnnotations  # type: ignore

        return ToolAnnotations(**data)
    except Exception:
        return data


class AuditLogger:
    """Thread-safe hash-chained tamper-evident JSONL audit ledger (IEC 62443 / ISO 13849).

    Every line links cryptographically to the previous entry via `prev_hash` and
    `entry_hash = SHA-256(prev_hash || canonical_entry)`, with optional HMAC
    anchoring when `S7_AUDIT_HMAC_KEY` is configured on the host.
    """

    GENESIS_HASH = "GENESIS"

    def __init__(self, log_path: Optional[Path] = None) -> None:
        self._lock = threading.Lock()
        self._log_path = log_path

    def set_log_path(self, log_path: Path) -> None:
        with self._lock:
            self._log_path = log_path

    @property
    def log_path(self) -> Path:
        if self._log_path is not None:
            return self._log_path
        default_dir = Path.home() / "Documents" / "Codex-Simatic7"
        return default_dir / "audit.jsonl"

    @staticmethod
    def _compute_entry_hash(prev_hash: str, body: Dict[str, Any]) -> str:
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
        return hashlib.sha256(f"{prev_hash}|{canonical}".encode("utf-8")).hexdigest()

    @staticmethod
    def _compute_hmac_tag(entry_hash: str) -> Optional[str]:
        key = (os.environ.get("S7_AUDIT_HMAC_KEY", "") or "").encode("utf-8")
        if not key:
            return None
        return hmac.new(key, entry_hash.encode("ascii"), hashlib.sha256).hexdigest()

    def _read_tail_state(self, path: Path) -> tuple[int, str]:
        if not path.is_file():
            return 0, self.GENESIS_HASH
        last_line = ""
        line_count = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    stripped = raw.strip()
                    if stripped:
                        last_line = stripped
                        line_count += 1
        except Exception:
            return 0, self.GENESIS_HASH
        if not last_line:
            return 0, self.GENESIS_HASH
        try:
            parsed = json.loads(last_line)
            prev_seq = int(parsed.get("seq", line_count))
            prev_hash = str(parsed.get("entry_hash") or hashlib.sha256(last_line.encode("utf-8")).hexdigest())
            return prev_seq, prev_hash
        except Exception:
            return line_count, hashlib.sha256(last_line.encode("utf-8")).hexdigest()

    def record(
        self,
        *,
        tool: str,
        action: str,
        success: bool,
        status: str,
        target: Optional[str] = None,
        content_hash: Optional[str] = None,
        failure_category: Optional[str] = None,
        latency_ms: Optional[float] = None,
        actor: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        fail_closed: bool = False,
    ) -> None:
        base_entry: Dict[str, Any] = {
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "tool": tool,
            "action": action,
            "success": bool(success),
            "status": status,
        }
        if actor is not None:
            base_entry["actor"] = actor
        if target is not None:
            base_entry["target"] = target
        if content_hash is not None:
            base_entry["content_hash"] = content_hash
        if failure_category is not None:
            base_entry["failure_category"] = failure_category
        if latency_ms is not None:
            base_entry["latency_ms"] = round(float(latency_ms), 2)
        if details:
            base_entry["details"] = details

        with self._lock:
            lock_fh = None
            try:
                path = self.log_path
                path.parent.mkdir(parents=True, exist_ok=True)
                lock_path = path.parent / f".{path.name}.lock"
                if _fcntl is not None:
                    lock_fh = lock_path.open("a+", encoding="utf-8")
                    _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_EX)
                prev_seq, prev_hash = self._read_tail_state(path)
                body = {"seq": prev_seq + 1, "prev_hash": prev_hash, **base_entry}
                entry_hash = self._compute_entry_hash(prev_hash, body)
                full_entry = {**body, "entry_hash": entry_hash}
                hmac_tag = self._compute_hmac_tag(entry_hash)
                if hmac_tag is not None:
                    full_entry["hmac_tag"] = hmac_tag
                line = json.dumps(full_entry, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
            except Exception as exc:
                if fail_closed:
                    raise RuntimeError(f"Fail-closed IEC 62443 audit write failed: {exc}") from exc
                # Non-critical telemetry writes never crash read-only tool calls
            finally:
                if lock_fh is not None:
                    try:
                        if _fcntl is not None:
                            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_UN)
                    except Exception:
                        pass
                    try:
                        lock_fh.close()
                    except Exception:
                        pass

    @classmethod
    def verify_chain(cls, log_path: Path) -> Dict[str, Any]:
        """Independently verify unbroken hash-chain integrity across an entire IEC 62443 audit log."""
        path = Path(log_path)
        if not path.is_file():
            return {"valid": True, "entries_checked": 0, "tampered_lines": [], "head_hash": cls.GENESIS_HASH}

        expected_prev = cls.GENESIS_HASH
        expected_seq = 1
        checked = 0
        tampered: List[Dict[str, Any]] = []
        hmac_key = (os.environ.get("S7_AUDIT_HMAC_KEY", "") or "").encode("utf-8")

        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw in enumerate(fh, start=1):
                stripped = raw.strip()
                if not stripped:
                    continue
                checked += 1
                try:
                    entry = json.loads(stripped)
                except Exception as exc:
                    tampered.append({"line": line_no, "reason": f"corrupt_json: {exc}"})
                    continue

                if "entry_hash" not in entry or "prev_hash" not in entry:
                    tampered.append({"line": line_no, "reason": "missing_chain_fields"})
                    continue

                got_prev = str(entry.get("prev_hash"))
                got_hash = str(entry.get("entry_hash"))
                got_seq = entry.get("seq")
                if got_prev != expected_prev:
                    tampered.append({
                        "line": line_no,
                        "reason": "broken_prev_hash_link",
                        "expected_prev_hash": expected_prev[:16],
                        "actual_prev_hash": got_prev[:16],
                    })
                if got_seq != expected_seq:
                    tampered.append({
                        "line": line_no,
                        "reason": "sequence_gap_or_reorder",
                        "expected_seq": expected_seq,
                        "actual_seq": got_seq,
                    })

                body = {k: v for k, v in entry.items() if k not in ("entry_hash", "hmac_tag")}
                recomputed = cls._compute_entry_hash(got_prev, body)
                if not hmac.compare_digest(got_hash, recomputed):
                    tampered.append({
                        "line": line_no,
                        "reason": "entry_hash_mismatch_tampered",
                        "expected_hash": recomputed[:16],
                        "actual_hash": got_hash[:16],
                    })

                if hmac_key and "hmac_tag" in entry:
                    exp_tag = hmac.new(hmac_key, got_hash.encode("ascii"), hashlib.sha256).hexdigest()
                    if not hmac.compare_digest(str(entry["hmac_tag"]), exp_tag):
                        tampered.append({"line": line_no, "reason": "hmac_tag_mismatch"})

                expected_prev = got_hash
                expected_seq += 1

        return {
            "valid": len(tampered) == 0,
            "entries_checked": checked,
            "tampered_count": len(tampered),
            "tampered_lines": tampered[:20],
            "head_hash": expected_prev,
        }

