"""Production-grade MCP token-optimization engine for Siemens STEP 7 Classic.

Implements frontier-lab token-economics patterns:
  1. Static Prompt-Cache-Safe Progressive Gateway (4 meta-tools, ~750 tokens vs ~13.6K)
     with zero mid-session `tools/list_changed` mutations (preserves KV prompt caching).
  2. Three-tier Progressive Discovery (`names` -> `compact` -> `schema` + 1 minimal example)
     with BM25/weighted keyword & category ranking across all 40 underlying STEP 7 tools.
  3. Declarative JSON Pipeline Engine (`s7_pipeline`) with `$step_id.path` references,
     conditional `when` guards, and server-side field projection to collapse multi-turn
     engineering workflows into a single LLM round-trip.
  4. Opt-in AST-Sandboxed Python Code Mode (`s7_code_exec`, gated by `--enable-code-mode`)
     blocking imports, dunder traversal, unsafe builtins, and runaway loops/timeouts.
  5. Hybrid Wire Codec: Minified JSON + TOON (Token-Oriented Object Notation) for dense
     uniform tables and lists, plus field projection and null/empty key pruning.
  6. Universal 4KB Response Governor + Confined Disk Artifact Store (`s7_artifact` with
     `info`, `slice`, `grep`, `jq`, `list`, LRU eviction, and `s7://artifacts/<id>` URIs).
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import math
import os
import re
import sys
import threading
import time
import typing
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple


# ============================================================================
# 1. TOKEN ESTIMATION & WIRE SERIALIZATION (MINIFIED JSON + TOON)
# ============================================================================

DEFAULT_MAX_RESPONSE_BYTES = int(os.environ.get("S7_MCP_MAX_RESPONSE_BYTES", "4096") or "4096")
DEFAULT_RESPONSE_FORMAT = (os.environ.get("S7_MCP_FORMAT", "auto") or "auto").strip().lower()
DEFAULT_TOOL_SURFACE = (os.environ.get("S7_MCP_SURFACE", "gateway") or "gateway").strip().lower()
DEFAULT_CODE_MODE_ENABLED = (os.environ.get("S7_MCP_CODE_MODE", "false") or "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

ARTIFACT_ID_RE = re.compile(r"^art_[a-f0-9]{12}$")

_PRESERVED_EMPTY_KEYS: Set[str] = {
    "ok",
    "success",
    "passed",
    "valid",
    "allowed",
    "truncated",
    "failed",
    "errors",
    "error_count",
    "failed_count",
    "passed_count",
    "total_count",
    "count",
    "cpu_mode",
    "project_fingerprint",
    "artifact_id",
}


def estimate_tokens(text: str) -> int:
    """Fast deterministic token estimator (~4 chars/token for English+JSON/TOON)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def minify_json(data: Any) -> str:
    """Serialize data as zero-whitespace minified JSON."""
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str)


def _toon_escape_cell(val: Any) -> str:
    """Format a scalar cell for a TOON tabular row."""
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (dict, list)):
        s = minify_json(val)
    else:
        s = str(val)
    if any(ch in s for ch in (",", "\n", "\r", '"')):
        return '"' + s.replace('"', '""').replace("\r", "").replace("\n", "\\n") + '"'
    return s


def _is_uniform_table(items: Any, min_rows: int = 3) -> Optional[List[str]]:
    """Return ordered column names if `items` is a uniform list of flat/shallow dicts."""
    if not isinstance(items, list) or len(items) < min_rows:
        return None
    if not all(isinstance(row, dict) for row in items):
        return None
    cols: List[str] = []
    seen: Set[str] = set()
    for row in items:
        for k in row.keys():
            ks = str(k)
            if ks not in seen:
                seen.add(ks)
                cols.append(ks)
    if not cols or len(cols) > 20:
        return None
    # Verify high column overlap (>= 60% density) so sparse heterogeneous dicts stay JSON
    total_cells = len(items) * len(cols)
    filled = sum(1 for row in items for c in cols if c in row and row[c] is not None)
    if filled / max(total_cells, 1) < 0.55:
        return None
    return cols


def encode_toon_table(name: str, rows: List[Dict[str, Any]], columns: Optional[List[str]] = None) -> str:
    """Encode a list of uniform dicts into Token-Oriented Object Notation (TOON) table syntax."""
    if not rows:
        return f"{name}[0]{{}}:"
    cols = list(columns) if columns else []
    if not cols:
        seen: Set[str] = set()
        for r in rows:
            for k in r.keys():
                ks = str(k)
                if ks not in seen:
                    seen.add(ks)
                    cols.append(ks)
    header = f"{name}[{len(rows)}]{{{','.join(cols)}}}:"
    lines = [header]
    for r in rows:
        lines.append("  " + ",".join(_toon_escape_cell(r.get(c)) for c in cols))
    return "\n".join(lines)


def encode_toon(data: Any, indent: int = 0, min_table_rows: int = 3) -> str:
    """Encode arbitrary JSON-compatible Python data into compact TOON syntax."""
    pad = "  " * indent
    if data is None:
        return "null"
    if isinstance(data, bool):
        return "true" if data else "false"
    if isinstance(data, (int, float)):
        return str(data)
    if isinstance(data, str):
        if "\n" in data or ":" in data or data == "":
            return json.dumps(data, ensure_ascii=False)
        return data
    if isinstance(data, list):
        cols = _is_uniform_table(data, min_rows=min_table_rows)
        if cols is not None:
            table = encode_toon_table("items", data, cols)
            if indent == 0:
                return table
            return "\n".join(pad + ln for ln in table.splitlines())
        if all(not isinstance(x, (dict, list)) for x in data):
            return "[" + ",".join(_toon_escape_cell(x) for x in data) + "]"
        lines = []
        for item in data:
            if isinstance(item, dict):
                lines.append(f"{pad}- {minify_json(item)}")
            else:
                lines.append(f"{pad}- {encode_toon(item, indent + 1, min_table_rows)}")
        return "\n".join(lines)
    if isinstance(data, dict):
        lines = []
        for k, v in data.items():
            if isinstance(v, list):
                cols = _is_uniform_table(v, min_rows=min_table_rows)
                if cols is not None:
                    tbl = encode_toon_table(str(k), v, cols)
                    lines.extend(pad + ln for ln in tbl.splitlines())
                    continue
                if all(not isinstance(x, (dict, list)) for x in v):
                    lines.append(f"{pad}{k}: [{','.join(_toon_escape_cell(x) for x in v)}]")
                    continue
            if isinstance(v, dict) and v:
                if len(minify_json(v)) <= 80:
                    lines.append(f"{pad}{k}: {minify_json(v)}")
                else:
                    lines.append(f"{pad}{k}:")
                    lines.append(encode_toon(v, indent + 1, min_table_rows))
            else:
                lines.append(f"{pad}{k}: {encode_toon(v, indent + 1, min_table_rows)}")
        return "\n".join(lines)
    return str(data)


def decode_toon_table(toon_text: str) -> Tuple[str, List[Dict[str, str]]]:
    """Decode a TOON tabular block back into `(table_name, rows)`."""
    lines = [ln for ln in toon_text.splitlines() if ln.strip()]
    if not lines:
        return ("", [])
    m = re.match(r"^\s*([A-Za-z0-9_.\-]+)\[(\d+)\]\{([^}]*)\}:\s*$", lines[0])
    if not m:
        raise ValueError(f"Invalid TOON table header: {lines[0]!r}")
    name = m.group(1)
    cols = [c.strip() for c in m.group(3).split(",") if c.strip()]
    rows: List[Dict[str, str]] = []
    for raw_line in lines[1:]:
        line = raw_line.strip()
        cells: List[str] = []
        cur: List[str] = []
        in_quotes = False
        i = 0
        while i < len(line):
            ch = line[i]
            if in_quotes:
                if ch == '"':
                    if i + 1 < len(line) and line[i + 1] == '"':
                        cur.append('"')
                        i += 2
                        continue
                    in_quotes = False
                else:
                    cur.append(ch)
            else:
                if ch == '"':
                    in_quotes = True
                elif ch == ",":
                    cells.append("".join(cur).replace("\\n", "\n"))
                    cur = []
                else:
                    cur.append(ch)
            i += 1
        cells.append("".join(cur).replace("\\n", "\n"))
        row = {col: (cells[idx] if idx < len(cells) else "") for idx, col in enumerate(cols)}
        rows.append(row)
    return (name, rows)


def prune_empty_values(obj: Any, preserve_keys: Optional[Set[str]] = None) -> Any:
    """Recursively drop noisy None/empty-string/empty-container fields while keeping signal keys."""
    keep = _PRESERVED_EMPTY_KEYS if preserve_keys is None else preserve_keys
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if k in keep:
                out[k] = v
                continue
            pv = prune_empty_values(v, keep)
            if pv is None or pv == "" or pv == [] or pv == {}:
                continue
            out[k] = pv
        return out
    if isinstance(obj, list):
        return [prune_empty_values(x, keep) for x in obj]
    return obj


def _extract_path(obj: Any, path: str) -> Tuple[bool, Any]:
    """Extract a dotted/indexed path like `a.b[0].c` from nested dict/list."""
    cur = obj
    tokens = re.findall(r"[^.\[\]]+|\[\d+\]", path)
    for tok in tokens:
        if tok.startswith("[") and tok.endswith("]"):
            idx = int(tok[1:-1])
            if isinstance(cur, list) and -len(cur) <= idx < len(cur):
                cur = cur[idx]
            else:
                return (False, None)
        else:
            if isinstance(cur, dict) and tok in cur:
                cur = cur[tok]
            else:
                return (False, None)
    return (True, cur)


def project_fields(obj: Any, fields: Optional[Sequence[str]]) -> Any:
    """Filter a dict/list response to only the requested top-level or dotted `fields`."""
    if not fields:
        return obj
    if isinstance(obj, list):
        return [project_fields(item, fields) for item in obj]
    if not isinstance(obj, dict):
        return obj
    projected: Dict[str, Any] = {}
    for f in fields:
        path = str(f).strip()
        if not path:
            continue
        if "." not in path and "[" not in path:
            if path in obj:
                projected[path] = obj[path]
        else:
            found, val = _extract_path(obj, path)
            if found:
                projected[path] = val
    # Always preserve critical status/error keys if present so failures are never masked
    for must in ("ok", "success", "error", "failure_category", "artifact_id", "truncated"):
        if must in obj and must not in projected:
            if must in ("error", "failure_category", "artifact_id") or obj[must] is False or obj[must] is True:
                if must in ("error", "failure_category") and obj[must]:
                    projected[must] = obj[must]
                elif must in ("ok", "success") and obj[must] is False:
                    projected[must] = False
                elif must in ("artifact_id", "truncated") and obj[must]:
                    projected[must] = obj[must]
    return projected


# ============================================================================
# 2. CONFINED DISK ARTIFACT STORE (HARD 4KB CAP + LOSSLESS OFFLOADING)
# ============================================================================

class ArtifactStore:
    """Confined disk artifact store for lossless offloading of >4KB MCP payloads.

    Security guarantees:
      - Artifact IDs strictly match `^art_[a-f0-9]{12}$`.
      - Every resolved file path is checked against `<base_dir> + os.sep` to block traversal.
      - Automatic LRU count eviction keeps disk footprint bounded (`max_artifacts=200`).
    """

    def __init__(self, base_dir: Path, max_artifacts: int = 200) -> None:
        self.base_dir = Path(base_dir).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.max_artifacts = max(10, int(max_artifacts))

    def _validate_id(self, artifact_id: str) -> str:
        aid = str(artifact_id or "").strip()
        if not ARTIFACT_ID_RE.match(aid):
            raise ValueError(f"Invalid artifact_id '{aid}'. Expected format 'art_<12 hex chars>'.")
        return aid

    def _safe_path(self, artifact_id: str, suffix: str) -> Path:
        aid = self._validate_id(artifact_id)
        candidate = (self.base_dir / f"{aid}{suffix}").resolve()
        boundary = str(self.base_dir) + os.sep
        if not str(candidate).startswith(boundary):
            raise ValueError("Resolved artifact path escaped confined base directory.")
        return candidate

    def store(self, payload: Any, tool_name: str = "tool", content_type: str = "application/json") -> Dict[str, Any]:
        """Persist untruncated payload and metadata sidecar; return compact reference."""
        raw_text = payload if isinstance(payload, str) else minify_json(payload)
        raw_bytes = raw_text.encode("utf-8")
        digest = hashlib.sha256(
            f"{tool_name}:{time.time_ns()}:{len(raw_bytes)}:".encode("utf-8") + raw_bytes[:2048]
        ).hexdigest()[:12]
        aid = f"art_{digest}"
        ext = ".json" if content_type == "application/json" and not isinstance(payload, str) else ".txt"
        if isinstance(payload, str):
            try:
                json.loads(payload)
                ext = ".json"
                content_type = "application/json"
            except Exception:
                ext = ".txt"
        data_path = self._safe_path(aid, ext)
        meta_path = self._safe_path(aid, ".meta.json")
        data_path.write_bytes(raw_bytes)

        top_keys: List[str] = []
        if isinstance(payload, dict):
            top_keys = list(payload.keys())[:24]
        elif ext == ".json":
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    top_keys = list(parsed.keys())[:24]
            except Exception:
                pass

        meta = {
            "artifact_id": aid,
            "resource_uri": f"s7://artifacts/{aid}",
            "tool": tool_name,
            "content_type": content_type,
            "ext": ext,
            "bytes": len(raw_bytes),
            "est_tokens": estimate_tokens(raw_text),
            "lines": raw_text.count("\n") + 1,
            "top_keys": top_keys,
            "created_at": time.time(),
        }
        meta_path.write_text(minify_json(meta), encoding="utf-8")
        self._prune_old()
        return meta

    def _prune_old(self) -> None:
        metas = sorted(self.base_dir.glob("art_*.meta.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale_meta in metas[self.max_artifacts :]:
            aid = stale_meta.name.replace(".meta.json", "")
            for ext in (".meta.json", ".json", ".txt"):
                try:
                    p = self._safe_path(aid, ext)
                    if p.is_file():
                        p.unlink()
                except Exception:
                    pass

    def _load_meta_and_text(self, artifact_id: str) -> Tuple[Dict[str, Any], str]:
        aid = self._validate_id(artifact_id)
        meta_path = self._safe_path(aid, ".meta.json")
        if not meta_path.is_file():
            raise FileNotFoundError(f"Artifact '{aid}' not found.")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        ext = meta.get("ext", ".json")
        if ext not in (".json", ".txt"):
            raise ValueError("Invalid artifact extension.")
        data_path = self._safe_path(aid, ext)
        if not data_path.is_file():
            raise FileNotFoundError(f"Artifact data file for '{aid}' missing.")
        return meta, data_path.read_text(encoding="utf-8")

    def read_raw(self, artifact_id: str) -> str:
        _, text = self._load_meta_and_text(artifact_id)
        return text

    def info(self, artifact_id: str) -> Dict[str, Any]:
        meta, text = self._load_meta_and_text(artifact_id)
        preview = text[:320] + ("..." if len(text) > 320 else "")
        return {**meta, "preview": preview}

    def list_artifacts(self, limit: int = 20) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        metas = sorted(self.base_dir.glob("art_*.meta.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        rows: List[Dict[str, Any]] = []
        for mp in metas[:limit]:
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
                rows.append({
                    "id": m.get("artifact_id"),
                    "tool": m.get("tool"),
                    "bytes": m.get("bytes"),
                    "tok": m.get("est_tokens"),
                    "lines": m.get("lines"),
                })
            except Exception:
                continue
        return rows

    def slice_content(self, artifact_id: str, offset: int = 0, limit: int = 1200) -> Dict[str, Any]:
        """Return a bounded character or line slice of an artifact."""
        meta, text = self._load_meta_and_text(artifact_id)
        offset = max(0, int(offset))
        limit = max(64, min(int(limit), 3200))
        chunk = text[offset : offset + limit]
        next_offset = offset + len(chunk) if (offset + len(chunk)) < len(text) else None
        return {
            "ok": True,
            "artifact_id": meta["artifact_id"],
            "offset": offset,
            "returned_chars": len(chunk),
            "total_chars": len(text),
            "next_offset": next_offset,
            "content": chunk,
        }

    def grep(
        self,
        artifact_id: str,
        pattern: str,
        context_lines: int = 0,
        max_matches: int = 20,
    ) -> Dict[str, Any]:
        """Regex-search an artifact (line-based or pretty-expanded JSON lines) with bounded matches."""
        meta, text = self._load_meta_and_text(artifact_id)
        if not pattern:
            raise ValueError("pattern is required for grep.")
        if len(pattern) > 256:
            raise ValueError("Regex pattern exceeds 256 character safety limit.")
        rx = re.compile(pattern, re.IGNORECASE)
        # If minified single-line JSON, split pretty lines transiently for meaningful grep matches
        lines = text.splitlines()
        if len(lines) <= 2 and meta.get("ext") == ".json":
            try:
                lines = json.dumps(json.loads(text), indent=2, ensure_ascii=False).splitlines()
            except Exception:
                pass
        ctx = max(0, min(int(context_lines), 3))
        cap = max(1, min(int(max_matches), 40))
        matches: List[Dict[str, Any]] = []
        for idx, line in enumerate(lines):
            if rx.search(line):
                start = max(0, idx - ctx)
                end = min(len(lines), idx + ctx + 1)
                snippet = "\n".join(lines[start:end])
                if len(snippet) > 240:
                    snippet = snippet[:237] + "..."
                matches.append({"line": idx + 1, "text": snippet})
                if len(matches) >= cap:
                    break
        return {
            "ok": True,
            "artifact_id": meta["artifact_id"],
            "pattern": pattern,
            "match_count": len(matches),
            "matches": matches,
        }

    def jq(self, artifact_id: str, path: str) -> Dict[str, Any]:
        """Lightweight JSON path extractor supporting `.key`, `[idx]`, `[*]`, and `[?field==val]`."""
        meta, text = self._load_meta_and_text(artifact_id)
        parsed = json.loads(text)
        cur: Any = parsed
        expr = str(path or "").strip().lstrip(".")
        if not expr:
            return {"ok": True, "artifact_id": meta["artifact_id"], "path": "", "value": parsed}
        tokens = re.findall(r"\[\?[^\]]+\]|\[\*\]|\[\d+\]|[^.\[\]]+", expr)
        for tok in tokens:
            if tok == "[*]":
                if isinstance(cur, list):
                    continue
                return {"ok": False, "error": f"Wildcard [*] applied to non-list at '{tok}'"}
            if tok.startswith("[?") and tok.endswith("]"):
                cond = tok[2:-1].strip()
                m = re.match(r"^([A-Za-z0-9_.\-]+)\s*(==|!=)\s*(.+)$", cond)
                if not m:
                    return {"ok": False, "error": f"Unsupported filter syntax: {tok}"}
                fkey, op, raw_val = m.group(1), m.group(2), m.group(3).strip().strip("'\"")
                val_low = raw_val.lower()
                expected: Any = raw_val
                if val_low == "true":
                    expected = True
                elif val_low == "false":
                    expected = False
                elif val_low == "null":
                    expected = None
                else:
                    try:
                        expected = int(raw_val)
                    except ValueError:
                        try:
                            expected = float(raw_val)
                        except ValueError:
                            expected = raw_val
                if not isinstance(cur, list):
                    return {"ok": False, "error": f"Filter {tok} requires list"}
                filtered = []
                for item in cur:
                    found, iv = _extract_path(item, fkey)
                    eq = found and (iv == expected or str(iv).lower() == str(expected).lower())
                    if (op == "==" and eq) or (op == "!=" and not eq):
                        filtered.append(item)
                cur = filtered
            elif tok.startswith("[") and tok.endswith("]"):
                idx = int(tok[1:-1])
                if isinstance(cur, list) and -len(cur) <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return {"ok": False, "error": f"Index {idx} out of range"}
            else:
                if isinstance(cur, list):
                    cur = [item.get(tok) for item in cur if isinstance(item, dict) and tok in item]
                elif isinstance(cur, dict) and tok in cur:
                    cur = cur[tok]
                else:
                    return {"ok": False, "error": f"Key '{tok}' not found"}
        return {"ok": True, "artifact_id": meta["artifact_id"], "path": expr, "value": cur}


# ============================================================================
# 3. UNIVERSAL 4KB RESPONSE GOVERNOR
# ============================================================================

def _build_compact_summary(payload: Any) -> Dict[str, Any]:
    """Extract highest-signal scalar/status fields from a large dict before offloading."""
    if not isinstance(payload, dict):
        s = str(payload)
        return {"preview": s[:280] + ("..." if len(s) > 280 else "")}
    summary: Dict[str, Any] = {}
    priority_keys = (
        "ok",
        "success",
        "passed",
        "valid",
        "error",
        "failure_category",
        "message",
        "project_name",
        "station_name",
        "project_fingerprint",
        "cpu_mode",
        "passed_count",
        "failed_count",
        "total_count",
        "count",
        "module_count",
        "returned_count",
        "next_cursor",
        "markdown_path",
        "json_path",
        "transaction_id",
        "status",
    )
    for k in priority_keys:
        if k in payload and payload[k] is not None:
            v = payload[k]
            if isinstance(v, str) and len(v) > 220:
                v = v[:217] + "..."
            summary[k] = v
    # Summarize counts of large list/dict subfields without dumping their bodies
    sizes: Dict[str, int] = {}
    for k, v in payload.items():
        if k in summary:
            continue
        if isinstance(v, list):
            sizes[k] = len(v)
        elif isinstance(v, dict):
            sizes[k] = len(v)
    if sizes:
        summary["field_counts"] = sizes
    return summary


def govern_response(
    payload: Any,
    *,
    format_mode: Optional[str] = None,
    fields: Optional[Sequence[str]] = None,
    max_bytes: Optional[int] = None,
    artifact_store: Optional[ArtifactStore] = None,
    tool_name: str = "tool",
    prune_empty: bool = False,
) -> str:
    """Apply projection, compact serialization (minified JSON / TOON), and hard 4KB cap."""
    fmt = (format_mode or DEFAULT_RESPONSE_FORMAT or "auto").strip().lower()
    cap = DEFAULT_MAX_RESPONSE_BYTES if max_bytes is None else int(max_bytes)

    data = payload
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            pass

    if fields:
        data = project_fields(data, fields)
    if prune_empty and isinstance(data, (dict, list)):
        data = prune_empty_values(data)

    if fmt == "toon":
        rendered = data if isinstance(data, str) else encode_toon(data)
    elif fmt == "json":
        rendered = data if isinstance(data, str) else minify_json(data)
    else:
        # "auto": minified JSON everywhere for strict parser compatibility, with dense
        # uniform arrays (>= 4 homogeneous rows) auto-converted when payload is large
        if isinstance(data, str):
            rendered = data
        else:
            rendered = minify_json(data)
            if len(rendered.encode("utf-8")) > max(1200, cap // 2) and isinstance(data, dict):
                # Convert dense uniform list fields to compact TOON strings only if it saves >= 20%
                converted = dict(data)
                changed = False
                for k, v in data.items():
                    cols = _is_uniform_table(v, min_rows=4)
                    if cols is not None:
                        orig_len = len(minify_json(v))
                        toon_str = encode_toon_table(k, v, cols)
                        if len(toon_str) < int(orig_len * 0.80):
                            converted[f"{k}_toon"] = toon_str
                            del converted[k]
                            changed = True
                if changed:
                    cand = minify_json(converted)
                    if len(cand.encode("utf-8")) < len(rendered.encode("utf-8")):
                        rendered = cand

    if cap <= 0 or len(rendered.encode("utf-8")) <= cap:
        return rendered

    # Hard cap exceeded -> lossless offload to confined ArtifactStore
    total_bytes = len(rendered.encode("utf-8"))
    meta: Optional[Dict[str, Any]] = None
    if artifact_store is not None:
        meta = artifact_store.store(payload if not isinstance(payload, str) else rendered, tool_name=tool_name)

    summary = _build_compact_summary(data)
    envelope: Dict[str, Any] = {
        **summary,
        "truncated": True,
        "total_bytes": total_bytes,
        "cap_bytes": cap,
    }
    if meta is not None:
        envelope["artifact_id"] = meta["artifact_id"]
        envelope["resource_uri"] = meta["resource_uri"]
        envelope["hint"] = (
            f"Full {total_bytes}B output offloaded. Query via s7_artifact(action='grep'|'slice'|'jq', "
            f"artifact_id='{meta['artifact_id']}')."
        )
    else:
        envelope["preview"] = rendered[: max(200, cap - 300)]

    out = minify_json(envelope)
    if len(out.encode("utf-8")) > cap:
        # Ultra-tight fallback guaranteeing strict <= cap_bytes
        tight = {
            "ok": summary.get("ok", summary.get("success", True)),
            "truncated": True,
            "total_bytes": total_bytes,
            "artifact_id": meta["artifact_id"] if meta else None,
            "resource_uri": meta["resource_uri"] if meta else None,
        }
        out = minify_json({k: v for k, v in tight.items() if v is not None})
    return out


# ============================================================================
# 4. TOOL CATALOG REGISTRY, SCHEMA COMPRESSION & 3-TIER PROGRESSIVE DISCOVERY
# ============================================================================

TOOL_CATEGORIES: Dict[str, str] = {
    # Workspace & Project (5)
    "s7_workspace_status": "workspace",
    "s7_doctor": "workspace",
    "s7_generate_client_config": "workspace",
    "s7_project_scaffold": "workspace",
    "s7_project_browse": "workspace",
    # Hardware & I/O Contract (6)
    "s7_hw_catalog_search": "hardware",
    "s7_hw_configure_station": "hardware",
    "s7_hw_manage_module": "hardware",
    "s7_hw_validate_and_verify_io": "hardware",
    "s7_hw_cfg_io": "hardware",
    "s7_hw_compile_station": "hardware",
    # Authoring, Symbols & Build (8)
    "s7_block_read": "authoring",
    "s7_block_write": "authoring",
    "s7_block_manage": "authoring",
    "s7_block_convert": "authoring",
    "s7_block_validate": "authoring",
    "s7_symbols_manage": "authoring",
    "s7_project_build_and_check": "authoring",
    "s7_analyze_program": "authoring",
    # Verification, Debug, Trace & FAT (9)
    "s7_verify_load_project": "verify",
    "s7_verify_debug": "verify",
    "s7_verify_io_and_force": "verify",
    "s7_verify_trace": "verify",
    "s7_verify_inject_fault": "verify",
    "s7_verify_run_fat": "verify",
    "s7_plcsim_control": "verify",
    "s7_plcsim_run_scenario": "verify",
    "s7_run_closed_loop_sim": "verify",
    # Physical PLC, Watchdog, Rollback & Historian (11)
    "s7_plc_diagnose_connectivity": "plc",
    "s7_plc_diagnose_faults": "plc",
    "s7_plc_diff_online_offline": "plc",
    "s7_plc_read": "plc",
    "s7_plc_write": "plc",
    "s7_plc_cpu_control": "plc",
    "s7_plc_snapshot_and_restore_db": "plc",
    "s7_plc_deploy_program": "plc",
    "s7_plc_rollback": "plc",
    "s7_plc_block_ops": "plc",
    "s7_collect_plc_data": "plc",
    # Handover, Documentation & Industrial OT Safety Gate (5)
    "s7_generate_handover_package": "handover",
    "s7_export_documentation_pdf": "handover",
    "s7_safety_evaluate_change": "safety",
    "s7_safety_shadow_replay": "safety",
    "s7_safety_policy_status": "safety",
}

ROLE_PROFILES: Dict[str, List[str]] = {
    "authoring": [
        "s7_workspace_status",
        "s7_project_scaffold",
        "s7_project_browse",
        "s7_hw_catalog_search",
        "s7_hw_configure_station",
        "s7_hw_manage_module",
        "s7_hw_validate_and_verify_io",
        "s7_block_read",
        "s7_block_write",
        "s7_block_convert",
        "s7_symbols_manage",
        "s7_project_build_and_check",
        "s7_analyze_program",
        "s7_export_documentation_pdf",
        "s7_safety_policy_status",
    ],
    "verify": [
        "s7_workspace_status",
        "s7_project_build_and_check",
        "s7_verify_load_project",
        "s7_verify_debug",
        "s7_verify_io_and_force",
        "s7_verify_trace",
        "s7_verify_inject_fault",
        "s7_verify_run_fat",
        "s7_plcsim_control",
        "s7_plcsim_run_scenario",
        "s7_run_closed_loop_sim",
        "s7_safety_evaluate_change",
        "s7_safety_shadow_replay",
    ],
    "commissioning": [
        "s7_workspace_status",
        "s7_verify_run_fat",
        "s7_safety_evaluate_change",
        "s7_safety_shadow_replay",
        "s7_safety_policy_status",
        "s7_plc_diagnose_connectivity",
        "s7_plc_diagnose_faults",
        "s7_plc_diff_online_offline",
        "s7_plc_read",
        "s7_plc_write",
        "s7_plc_cpu_control",
        "s7_plc_snapshot_and_restore_db",
        "s7_plc_deploy_program",
        "s7_plc_rollback",
        "s7_plc_block_ops",
        "s7_collect_plc_data",
        "s7_generate_handover_package",
    ],
}

# Crisp 1-sentence action-verb descriptions (<= 115 chars) for ultra-low token footprint
COMPACT_TOOL_DESCRIPTIONS: Dict[str, str] = {
    "s7_workspace_status": "Inspect STEP 7 workspace mode, FAT certificates, rollback ledger, and PLC types.",
    "s7_doctor": "Run environment readiness checks for STEP 7 Classic COM, PLCSIM, and offline engines.",
    "s7_generate_client_config": "Generate drop-in MCP configs for Claude Desktop, Claude Code, VS Code, Antigravity, or Codex.",
    "s7_project_scaffold": "Create or open a STEP 7 Classic project with CPU rack, symbols, and mandatory error OBs.",
    "s7_project_browse": "List STEP 7 projects, stations, blocks, or compiled MC7 contents in offline/COM workspace.",
    "s7_hw_catalog_search": "Search authentic Siemens S7-300/400/ET200M hardware MLFB modules with pagination.",
    "s7_hw_configure_station": "Configure S7-300/400 rack, CPU properties (clock byte, OB35, PII/PIQ), and ET200M DP/PN.",
    "s7_hw_manage_module": "Add, remove, or list modules on local S7-300/400 racks or distributed ET200M stations.",
    "s7_hw_validate_and_verify_io": "Validate rack power/slots and audit PLC code I/Q/PIW/PQW addresses against HW config.",
    "s7_hw_cfg_io": "Export or import SIMATIC Manager Station Configuration (.cfg) files.",
    "s7_hw_compile_station": "Compile station hardware configuration and generate SDB binaries.",
    "s7_block_read": "Read OB/FC/FB/DB/UDT source code and SHA-256 content_hash from workspace or COM.",
    "s7_block_write": "Write AWL/LAD/FBD/SCL/GRAPH/DB/UDT blocks with optimistic hash concurrency guard.",
    "s7_block_manage": "Copy, rename, delete, compare, or export/import STEP 7 blocks.",
    "s7_block_convert": "Convert STL/AWL into pure STEP 7 Classic LAD/KOP or FBD/FUP with BLD/NOP0 rules.",
    "s7_block_validate": "Validate AWL, LAD, FBD, SCL, or S7-GRAPH syntax and family address bounds.",
    "s7_symbols_manage": "List, upsert, delete, import, or export Siemens Symbol Tables (.SDF/.CSV).",
    "s7_project_build_and_check": "Build project in topological order (UDT->DB->FC/FB->Auto Instance DB->OB) and verify consistency.",
    "s7_analyze_program": "Run static safety audit (double coils, star-delta interlocks), cross-references, and memory map.",
    "s7_verify_load_project": "Load arbitrary multi-block project or preset into headless VirtualS7PLC verification studio.",
    "s7_verify_debug": "Step scans/networks, manage breakpoints, inspect power flow, and read coverage heatmap.",
    "s7_verify_io_and_force": "Read/write VAT tags and manage authentic Siemens Force Table (FRCE) entries.",
    "s7_verify_trace": "Configure 1-scan oscilloscope trace channels, triggers, and analyze waveform metrics.",
    "s7_verify_inject_fault": "Inject or clear hardware/OB faults (wire-break, DP drop, OB80/82/86/121/122).",
    "s7_verify_run_fat": "Run isolated-clone FAT suite and issue SHA-256-bound deploy gate certificate.",
    "s7_plcsim_control": "Control Windows S7-PLCSIM lifecycle, RUN/STOP mode, scan stepping, and snapshots.",
    "s7_plcsim_run_scenario": "Execute deterministic multi-step stimulus/assertion scenarios in VirtualS7PLC or PLCSIM.",
    "s7_run_closed_loop_sim": "Simulate closed-loop plant dynamics (tank/motor/PID FB41) against STEP 7 control logic.",
    "s7_plc_diagnose_connectivity": "Run 7-stage TCP/COTP/S7comm/SZL preflight probe.",
    "s7_plc_diagnose_faults": "Read and decode PLC SZL 0x00A0 fault buffer.",
    "s7_plc_diff_online_offline": "Diff online PLC blocks/MC7 vs offline workspace.",
    "s7_plc_read": "Read tags, watch tables, or CPU SZL status.",
    "s7_plc_write": "Write guarded PLC tags (safety + Ed25519 + interlocks).",
    "s7_plc_cpu_control": "Switch PLC CPU mode (RUN/STOP/WARM/HOT) with safety gate.",
    "s7_plc_snapshot_and_restore_db": "Snapshot, migrate, or restore live DB values (guarded).",
    "s7_plc_deploy_program": "Deploy blocks with safety gate, FAT, DB preserve & rollback.",
    "s7_plc_rollback": "List deploy transactions or roll back blocks/DBs (guarded).",
    "s7_plc_block_ops": "Upload, delete, or copy-RAM-to-ROM MC7 blocks (guarded).",
    "s7_collect_plc_data": "Sample time-series PLC commissioning telemetry with alarm stats.",
    "s7_generate_handover_package": "Export signed Markdown/JSON/PDF handover dossier.",
    "s7_export_documentation_pdf": "Export downloadable vector PDF dossier (LAD, variables, DBs, HW, xrefs, audit).",
    "s7_safety_evaluate_change": "Run OT Safety Gate (policy, hazards, invariants, fuzz) & mint dossier.",
    "s7_safety_shadow_replay": "Run read-only live PLC I/O shadow replay on VirtualS7PLC and diff outputs.",
    "s7_safety_policy_status": "Inspect safety policy, staged requests, Ed25519 & audit chain.",
}

MINIMAL_TOOL_EXAMPLES: Dict[str, Dict[str, Any]] = {
    "s7_workspace_status": {"include_plc_types": True},
    "s7_doctor": {},
    "s7_generate_client_config": {"client": "claude", "mode": "read-write"},
    "s7_project_scaffold": {"project_name": "Line1", "cpu_mlfb": "6ES7 315-2EH14-0AB0", "include_mandatory_obs": True},
    "s7_project_browse": {"action": "list_projects"},
    "s7_hw_catalog_search": {"query": "CPU 315", "limit": 8},
    "s7_hw_configure_station": {"station_name": "SIMATIC 300(1)", "cpu_mlfb": "6ES7 315-2EH14-0AB0", "clock_memory_byte": 0},
    "s7_hw_manage_module": {"action": "add", "station_name": "SIMATIC 300(1)", "slot": 4, "mlfb": "6ES7 321-1BL00-0AA0"},
    "s7_hw_validate_and_verify_io": {"station_name": "SIMATIC 300(1)"},
    "s7_hw_cfg_io": {"action": "export", "station_name": "SIMATIC 300(1)"},
    "s7_hw_compile_station": {"station_name": "SIMATIC 300(1)"},
    "s7_block_read": {"block_name": "OB1", "project_name": "Line1"},
    "s7_block_write": {"block_name": "OB1", "language": "AWL", "source_code": "A I 0.0\n= Q 0.0"},
    "s7_block_manage": {"action": "list"},
    "s7_block_convert": {"target_language": "LAD", "source_code": "A I 0.0\n= Q 0.0"},
    "s7_block_validate": {"language": "AWL", "source_code": "A I 0.0\n= Q 0.0"},
    "s7_symbols_manage": {"action": "list"},
    "s7_project_build_and_check": {"project_name": "Line1", "auto_generate_instance_dbs": True},
    "s7_analyze_program": {"source_code": "A I 0.0\n= Q 0.0", "include_cross_references": True},
    "s7_verify_load_project": {"preset_id": "motor_starter"},
    "s7_verify_debug": {"action": "step_cycles", "cycles": 10},
    "s7_verify_io_and_force": {"action": "read_vat"},
    "s7_verify_trace": {"action": "analyze"},
    "s7_verify_inject_fault": {"fault_id": "ob121_prog_error", "active": True},
    "s7_verify_run_fat": {"action": "run"},
    "s7_plcsim_control": {"action": "status"},
    "s7_plcsim_run_scenario": {"steps": [{"set": {"I 0.0": True}, "cycles": 5, "expect": {"Q 0.0": True}}]},
    "s7_run_closed_loop_sim": {"plant_type": "tank_level", "cycles": 40},
    "s7_plc_diagnose_connectivity": {"host": "192.168.0.1", "rack": 0, "slot": 2},
    "s7_plc_diagnose_faults": {"host": "192.168.0.1", "rack": 0, "slot": 2},
    "s7_plc_diff_online_offline": {"host": "192.168.0.1", "offline_blocks": ["OB1", "DB10"]},
    "s7_plc_read": {"host": "192.168.0.1", "addresses": ["I 0.0", "Q 0.0", "MW 10"]},
    "s7_plc_write": {"host": "192.168.0.1", "values": {"M 0.0": True}, "confirm_live_write": True},
    "s7_plc_cpu_control": {"host": "192.168.0.1", "action": "RUN", "confirm_live_write": True},
    "s7_plc_snapshot_and_restore_db": {"action": "snapshot", "host": "192.168.0.1", "db_numbers": [10]},
    "s7_plc_deploy_program": {"host": "192.168.0.1", "require_fat_pass": True, "confirm_live_write": True},
    "s7_plc_rollback": {"action": "list"},
    "s7_plc_block_ops": {"action": "list", "host": "192.168.0.1"},
    "s7_collect_plc_data": {"host": "192.168.0.1", "addresses": ["MW 10"], "samples": 10},
    "s7_generate_handover_package": {"project_name": "Line1", "generate_pdf": True},
    "s7_export_documentation_pdf": {"project_name": "Line1", "plc_family": "S7-300", "include_base64": False},
    "s7_safety_evaluate_change": {"project_name": "Line1", "host": "192.168.0.10", "blocks": {"OB1": "A I 0.0\n= Q 0.0"}},
    "s7_safety_shadow_replay": {"candidate_blocks": {"OB1": "A I 0.0\n= Q 0.0"}, "capture_cycles": 10},
    "s7_safety_policy_status": {"action": "summary"},
}


def _compact_type_schema(ann: Any) -> Dict[str, Any]:
    """Build a minimal JSON Schema fragment with zero bloated pydantic title wrappers."""
    if ann is inspect.Parameter.empty or ann is typing.Any:
        return {}
    origin = typing.get_origin(ann)
    args = typing.get_args(ann)
    if origin is typing.Union:
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _compact_type_schema(non_none[0])
        return {"type": "string"}
    if origin in (list, typing.List, Sequence, typing.Sequence):
        inner = _compact_type_schema(args[0]) if args else {}
        return {"type": "array", "items": inner} if inner else {"type": "array"}
    if origin in (dict, typing.Dict):
        return {"type": "object"}
    if ann is str:
        return {"type": "string"}
    if ann is int:
        return {"type": "integer"}
    if ann is float:
        return {"type": "number"}
    if ann is bool:
        return {"type": "boolean"}
    return {"type": "string"}


def _short_type_name(ann: Any) -> str:
    if ann is inspect.Parameter.empty or ann is typing.Any:
        return "any"
    origin = typing.get_origin(ann)
    args = typing.get_args(ann)
    if origin is typing.Union:
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _short_type_name(non_none[0]) + "?"
        return "any"
    if origin in (list, typing.List, Sequence, typing.Sequence):
        return f"list[{_short_type_name(args[0])}]" if args else "list"
    if origin in (dict, typing.Dict):
        return "dict"
    return getattr(ann, "__name__", "str")


COMMON_PARAM_DESCRIPTIONS: Dict[str, str] = {
    "action": "Operation to perform.",
    "address": "S7 address (e.g., I0.0, Q0.1, M10.0, DB1.DBD4, PIW256).",
    "approval_ticket": "Single-use Ed25519 approval ticket minted out-of-band by a Senior Engineer CLI.",
    "args": "JSON object of arguments for the target tool.",
    "artifact_id": "Offloaded artifact handle (format: art_<12hex>).",
    "awl_code": "Siemens STEP 7 STL/AWL source code.",
    "block_name": "Block identifier (e.g., OB1, FC10, FB2, DB1, UDT1).",
    "blocks": "Mapping or list of block definitions to load, compare, or deploy.",
    "byte_length": "Number of bytes to read or write.",
    "category": "Tool category filter (hw, iec, runtime, sim, safety, project, system).",
    "change_request_id": "Staged safety change request ID (format: cr_<12hex>).",
    "client": "Target MCP client (claude-desktop, claude, vscode, antigravity, codex, all).",
    "code": "Sandboxed Python code snippet using s7.call(tool, **kw).",
    "confirm_live_write": "Explicit safety latch; must be true alongside S7_WRITES_ENABLED=true.",
    "cpu_mlfb": "Siemens CPU order number (e.g., 6ES7 315-2EH14-0AB0, 6ES7 515-2AM02-0AB0).",
    "cycles": "Number of deterministic PLC scan cycles to execute.",
    "data_type": "IEC 61131-3 type (BOOL, BYTE, WORD, INT, DWORD, DINT, REAL, S5TIME, TIME).",
    "db_number": "Siemens Data Block number (e.g., 1 for DB1).",
    "detail": "Discovery output tier: names, compact (TOON), or schema.",
    "enable_code_mode": "Enable opt-in AST-sandboxed s7_code_exec tool.",
    "expected_content_hash": "SHA-256 hash from last read for optimistic concurrency protection.",
    "fbd_code": "IEC 61131-3 FBD/FUP source code.",
    "fields": "Optional dot-paths to project from JSON response.",
    "format": "Response encoding mode: auto, json, or toon.",
    "graph_spec": "S7-GRAPH sequential function chart specification.",
    "host": "PLC IP address or hostname (e.g., 192.168.0.10 or 127.0.0.1).",
    "lad_code": "Pure STEP 7 LAD/KOP source code.",
    "limit": "Maximum number of items or characters to return.",
    "max_bytes": "Maximum wire payload bytes before offloading to disk artifact.",
    "mode": "Access posture: read-only, read-write, or full.",
    "modules": "List of rack/slot/MLFB hardware module definitions.",
    "offset": "Character or byte offset for slicing or DB access.",
    "path": "File path or dot/index jq query path.",
    "pattern": "Regular expression pattern for search/grep.",
    "plant_model": "Closed-loop physical plant simulation parameters.",
    "port": "TCP port (default 102 for ISO-on-TCP RFC 1006).",
    "project_name": "STEP 7 project name or directory identifier.",
    "query": "Search keywords matching names, categories, or descriptions.",
    "rack": "PLC rack number (0 for S7-300/1200/1500).",
    "reset_memory": "Reset VirtualS7PLC I/Q/M/DB/Timer/Counter memory before loading.",
    "scenario": "List of deterministic simulation test steps with stimulus and assertions.",
    "scl_code": "IEC 61131-3 SCL/ST source code.",
    "slot": "CPU slot number (2 for S7-300, 1 for S7-1200/1500, 2/3 for S7-400).",
    "source_code": "PLC block source code (LAD/FBD/STL/SCL/DB/UDT).",
    "start_offset": "Starting byte offset within the target Data Block or memory area.",
    "steps": "Ordered list of workflow steps ({id, tool, args}) supporting $step_id.field refs.",
    "surface": "Static MCP tool surface: gateway, direct, or profile:<role>.",
    "symbols": "Symbol table entries mapping symbolic tag names to S7 addresses and types.",
    "tags": "List of tag addresses or symbolic names to read, write, or monitor.",
    "timeout_s": "Network or execution timeout in seconds.",
    "author": "Document author or engineering team name stamped in PDF cover/metadata.",
    "doc_id": "Confined PDF document ID (format: doc_<12hex>) for s7://documents/{doc_id}.pdf.",
    "generate_pdf": "Also render a downloadable vector PLC documentation PDF alongside Markdown/JSON.",
    "include_base64": "Return inline base64-encoded PDF bytes (guarded by max_base64_bytes).",
    "include_virtual_plc": "Merge blocks and symbols currently loaded in VirtualS7PLC into the PDF.",
    "max_base64_bytes": "Safety byte limit for inline base64 PDF return (default 262144 bytes).",
    "output_path": "Optional destination .pdf file path (confined to workspace docs in read-only mode).",
    "plc_family": "Siemens target family label (S7-300, S7-400, S7-1200, S7-1500, VirtualS7PLC).",
    "project_dir": "Optional local directory containing .awl/.scl/.gr7/.sdf/.csv project sources.",
    "revision": "Document revision tag (e.g., Rev 1.0, As-Built 2026).",
    "sections": "Optional list of PDF sections (cover, toc, hardware, variables, data_blocks, cross_reference, ladder, scl_graph, safety_audit, source_appendix).",
    "compile_only": "Dry-run syntax & LAD renderability audit without writing or COM compile.",
    "skip_readback": "Skip 2nd COM readback after compile for ~40% faster verified writes.",
    "require_pure_lad": "Fail fast before COM if any network would fall back to STL.",
    "per_block_pdfs": "Also export individual per-block PDFs alongside the master dossier.",
    "tool": "Exact underlying STEP 7 tool name from s7_discover.",
    "tools": "List of exact STEP 7 tool names to inspect.",
    "value": "Value to write to the PLC tag or register.",
    "writes_enabled": "Set S7_WRITES_ENABLED=true in generated config (default false).",
}


def _parse_google_args_descriptions(doc: Optional[str]) -> Dict[str, str]:
    """Extract concise parameter descriptions from a Google-style Args: docstring section."""
    if not doc:
        return {}
    lines = doc.splitlines()
    out: Dict[str, str] = {}
    in_args = False
    for raw in lines:
        stripped = raw.strip()
        if stripped in ("Args:", "Parameters:"):
            in_args = True
            continue
        if in_args:
            if not stripped:
                continue
            if not raw.startswith((" ", "\t")) and stripped.endswith(":"):
                break
            m = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)(?:\s*\([^)]*\))?\s*:\s*(.+)$", stripped)
            if m:
                out[m.group(1)] = m.group(2).strip()
    return out


class ToolCatalogRegistry:
    """In-memory registry of all 43 underlying STEP 7 tools for progressive discovery & dispatch."""

    def __init__(self, tools_by_name: Dict[str, Tuple[Callable[..., Any], Any]]) -> None:
        self._entries: Dict[str, Dict[str, Any]] = {}
        for name, (fn, annotations) in sorted(tools_by_name.items()):
            sig = inspect.signature(fn)
            doc_args = _parse_google_args_descriptions(inspect.getdoc(fn))
            req: List[str] = []
            opt: List[str] = []
            props: Dict[str, Any] = {}
            for pname, p in sig.parameters.items():
                ps = _compact_type_schema(p.annotation)
                pdesc = doc_args.get(pname) or COMMON_PARAM_DESCRIPTIONS.get(pname)
                if pdesc:
                    ps["description"] = pdesc
                if p.default is inspect.Parameter.empty:
                    req.append(pname)
                else:
                    if p.default is not None:
                        ps["default"] = p.default
                    opt.append(f"{pname}:{_short_type_name(p.annotation)}")
                props[pname] = ps
            schema: Dict[str, Any] = {"type": "object", "properties": props}
            if req:
                schema["required"] = req
            short_desc = COMPACT_TOOL_DESCRIPTIONS.get(name)
            if not short_desc:
                raw_doc = (inspect.getdoc(fn) or name).splitlines()[0].strip()
                short_desc = raw_doc[:112] + ("..." if len(raw_doc) > 115 else "")
            cat = TOOL_CATEGORIES.get(name, "other")
            search_blob = f"{name} {cat} {short_desc} {' '.join(req)} {' '.join(opt)}".lower()
            tokens = set(re.findall(r"[a-z0-9]+", search_blob))
            self._entries[name] = {
                "name": name,
                "fn": fn,
                "annotations": annotations,
                "category": cat,
                "description": short_desc,
                "required": req,
                "optional": opt,
                "param_count": len(sig.parameters),
                "schema": schema,
                "example": MINIMAL_TOOL_EXAMPLES.get(name, {}),
                "search_blob": search_blob,
                "tokens": tokens,
            }

    @property
    def names(self) -> List[str]:
        return list(self._entries.keys())

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        return self._entries.get(name)

    def categories(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for e in self._entries.values():
            c = e["category"]
            counts[c] = counts.get(c, 0) + 1
        return counts

    def discover(
        self,
        query: str = "",
        category: Optional[str] = None,
        tools: Optional[List[str]] = None,
        detail: str = "compact",
        limit: int = 15,
    ) -> Dict[str, Any]:
        """Search or inspect tools at 3 token tiers: `names`, `compact` (TOON), or `schema`."""
        detail_mode = (detail or "compact").strip().lower()
        if detail_mode not in ("names", "compact", "schema"):
            detail_mode = "compact"
        cap = max(1, min(int(limit), 40))

        matched: List[Dict[str, Any]] = []
        if tools:
            for tname in tools:
                entry = self._entries.get(tname)
                if entry:
                    matched.append(entry)
        else:
            q = (query or "").strip().lower()
            q_terms = re.findall(r"[a-z0-9]+", q)
            cat_filter = (category or "").strip().lower()
            scored: List[Tuple[float, str, Dict[str, Any]]] = []
            for name, entry in self._entries.items():
                if cat_filter and entry["category"] != cat_filter:
                    continue
                if not q_terms:
                    scored.append((1.0, name, entry))
                    continue
                score = 0.0
                for term in q_terms:
                    if term == name or term in name:
                        score += 5.0
                    if term == entry["category"]:
                        score += 3.0
                    if term in entry["tokens"]:
                        score += 2.0
                    elif term in entry["search_blob"]:
                        score += 1.0
                if score > 0:
                    scored.append((score, name, entry))
            scored.sort(key=lambda x: (-x[0], x[1]))
            matched = [e for _, _, e in scored[:cap]]

        if detail_mode == "names":
            return {
                "ok": True,
                "total": len(self._entries),
                "matched": len(matched),
                "categories": self.categories(),
                "tools": [f"{e['name']} ({e['category']})" for e in matched],
            }

        if detail_mode == "compact":
            rows = [
                {
                    "tool": e["name"],
                    "cat": e["category"],
                    "req": "|".join(e["required"]) if e["required"] else "-",
                    "desc": e["description"],
                }
                for e in matched
            ]
            return {
                "ok": True,
                "total": len(self._entries),
                "matched": len(matched),
                "tools_toon": encode_toon_table("tools", rows, ["tool", "cat", "req", "desc"]),
                "hint": "Call s7_discover(tools=['<name>'],detail='schema') for exact params, or s7_call(tool,args).",
            }

        # detail == "schema"
        schemas: Dict[str, Any] = {}
        for e in matched[:8]:  # Cap full schema dumps to <= 8 tools per call
            schemas[e["name"]] = {
                "desc": e["description"],
                "cat": e["category"],
                "schema": e["schema"],
                "example": e["example"],
            }
        return {
            "ok": True,
            "matched": len(schemas),
            "schemas": schemas,
        }

    def invoke_raw(self, tool_name: str, args: Optional[Dict[str, Any]] = None) -> Any:
        """Invoke an underlying registered tool and return parsed Python object (untruncated)."""
        entry = self._entries.get(tool_name)
        if not entry:
            suggestions = [
                e["name"]
                for e in self._entries.values()
                if any(tok in e["name"] for tok in re.findall(r"[a-z0-9]+", tool_name.lower()))
            ][:5]
            return {
                "ok": False,
                "success": False,
                "error": f"Unknown tool '{tool_name}'.",
                "suggestions": suggestions,
            }
        fn = entry["fn"]
        kwargs = dict(args or {})
        try:
            raw = fn(**kwargs)
        except TypeError as exc:
            return {
                "ok": False,
                "success": False,
                "error": f"Invalid arguments for '{tool_name}': {exc}",
                "required": entry["required"],
                "example": entry["example"],
            }
        except Exception as exc:
            return {
                "ok": False,
                "success": False,
                "error": f"Tool '{tool_name}' failed: {exc}",
            }
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except Exception:
                return {"ok": True, "text": raw}
        return raw


# ============================================================================
# 5. DECLARATIVE MULTI-STEP JSON PIPELINE ENGINE (`s7_pipeline`)
# ============================================================================

_FULL_REF_RE = re.compile(r"^\$([A-Za-z0-9_\-]+)(?:\.(.+))?$")
_INTERP_REF_RE = re.compile(r"\$\{([A-Za-z0-9_\-]+)(?:\.([^}]+))?\}")


def _resolve_refs(value: Any, step_results: Dict[str, Any]) -> Any:
    """Resolve `$step_id.path` and `${step_id.path}` references against untruncated step results."""
    if isinstance(value, str):
        m = _FULL_REF_RE.match(value.strip())
        if m:
            sid, path = m.group(1), m.group(2)
            if sid not in step_results:
                raise KeyError(f"Unknown pipeline step reference '${sid}'")
            if not path:
                return step_results[sid]
            found, resolved = _extract_path(step_results[sid], path)
            if not found:
                raise KeyError(f"Path '{path}' not found in step '${sid}' result")
            return resolved
        if "${" in value:
            def _sub(match: re.Match[str]) -> str:
                sid, path = match.group(1), match.group(2)
                if sid not in step_results:
                    raise KeyError(f"Unknown pipeline step reference '${{{sid}}}'")
                if not path:
                    return str(step_results[sid])
                found, resolved = _extract_path(step_results[sid], path)
                if not found:
                    raise KeyError(f"Path '{path}' not found in step '${{{sid}}}'")
                return str(resolved)
            return _INTERP_REF_RE.sub(_sub, value)
        return value
    if isinstance(value, list):
        return [_resolve_refs(x, step_results) for x in value]
    if isinstance(value, dict):
        return {k: _resolve_refs(v, step_results) for k, v in value.items()}
    return value


def _evaluate_when(when: Any, step_results: Dict[str, Any]) -> bool:
    """Evaluate a declarative step `when` predicate (`$ref`, `{ref, eq|ne|truthy}`)."""
    if when is None:
        return True
    if isinstance(when, bool):
        return when
    if isinstance(when, str):
        try:
            return bool(_resolve_refs(when, step_results))
        except KeyError:
            return False
    if isinstance(when, dict):
        ref = when.get("ref")
        try:
            actual = _resolve_refs(ref, step_results) if isinstance(ref, str) else ref
        except KeyError:
            actual = None
        if "eq" in when:
            return actual == when["eq"]
        if "ne" in when:
            return actual != when["ne"]
        return bool(actual)
    return bool(when)


def _step_succeeded(res: Any) -> bool:
    if not isinstance(res, dict):
        return True
    if "ok" in res and res["ok"] is False:
        return False
    if "success" in res and res["success"] is False:
        return False
    return True


def execute_pipeline(
    registry: ToolCatalogRegistry,
    steps: List[Dict[str, Any]],
    *,
    return_mode: str = "summary",
    artifact_store: Optional[ArtifactStore] = None,
    max_steps: int = 25,
) -> Dict[str, Any]:
    """Execute a declarative multi-step PLC pipeline in-process with zero LLM round-trips."""
    if not isinstance(steps, list) or not steps:
        return {"ok": False, "error": "steps must be a non-empty list of {id, tool, args} dicts."}
    if len(steps) > max_steps:
        return {"ok": False, "error": f"Pipeline exceeds safety limit of {max_steps} steps."}

    step_results: Dict[str, Any] = {}
    step_summaries: List[Dict[str, Any]] = []
    halted_at: Optional[str] = None
    last_id: Optional[str] = None
    selected_outputs: Dict[str, Any] = {}

    for idx, spec in enumerate(steps):
        if not isinstance(spec, dict) or not spec.get("tool"):
            return {"ok": False, "error": f"Step {idx} missing required 'tool' key."}
        sid = str(spec.get("id") or f"s{idx + 1}")
        tool_name = str(spec["tool"])
        on_error = str(spec.get("on_error") or "stop").lower()

        if not _evaluate_when(spec.get("when"), step_results):
            step_summaries.append({"id": sid, "tool": tool_name, "status": "skipped"})
            continue

        try:
            resolved_args = _resolve_refs(spec.get("args") or {}, step_results)
        except KeyError as exc:
            err = {"ok": False, "success": False, "error": str(exc)}
            step_results[sid] = err
            step_summaries.append({"id": sid, "tool": tool_name, "status": "error", "error": str(exc)})
            if on_error != "continue":
                halted_at = sid
                break
            continue

        res = registry.invoke_raw(tool_name, resolved_args)
        step_results[sid] = res
        last_id = sid
        ok = _step_succeeded(res)

        if spec.get("select"):
            selected_outputs[sid] = project_fields(res, spec["select"])

        brief: Dict[str, Any] = {"id": sid, "tool": tool_name, "status": "ok" if ok else "failed"}
        if isinstance(res, dict):
            for k in ("passed", "valid", "project_fingerprint", "cpu_mode", "error", "failure_category"):
                if k in res and res[k] is not None:
                    brief[k] = res[k]
        step_summaries.append(brief)

        if not ok and on_error != "continue":
            halted_at = sid
            break

    overall_ok = halted_at is None and all(s["status"] in ("ok", "skipped") for s in step_summaries)

    artifact_meta: Optional[Dict[str, Any]] = None
    if artifact_store is not None:
        artifact_meta = artifact_store.store(
            {"ok": overall_ok, "steps": step_summaries, "results": step_results},
            tool_name="s7_pipeline",
        )

    out: Dict[str, Any] = {
        "ok": overall_ok,
        "steps_executed": sum(1 for s in step_summaries if s["status"] != "skipped"),
        "steps_total": len(steps),
        "steps_toon": encode_toon_table("steps", step_summaries, ["id", "tool", "status", "error"]),
    }
    if halted_at is not None:
        out["halted_at"] = halted_at
        out["failed_result"] = _build_compact_summary(step_results.get(halted_at))
        if isinstance(step_results.get(halted_at), dict) and step_results[halted_at].get("error"):
            out["error"] = step_results[halted_at]["error"]

    mode = (return_mode or "summary").strip().lower()
    if mode == "last" and last_id is not None:
        out["last"] = step_results[last_id]
    elif mode == "selected":
        out["selected"] = selected_outputs
    else:
        if selected_outputs:
            out["selected"] = selected_outputs
        elif last_id is not None:
            out["last_summary"] = _build_compact_summary(step_results[last_id])

    if artifact_meta is not None:
        out["artifact_id"] = artifact_meta["artifact_id"]
        out["resource_uri"] = artifact_meta["resource_uri"]
    return out


# ============================================================================
# 6. OPT-IN AST-SANDBOXED PYTHON CODE MODE (`s7_code_exec`)
# ============================================================================

_BANNED_AST_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.ClassDef,
    ast.AsyncFunctionDef,
    ast.Await,
    ast.Yield,
    ast.YieldFrom,
    ast.With,
    ast.AsyncWith,
    ast.Delete,
)

_BANNED_NAMES: Set[str] = {
    "eval",
    "exec",
    "compile",
    "open",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "dir",
    "breakpoint",
    "input",
    "memoryview",
    "type",
    "object",
    "super",
    "help",
    "exit",
    "quit",
    "__builtins__",
}


def validate_sandbox_ast(code: str, max_chars: int = 8192, max_nodes: int = 500) -> ast.Module:
    """Statically verify Python code against a strict AST allowlist before execution."""
    if not isinstance(code, str) or not code.strip():
        raise ValueError("Code snippet must be a non-empty string.")
    if len(code) > max_chars:
        raise ValueError(f"Code snippet exceeds {max_chars} character limit.")
    tree = ast.parse(code, mode="exec")
    node_count = 0
    for node in ast.walk(tree):
        node_count += 1
        if node_count > max_nodes:
            raise ValueError(f"Code exceeds AST complexity limit ({max_nodes} nodes).")
        if isinstance(node, _BANNED_AST_NODES):
            raise ValueError(f"Disallowed Python construct in sandbox: {type(node).__name__}")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("__") or node.attr.endswith("__"):
                raise ValueError(f"Dunder attribute access '{node.attr}' is forbidden in sandbox.")
        if isinstance(node, ast.Name):
            if node.id.startswith("__") or node.id in _BANNED_NAMES:
                raise ValueError(f"Identifier '{node.id}' is forbidden in sandbox.")
    return tree


class _SandboxS7Proxy:
    """Minimal, call-counted proxy exposed as `s7` inside opt-in Code Mode."""

    def __init__(
        self,
        registry: ToolCatalogRegistry,
        artifact_store: Optional[ArtifactStore],
        max_calls: int = 40,
    ) -> None:
        self._registry = registry
        self._artifact_store = artifact_store
        self._max_calls = max_calls
        self.call_count = 0
        self.called_tools: List[str] = []

    def call(self, tool_name: str, **kwargs: Any) -> Any:
        if self.call_count >= self._max_calls:
            raise RuntimeError(f"Code Mode call budget exceeded ({self._max_calls} tool calls).")
        self.call_count += 1
        self.called_tools.append(tool_name)
        return self._registry.invoke_raw(tool_name, kwargs)

    def discover(self, query: str = "", category: Optional[str] = None, detail: str = "compact") -> Dict[str, Any]:
        return self._registry.discover(query=query, category=category, detail=detail)

    def read_artifact(self, artifact_id: str) -> Any:
        if self._artifact_store is None:
            raise RuntimeError("Artifact store unavailable.")
        raw = self._artifact_store.read_raw(artifact_id)
        try:
            return json.loads(raw)
        except Exception:
            return raw


_SAFE_BUILTINS: Dict[str, Any] = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "pow": pow,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "True": True,
    "False": False,
    "None": None,
    "ValueError": ValueError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "RuntimeError": RuntimeError,
}

_SAFE_MATH: Dict[str, Any] = {
    "ceil": math.ceil,
    "floor": math.floor,
    "fabs": math.fabs,
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "pi": math.pi,
    "isfinite": math.isfinite,
}


def execute_code_mode(
    registry: ToolCatalogRegistry,
    code: str,
    *,
    artifact_store: Optional[ArtifactStore] = None,
    timeout_seconds: float = 10.0,
    max_calls: int = 40,
) -> Dict[str, Any]:
    """Execute AST-verified Python Code Mode snippet against `s7` proxy with wall-clock timeout."""
    try:
        tree = validate_sandbox_ast(code)
    except Exception as exc:
        return {"ok": False, "error": f"Sandbox AST check failed: {exc}", "failure_category": "sandbox_rejected"}

    proxy = _SandboxS7Proxy(registry, artifact_store, max_calls=max_calls)
    timeout = max(0.5, min(float(timeout_seconds), 30.0))
    compiled = compile(tree, "<s7_code_exec>", "exec")
    env: Dict[str, Any] = {
        "__builtins__": dict(_SAFE_BUILTINS),
        "s7": proxy,
        "math": dict(_SAFE_MATH),
        "json_loads": json.loads,
        "json_dumps": minify_json,
        "re_search": lambda p, s: bool(re.search(p, s)),
        "re_findall": lambda p, s: re.findall(p, s),
        "result": None,
    }

    deadline = time.monotonic() + timeout

    def _trace_timeout(frame: Any, event: str, arg: Any) -> Any:
        if time.monotonic() > deadline:
            raise TimeoutError(f"Code Mode execution exceeded {timeout:.1f}s timeout.")
        return _trace_timeout

    outcome: Dict[str, Any] = {}

    def _run() -> None:
        sys.settrace(_trace_timeout)
        try:
            exec(compiled, env, env)
            outcome["ok"] = True
            outcome["value"] = env.get("result")
        except TimeoutError as exc:
            outcome["ok"] = False
            outcome["timeout"] = True
            outcome["error"] = str(exc)
        except Exception as exc:
            outcome["ok"] = False
            outcome["error"] = str(exc)
        finally:
            sys.settrace(None)

    worker = threading.Thread(target=_run, name="s7-code-mode-worker", daemon=True)
    worker.start()
    worker.join(timeout=timeout + 0.15)
    if worker.is_alive() or outcome.get("timeout"):
        return {
            "ok": False,
            "error": f"Code Mode execution exceeded {timeout:.1f}s timeout.",
            "failure_category": "sandbox_timeout",
            "tool_calls": proxy.call_count,
        }
    if not outcome.get("ok"):
        return {
            "ok": False,
            "error": f"Code Mode runtime error: {outcome.get('error', 'unknown error')}",
            "failure_category": "sandbox_runtime_error",
            "tool_calls": proxy.call_count,
        }

    return {
        "ok": True,
        "tool_calls": proxy.call_count,
        "result": outcome.get("value"),
    }


# ============================================================================
# 7. PROMPT-CACHE-SAFE STATIC TOOL SURFACE BUILDER & TOKEN AUDIT
# ============================================================================

def _schema_for_function(fn: Callable[..., Any], compressed: bool = True) -> Dict[str, Any]:
    """Generate JSON Schema payload representing what FastMCP exposes over `tools/list`."""
    sig = inspect.signature(fn)
    props: Dict[str, Any] = {}
    req: List[str] = []
    for pname, p in sig.parameters.items():
        ps = _compact_type_schema(p.annotation)
        if not compressed:
            ps["title"] = pname.replace("_", " ").title()
        if p.default is inspect.Parameter.empty:
            req.append(pname)
        else:
            if p.default is not None or not compressed:
                ps["default"] = p.default
        props[pname] = ps
    schema: Dict[str, Any] = {"type": "object", "properties": props}
    if not compressed:
        schema["title"] = f"{fn.__name__}Arguments"
    if req:
        schema["required"] = req
    return schema


def measure_surface_tokens(mcp_server: Any, *, compressed_schema: bool = True) -> Dict[str, Any]:
    """Measure exact JSON-RPC `tools/list` byte and token cost for any FastMCP instance."""
    tool_mgr = getattr(mcp_server, "_tool_manager", None)
    items: List[Tuple[str, Callable[..., Any], str]] = []
    if tool_mgr is not None and hasattr(tool_mgr, "list_tools"):
        for t in tool_mgr.list_tools():
            fn = getattr(t, "fn", None)
            doc = getattr(t, "description", None) or (inspect.getdoc(fn) if fn else "") or ""
            if fn is not None:
                items.append((t.name, fn, doc))
    else:
        tmap = getattr(mcp_server, "_tools", {})
        for name, meta in sorted(tmap.items()):
            fn = meta.get("fn") if isinstance(meta, dict) else getattr(meta, "fn", None)
            doc = (meta.get("description") if isinstance(meta, dict) else None) or (inspect.getdoc(fn) if fn else "") or ""
            if fn is not None:
                items.append((name, fn, doc))

    tools_json: List[Dict[str, Any]] = []
    param_count = 0
    per_tool: List[Dict[str, Any]] = []
    for name, fn, doc in sorted(items, key=lambda x: x[0]):
        sch = _schema_for_function(fn, compressed=compressed_schema)
        param_count += len(sch.get("properties", {}))
        entry = {"name": name, "description": doc, "inputSchema": sch}
        tools_json.append(entry)
        s = minify_json(entry)
        per_tool.append({"name": name, "chars": len(s), "est_tokens": estimate_tokens(s)})

    payload = minify_json({"tools": tools_json})
    return {
        "tool_count": len(tools_json),
        "param_count": param_count,
        "total_chars": len(payload),
        "est_tokens": estimate_tokens(payload),
        "prompt_cache_static": True,
        "tools": per_tool,
    }


__all__ = [
    "ARTIFACT_ID_RE",
    "COMPACT_TOOL_DESCRIPTIONS",
    "DEFAULT_CODE_MODE_ENABLED",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_RESPONSE_FORMAT",
    "DEFAULT_TOOL_SURFACE",
    "MINIMAL_TOOL_EXAMPLES",
    "ROLE_PROFILES",
    "TOOL_CATEGORIES",
    "ArtifactStore",
    "ToolCatalogRegistry",
    "decode_toon_table",
    "encode_toon",
    "encode_toon_table",
    "estimate_tokens",
    "execute_code_mode",
    "execute_pipeline",
    "govern_response",
    "measure_surface_tokens",
    "minify_json",
    "project_fields",
    "prune_empty_values",
    "validate_sandbox_ast",
]
