#!/usr/bin/env python3
"""Unified deterministic verification runner for simatic7-mcp.

Embodies Lauren Tan's (SpaceXSI) verification pyramid in one reproducible command:
  1. Static syntax compile check (py_compile)
  2. flake8 (exact CI flags including F401 unused imports)
  3. Custom AST/signature/version/token/exception invariants
  4. Unit & property-based fuzz test suite (pytest or unittest fallback)
  5. Live stdio + Streamable HTTP MCP protocol E2E smoke test
  6. CLI smoke checks (doctor, token-audit, export-pdf --demo)
  7. Optional package build validation (--with-build)
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_stage(name: str, cmd: List[str], timeout: float = 180.0, optional: bool = False) -> Dict[str, Any]:
    t0 = time.perf_counter()
    exe = shutil.which(cmd[0]) if cmd and "/" not in cmd[0] and "\\" not in cmd[0] else (cmd[0] if cmd else None)
    if exe is None:
        return {
            "stage": name,
            "status": "SKIP" if optional else "FAIL",
            "duration_ms": 0.0,
            "detail": f"Command not found: {cmd[0]}",
        }
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "stage": name,
            "status": "FAIL",
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "detail": f"Timed out after {timeout:.0f}s",
        }
    dur = round((time.perf_counter() - t0) * 1000.0, 1)
    combined = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode == 0:
        return {
            "stage": name,
            "status": "PASS",
            "duration_ms": dur,
            "detail": combined.splitlines()[-1] if combined else "OK",
        }
    return {
        "stage": name,
        "status": "FAIL",
        "duration_ms": dur,
        "detail": combined[-2000:],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Unified verification pyramid runner for simatic7-mcp")
    ap.add_argument("--json", action="store_true", help="Emit JSON summary report")
    ap.add_argument("--with-build", action="store_true", help="Also verify sdist/wheel build via `python -m build`")
    ap.add_argument("--fail-fast", action="store_true", help="Stop at the first failing stage")
    ap.add_argument("--skip-e2e", action="store_true", help="Skip live subprocess E2E smoke test")
    args = ap.parse_args()

    py = sys.executable
    stages: List[Dict[str, Any]] = []

    def exec_stage(name: str, cmd: List[str], timeout: float = 180.0, optional: bool = False) -> bool:
        res = _run_stage(name, cmd, timeout=timeout, optional=optional)
        stages.append(res)
        if not args.json:
            print(f"[{res['status']:4s}] {name:<32s} {res['duration_ms']:7.1f} ms")
            if res["status"] == "FAIL":
                print(res["detail"])
        return res["status"] != "FAIL"

    # 1. Bytecode compile check
    py_targets = [
        "simatic_s7_mcp_server.py",
        "lad_converter.py",
        "scripts/check_invariants.py",
        "scripts/feature_map.py",
        "scripts/verify.py",
    ] + [str(p.relative_to(REPO_ROOT)) for p in sorted((REPO_ROOT / "simatic_s7_mcp").glob("*.py"))]
    ok = exec_stage("py_compile", [py, "-m", "py_compile", *py_targets])
    if not ok and args.fail_fast:
        return 1

    # 2. flake8 (exact CI flags including F401 unused imports)
    has_flake8 = subprocess.run([py, "-m", "flake8", "--version"], capture_output=True).returncode == 0
    if has_flake8:
        ok = exec_stage(
            "flake8 (CI E9,F401,F63,F7,F82)",
            [
                py, "-m", "flake8",
                "simatic_s7_mcp_server.py", "lad_converter.py", "simatic_s7_mcp", "tests", "scripts",
                "--select=E9,F401,F63,F7,F82", "--show-source", "--statistics",
            ],
        )
        if not ok and args.fail_fast:
            return 1
    else:
        stages.append({
            "stage": "flake8 (CI E9,F401,F63,F7,F82)",
            "status": "SKIP",
            "duration_ms": 0.0,
            "detail": "flake8 not installed in this Python environment",
        })
        if not args.json:
            print(f"[SKIP] {'flake8 (CI E9,F401,F63,F7,F82)':<32s}     0.0 ms (not installed)")

    # 3. Custom AST/signature/version/token/exception invariants
    ok = exec_stage("AST & repo invariants", [py, "scripts/check_invariants.py"])
    if not ok and args.fail_fast:
        return 1

    # 3b. Machine-checked Feature Map (44 tools / 6 resources / 4 prompts)
    ok = exec_stage("Feature Map (44/6/4 coverage)", [py, "scripts/feature_map.py"])
    if not ok and args.fail_fast:
        return 1

    # 4. Unit + property-based fuzz tests (pytest when installed, else stdlib unittest)
    has_pytest = subprocess.run([py, "-m", "pytest", "--version"], capture_output=True).returncode == 0
    if has_pytest:
        test_cmd = [py, "-m", "pytest", "-q"]
        if args.skip_e2e:
            test_cmd.extend(["--ignore=tests/test_live_mcp_transports_e2e.py"])
        ok = exec_stage("pytest (unit + fuzz + e2e)", test_cmd, timeout=240.0)
    else:
        ok = exec_stage("unittest (unit + fuzz + e2e)", [py, "-m", "unittest", "discover", "-s", "tests", "-q"], timeout=240.0)
    if not ok and args.fail_fast:
        return 1

    # 5. Live CLI smoke checks (doctor, token-audit, export-pdf --demo)
    with tempfile.TemporaryDirectory(prefix="s7_verify_pdf_") as td:
        demo_pdf = str(Path(td) / "demo_dossier.pdf")
        for label, cli_args in (
            ("cli: doctor", [py, "simatic_s7_mcp_server.py", "doctor"]),
            ("cli: token-audit", [py, "simatic_s7_mcp_server.py", "token-audit"]),
            ("cli: export-pdf --demo", [py, "simatic_s7_mcp_server.py", "export-pdf", "--demo", "--output", demo_pdf]),
        ):
            ok = exec_stage(label, cli_args, timeout=60.0)
            if not ok and args.fail_fast:
                return 1
        pdf_p = Path(demo_pdf)
        if pdf_p.is_file() and pdf_p.read_bytes().startswith(b"%PDF-1.4"):
            stages.append({"stage": "cli: demo PDF magic check", "status": "PASS", "duration_ms": 0.0, "detail": f"{pdf_p.stat().st_size} bytes"})
            if not args.json:
                print(f"[PASS] {'cli: demo PDF magic check':<32s}     0.0 ms ({pdf_p.stat().st_size} bytes)")
        else:
            stages.append({"stage": "cli: demo PDF magic check", "status": "FAIL", "duration_ms": 0.0, "detail": "Demo PDF missing or invalid header"})
            if not args.json:
                print(f"[FAIL] {'cli: demo PDF magic check':<32s}     0.0 ms")

    # 6. Optional clean packaging, twine metadata & installed-wheel smoke check
    if args.with_build:
        with tempfile.TemporaryDirectory(prefix="s7_build_") as bd:
            build_cmd = [py, "-m", "build", "--outdir", bd]
            # Debian/Ubuntu venvs may lack ensurepip; use --no-isolation when needed
            has_ensurepip = subprocess.run([py, "-c", "import ensurepip"], capture_output=True).returncode == 0
            if not has_ensurepip:
                build_cmd.insert(3, "--no-isolation")
            ok = exec_stage("package build (sdist+wheel)", build_cmd, timeout=180.0)
            if not ok and args.fail_fast:
                return 1

            dist_files = sorted(str(p) for p in Path(bd).iterdir() if p.suffix in (".whl", ".gz"))
            has_twine = subprocess.run([py, "-m", "twine", "--version"], capture_output=True).returncode == 0
            if has_twine and dist_files:
                ok = exec_stage("twine check (metadata)", [py, "-m", "twine", "check", *dist_files], timeout=60.0)
                if not ok and args.fail_fast:
                    return 1
            elif not has_twine:
                stages.append({"stage": "twine check (metadata)", "status": "SKIP", "duration_ms": 0.0, "detail": "twine not installed"})
                if not args.json:
                    print(f"[SKIP] {'twine check (metadata)':<32s}     0.0 ms (not installed)")

            wheels = [p for p in Path(bd).glob("*.whl")]
            if wheels:
                with tempfile.TemporaryDirectory(prefix="s7_whl_smoke_") as wd:
                    # Unpack wheel directly into isolated directory (zero repo checkout on sys.path)
                    import zipfile
                    unpack_dir = Path(wd) / "site"
                    unpack_dir.mkdir(parents=True, exist_ok=True)
                    with zipfile.ZipFile(wheels[0], "r") as zf:
                        zf.extractall(unpack_dir)
                    whl_pdf = Path(wd) / "whl_demo.pdf"
                    smoke_code = "\n".join([
                        "import sys",
                        "from pathlib import Path",
                        f"ud = Path({str(unpack_dir)!r}).resolve()",
                        "sys.path.insert(0, str(ud))",
                        "import simatic_s7_mcp_server as s, lad_converter as lc, simatic_s7_mcp as pkg",
                        "for m in (s, lc, pkg):",
                        "    mp = Path(m.__file__).resolve()",
                        "    assert mp.is_relative_to(ud), f'Wheel isolation breach: {m.__name__} loaded from {mp}'",
                        "s.main(['doctor'])",
                        f"rc = s.main(['export-pdf', '--demo', '--output', {str(whl_pdf)!r}])",
                        "assert rc in (0, None), rc",
                        f"b = Path({str(whl_pdf)!r}).read_bytes()",
                        "assert b.startswith(b'%PDF-1.4') and b.rstrip().endswith(b'%%EOF')",
                        "print(f'isolated wheel smoke OK ({len(b)} bytes)')",
                    ])
                    # Run with cwd=wd and -I/-P-style isolation excluding repo root
                    smoke_env = {k: v for k, v in __import__("os").environ.items() if k != "PYTHONPATH"}
                    t0 = time.perf_counter()
                    proc = subprocess.run(
                        [py, "-c", smoke_code],
                        cwd=wd,
                        env=smoke_env,
                        capture_output=True,
                        text=True,
                        timeout=60.0,
                    )
                    dur = round((time.perf_counter() - t0) * 1000.0, 1)
                    if proc.returncode == 0:
                        stages.append({"stage": "wheel smoke (outside repo)", "status": "PASS", "duration_ms": dur, "detail": proc.stdout.strip()})
                        if not args.json:
                            print(f"[PASS] {'wheel smoke (outside repo)':<32s} {dur:7.1f} ms")
                    else:
                        detail = (proc.stdout + "\n" + proc.stderr).strip()[-1500:]
                        stages.append({"stage": "wheel smoke (outside repo)", "status": "FAIL", "duration_ms": dur, "detail": detail})
                        if not args.json:
                            print(f"[FAIL] {'wheel smoke (outside repo)':<32s} {dur:7.1f} ms\n{detail}")
                        if args.fail_fast:
                            return 1

    # 7. Node health responder syntax check
    if shutil.which("node") and (REPO_ROOT / "dev_server.mjs").is_file():
        exec_stage("node -c dev_server.mjs", ["node", "-c", "dev_server.mjs"])

    failed = [s for s in stages if s["status"] == "FAIL"]
    passed = [s for s in stages if s["status"] == "PASS"]
    skipped = [s for s in stages if s["status"] == "SKIP"]

    if args.json:
        print(json.dumps({
            "ok": len(failed) == 0,
            "passed": len(passed),
            "failed": len(failed),
            "skipped": len(skipped),
            "stages": stages,
        }, indent=2))
    else:
        print(f"\nSummary: {len(passed)} passed, {len(failed)} failed, {len(skipped)} skipped.")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
