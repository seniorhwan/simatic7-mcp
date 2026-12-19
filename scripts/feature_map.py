#!/usr/bin/env python3
"""Machine-checked Feature Map verification artifact for simatic7-mcp.

Cross-references the live registered MCP server surface (44 tools, 6 resources,
4 prompts) against:
  1. Static TOOL_CATALOG integrity (no phantom or unregistered tools)
  2. Compressed schema generation (every tool produces valid compact JSON schema)
  3. Gateway discovery reachability (`s7_discover` finds every tool by exact name)
  4. Automated test-suite coverage (every tool/resource/prompt referenced in tests/)

Emits a deterministic JSON artifact with `--json` or a crisp summary table.
Exits non-zero if any registered surface capability is unmapped or broken.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Set

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_test_code_tokens(root: Path) -> Dict[str, Set[str]]:
    """Extract real executable code string literals and identifiers via AST (ignores comments & docstrings)."""
    string_literals: Set[str] = set()
    identifiers: Set[str] = set()
    for p in sorted((root / "tests").glob("*.py")):
        src = p.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src, filename=str(p))
        docstring_ids: Set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                    if isinstance(node.body[0].value.value, str):
                        docstring_ids.add(id(node.body[0].value))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_ids:
                string_literals.add(node.value)
            elif isinstance(node, ast.Name):
                identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)
            elif isinstance(node, ast.FunctionDef):
                identifiers.add(node.name)
    return {"strings": string_literals, "idents": identifiers}


def _token_in_code(needle: str, tokens: Dict[str, Set[str]], *, exact_ident: bool = True) -> bool:
    if exact_ident and needle in tokens["idents"]:
        return True
    for s in tokens["strings"]:
        if needle == s:
            return True
        if exact_ident:
            if re.search(rf"\b{re.escape(needle)}\b", s):
                return True
        elif needle in s:
            return True
    return False


def _extract_registered_surface(srv: Any) -> Dict[str, List[str]]:
    direct_srv = srv.create_mcp_server("direct", False)
    tools: Set[str] = set()
    tool_mgr = getattr(direct_srv, "_tool_manager", None)
    if tool_mgr is not None and hasattr(tool_mgr, "list_tools"):
        tools = {t.name for t in tool_mgr.list_tools()}
    else:
        tools = set(srv.TOOL_CATALOG.names)

    server_src = (REPO_ROOT / "simatic_s7_mcp_server.py").read_text(encoding="utf-8")
    resources = sorted(set(re.findall(r'@mcp\.resource\("([^"]+)"', server_src)))
    prompts = sorted(set(re.findall(r'@mcp\.prompt\(\)\s*\ndef\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(', server_src)))
    return {
        "tools": sorted(tools),
        "resources": resources,
        "prompts": prompts,
    }


def build_feature_map(root: Path = REPO_ROOT) -> Dict[str, Any]:
    import simatic_s7_mcp_server as srv

    surface = _extract_registered_surface(srv)
    tokens = _load_test_code_tokens(root)
    catalog_names = set(srv.TOOL_CATALOG.names)
    live_tools = set(surface["tools"])

    phantom_in_catalog = sorted(catalog_names - live_tools)
    missing_from_catalog = sorted(live_tools - catalog_names)

    tool_entries: List[Dict[str, Any]] = []
    unverified_tools: List[str] = []
    undiscoverable_tools: List[str] = []
    broken_schemas: List[str] = []

    for name in surface["tools"]:
        # 1. Schema generation check
        schema_ok = True
        try:
            detail = srv.TOOL_CATALOG.discover(tools=[name], detail="schema")
            schema_ok = bool(detail) and name in json.dumps(detail)
        except Exception:
            schema_ok = False
        if not schema_ok:
            broken_schemas.append(name)

        # 2. Discovery check
        disc_ok = False
        try:
            d = srv.TOOL_CATALOG.discover(query=name, detail="names", limit=20)
            disc_ok = name in json.dumps(d)
        except Exception:
            disc_ok = False
        if not disc_ok:
            undiscoverable_tools.append(name)

        # 3. Real AST code reference check (comments & docstrings excluded)
        in_tests = _token_in_code(name, tokens, exact_ident=True)
        if not in_tests:
            unverified_tools.append(name)

        tool_entries.append({
            "name": name,
            "in_catalog": name in catalog_names,
            "schema_ok": schema_ok,
            "discoverable": disc_ok,
            "referenced_in_tests": in_tests,
            "verified": (name in catalog_names and schema_ok and disc_ok and in_tests),
        })

    resource_entries: List[Dict[str, Any]] = []
    unverified_resources: List[str] = []
    for uri in surface["resources"]:
        stem = uri.split("{", 1)[0]
        in_tests = _token_in_code(uri, tokens, exact_ident=False) or _token_in_code(stem, tokens, exact_ident=False)
        if not in_tests:
            unverified_resources.append(uri)
        resource_entries.append({
            "uri": uri,
            "referenced_in_tests": in_tests,
            "verified": in_tests,
        })

    prompt_entries: List[Dict[str, Any]] = []
    unverified_prompts: List[str] = []
    for pname in surface["prompts"]:
        in_tests = _token_in_code(pname, tokens, exact_ident=True)
        if not in_tests:
            unverified_prompts.append(pname)
        prompt_entries.append({
            "name": pname,
            "referenced_in_tests": in_tests,
            "verified": in_tests,
        })

    all_ok = (
        not phantom_in_catalog
        and not missing_from_catalog
        and not broken_schemas
        and not undiscoverable_tools
        and not unverified_tools
        and not unverified_resources
        and not unverified_prompts
    )

    return {
        "ok": all_ok,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "sdk_family": getattr(srv, "MCP_SDK_FAMILY", "unknown"),
        "surface_totals": {
            "tools": len(surface["tools"]),
            "resources": len(surface["resources"]),
            "prompts": len(surface["prompts"]),
        },
        "verified_counts": {
            "tools": sum(1 for e in tool_entries if e["verified"]),
            "resources": sum(1 for e in resource_entries if e["verified"]),
            "prompts": sum(1 for e in prompt_entries if e["verified"]),
        },
        "gaps": {
            "phantom_in_catalog": phantom_in_catalog,
            "missing_from_catalog": missing_from_catalog,
            "broken_schemas": broken_schemas,
            "undiscoverable_tools": undiscoverable_tools,
            "unverified_tools": unverified_tools,
            "unverified_resources": unverified_resources,
            "unverified_prompts": unverified_prompts,
        },
        "tools": tool_entries,
        "resources": resource_entries,
        "prompts": prompt_entries,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify complete Feature Map coverage for simatic7-mcp")
    ap.add_argument("--json", action="store_true", help="Emit full JSON verification artifact")
    args = ap.parse_args()

    fmap = build_feature_map(REPO_ROOT)
    if args.json:
        print(json.dumps(fmap, indent=2))
    else:
        st = fmap["surface_totals"]
        vc = fmap["verified_counts"]
        print(
            f"Feature Map ({fmap['sdk_family']}, py{fmap['python_version']}): "
            f"tools {vc['tools']}/{st['tools']}, "
            f"resources {vc['resources']}/{st['resources']}, "
            f"prompts {vc['prompts']}/{st['prompts']}"
        )
        for k, vals in fmap["gaps"].items():
            if vals:
                print(f"  [GAP] {k}: {vals}")
    return 0 if fmap["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
