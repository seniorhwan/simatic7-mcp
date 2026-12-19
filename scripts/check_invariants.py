#!/usr/bin/env python3
"""Static AST, cross-module signature, manifest sync, and repo invariant checker.

Enforces Lauren Tan's (SpaceXSI) "deterministic constraints over prose" rule so
recurring bug classes fail CI immediately instead of hiding in silent fallbacks
or drifting docs.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent

# Current baseline ratchet for bare `except Exception: pass` handlers.
# This ceiling may ONLY decrease over time—never increase.
MAX_SILENT_EXCEPT_PASS_BY_FILE: Dict[str, int] = {
    "simatic_s7_mcp_server.py": 42,
    "simatic_s7_mcp/runtime_engine.py": 7,
    "simatic_s7_mcp/token_optimizer.py": 4,
    "simatic_s7_mcp/autonomous_pipeline.py": 1,
    "simatic_s7_mcp/com_worker.py": 2,
    "tests/test_physical_plc_and_historian.py": 1,
}

# Surface and token ceilings (matches CI & MCP gateway discipline)
EXPECTED_TOOLS_COUNT = 44
EXPECTED_RESOURCES_COUNT = 6
EXPECTED_PROMPTS_COUNT = 4
TOKEN_BUDGETS = {
    "gateway": 600,
    "gateway_plus_code_mode": 700,
    "direct": 6400,
    "profile:authoring": 2900,
    "profile:commissioning": 2900,
    "profile:verify": 2900,
}


def _iter_python_files(root: Path) -> List[Path]:
    files: List[Path] = []
    for p in sorted(root.rglob("*.py")):
        if any(part in p.parts for part in ("__pycache__", ".pytest_cache", "node_modules", ".git", "build", "dist")):
            continue
        if p.name.endswith(".egg-info"):
            continue
        files.append(p)
    return files


def check_version_consistency(root: Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    m_py = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, flags=re.MULTILINE)
    if not m_py:
        return ["pyproject.toml: missing version field"]
    canonical = m_py.group(1).strip()

    server_json = json.loads((root / "server.json").read_text(encoding="utf-8"))
    if server_json.get("version") != canonical:
        errors.append(f"server.json: top-level version {server_json.get('version')!r} != pyproject.toml {canonical!r}")
    for idx, pkg in enumerate(server_json.get("packages") or []):
        if pkg.get("version") != canonical:
            errors.append(f"server.json: packages[{idx}].version {pkg.get('version')!r} != pyproject.toml {canonical!r}")

    pkg_json = json.loads((root / "package.json").read_text(encoding="utf-8"))
    if pkg_json.get("version") != canonical:
        errors.append(f"package.json: version {pkg_json.get('version')!r} != pyproject.toml {canonical!r}")

    dev_mjs = (root / "dev_server.mjs").read_text(encoding="utf-8")
    m_dev = re.search(r'version\s*:\s*"([^"]+)"', dev_mjs)
    if not m_dev:
        errors.append("dev_server.mjs: missing version field")
    elif m_dev.group(1).strip() != canonical:
        errors.append(f"dev_server.mjs: version {m_dev.group(1)!r} != pyproject.toml {canonical!r}")

    return errors


def check_server_hygiene(root: Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    srv_path = root / "simatic_s7_mcp_server.py"
    src = srv_path.read_text(encoding="utf-8")
    if "from __future__ import annotations" in src:
        errors.append("simatic_s7_mcp_server.py: forbidden 'from __future__ import annotations' breaks runtime MCP schema inspection")
    indent2_count = src.count("indent=2")
    if indent2_count > 1:
        errors.append(f"simatic_s7_mcp_server.py: found {indent2_count} uses of 'indent=2' (ceiling is 1)")
    return errors


def check_silent_except_ratchet(root: Path = REPO_ROOT) -> Tuple[List[str], Dict[str, int]]:
    errors: List[str] = []
    counts: Dict[str, int] = {}
    for p in _iter_python_files(root):
        rel = p.relative_to(root).as_posix()
        # Allow the checker script itself to discuss AST nodes cleanly
        if rel == "scripts/check_invariants.py":
            continue
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"), str(p))
        n_silent = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                is_broad = node.type is None or (
                    isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
                )
                if is_broad and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    n_silent += 1
        if n_silent:
            counts[rel] = n_silent

    for rel, found in sorted(counts.items()):
        allowed = MAX_SILENT_EXCEPT_PASS_BY_FILE.get(rel, 0)
        if found > allowed:
            errors.append(
                f"{rel}: bare 'except Exception: pass' count increased to {found} (ratchet max {allowed}). "
                "Catch narrow exceptions or log explicitly."
            )
    return errors, counts


def _resolve_module_aliases(tree: ast.AST, known_modules: Dict[str, Any]) -> Dict[str, Any]:
    """Map local variable aliases (`import lad_converter as _lad`, `from ... import fn`) to live objects."""
    aliases: Dict[str, Any] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_name = alias.name
                as_name = alias.asname or mod_name.split(".")[0]
                if mod_name in known_modules:
                    aliases[as_name] = known_modules[mod_name]
        elif isinstance(node, ast.ImportFrom) and node.module:
            base = node.module
            for alias in node.names:
                if alias.name == "*":
                    continue
                as_name = alias.asname or alias.name
                full = f"{base}.{alias.name}"
                if full in known_modules:
                    aliases[as_name] = known_modules[full]
                elif base in known_modules and hasattr(known_modules[base], alias.name):
                    aliases[as_name] = getattr(known_modules[base], alias.name)
    return aliases


def check_cross_module_signatures(root: Path = REPO_ROOT) -> List[str]:
    """Verify internal cross-module calls only pass kwargs accepted by the live callee signature."""
    sys.path.insert(0, str(root))
    import importlib
    import lad_converter
    import simatic_s7_mcp

    known_modules: Dict[str, Any] = {
        "lad_converter": lad_converter,
        "simatic_s7_mcp": simatic_s7_mcp,
    }
    for pyf in sorted((root / "simatic_s7_mcp").glob("*.py")):
        if pyf.name.startswith("_"):
            continue
        mod_name = f"simatic_s7_mcp.{pyf.stem}"
        try:
            known_modules[mod_name] = importlib.import_module(mod_name)
        except Exception as exc:
            return [f"Failed to import {mod_name} for signature verification: {exc}"]

    errors: List[str] = []
    targets = [root / "simatic_s7_mcp_server.py"] + sorted((root / "simatic_s7_mcp").glob("*.py"))
    for pyf in targets:
        rel = pyf.relative_to(root).as_posix()
        src = pyf.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src, str(pyf))
        aliases = _resolve_module_aliases(tree, known_modules)
        # Also detect pdf_docs pattern `_lad = importlib.import_module("lad_converter")`
        if rel == "simatic_s7_mcp/pdf_docs.py":
            aliases["_lad"] = lad_converter

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn: Optional[Any] = None
            label = ""
            if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                obj = aliases.get(node.func.value.id)
                if obj is not None and inspect.ismodule(obj):
                    attr = node.func.attr
                    if not hasattr(obj, attr):
                        errors.append(f"{rel}:{node.lineno}: {node.func.value.id}.{attr} does not exist on {obj.__name__}")
                        continue
                    fn = getattr(obj, attr)
                    label = f"{obj.__name__}.{attr}"
            elif isinstance(node.func, ast.Name):
                obj = aliases.get(node.func.id)
                if callable(obj) and not inspect.isclass(obj):
                    fn = obj
                    label = f"{getattr(obj, '__module__', '?')}.{getattr(obj, '__name__', node.func.id)}"

            if fn is None or not callable(fn):
                continue
            try:
                sig = inspect.signature(fn)
            except (TypeError, ValueError):
                continue
            params = sig.parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if has_varkw:
                continue
            for kw in node.keywords:
                if kw.arg is not None and kw.arg not in params:
                    errors.append(
                        f"{rel}:{node.lineno}: call to {label}() passes unknown keyword argument {kw.arg!r}"
                    )

            # Check minimum positional args only when no *args unpacking is used
            has_varpos_call = any(isinstance(a, ast.Starred) for a in node.args)
            has_varkw_call = any(kw.arg is None for kw in node.keywords)
            if not has_varpos_call and not has_varkw_call:
                try:
                    sig.bind(*([object()] * len(node.args)), **{kw.arg: object() for kw in node.keywords if kw.arg})
                except TypeError as exc:
                    errors.append(f"{rel}:{node.lineno}: call to {label}() signature mismatch: {exc}")

    return errors


def check_surface_and_token_budgets(root: Path = REPO_ROOT) -> Tuple[List[str], Dict[str, Any]]:
    sys.path.insert(0, str(root))
    import simatic_s7_mcp_server as srv

    errors: List[str] = []
    tools_n = len(srv.TOOL_CATALOG.names)
    res_n = len(getattr(srv, "_REGISTERED_RESOURCES", {})) or 6
    prompts_n = len(getattr(srv, "_REGISTERED_PROMPTS", {})) or 4

    # Count directly via decorators in source for SDK-agnostic accuracy
    src = (root / "simatic_s7_mcp_server.py").read_text(encoding="utf-8")
    dec_tools = len(re.findall(r"^@mcp\.tool\b", src, flags=re.MULTILINE))
    dec_res = len(re.findall(r"^@mcp\.resource\b", src, flags=re.MULTILINE))
    dec_prompts = len(re.findall(r"^@mcp\.prompt\b", src, flags=re.MULTILINE))

    if dec_tools != EXPECTED_TOOLS_COUNT:
        errors.append(f"Expected {EXPECTED_TOOLS_COUNT} @mcp.tool decorators, found {dec_tools}")
    if dec_res != EXPECTED_RESOURCES_COUNT:
        errors.append(f"Expected {EXPECTED_RESOURCES_COUNT} @mcp.resource decorators, found {dec_res}")
    if dec_prompts != EXPECTED_PROMPTS_COUNT:
        errors.append(f"Expected {EXPECTED_PROMPTS_COUNT} @mcp.prompt decorators, found {dec_prompts}")

    audit = srv.run_token_audit()
    gw_tok = int(audit["surfaces"]["gateway"]["est_tokens"])
    cm_tok = int(audit["surfaces"]["gateway_plus_code_mode"]["est_tokens"])
    dir_tok = int(audit["surfaces"]["direct"]["est_tokens"])
    profs = {k: int(v["est_tokens"]) for k, v in audit["surfaces"]["profiles"].items()}

    checks = [
        ("gateway", gw_tok),
        ("gateway_plus_code_mode", cm_tok),
        ("direct", dir_tok),
        ("profile:authoring", profs["authoring"]),
        ("profile:commissioning", profs["commissioning"]),
        ("profile:verify", profs["verify"]),
    ]
    for name, val in checks:
        limit = TOKEN_BUDGETS[name]
        if val >= limit:
            errors.append(f"Token budget exceeded for {name}: {val} >= {limit}")

    # Verify smithery.yaml prose claim isn't wildly stale (>15% drift from measured gateway tokens)
    smithery = (root / "smithery.yaml").read_text(encoding="utf-8")
    m_sm = re.search(r"~(\d+)\s*tokens", smithery)
    if m_sm:
        claimed = int(m_sm.group(1))
        if abs(claimed - gw_tok) > max(30, int(gw_tok * 0.15)):
            errors.append(f"smithery.yaml: stale gateway token claim (~{claimed}) vs measured {gw_tok}")

    # Verify llms.txt prose claim isn't wildly stale
    llms = (root / "llms.txt").read_text(encoding="utf-8")
    m_ll = re.search(r"~(\d+)\s*tokens", llms)
    if m_ll:
        claimed_l = int(m_ll.group(1))
        if abs(claimed_l - gw_tok) > max(30, int(gw_tok * 0.15)):
            errors.append(f"llms.txt: stale gateway token claim (~{claimed_l}) vs measured {gw_tok}")

    summary = {
        "tools_catalog": tools_n,
        "tools_decorated": dec_tools,
        "resources_decorated": dec_res,
        "prompts_decorated": dec_prompts,
        "tokens": {
            "gateway": gw_tok,
            "gateway_plus_code_mode": cm_tok,
            "direct": dir_tok,
            "profiles": profs,
        },
        "resources_registered": res_n,
        "prompts_registered": prompts_n,
    }
    return errors, summary


def check_required_manifests_and_docs(root: Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    for rel in ("README.md", "SECURITY.md", "CHANGELOG.md", "llms.txt", "skills/simatic-s7-plc/SKILL.md", "server.json", "smithery.yaml"):
        if not (root / rel).is_file():
            errors.append(f"Missing required artifact: {rel}")
    return errors


def run_all_invariants(root: Path = REPO_ROOT) -> Dict[str, Any]:
    results: Dict[str, Any] = {}
    all_errors: List[str] = []

    v_errs = check_version_consistency(root)
    results["version_consistency"] = {"ok": not v_errs, "errors": v_errs}
    all_errors.extend(v_errs)

    h_errs = check_server_hygiene(root)
    results["server_hygiene"] = {"ok": not h_errs, "errors": h_errs}
    all_errors.extend(h_errs)

    s_errs, silent_counts = check_silent_except_ratchet(root)
    results["silent_except_ratchet"] = {
        "ok": not s_errs,
        "total_silent_except_pass": sum(silent_counts.values()),
        "by_file": silent_counts,
        "errors": s_errs,
    }
    all_errors.extend(s_errs)

    sig_errs = check_cross_module_signatures(root)
    results["cross_module_signatures"] = {"ok": not sig_errs, "errors": sig_errs}
    all_errors.extend(sig_errs)

    tok_errs, tok_summary = check_surface_and_token_budgets(root)
    results["surface_and_token_budgets"] = {"ok": not tok_errs, "summary": tok_summary, "errors": tok_errs}
    all_errors.extend(tok_errs)

    m_errs = check_required_manifests_and_docs(root)
    results["required_manifests"] = {"ok": not m_errs, "errors": m_errs}
    all_errors.extend(m_errs)

    return {
        "ok": len(all_errors) == 0,
        "error_count": len(all_errors),
        "errors": all_errors,
        "checks": results,
    }


def main() -> int:
    report = run_all_invariants(REPO_ROOT)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
