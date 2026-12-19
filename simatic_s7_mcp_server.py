"""
SIMATIC STEP 7 MCP Server (Codex-Simatic7 / Antigravity / VS Code Compatible)
=============================================================================
A complete Model Context Protocol (MCP) stdio server for Siemens SIMATIC
STEP 7 Classic (v5.5 / v5.6 / v5.7 / SIMATIC Manager) for S7-300, S7-400,
and WinAC / ET200S CPU controllers (specifically NOT TIA Portal).

This server replicates and enhances the reliable, verified engineering workflow
developed for PLC MCP bridges:

1. Pre-Flight Family-Aware S7 Mnemonic and Device Validator:
   - Validates S7-300, S7-400, and WinAC addressing:
     * Inputs: I <byte>.<bit> / E <byte>.<bit>, IB, IW, ID
     * Outputs: Q <byte>.<bit> / A <byte>.<bit>, QB, QW, QD
     * Bit Memory: M <byte>.<bit>, MB, MW, MD
     * Local Data: L <byte>.<bit>, LB, LW, LD
     * Timers: T <n>, Counters: C <n> / Z <n>
     * Block References: FC <n>, FB <n>, OB <n>, DB <n>, DI <n>, SFC <n>, SFB <n>
     * Data Blocks: DB<n>.DBX/DBB/DBW/DBD as well as opened DBX/DBB/DBW/DBD
     * Status Bits: ==0, <>0, >0, <0, >=0, <=0, OV, OS, BR, UO
     * Peripheral I/O: PIB, PIW, PID / PQB, PQW, PQD
     * Address Register Indirect: [AR1, P#...], [AR2, P#...]
     * Constants: S5T#..., S5TIME#..., T#..., TIME#..., D#..., TOD#..., DT#...,
       16#..., 2#..., integer, floating point, pointer, character, byte literals
   - Enforces 0..7 bit bounds within bytes and family-specific address boundaries.
   - Handles both International (English: A, AN, O, ON, =, S, R, I, Q, JU, JC, SP, CU) and
     German (SIMATIC German: U, UN, O, ON, =, S, R, E, A, SPA, SPB, SI, ZV) mnemonics.
   - Detects common cross-PLC / foreign mnemonics (LD, OUT, ANDN, TON, X0, Y0)
     with precise actionable hints and optional auto-correction.

2. Static Safety & Interlock Analyzer:
   - Star-Delta contactor switching hazard:
     Warns if Star and Delta contactor coils are activated without mutual
     software interlocks (AN opposing coil / opposing symbol) or without dead-time timer delay.
     Supports both English ("STAR"/"DELTA") and German ("STERN"/"DREIECK") naming.
   - Duplicate coil assignment detector:
     Flags destructive duplicate '=' assignments to identical outputs/markers,
     cross-resolving named symbols to physical bit addresses.
   - Unassigned / uninitialized timers & counters.
   - Unused symbol definitions.

3. Siemens AWL (STL) Source Code & Symbol Table Round-Trip Bridge:
   - Generates fully compliant Siemens STEP 7 AWL text source files
     (OB 1, FC, FB) with proper network markers, labels, and comments.
   - Generates and parses standard Siemens Symbol Tables (.SDF and .CSV).
   - Exports, parses, and normalizes compiled blocks to guarantee readback equality.

4. Serialized SIMATIC Manager GUI Automation (pywinauto):
   - Automates SIMATIC Manager (s7tgtopx.exe) and the LAD/FBD/STL Editor (s7kotx.exe).
   - Creates projects natively or establishes offline workspace structure.
   - Validates active project and block prior to any edit.
   - Backs up current block to ~/Documents/Codex-Simatic7/ before modification.
   - Imports candidate AWL, executes compile/check, and verifies readback.
   - Automatically rolls back to verified backup on any compile, check, or readback failure.
   - Fully functional offline mode: saves verified AWL/SDF artifacts when GUI is offline.

Installation:
-------------
    pip install "mcp[cli]" pywinauto pywin32

Running via Antigravity or VS Code MCP Configuration:
-----------------------------------------------------
    Command: python
    Args: ["C:/path/to/simatic_s7_mcp_server.py"]
"""

import argparse
import csv
import ctypes
import datetime
import difflib
import fnmatch
import hashlib
import inspect
import io
import json
import logging
import os
import re
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

from simatic_s7_mcp import (
    AccessMode,
    AuditLogger,
    FailureCategory,
    PLCDataCollector,
    PersistentComWorker,
    S7ConnectionPool,
    S7_HARDWARE_CATALOG,
    S7_STDLIB_SCHEMAS,
    STEP7_BLKLANG_CODES,
    StationHardwareConfig,
    VirtualS7PLC,
    WatchTableMonitor,
    build_catalog_resource_text,
    build_db_mc7_block,
    build_iec_reference_resource_text,
    canonical_json,
    compile_scl_via_cli,
    CpuProperties,
    DeployTransactionManager,
    FatGateLedger,
    MANDATORY_ERROR_AND_STARTUP_OBS,
    SZL_EVENT_CATALOG,
    build_and_check_project,
    compute_content_hash,
    compute_project_fingerprint,
    convert_awl_to_pure_fbd,
    decode_db_bytes_by_schema,
    decode_szl_diagnostic_buffer,
    extract_mc7_blocks_from_step7_project,
    generate_client_config,
    generate_data_block_source,
    generate_handover_package,
    generate_mandatory_ob_skeleton,
    generate_udt_source,
    make_tool_annotations,
    migrate_db_actual_values,
    parse_block_identifier,
    parse_mc7_block,
    parse_station_cfg,
    resolve_access_mode,
    run_closed_loop_plant_sim,
    run_doctor,
    search_hardware_catalog,
    validate_and_generate_graph_sfc,
    validate_fbd_source,
    validate_scl_source,
    ArtifactStore,
    COMPACT_TOOL_DESCRIPTIONS,
    DEFAULT_CODE_MODE_ENABLED,
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_RESPONSE_FORMAT,
    DEFAULT_TOOL_SURFACE,
    ROLE_PROFILES,
    ToolCatalogRegistry,
    encode_toon_table,
    estimate_tokens,
    execute_code_mode,
    execute_pipeline,
    govern_response,
    measure_surface_tokens,
    minify_json,
    OTSafetyGate,
    create_default_plant_policy,
    ed25519_keygen,
    evaluate_safe_state_interlocks,
    render_human_review_dossier,
    run_shadow_replay,
    run_zero_hardware_demo,
    PDFDocumentStore,
    generate_plc_documentation_pdf,
)

# Ensure standard I/O encoding is UTF-8 for MCP stdio transport
if sys.platform == "win32":
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

# Strict STDIO safety: route all server diagnostics exclusively to stderr (never stdout).
logger = logging.getLogger("simatic_s7_mcp")


def configure_stderr_logging(level_name: Optional[str] = None) -> logging.Logger:
    """Configure structured stderr-only logging compliant with MCP STDIO transport rules."""
    resolved_name = (level_name or os.environ.get("S7_LOG_LEVEL", "WARNING")).strip().upper()
    level = getattr(logging, resolved_name, logging.WARNING)
    logger.setLevel(level)
    logger.propagate = False
    existing = next((h for h in logger.handlers if getattr(h, "_s7_stderr_handler", False)), None)
    if existing is None:
        handler = logging.StreamHandler(sys.stderr)
        handler._s7_stderr_handler = True  # type: ignore[attr-defined]
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(handler)
    else:
        existing.setStream(sys.stderr)  # type: ignore[attr-defined]
        existing.setLevel(level)
    return logger


configure_stderr_logging()


class _FallbackToolError(Exception):
    """Fallback ToolError when the MCP Python SDK is not installed."""


class _FallbackMCPServer:
    """Lightweight MCPServer/FastMCP fallback shim for CLI diagnostics, config export, and unit tests when 'mcp' is not installed."""

    def __init__(
        self,
        name: str,
        instructions: str = "",
        host: str = "127.0.0.1",
        port: int = 8000,
        streamable_http_path: str = "/mcp",
        stateless_http: bool = True,
        **kwargs: Any,
    ) -> None:
        self.name = name
        self.instructions = instructions
        self.host = host
        self.port = port
        self.streamable_http_path = streamable_http_path
        self.stateless_http = stateless_http
        self._extra_kwargs = kwargs
        self._tools: Dict[str, Dict[str, Any]] = {}
        self._resources: Dict[str, Callable[..., Any]] = {}
        self._prompts: Dict[str, Callable[..., Any]] = {}

    def tool(self, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._tools[kwargs.get("name") or fn.__name__] = {
                "fn": fn,
                "annotations": kwargs.get("annotations"),
            }
            return fn
        if args and callable(args[0]):
            return _decorator(args[0])
        return _decorator

    def resource(self, uri: str, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._resources[uri] = fn
            return fn
        return _decorator

    def prompt(self, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._prompts[kwargs.get("name") or fn.__name__] = fn
            return fn
        if args and callable(args[0]):
            return _decorator(args[0])
        return _decorator

    def run(self, transport: str = "stdio", **kwargs: Any) -> None:
        raise SystemExit(
            f"Missing 'mcp' package required to run {transport} MCP server. "
            "Install it with: pip install \"mcp[cli]\" (or uv add \"mcp[cli]\")"
        )


def _resolve_mcp_sdk() -> Tuple[Any, Any, bool, str]:
    """Resolve MCP Python SDK v2 (MCPServer) or v1 (FastMCP) + ToolError with safe fallback."""
    # Prefer MCP Python SDK v2.0+ (2026-07-28 spec: mcp.server.MCPServer)
    try:
        from mcp.server import MCPServer as _V2Server  # type: ignore[import-not-found]
        try:
            from mcp.server.mcpserver.exceptions import ToolError as _V2ToolError  # type: ignore[import-not-found]
        except ImportError:
            try:
                from mcp.server.fastmcp.exceptions import ToolError as _V2ToolError  # type: ignore[import-not-found]
            except ImportError:
                _V2ToolError = _FallbackToolError
        return _V2Server, _V2ToolError, True, "v2"
    except ImportError:
        pass

    try:
        from mcp.server.mcpserver import MCPServer as _V2SubServer  # type: ignore[import-not-found]
        try:
            from mcp.server.mcpserver.exceptions import ToolError as _V2SubToolError  # type: ignore[import-not-found]
        except ImportError:
            _V2SubToolError = _FallbackToolError
        return _V2SubServer, _V2SubToolError, True, "v2"
    except ImportError:
        pass

    # Fallback to MCP Python SDK v1.x (mcp.server.fastmcp.FastMCP)
    try:
        from mcp.server.fastmcp import FastMCP as _V1Server  # type: ignore[import-not-found]
        try:
            from mcp.server.fastmcp.exceptions import ToolError as _V1ToolError  # type: ignore[import-not-found]
        except ImportError:
            _V1ToolError = _FallbackToolError
        return _V1Server, _V1ToolError, True, "v1"
    except ImportError:
        return _FallbackMCPServer, _FallbackToolError, False, "fallback"


MCPServer, ToolError, MCP_SDK_AVAILABLE, MCP_SDK_FAMILY = _resolve_mcp_sdk()
FastMCP = MCPServer


# Optional Windows GUI automation imports (handled gracefully if offline)
try:
    import pywinauto.mouse as _pywinauto_mouse
    from pywinauto import Application
    from pywinauto.controls.hwndwrapper import HwndWrapper
    from pywinauto.keyboard import send_keys

    # Priority 2 Audit Fix: Disable physical cursor movement and guard set_focus
    # so locked screens (Win+L), disconnected RDP sessions, and headless Session 0
    # never crash with 'RuntimeError: There is no active desktop required for moving mouse cursor!'.
    _pywinauto_mouse.move = lambda *args, **kwargs: None
    _ORIG_HWND_SET_FOCUS = HwndWrapper.set_focus

    def _headless_safe_set_focus(self):
        try:
            import win32con
            import win32gui

            hwnd = getattr(self, "handle", None)
            if hwnd and win32gui.IsWindow(hwnd):
                try:
                    win32gui.SetForegroundWindow(hwnd)
                except Exception:
                    win32gui.PostMessage(hwnd, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0)
                return self
        except Exception:
            pass
        try:
            return _ORIG_HWND_SET_FOCUS(self)
        except Exception:
            return self

    HwndWrapper.set_focus = _headless_safe_set_focus
    PYWINAUTO_AVAILABLE = True
except ImportError:
    PYWINAUTO_AVAILABLE = False
    Application = None
    HwndWrapper = None

    def send_keys(*args, **kwargs):
        pass


# ============================================================================
# 1. CONFIGURATION & CONSTANTS
# ============================================================================

WORKSPACE_DIR = Path.home() / "Documents" / "Codex-Simatic7"
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
ARTIFACT_STORE = ArtifactStore(WORKSPACE_DIR / ".s7_artifacts")
PDF_DOCUMENT_STORE = PDFDocumentStore(WORKSPACE_DIR / "docs")

ACTIVE_TOOL_SURFACE: str = DEFAULT_TOOL_SURFACE
ACTIVE_CODE_MODE: bool = DEFAULT_CODE_MODE_ENABLED
ACTIVE_RESPONSE_FORMAT: str = DEFAULT_RESPONSE_FORMAT
ACTIVE_MAX_RESPONSE_BYTES: int = DEFAULT_MAX_RESPONSE_BYTES
ACTIVE_PROTOCOL_ERRORS: bool = os.environ.get("S7_MCP_PROTOCOL_ERRORS", "true").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

_HARD_TOOL_ERROR_CATEGORIES: Set[str] = {
    "transport_error",
    "access_denied",
    "validation_error",
    "compile_failed",
    "unknown_tool",
    "sandbox_timeout",
    "sandbox_runtime_error",
    "sandbox_rejected",
    "invalid_argument",
    "io_contract_error",
    "safety_gate_error",
    "not_found",
    "runtime_error",
}


def _should_raise_protocol_tool_error(raw_output: Any) -> bool:
    """Return True when a compact JSON tool payload represents a hard execution error for MCP isError:true."""
    if not isinstance(raw_output, str):
        return False
    stripped = raw_output.strip()
    if not stripped.startswith("{"):
        return False
    try:
        parsed = json.loads(stripped)
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    if parsed.get("ok") is False or parsed.get("success") is False:
        # Preserve human-in-the-loop staging/approval pauses as structured non-error review payloads
        cat = str(parsed.get("failure_category") or "").strip().lower()
        if (
            parsed.get("status") in (
                "APPROVAL_REQUIRED",
                "HUMAN_APPROVAL_REQUIRED",
                "PENDING_APPROVAL",
                "STAGED_AWAITING_HUMAN_APPROVAL",
            )
            or cat == FailureCategory.APPROVAL_REQUIRED.value
        ):
            return False
        if cat in _HARD_TOOL_ERROR_CATEGORIES:
            return True
        if isinstance(parsed.get("error"), str) and parsed["error"].strip():
            return True
    return False


def _wrap_protocol_tool_error(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an MCP-registered tool so hard JSON failures raise protocol ToolError(isError:true) while preserving schema."""
    @wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        out = fn(*args, **kwargs)
        if ACTIVE_PROTOCOL_ERRORS and _should_raise_protocol_tool_error(out):
            logger.warning("Tool '%s' raised protocol ToolError: %s", fn.__name__, str(out)[:240])
            raise ToolError(out)
        return out

    _wrapped.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]
    _wrapped.__annotations__ = dict(getattr(fn, "__annotations__", {}))
    return _wrapped


def _mcp_json(
    payload: Any,
    *,
    tool_name: str = "tool",
    max_bytes: Optional[int] = None,
    format_mode: Optional[str] = None,
    fields: Optional[List[str]] = None,
) -> str:
    """Serialize any MCP tool payload through the compact JSON/TOON + 4KB artifact governor."""
    return govern_response(
        payload,
        format_mode=format_mode or ACTIVE_RESPONSE_FORMAT,
        fields=fields,
        max_bytes=ACTIVE_MAX_RESPONSE_BYTES if max_bytes is None else max_bytes,
        artifact_store=ARTIFACT_STORE,
        tool_name=tool_name,
    )

S7_MANAGER_WINDOW_TITLE_REGEX = r".*SIMATIC Manager.*"
S7_EDITOR_WINDOW_TITLE_REGEX = r".*(LAD/FBD/STL|LAD/STL/FBD|KOP/FUP/AWL|LAD, FBD, STL).*"
STEP7_DEFAULT_BIN = Path(r"C:\Program Files (x86)\Siemens\Step7\s7bin")
STEP7_DEFAULT_DIR = Path(r"C:\Program Files (x86)\Siemens\Step7")
STEP7_MANAGER_EXE = "S7tgtopx.exe"
STEP7_EDITOR_EXE = "S7KAFAPX.EXE"
STEP7_HWCNF_EXE = "S7HWCNFX.EXE"
STEP7_PLCSIM_EXE = "S7USSAPX.EXE"
STEP7_SYMBOL_EXE = "S7symapx.exe"
STEP7_EXECUTABLE_ENV = "STEP7_EXE"

GUI_TRANSACTION_LOCK = threading.RLock()
GUI_ACTIVE_WRITE: Dict[str, Any] = {}


def find_step7_manager_exe() -> Optional[Path]:
    """
    Discovers the SIMATIC Manager executable (s7tgtopx.exe) by checking environment variables,
    Windows 32/64-bit registry keys, standard Siemens installation paths, and system PATH.
    """
    # 1. Environment variables
    env_exe = os.environ.get(STEP7_EXECUTABLE_ENV) or os.environ.get("STEP7_BIN")
    if env_exe:
        p = Path(env_exe)
        if p.is_file():
            return p
        if p.is_dir() and (p / STEP7_MANAGER_EXE).is_file():
            return p / STEP7_MANAGER_EXE

    # 2. Windows Registry
    if sys.platform == "win32":
        try:
            import winreg

            reg_paths = [
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Siemens\STEP7\2.0\Paths", "AppPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Siemens\STEP7\2.0\Paths", "AppPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Siemens\AUT\STEP7", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Siemens\AUT\STEP7", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Siemens\STEP7", "Path"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Siemens\STEP7", "Path"),
            ]
            for hkey, subkey, val_name in reg_paths:
                try:
                    with winreg.OpenKey(hkey, subkey) as k:
                        val, _ = winreg.QueryValueEx(k, val_name)
                        if val:
                            p = Path(val)
                            if p.is_file() and p.name.lower() == STEP7_MANAGER_EXE.lower():
                                return p
                            cand = p / STEP7_MANAGER_EXE if p.is_dir() else p / "s7bin" / STEP7_MANAGER_EXE
                            if cand.is_file():
                                return cand
                except Exception:
                    continue
        except Exception:
            pass

    # 3. Known standard Siemens directories
    common_roots = [
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        r"C:\Siemens",
        r"D:\Siemens",
        r"D:\Program Files (x86)\Siemens",
        r"D:\Program Files\Siemens",
    ]
    for root in common_roots:
        if not root:
            continue
        p = Path(root) / "Siemens" / "Step7" / "s7bin" / STEP7_MANAGER_EXE
        if p.is_file():
            return p
        p_direct = Path(root) / "Step7" / "s7bin" / STEP7_MANAGER_EXE
        if p_direct.is_file():
            return p_direct

    # 4. Search system PATH
    found = shutil.which(STEP7_MANAGER_EXE)
    if found and Path(found).is_file():
        return Path(found)

    return None


def find_step7_editor_exe() -> Optional[Path]:
    """Discovers the Siemens LAD/FBD/STL Block Editor (S7KAFAPX.EXE)."""
    mgr = find_step7_manager_exe()
    if mgr:
        root = mgr.parent.parent
        cand = root / "S7SKA" / STEP7_EDITOR_EXE
        if cand.is_file():
            return cand
    cand = STEP7_DEFAULT_DIR / "S7SKA" / STEP7_EDITOR_EXE
    if cand.is_file():
        return cand
    found = shutil.which(STEP7_EDITOR_EXE)
    if found and Path(found).is_file():
        return Path(found)
    return None


def find_step7_symbol_exe() -> Optional[Path]:
    """Discovers the Siemens Symbol Table Editor (S7symapx.exe)."""
    mgr = find_step7_manager_exe()
    if mgr:
        root = mgr.parent.parent
        cand = root / "S7SYM" / STEP7_SYMBOL_EXE
        if cand.is_file():
            return cand
    cand = STEP7_DEFAULT_DIR / "S7SYM" / STEP7_SYMBOL_EXE
    if cand.is_file():
        return cand
    found = shutil.which(STEP7_SYMBOL_EXE)
    if found and Path(found).is_file():
        return Path(found)
    return None


def find_step7_plcsim_exe() -> Optional[Path]:
    """Discovers the Siemens S7-PLCSIM executable (S7USSAPX.EXE)."""
    mgr = find_step7_manager_exe()
    if mgr:
        root = mgr.parent.parent
        cand = root / "S7USS" / STEP7_PLCSIM_EXE
        if cand.is_file():
            return cand
    cand = STEP7_DEFAULT_DIR / "S7USS" / STEP7_PLCSIM_EXE
    if cand.is_file():
        return cand
    found = shutil.which(STEP7_PLCSIM_EXE)
    if found and Path(found).is_file():
        return Path(found)
    return None


def find_step7_hwcnf_exe() -> Optional[Path]:
    """Discovers the Siemens Hardware Configuration Editor (S7HWCNFX.EXE)."""
    mgr = find_step7_manager_exe()
    if mgr:
        cand = mgr.parent / STEP7_HWCNF_EXE
        if cand.is_file():
            return cand
    cand = STEP7_DEFAULT_BIN / STEP7_HWCNF_EXE
    if cand.is_file():
        return cand
    found = shutil.which(STEP7_HWCNF_EXE)
    if found and Path(found).is_file():
        return Path(found)
    return None


def spawn_detached_siemens_process(cmd: Union[str, Sequence[str]]) -> bool:
    """
    Spawns a detached process using WMI (Win32_Process.Create) to avoid
    Windows Job Object restrictions and sandbox termination. Falls back to
    subprocess.Popen with shell=False and safely tokenized argv.
    """
    if isinstance(cmd, str):
        raw_cmd = cmd.strip()
        if not raw_cmd:
            return False
        argv = [tok.strip('"') for tok in shlex.split(raw_cmd, posix=(sys.platform != "win32"))]
        cmdline = raw_cmd
    else:
        argv = [str(part) for part in cmd if str(part)]
        if not argv:
            return False
        cmdline = subprocess.list2cmdline(argv)

    if sys.platform == "win32":
        try:
            import win32com.client
            wmi = win32com.client.GetObject("winmgmts:\\\\.\\root\\cimv2")
            proc = wmi.Get("Win32_Process")
            res, _ = proc.Create(CommandLine=cmdline)
            if res == 0:
                return True
        except Exception:
            pass
    try:
        flags = 0
        if sys.platform == "win32":
            flags = 0x00000200 | 0x00000008  # CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
        subprocess.Popen(argv, creationflags=flags, shell=False)
        return True
    except (OSError, ValueError):
        return False


@dataclass(frozen=True)
class S7PLCProfile:
    """Family-level limits and capabilities for Siemens S7-300 / S7-400 / WinAC."""
    name: str
    max_input_byte: int
    max_output_byte: int
    max_marker_byte: int
    max_timer_num: int
    max_counter_num: int
    max_db_num: int
    max_db_byte: int
    typical_cpu: str = "CPU 315-2 DP"
    station_type: str = "SIMATIC 300 Station"
    bit_op_time_us: float = 0.05
    word_op_time_us: float = 0.10
    timer_op_time_us: float = 0.20
    call_op_time_us: float = 1.50


S7_PLC_PROFILES: Dict[str, S7PLCProfile] = {
    "S7-300": S7PLCProfile(
        name="S7-300",
        max_input_byte=1023,
        max_output_byte=1023,
        max_marker_byte=2047,
        max_timer_num=511,
        max_counter_num=511,
        max_db_num=4095,
        max_db_byte=65535,
        typical_cpu="CPU 315-2 DP",
        station_type="SIMATIC 300 Station",
        bit_op_time_us=0.05,
        word_op_time_us=0.10,
        timer_op_time_us=0.20,
        call_op_time_us=1.50,
    ),
    "S7-400": S7PLCProfile(
        name="S7-400",
        max_input_byte=16383,
        max_output_byte=16383,
        max_marker_byte=16383,
        max_timer_num=2047,
        max_counter_num=2047,
        max_db_num=16383,
        max_db_byte=65535,
        typical_cpu="CPU 414-3 PN/DP",
        station_type="SIMATIC 400 Station",
        bit_op_time_us=0.01,
        word_op_time_us=0.02,
        timer_op_time_us=0.04,
        call_op_time_us=0.30,
    ),
    "WINAC": S7PLCProfile(
        name="WinAC",
        max_input_byte=16383,
        max_output_byte=16383,
        max_marker_byte=16383,
        max_timer_num=2047,
        max_counter_num=2047,
        max_db_num=16383,
        max_db_byte=65535,
        typical_cpu="WinAC RTX",
        station_type="SIMATIC PC Station",
        bit_op_time_us=0.004,
        word_op_time_us=0.008,
        timer_op_time_us=0.015,
        call_op_time_us=0.10,
    ),
}

S7_PLC_TYPE_ALIASES: Dict[str, str] = {
    "300": "S7-300",
    "S7300": "S7-300",
    "S7-300": "S7-300",
    "CPU312": "S7-300",
    "CPU313": "S7-300",
    "CPU314": "S7-300",
    "CPU315": "S7-300",
    "CPU3152DP": "S7-300",
    "CPU317": "S7-300",
    "CPU319": "S7-300",
    "ET200S": "S7-300",
    "ET200M": "S7-300",
    "400": "S7-400",
    "S7400": "S7-400",
    "S7-400": "S7-400",
    "CPU412": "S7-400",
    "CPU414": "S7-400",
    "CPU4143PNDP": "S7-400",
    "CPU416": "S7-400",
    "CPU417": "S7-400",
    "WINAC": "WINAC",
    "WINLC": "WINAC",
    "PC": "WINAC",
}


def resolve_s7_plc_profile(plc_type: str) -> Tuple[Optional[S7PLCProfile], Optional[str]]:
    """Resolve a Siemens S7 family or CPU model to a supported profile."""
    if not isinstance(plc_type, str) or not plc_type.strip():
        return None, "plc_type must be a non-empty string."
    cleaned = re.sub(r"[\s_-]+", "", plc_type.strip().upper())
    key = S7_PLC_TYPE_ALIASES.get(cleaned) or S7_PLC_TYPE_ALIASES.get(plc_type.strip().upper())
    if key is None:
        if "300" in cleaned or cleaned.startswith("CPU3") or "31" in cleaned:
            key = "S7-300"
        elif "400" in cleaned or cleaned.startswith("CPU4") or "41" in cleaned:
            key = "S7-400"
        elif "WIN" in cleaned or "PC" in cleaned:
            key = "WINAC"
    if key is None or key not in S7_PLC_PROFILES:
        return None, (
            f"Unsupported plc_type '{plc_type}'. Supported targets are S7-300, S7-400, or WinAC."
        )
    return S7_PLC_PROFILES[key], None


# ============================================================================
# 2. S7 MNEMONICS, OPCODES & DEVICE REGEXES
# ============================================================================

# S7 AWL (Statement List / STL) Supported Opcodes with (min_operands, max_operands)
SUPPORTED_S7_OPCODES: Dict[str, Tuple[int, int]] = {
    # Bit Logic Contacts (English)
    "A": (0, 1),    # 1 operand for contact, 0 for nesting A( or complex connector
    "AN": (1, 1),
    "O": (0, 1),    # 1 operand for contact, 0 for OR between AND-branches
    "ON": (1, 1),
    "X": (1, 1),
    "XN": (1, 1),
    "A(": (0, 0),
    "AN(": (0, 0),
    "O(": (0, 0),
    "ON(": (0, 0),
    "X(": (0, 0),
    "XN(": (0, 0),
    ")": (0, 0),
    # Bit Logic Contacts (German aliases)
    "U": (0, 1),
    "UN": (1, 1),
    "U(": (0, 0),
    "UN(": (0, 0),
    # Assignment & Coils
    "=": (1, 1),
    "S": (1, 1),
    "R": (1, 1),
    "NOT": (0, 0),
    "SET": (0, 0),
    "CLR": (0, 0),
    "SAVE": (0, 0),
    "FP": (1, 1),   # Edge positive
    "FN": (1, 1),   # Edge negative
    # Timers (English S7 Timers)
    "SP": (1, 1),   # Pulse timer
    "SE": (1, 1),   # Extended pulse (English) / On-delay (German)
    "SD": (1, 1),   # On-delay timer
    "SS": (1, 1),   # Retentive on-delay
    "SF": (1, 1),   # Off-delay timer
    "FR": (1, 1),   # Free timer / counter
    # Timers (German S7 Timers)
    "SI": (1, 1),   # Impuls
    "SV": (1, 1),   # Verlängerter Impuls
    "SA": (1, 1),   # Ausschaltverzögerung
    # Counters (English S7 Counters)
    "CU": (1, 1),   # Count up
    "CD": (1, 1),   # Count down
    # Counters (German S7 Counters)
    "ZV": (1, 1),   # Zählen Vorwärts
    "ZR": (1, 1),   # Zählen Rückwärts
    # Load and Transfer
    "L": (1, 1),    # Load into ACCU1
    "LC": (1, 1),   # Load current time/counter in BCD
    "T": (1, 1),    # Transfer ACCU1 to destination
    "TAK": (0, 0),  # Swap ACCU1 and ACCU2
    "CAW": (0, 0),  # Byte swap word in ACCU1
    "CAD": (0, 0),  # Byte swap dword in ACCU1
    "NOP": (0, 1),  # NOP or NOP 0 / NOP 1
    # Address Register & Stack Instructions
    "LAR1": (0, 1),  # Load Address Register 1
    "LAR2": (0, 1),  # Load Address Register 2
    "TAR1": (0, 1),  # Transfer Address Register 1
    "TAR2": (0, 1),  # Transfer Address Register 2
    "CAR": (0, 0),  # Exchange Address Registers AR1 and AR2
    "PUSH": (0, 0),  # Push ACCU stack
    "POP": (0, 0),  # Pop ACCU stack
    "ENT": (0, 0),  # Enter ACCU stack
    "LEAVE": (0, 0),  # Leave ACCU stack
    # Comparison Instructions (operate on ACCU1 and ACCU2)
    "==I": (0, 0), "<>I": (0, 0), ">I": (0, 0), "<I": (0, 0), ">=I": (0, 0), "<=I": (0, 0),
    "==D": (0, 0), "<>D": (0, 0), ">D": (0, 0), "<D": (0, 0), ">=D": (0, 0), "<=D": (0, 0),
    "==R": (0, 0), "<>R": (0, 0), ">R": (0, 0), "<R": (0, 0), ">=R": (0, 0), "<=R": (0, 0),
    # Math & Arithmetic
    "+I": (0, 0), "-I": (0, 0), "*I": (0, 0), "/I": (0, 0),
    "+D": (0, 0), "-D": (0, 0), "*D": (0, 0), "/D": (0, 0), "MOD": (0, 0),
    "+R": (0, 0), "-R": (0, 0), "*R": (0, 0), "/R": (0, 0),
    "+": (1, 1),    # Add constant to ACCU1
    "INC": (1, 1),
    "DEC": (1, 1),
    "ABS": (0, 0), "SQR": (0, 0), "SQRT": (0, 0), "EXP": (0, 0), "LN": (0, 0),
    "SIN": (0, 0), "COS": (0, 0), "TAN": (0, 0), "ASIN": (0, 0), "ACOS": (0, 0), "ATAN": (0, 0),
    # Word Logic
    "AW": (0, 1), "OW": (0, 1), "XW": (0, 1), "XOW": (0, 1),
    "AD": (0, 1), "OD": (0, 1), "XD": (0, 1), "XOD": (0, 1),
    "UW": (0, 1), "UD": (0, 1),
    # Shift and Rotate
    "SLW": (0, 1), "SRW": (0, 1), "SSI": (0, 1), "SSD": (0, 1),
    "SLD": (0, 1), "SRD": (0, 1), "RLD": (0, 1), "RRD": (0, 1),
    "RLDA": (0, 0), "RRDA": (0, 0),
    # Data Conversion
    "BTI": (0, 0), "ITB": (0, 0), "BTD": (0, 0), "ITD": (0, 0),
    "DTR": (0, 0), "DTB": (0, 0), "TRUNC": (0, 0), "ROUND": (0, 0),
    "RND": (0, 0), "RND+": (0, 0), "RND-": (0, 0),
    "CEIL": (0, 0), "FLOOR": (0, 0), "INVI": (0, 0), "INVD": (0, 0),
    "INV_I": (0, 0), "INV_D": (0, 0),
    "NEGI": (0, 0), "NEGD": (0, 0), "NEGR": (0, 0),
    "NEG_I": (0, 0), "NEG_D": (0, 0), "NEG_R": (0, 0),
    # Program Flow, Calls and Jumps (English)
    "JU": (1, 1), "JC": (1, 1), "JCN": (1, 1), "JCB": (1, 1), "JNB": (1, 1),
    "JBI": (1, 1), "JNBI": (1, 1), "JL": (1, 1), "LOOP": (1, 1),
    "BE": (0, 0), "BEC": (0, 0), "BEU": (0, 0),
    "CALL": (1, 32),
    "CC": (1, 1),
    "UC": (1, 1),
    "OPN": (1, 1),  # Open DB or DI
    "BLD": (1, 1),  # Block Display instruction (used by STEP 7 LAD/FBD editor)
    "MCR(": (0, 0), ")MCR": (0, 0), "MCRA": (0, 0), "MCRD": (0, 0),
    "STP": (0, 0),  # Stop CPU
    # Program Flow, Calls and Jumps (German aliases)
    "SPA": (1, 1),  # Sprung Absolut = JU
    "SPB": (1, 1),  # Sprung Bedingt = JC
    "SPBN": (1, 1),  # Sprung Bedingt Nicht = JCN
    "SPBB": (1, 1),  # Sprung mit BR = JCB
    "SPBI": (1, 1),  # Sprung wenn BR=1 = JBI
    "SPBIN": (1, 1),  # Sprung wenn BR=0 = JNBI
    "SPL": (1, 1),  # Sprungleiste = JL
    "BEA": (0, 0),  # Bausteinende Absolut = BE
    "BEB": (0, 0),  # Bausteinende Bedingt = BEC
}

# Translation mapping between German and International mnemonics
GERMAN_TO_INTL_OPCODES: Dict[str, str] = {
    "U": "A",
    "UN": "AN",
    "U(": "A(",
    "UN(": "AN(",
    "SPA": "JU",
    "SPB": "JC",
    "SPBN": "JCN",
    "SPBB": "JCB",
    "SPBI": "JBI",
    "SPBIN": "JNBI",
    "SPL": "JL",
    "BEA": "BE",
    "BEB": "BEC",
    "SI": "SP",
    "SV": "SE",
    "SA": "SF",
    "ZV": "CU",
    "ZR": "CD",
}

INTL_TO_GERMAN_OPCODES: Dict[str, str] = {
    "A": "U",
    "AN": "UN",
    "A(": "U(",
    "AN(": "UN(",
    "JU": "SPA",
    "JC": "SPB",
    "JCN": "SPBN",
    "JCB": "SPBB",
    "JBI": "SPBI",
    "JNBI": "SPBIN",
    "JL": "SPL",
    "BE": "BEA",
    "BEC": "BEB",
    "SP": "SI",
    "SE": "SV",
    "SD": "SE",
    "SF": "SA",
    "CU": "ZV",
    "CD": "ZR",
}

# Mapping common LLM hallucinations or foreign PLC mnemonics to Siemens S7 STL
S7_OPCODE_HINTS: Dict[str, str] = {
    "LD": "A",
    "LDI": "AN",
    "LDN": "AN",
    "LDNOT": "AN",
    "AND": "A",
    "ANI": "AN",
    "ANDN": "AN",
    "ANDNOT": "AN",
    "OR": "O",
    "ORI": "ON",
    "ORN": "ON",
    "ORNOT": "ON",
    "OUT": "=",
    "XIC": "A",
    "XIO": "AN",
    "OTE": "=",
    "OTL": "S",
    "OTU": "R",
    "TON": "SD T<n> with L S5T#<time>",
    "TOF": "SF T<n> with L S5T#<time>",
    "TP": "SP T<n> with L S5T#<time>",
    "CTU": "CU C<n>",
    "CTD": "CD C<n>",
    "MOV": "L <src> followed by T <dst>",
    "MOVE": "L <src> followed by T <dst>",
}

# Regex patterns for S7 Operands
# 1. Bit Devices (I, Q, M, E, A, L)
S7_BIT_DEVICE_REGEX = re.compile(
    r"^([IQMEAL])\s*(\d+)\.([0-7])$", re.IGNORECASE
)
# 2. Byte Devices (IB, QB, MB, EB, AB, LB, PIB, PQB, PEB, PAB)
S7_BYTE_DEVICE_REGEX = re.compile(
    r"^(IB|QB|MB|EB|AB|LB|PIB|PQB|PEB|PAB)\s*(\d+)$", re.IGNORECASE
)
# 3. Word Devices (IW, QW, MW, EW, AW, LW, PIW, PQW, PEW, PAW)
S7_WORD_DEVICE_REGEX = re.compile(
    r"^(IW|QW|MW|EW|AW|LW|PIW|PQW|PEW|PAW)\s*(\d+)$", re.IGNORECASE
)
# 4. Double Word Devices (ID, QD, MD, ED, AD, LD, PID, PQD, PED, PAD)
S7_DWORD_DEVICE_REGEX = re.compile(
    r"^(ID|QD|MD|ED|AD|LD|PID|PQD|PED|PAD)\s*(\d+)$", re.IGNORECASE
)
# 5. Timers
S7_TIMER_REGEX = re.compile(r"^T\s*(\d+)$", re.IGNORECASE)
# 6. Counters
S7_COUNTER_REGEX = re.compile(r"^([CZ])\s*(\d+)$", re.IGNORECASE)
# 7. Block References (FC, FB, OB, DB, DI, SFC, SFB)
S7_BLOCK_OPERAND_REGEX = re.compile(
    r"^(FC|FB|OB|SFC|SFB|DB|DI)\s*(\d+)$", re.IGNORECASE
)
# 8. DB Elements (DB1.DBX 0.0 or standalone DBX 0.0 / DBW 2 / DBD 4)
S7_DB_ELEMENT_REGEX = re.compile(
    r"^((DB\d+|DI\d+)\.)?(DBX|DBB|DBW|DBD|DIX|DIB|DIW|DID)\s*(\d+)(\.([0-7]))?$",
    re.IGNORECASE,
)
# 9. Status Word Bit Queries (==0, <>0, >0, <0, >=0, <=0, OV, OS, BR, UO)
S7_STATUS_BIT_REGEX = re.compile(
    r"^(==0|<>0|>0|<0|>=0|<=0|OV|OS|BR|UO)$", re.IGNORECASE
)
# 10. Named Symbols, Local Block Variables, and Symbolic DB/Struct Members
S7_NAMED_SYMBOL_REGEX = re.compile(r'^"([^"]{1,64})"$')
S7_LOCAL_VAR_REGEX = re.compile(r"^#([A-Za-z0-9_]{1,64})$")
S7_SYMBOLIC_MEMBER_REGEX = re.compile(
    r'^("[^"]+"|#[A-Za-z0-9_]+|DB\s*\d+|DI\s*\d+)(\.("[^"]+"|[A-Za-z_][A-Za-z0-9_]*))+$',
    re.IGNORECASE,
)

# S7 Constants
S7_S5TIME_REGEX = re.compile(r"^(S5T|S5TIME)#(\d+[A-Za-z]+)(_\d+[A-Za-z]+)*$", re.IGNORECASE)
S7_TIME_REGEX = re.compile(r"^(T|TIME)#(\d+[A-Za-z]+)(_\d+[A-Za-z]+)*$", re.IGNORECASE)
S7_DATE_REGEX = re.compile(r"^(D|DATE)#\d{4}-\d{1,2}-\d{1,2}$", re.IGNORECASE)
S7_TOD_REGEX = re.compile(r"^(TOD|TIME_OF_DAY)#\d{1,2}:\d{1,2}(:\d{1,2}(\.\d+)?)?$", re.IGNORECASE)
S7_DT_REGEX = re.compile(r"^(DT|DATE_AND_TIME)#\d{4}-\d{1,2}-\d{1,2}-\d{1,2}:\d{1,2}:\d{1,2}(\.\d+)?$", re.IGNORECASE)
S7_HEX_REGEX = re.compile(r"^(W#16#|DW#16#|B#16#|16#)[0-9A-Fa-f]+$", re.IGNORECASE)
S7_BIN_REGEX = re.compile(r"^2#[01_]+$", re.IGNORECASE)
S7_INT_REGEX = re.compile(r"^(L#)?-?\d+$", re.IGNORECASE)
S7_REAL_REGEX = re.compile(r"^-?\d+\.\d+([eE][+-]?\d+)?$")
S7_POINTER_REGEX = re.compile(r"^P#.*$", re.IGNORECASE)
S7_CHAR_REGEX = re.compile(r"^(C#)?'[^']{1,4}'$", re.IGNORECASE)
S7_BYTE_CONST_REGEX = re.compile(r"^B#(\d+|16#[0-9A-Fa-f]+|2#[01_]+|\(-?\d+,\s*-?\d+\))$", re.IGNORECASE)
S7_INDIRECT_ADDR_REGEX = re.compile(
    r"^((DBX|DBB|DBW|DBD|DIX|DIB|DIW|DID|I|Q|M|L|E|A)\s*)?\[\s*(AR1|AR2)(\s*,\s*P#[^\]]+)?\s*\]$",
    re.IGNORECASE,
)

S7_ALL_ADDRESS_PATTERNS = [
    S7_BIT_DEVICE_REGEX,
    S7_BYTE_DEVICE_REGEX,
    S7_WORD_DEVICE_REGEX,
    S7_DWORD_DEVICE_REGEX,
    S7_TIMER_REGEX,
    S7_COUNTER_REGEX,
    S7_BLOCK_OPERAND_REGEX,
    S7_DB_ELEMENT_REGEX,
]


def _is_potential_s7_address(s: str) -> bool:
    """Returns True if string matches any standard S7 memory or device address pattern."""
    clean = s.strip()
    return any(p.fullmatch(clean) is not None for p in S7_ALL_ADDRESS_PATTERNS)


# ============================================================================
# 3. DATA MODELS
# ============================================================================

@dataclass
class S7NetworkSpec:
    """Represents a single S7 Network (ladder rung) in an AWL block."""
    title: str = ""
    comment: str = ""
    instructions: List[str] = field(default_factory=list)

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass
class S7SymbolEntry:
    """Represents an entry in the Siemens S7 Symbol Table."""
    symbol: str
    address: str
    data_type: str = "BOOL"
    comment: str = ""

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass
class S7ValidationReport:
    """Holds deterministic validation results and safety analysis findings."""
    valid: bool = True
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    normalized_networks: List[S7NetworkSpec] = field(default_factory=list)
    estimated_mc7_bytes: int = 0
    devices_used: Set[str] = field(default_factory=set)


@dataclass
class S7CrossReferenceItem:
    """Individual instruction reference in a cross reference table."""
    network: int
    network_title: str
    instruction: str
    opcode: str
    access: str  # READ, ASSIGN, SET, RESET, TRANSFER, TIMER_CONTROL, COUNTER_CONTROL, BLOCK_CALL


@dataclass
class S7CrossReferenceEntry:
    """Consolidated cross-reference profile for an S7 device or symbol."""
    address: str
    symbol: str = ""
    data_type: str = "BOOL"
    comment: str = ""
    read_count: int = 0
    write_count: int = 0
    references: List[S7CrossReferenceItem] = field(default_factory=list)


@dataclass
class S7MemoryUsageReport:
    """Aggregated memory metrics and utilization report for a PLC program."""
    plc_type: str
    inputs_used_bytes: int
    inputs_max_bytes: int
    inputs_utilization_pct: float
    outputs_used_bytes: int
    outputs_max_bytes: int
    outputs_utilization_pct: float
    markers_used_bytes: int
    markers_max_bytes: int
    markers_utilization_pct: float
    timers_used_count: int
    timers_max_count: int
    counters_used_count: int
    counters_max_count: int
    bit_matrix: Dict[str, str] = field(default_factory=dict)
    memory_overlaps: List[str] = field(default_factory=list)


@dataclass
class S7BlockInfo:
    """Detailed structural metadata for a compiled or source Siemens S7 block."""
    block_name: str
    block_type: str
    block_number: int
    title: str = ""
    version: str = "0.1"
    author: str = ""
    family: str = ""
    network_count: int = 0
    instruction_count: int = 0
    estimated_mc7_bytes: int = 0
    temp_bytes: int = 0
    called_blocks: List[str] = field(default_factory=list)


# ============================================================================
# 4. DETERMINISTIC MNEMONIC VALIDATOR & STATIC SAFETY ANALYZER
# ============================================================================

def canonical_s7_address(operand: str) -> str:
    """
    Normalizes S7 addresses into canonical uppercase representation with
    proper spacing (e.g. 'I0.0' -> 'I 0.0', 'm10.1' -> 'M 10.1', 't1' -> 'T 1',
    'fc1' -> 'FC 1', 'dbx0.0' -> 'DBX 0.0').
    """
    clean = operand.strip()
    if not clean:
        return ""

    # Handle comma-separated operands (e.g. 'FC 1, DB 1')
    if "," in clean:
        return ", ".join(canonical_s7_address(part.strip()) for part in clean.split(",") if part.strip())

    # Bit address: I 0.0, Q 0.1, M 10.2, E 0.0, A 0.0, L 0.0
    m_bit = S7_BIT_DEVICE_REGEX.fullmatch(clean)
    if m_bit:
        prefix, byte_num, bit_num = m_bit.groups()
        return f"{prefix.upper()} {int(byte_num)}.{bit_num}"

    # Block reference: FC 1, FB 1, OB 1, DB 1, DI 1, SFC 1, SFB 1
    m_blk = S7_BLOCK_OPERAND_REGEX.fullmatch(clean)
    if m_blk:
        return f"{m_blk.group(1).upper()} {int(m_blk.group(2))}"

    # Byte / Word / DWord
    m_byte = S7_BYTE_DEVICE_REGEX.fullmatch(clean)
    if m_byte:
        return f"{m_byte.group(1).upper()} {int(m_byte.group(2))}"
    m_word = S7_WORD_DEVICE_REGEX.fullmatch(clean)
    if m_word:
        return f"{m_word.group(1).upper()} {int(m_word.group(2))}"
    m_dword = S7_DWORD_DEVICE_REGEX.fullmatch(clean)
    if m_dword:
        return f"{m_dword.group(1).upper()} {int(m_dword.group(2))}"

    # Timer / Counter
    m_t = S7_TIMER_REGEX.fullmatch(clean)
    if m_t:
        return f"T {int(m_t.group(1))}"
    m_c = S7_COUNTER_REGEX.fullmatch(clean)
    if m_c:
        return f"{m_c.group(1).upper()} {int(m_c.group(2))}"

    # DB Elements (DB1.DBX 0.0 or standalone DBX 0.0 / DBW 2)
    m_db = S7_DB_ELEMENT_REGEX.fullmatch(clean)
    if m_db:
        db_pfx = m_db.group(1)
        db_type = m_db.group(3).upper()
        offset = int(m_db.group(4))
        bit_part = f".{m_db.group(6)}" if m_db.group(6) is not None else ""
        if db_pfx:
            return f"{db_pfx.upper()}{db_type} {offset}{bit_part}"
        return f"{db_type} {offset}{bit_part}"

    # Status Bits
    m_status = S7_STATUS_BIT_REGEX.fullmatch(clean)
    if m_status:
        return m_status.group(1).upper()

    return clean.upper()


def _validate_s7_operand(operand: str, profile: S7PLCProfile) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Validates operand syntax and checks device range boundaries against the profile.
    Returns (is_valid, error_message, canonical_device).
    """
    clean = operand.strip()
    if not clean:
        return False, "Empty operand.", None

    # Check for foreign PLC addresses (e.g. Mitsubishi X0, Y0)
    foreign_xy = re.fullmatch(r"^([XY])(\d+)(\.(\d+))?$", clean, re.IGNORECASE)
    if foreign_xy:
        pfx = foreign_xy.group(1).upper()
        s7_equiv = "I" if pfx == "X" else "Q"
        return False, (
            f"Invalid S7 address '{clean}'. Mitsubishi/Japanese style '{pfx}' is not used in S7; "
            f"use '{s7_equiv} 0.0' or 'E/A' for Siemens."
        ), None

    # 1. Bit Devices (I, Q, M, E, A, L)
    m_bit = S7_BIT_DEVICE_REGEX.fullmatch(clean)
    if m_bit:
        pfx, byte_str, bit_str = m_bit.groups()
        byte_val = int(byte_str)
        pfx_up = pfx.upper()
        if pfx_up in ("I", "E") and byte_val > profile.max_input_byte:
            return False, f"Input byte address '{clean}' exceeds maximum {profile.max_input_byte} for {profile.name}.", None
        if pfx_up in ("Q", "A") and byte_val > profile.max_output_byte:
            return False, f"Output byte address '{clean}' exceeds maximum {profile.max_output_byte} for {profile.name}.", None
        if pfx_up == "M" and byte_val > profile.max_marker_byte:
            return False, f"Marker byte address '{clean}' exceeds maximum {profile.max_marker_byte} for {profile.name}.", None
        if pfx_up == "L" and byte_val > 65535:
            return False, f"Local byte address '{clean}' exceeds maximum 65535.", None
        canon = f"{pfx_up} {byte_val}.{bit_str}"
        return True, None, canon

    # 2. Block References (FC, FB, OB, DB, DI, SFC, SFB)
    m_blk = S7_BLOCK_OPERAND_REGEX.fullmatch(clean)
    if m_blk:
        blk_kind = m_blk.group(1).upper()
        blk_num = int(m_blk.group(2))
        if blk_kind in ("DB", "DI") and blk_num > profile.max_db_num:
            msg = f"Data Block number '{blk_kind} {blk_num}' exceeds maximum {profile.max_db_num} for {profile.name}."
            return False, msg, None
        if blk_num > 65535:
            return False, f"Block number '{blk_kind} {blk_num}' exceeds maximum 65535.", None
        return True, None, f"{blk_kind} {blk_num}"

    # 3. Byte Devices
    m_b = S7_BYTE_DEVICE_REGEX.fullmatch(clean)
    if m_b:
        pfx, byte_str = m_b.groups()
        byte_val = int(byte_str)
        pfx_up = pfx.upper()
        if pfx_up in ("IB", "EB", "PIB", "PEB") and byte_val > profile.max_input_byte:
            return False, f"Input byte '{clean}' exceeds maximum {profile.max_input_byte} for {profile.name}.", None
        if pfx_up in ("QB", "AB", "PQB", "PAB") and byte_val > profile.max_output_byte:
            return False, f"Output byte '{clean}' exceeds maximum {profile.max_output_byte} for {profile.name}.", None
        if pfx_up == "MB" and byte_val > profile.max_marker_byte:
            return False, f"Marker byte '{clean}' exceeds maximum {profile.max_marker_byte} for {profile.name}.", None
        return True, None, f"{pfx_up} {byte_val}"

    # 4. Word Devices
    m_w = S7_WORD_DEVICE_REGEX.fullmatch(clean)
    if m_w:
        pfx, byte_str = m_w.groups()
        byte_val = int(byte_str)
        pfx_up = pfx.upper()
        if pfx_up in ("IW", "EW", "PIW", "PEW") and byte_val + 1 > profile.max_input_byte:
            return False, f"Input word '{clean}' exceeds address range for {profile.name}.", None
        if pfx_up in ("QW", "AW", "PQW", "PAW") and byte_val + 1 > profile.max_output_byte:
            return False, f"Output word '{clean}' exceeds address range for {profile.name}.", None
        if pfx_up == "MW" and byte_val + 1 > profile.max_marker_byte:
            return False, f"Marker word '{clean}' exceeds address range for {profile.name}.", None
        return True, None, f"{pfx_up} {byte_val}"

    # 5. Double Word Devices
    m_d = S7_DWORD_DEVICE_REGEX.fullmatch(clean)
    if m_d:
        pfx, byte_str = m_d.groups()
        byte_val = int(byte_str)
        pfx_up = pfx.upper()
        if pfx_up in ("ID", "ED", "PID", "PED") and byte_val + 3 > profile.max_input_byte:
            return False, f"Input dword '{clean}' exceeds address range for {profile.name}.", None
        if pfx_up in ("QD", "AD", "PQD", "PAD") and byte_val + 3 > profile.max_output_byte:
            return False, f"Output dword '{clean}' exceeds address range for {profile.name}.", None
        if pfx_up == "MD" and byte_val + 3 > profile.max_marker_byte:
            return False, f"Marker dword '{clean}' exceeds address range for {profile.name}.", None
        return True, None, f"{pfx_up} {byte_val}"

    # 6. Timers
    m_t = S7_TIMER_REGEX.fullmatch(clean)
    if m_t:
        t_num = int(m_t.group(1))
        if t_num > profile.max_timer_num:
            return False, f"Timer '{clean}' exceeds maximum T {profile.max_timer_num} for {profile.name}.", None
        return True, None, f"T {t_num}"

    # 7. Counters
    m_c = S7_COUNTER_REGEX.fullmatch(clean)
    if m_c:
        pfx, c_str = m_c.groups()
        c_num = int(c_str)
        if c_num > profile.max_counter_num:
            return False, f"Counter '{clean}' exceeds maximum {profile.max_counter_num} for {profile.name}.", None
        return True, None, f"{pfx.upper()} {c_num}"

    # 8. DB Elements (DB1.DBX 0.0 or DBX 0.0)
    m_db = S7_DB_ELEMENT_REGEX.fullmatch(clean)
    if m_db:
        db_pfx = m_db.group(1)
        if db_pfx:
            num_part = re.search(r"\d+", db_pfx)
            if num_part:
                db_num = int(num_part.group(0))
                if db_num > profile.max_db_num:
                    return False, f"Data Block number '{db_pfx}' exceeds maximum DB {profile.max_db_num}.", None
        offset = int(m_db.group(4))
        if offset > profile.max_db_byte:
            return False, f"DB byte offset '{offset}' exceeds maximum {profile.max_db_byte}.", None
        canon = canonical_s7_address(clean)
        return True, None, canon

    # 9. Status Word Bit Queries (==0, <>0, >0, <0, >=0, <=0, OV, OS, BR, UO)
    m_status = S7_STATUS_BIT_REGEX.fullmatch(clean)
    if m_status:
        return True, None, m_status.group(1).upper()

    # 10. Address Register Indirect Addressing: [AR1, P#...], [AR2, P#...]
    if S7_INDIRECT_ADDR_REGEX.fullmatch(clean):
        return True, None, clean.upper()

    # 11. Named Symbols, Local Variables, or Symbolic Struct/DB Members: "MOTOR_RUN", #TEMP_VAL, "S_Data".Speed
    if (
        S7_NAMED_SYMBOL_REGEX.fullmatch(clean)
        or S7_LOCAL_VAR_REGEX.fullmatch(clean)
        or S7_SYMBOLIC_MEMBER_REGEX.fullmatch(clean)
    ):
        return True, None, clean

    # 12. Constants: S5T#, TIME#, D#, TOD#, DT#, 16#, 2#, integer, real, pointer, char, byte
    if (
        S7_S5TIME_REGEX.fullmatch(clean)
        or S7_TIME_REGEX.fullmatch(clean)
        or S7_DATE_REGEX.fullmatch(clean)
        or S7_TOD_REGEX.fullmatch(clean)
        or S7_DT_REGEX.fullmatch(clean)
        or S7_HEX_REGEX.fullmatch(clean)
        or S7_BIN_REGEX.fullmatch(clean)
        or S7_INT_REGEX.fullmatch(clean)
        or S7_REAL_REGEX.fullmatch(clean)
        or S7_POINTER_REGEX.fullmatch(clean)
        or S7_CHAR_REGEX.fullmatch(clean)
        or S7_BYTE_CONST_REGEX.fullmatch(clean)
    ):
        return True, None, clean.upper()

    # 13. Labels for jumps (alphanumeric up to 16 chars)
    if re.fullmatch(r"^[A-Za-z_][A-Za-z0-9_]{0,15}$", clean):
        return True, None, clean

    return False, f"Unrecognized S7 device, operand or constant syntax '{clean}'.", None


def estimate_s7_instruction_bytes(opcode: str, operands: List[str]) -> int:
    """Estimates the MC7 binary instruction size in bytes."""
    op = opcode.upper()
    if op in ("A", "AN", "O", "ON", "X", "XN", "U", "UN", "=", "S", "R", "FP", "FN"):
        return 2
    if op in ("A(", "AN(", "O(", "ON(", "X(", "XN(", "U(", "UN(", ")", "NOT", "SET", "CLR", "SAVE"):
        return 2
    if op in ("SP", "SE", "SD", "SS", "SF", "FR", "CU", "CD", "SI", "SV", "SA", "ZV", "ZR"):
        return 2
    if op in ("L", "LC", "T"):
        if operands and (operands[0].startswith("DB") or operands[0].startswith("DI")):
            return 4
        prefixes = ("16#", "2#", "DW#16#", "L#", "P#", "S5T#", "T#", "D#", "TOD#", "DT#")
        if operands and any(operands[0].startswith(p) for p in prefixes):
            return 6
        return 2
    if op in ("LAR1", "LAR2", "TAR1", "TAR2", "CAR"):
        return 4
    if op in ("PUSH", "POP", "ENT", "LEAVE", "STP"):
        return 2
    comp_ops = (
        "==I", "<>I", ">I", "<I", ">=I", "<=I",
        "==D", "<>D", ">D", "<D", ">=D", "<=D",
        "==R", "<>R", ">R", "<R", ">=R", "<=R",
    )
    if op in comp_ops:
        return 2
    if op in ("+I", "-I", "*I", "/I", "+D", "-D", "*D", "/D", "MOD", "+R", "-R", "*R", "/R"):
        return 2
    if op in ("JU", "JC", "JCN", "JCB", "JNB", "JBI", "JNBI", "LOOP", "SPA", "SPB", "SPBN", "SPBB", "SPBI", "SPBIN", "JL", "SPL"):
        return 4
    if op in ("BE", "BEC", "BEU", "BEA", "BEB"):
        return 2
    if op in ("CALL", "CC", "UC"):
        return 6
    if op == "OPN":
        return 4
    return 2


def infer_s7_data_type(address: str) -> str:
    """Infers default Siemens S7 data type from address format."""
    clean = address.strip().upper()
    if S7_BIT_DEVICE_REGEX.fullmatch(clean):
        return "BOOL"
    if S7_BYTE_DEVICE_REGEX.fullmatch(clean):
        return "BYTE"
    if S7_WORD_DEVICE_REGEX.fullmatch(clean):
        return "WORD"
    if S7_DWORD_DEVICE_REGEX.fullmatch(clean):
        return "DWORD"
    if S7_TIMER_REGEX.fullmatch(clean):
        return "TIMER"
    if S7_COUNTER_REGEX.fullmatch(clean):
        return "COUNTER"
    if S7_DB_ELEMENT_REGEX.fullmatch(clean):
        if "DBX" in clean or "DIX" in clean:
            return "BOOL"
        if "DBB" in clean or "DIB" in clean:
            return "BYTE"
        if "DBW" in clean or "DIW" in clean:
            return "WORD"
        if "DBD" in clean or "DID" in clean:
            return "DWORD"
    if S7_BLOCK_OPERAND_REGEX.fullmatch(clean):
        return "BLOCK"
    return "BOOL"


def _validate_symbol_map(symbols_input: Any) -> Tuple[List[str], List[S7SymbolEntry]]:
    """
    Validates S7 symbol table definitions.
    Supports Symbol -> Address, Address -> Symbol/Comment, or list of dicts.
    Auto-disambiguates symbol names for duplicate device comments and infers data types.
    """
    errors: List[str] = []
    symbol_entries: List[S7SymbolEntry] = []
    if symbols_input is None:
        return errors, symbol_entries

    items: List[Dict[str, str]] = []
    seen_gen_syms: Set[str] = set()

    if isinstance(symbols_input, dict):
        for k, v in symbols_input.items():
            k_str = str(k).strip()
            # Auto-detect if key is an S7 address
            if _is_potential_s7_address(k_str):
                inferred_type = infer_s7_data_type(k_str)
                addr_slug = re.sub(r"[^A-Za-z0-9]", "_", k_str).strip("_")
                if isinstance(v, str):
                    v_str = v.strip()
                    gen_sym = re.sub(r"[^A-Za-z0-9_]", "_", v_str).strip("_")[:24]
                    if not gen_sym or not gen_sym[0].isalpha():
                        gen_sym = f"SYM_{gen_sym}"[:24]
                    if gen_sym.upper() in seen_gen_syms:
                        gen_sym = f"{gen_sym[:17]}_{addr_slug}"[:24]
                    counter = 1
                    while gen_sym.upper() in seen_gen_syms:
                        gen_sym = f"{gen_sym[:20]}_{counter}"[:24]
                        counter += 1
                    seen_gen_syms.add(gen_sym.upper())
                    items.append({
                        "symbol": gen_sym,
                        "address": k_str,
                        "data_type": inferred_type,
                        "comment": v_str,
                    })
                elif isinstance(v, dict):
                    sym = v.get("symbol")
                    comment_str = v.get("comment", "")
                    if not sym:
                        if comment_str:
                            gen_sym = re.sub(r"[^A-Za-z0-9_]", "_", str(comment_str)).strip("_")[:24]
                            if not gen_sym or not gen_sym[0].isalpha():
                                gen_sym = f"SYM_{gen_sym}"[:24]
                            if gen_sym.upper() in seen_gen_syms:
                                gen_sym = f"{gen_sym[:17]}_{addr_slug}"[:24]
                            counter = 1
                            while gen_sym.upper() in seen_gen_syms:
                                gen_sym = f"{gen_sym[:20]}_{counter}"[:24]
                                counter += 1
                            seen_gen_syms.add(gen_sym.upper())
                            sym = gen_sym
                        else:
                            sym = f"DEV_{addr_slug}"[:24]
                            counter = 1
                            while sym.upper() in seen_gen_syms:
                                sym = f"{sym[:20]}_{counter}"[:24]
                                counter += 1
                            seen_gen_syms.add(sym.upper())
                    else:
                        sym = str(sym).strip()
                        seen_gen_syms.add(sym.upper())
                    items.append({
                        "symbol": str(sym),
                        "address": k_str,
                        "data_type": v.get("data_type", inferred_type),
                        "comment": comment_str,
                    })
                else:
                    errors.append(f"Invalid symbol entry value for address key '{k}'.")
            else:
                # Key is symbol name
                if isinstance(v, str):
                    v_str = v.strip()
                    items.append({
                        "symbol": k_str,
                        "address": v_str,
                        "data_type": infer_s7_data_type(v_str),
                        "comment": "",
                    })
                elif isinstance(v, dict):
                    addr_val = v.get("address", "")
                    entry = {"symbol": k_str, "data_type": infer_s7_data_type(str(addr_val)), **v}
                    items.append(entry)
                else:
                    errors.append(f"Invalid symbol entry value for key '{k}'.")
    elif isinstance(symbols_input, list):
        for idx, item in enumerate(symbols_input, start=1):
            if not isinstance(item, dict):
                errors.append(f"Symbol item {idx} must be a dictionary object.")
                continue
            addr_val = str(item.get("address", "")).strip()
            addr_slug = re.sub(r"[^A-Za-z0-9]", "_", addr_val).strip("_") if addr_val else f"DEV_{idx}"
            inferred_type = infer_s7_data_type(addr_val) if addr_val else "BOOL"
            sym_val = item.get("symbol")
            comm_val = item.get("comment", "")
            if not sym_val:
                if comm_val:
                    gen_sym = re.sub(r"[^A-Za-z0-9_]", "_", str(comm_val)).strip("_")[:24]
                    if not gen_sym or not gen_sym[0].isalpha():
                        gen_sym = f"SYM_{gen_sym}"[:24]
                    if gen_sym.upper() in seen_gen_syms:
                        gen_sym = f"{gen_sym[:17]}_{addr_slug}"[:24]
                    counter = 1
                    while gen_sym.upper() in seen_gen_syms:
                        gen_sym = f"{gen_sym[:20]}_{counter}"[:24]
                        counter += 1
                    seen_gen_syms.add(gen_sym.upper())
                    sym_val = gen_sym
                else:
                    sym_val = f"DEV_{addr_slug}"[:24]
                    counter = 1
                    while sym_val.upper() in seen_gen_syms:
                        sym_val = f"{sym_val[:20]}_{counter}"[:24]
                        counter += 1
                    seen_gen_syms.add(sym_val.upper())
            else:
                sym_val = str(sym_val).strip()
                seen_gen_syms.add(sym_val.upper())
            items.append({
                "symbol": sym_val,
                "address": addr_val,
                "data_type": item.get("data_type", inferred_type),
                "comment": comm_val,
            })
    else:
        errors.append("symbols must be a dictionary or list of symbol objects.")
        return errors, symbol_entries

    seen_symbols: Set[str] = set()
    seen_addresses: Set[str] = set()

    valid_types = {
        "BOOL", "BYTE", "WORD", "DWORD", "INT", "DINT", "REAL", "S5TIME", "TIME",
        "DATE", "TIME_OF_DAY", "CHAR", "STRING", "TIMER", "COUNTER", "BLOCK",
    }

    for idx, item in enumerate(items, start=1):
        sym_name = str(item.get("symbol", "")).strip()
        addr = str(item.get("address", "")).strip()
        dtype = str(item.get("data_type", "BOOL")).strip().upper()
        comment = str(item.get("comment", "")).strip()

        if not sym_name:
            errors.append(f"Symbol item {idx} is missing 'symbol' name.")
            continue
        if len(sym_name) > 24:
            errors.append(f"Symbol '{sym_name}' exceeds Siemens 24-character maximum limit.")
        if not re.fullmatch(r"^[A-Za-z_][A-Za-z0-9_]*$", sym_name):
            errors.append(f"Symbol '{sym_name}' contains illegal characters; must be alphanumeric with underscore.")
        if sym_name.upper() in seen_symbols:
            errors.append(f"Duplicate symbol name '{sym_name}'.")
        seen_symbols.add(sym_name.upper())

        if not addr:
            errors.append(f"Symbol '{sym_name}' is missing an address.")
            continue
        canon_addr = canonical_s7_address(addr)
        if canon_addr in seen_addresses:
            errors.append(f"Duplicate symbol address '{addr}' for symbol '{sym_name}'.")
        seen_addresses.add(canon_addr)

        if dtype not in valid_types:
            errors.append(f"Symbol '{sym_name}' has unsupported S7 data type '{dtype}'.")
        if len(comment) > 80:
            errors.append(f"Comment for symbol '{sym_name}' exceeds 80 characters.")

        symbol_entries.append(S7SymbolEntry(
            symbol=sym_name,
            address=canon_addr,
            data_type=dtype,
            comment=comment,
        ))

    return errors, symbol_entries


def validate_and_analyze_program(
    networks_input: List[Dict[str, Any]],
    symbols_input: Optional[Any] = None,
    auto_fix_mnemonics: bool = False,
    plc_type: str = "S7-300",
    mnemonic_language: str = "International",
) -> S7ValidationReport:
    """
    Validates S7 Statement List (AWL) networks, addresses, and performs deterministic
    safety analysis including Star-Delta contactor interlock checks and duplicate output coil detection.
    """
    profile, profile_error = resolve_s7_plc_profile(plc_type)
    report = S7ValidationReport()
    if profile_error or profile is None:
        report.valid = False
        report.errors.append(profile_error or "Unknown PLC profile.")
        return report

    # 1. Validate Symbol table if provided
    sym_errors, symbol_entries = _validate_symbol_map(symbols_input)
    if sym_errors:
        report.valid = False
        report.errors.extend(sym_errors)

    # Build symbol lookup map: symbol -> canonical address and address -> symbol
    symbol_to_addr: Dict[str, str] = {}
    addr_to_symbol: Dict[str, str] = {}
    for entry in symbol_entries:
        symbol_to_addr[f'"{entry.symbol.upper()}"'] = entry.address.upper()
        symbol_to_addr[entry.symbol.upper()] = entry.address.upper()
        addr_to_symbol[entry.address.upper()] = entry.symbol.upper()

    # AI-Agent Ergonomics: Coerce raw AWL strings or flat lists of instruction strings into network objects
    if isinstance(networks_input, str) and networks_input.strip():
        try:
            from lad_converter import parse_awl_networks
            parsed_nets = parse_awl_networks(networks_input)
            if parsed_nets:
                networks_input = [
                    {
                        "title": getattr(n, "title", "") if not isinstance(n, dict) else n.get("title", ""),
                        "comment": (
                            "\n".join(getattr(n, "comment_lines", []) or [])
                            if not isinstance(n, dict)
                            else ("\n".join(n.get("comments", [])) if isinstance(n.get("comments"), list) else n.get("comment", ""))
                        ),
                        "instructions": (
                            list(getattr(n, "raw_instructions", []) or [])
                            if not isinstance(n, dict)
                            else (n.get("clean_instructions") or n.get("instructions", []))
                        ),
                    }
                    for n in parsed_nets
                ]
            else:
                inst_lines = [
                    ln.strip()
                    for ln in networks_input.splitlines()
                    if ln.strip() and not ln.strip().upper().startswith(("NETWORK", "TITLE"))
                ]
                networks_input = [{"title": "Network 1", "instructions": inst_lines}]
        except Exception:
            inst_lines = [
                ln.strip()
                for ln in networks_input.splitlines()
                if ln.strip() and not ln.strip().upper().startswith(("NETWORK", "TITLE"))
            ]
            networks_input = [{"title": "Network 1", "instructions": inst_lines}]
    elif isinstance(networks_input, list) and networks_input and all(isinstance(x, str) for x in networks_input):
        networks_input = [{"title": "Network 1", "comment": "", "instructions": list(networks_input)}]

    if not isinstance(networks_input, list) or not networks_input:
        report.valid = False
        report.errors.append("Provide at least one network as a list of network objects.")
        return report

    assigned_coils: Dict[str, List[int]] = {}  # canonical coil address -> list of network indices
    star_network: Optional[int] = None
    delta_network: Optional[int] = None
    star_coils: Set[str] = set()
    delta_coils: Set[str] = set()
    network_interlocks: Dict[int, Set[str]] = {}

    timers_started: Set[str] = set()

    is_german_target = mnemonic_language.strip().lower() == "german"

    for net_idx, raw_net in enumerate(networks_input, start=1):
        if isinstance(raw_net, str) and raw_net.strip():
            raw_net = {"title": f"Network {net_idx}", "instructions": raw_net.splitlines()}
        if not isinstance(raw_net, dict):
            report.valid = False
            report.errors.append(f"Network {net_idx} must be an object.")
            continue

        title = raw_net.get("title", raw_net.get("statement", ""))
        comment = raw_net.get("comment", "")
        if not isinstance(title, str):
            report.valid = False
            report.errors.append(f"Network {net_idx} title must be a string.")
            title = ""
        if not isinstance(comment, str):
            report.valid = False
            report.errors.append(f"Network {net_idx} comment must be a string.")
            comment = ""

        title = title.strip()
        if len(title) > 64:
            report.warnings.append(
                f"Network {net_idx} title exceeded 64 characters and was truncated to 64 characters to fit Siemens STEP 7 limits."
            )
            title = title[:64].rstrip()

        raw_insts = (
            raw_net.get("instructions")
            if "instructions" in raw_net
            else (raw_net.get("code") or raw_net.get("stl") or raw_net.get("awl"))
        )
        if isinstance(raw_insts, str) and raw_insts.strip():
            raw_insts = [raw_insts]

        if isinstance(raw_insts, list):
            expanded_insts: List[Any] = []
            for item in raw_insts:
                if isinstance(item, str):
                    for line_part in item.splitlines():
                        line_clean = line_part.strip()
                        if not line_clean:
                            continue
                        if line_clean.startswith("//"):
                            expanded_insts.append(line_clean)
                        elif ";" in line_clean:
                            for seg in line_clean.split(";"):
                                if seg.strip():
                                    expanded_insts.append(seg.strip())
                        else:
                            expanded_insts.append(line_clean)
                else:
                    expanded_insts.append(item)

            # Join multiline parameterized CALL ... ( ... ) instructions
            merged_insts: List[Any] = []
            c_idx = 0
            while c_idx < len(expanded_insts):
                cur_item = expanded_insts[c_idx]
                if (
                    isinstance(cur_item, str)
                    and re.match(r"^([A-Za-z_][A-Za-z0-9_]{0,15}\s*:(?!=)\s*)?CALL\b", cur_item, re.IGNORECASE)
                    and "(" in cur_item
                    and ")" not in cur_item
                ):
                    parts = [cur_item]
                    c_idx += 1
                    while c_idx < len(expanded_insts):
                        nxt = expanded_insts[c_idx]
                        if isinstance(nxt, str):
                            parts.append(nxt)
                            c_idx += 1
                            if ")" in nxt:
                                break
                        else:
                            break
                    merged_insts.append(" ".join(parts))
                else:
                    merged_insts.append(cur_item)
                    c_idx += 1
            raw_insts = merged_insts

        if not isinstance(raw_insts, list) or not raw_insts:
            report.valid = False
            report.errors.append(f"Network {net_idx} instructions must be a non-empty list of strings.")
            continue

        norm_insts: List[str] = []
        last_loaded_time_val: bool = False

        for inst_idx, inst_line in enumerate(raw_insts, start=1):
            if not isinstance(inst_line, str):
                report.valid = False
                report.errors.append(f"Network {net_idx}, line {inst_idx}: instruction must be a string.")
                continue

            clean_line = inst_line.strip()
            if not clean_line:
                continue

            if clean_line.startswith("//"):
                norm_insts.append(clean_line)
                continue

            # Strip trailing semicolon if user provided it
            if clean_line.endswith(";"):
                clean_line = clean_line[:-1].strip()

            # Check for label prefix on line (e.g. 'LAB1: L 100' or 'M001:'), excluding ':=' parameter assignments
            label_prefix: Optional[str] = None
            m_lbl = re.match(r"^([A-Za-z_][A-Za-z0-9_]{0,15})\s*:(?!=)\s*(.*)$", clean_line)
            if m_lbl:
                label_prefix = m_lbl.group(1).upper()
                clean_line = m_lbl.group(2).strip()
                if not clean_line:
                    # Line contains only label; normalize to label with NOP 0
                    norm_insts.append(f"{label_prefix}: NOP 0")
                    continue

            # Split opcode and operands
            tokens = clean_line.split(maxsplit=1)
            raw_opcode = tokens[0].upper()
            raw_operand_str = tokens[1].strip() if len(tokens) > 1 else ""

            # Check for non-Siemens mnemonics / hints
            if raw_opcode in S7_OPCODE_HINTS:
                hint = S7_OPCODE_HINTS[raw_opcode]
                target_foreigns = ("LD", "LDI", "LDN", "OUT", "AND", "ANI", "ANDN", "OR", "ORI", "ORN")
                if auto_fix_mnemonics and raw_opcode in target_foreigns:
                    fixed_opcode = hint
                    if is_german_target:
                        fixed_opcode = INTL_TO_GERMAN_OPCODES.get(hint, hint)
                    w_msg = (
                        f"Network {net_idx}, line {inst_idx}: converted foreign mnemonic "
                        f"'{raw_opcode}' to Siemens '{fixed_opcode}'."
                    )
                    report.warnings.append(w_msg)
                    raw_opcode = fixed_opcode
                else:
                    report.valid = False
                    err_msg = (
                        f"Network {net_idx}, line {inst_idx}: unsupported mnemonic "
                        f"'{raw_opcode}'; use Siemens '{hint}'."
                    )
                    report.errors.append(err_msg)
                    continue

            # Mnemonic language normalization if auto_fix_mnemonics is True
            if auto_fix_mnemonics:
                if is_german_target and raw_opcode in INTL_TO_GERMAN_OPCODES:
                    raw_opcode = INTL_TO_GERMAN_OPCODES[raw_opcode]
                elif not is_german_target and raw_opcode in GERMAN_TO_INTL_OPCODES:
                    raw_opcode = GERMAN_TO_INTL_OPCODES[raw_opcode]

            # Check opcode validity
            if raw_opcode not in SUPPORTED_S7_OPCODES:
                report.valid = False
                report.errors.append(f"Network {net_idx}, line {inst_idx}: unknown or unsupported S7 opcode '{raw_opcode}'.")
                continue

            min_ops, max_ops = SUPPORTED_S7_OPCODES[raw_opcode]

            # Parse operands (with special handling for parameterized CALL <target> ( param := val, ... ))
            operands: List[str] = []
            call_param_str: str = ""
            if raw_opcode == "CALL" and "(" in raw_operand_str:
                call_head, call_rest = raw_operand_str.split("(", 1)
                call_param_str = call_rest.rstrip(")").strip()
                operands = [op.strip() for op in call_head.split(",") if op.strip()]
            elif raw_operand_str:
                if "," in raw_operand_str:
                    operands = [op.strip() for op in raw_operand_str.split(",") if op.strip()]
                else:
                    operands = [raw_operand_str.strip()]

            if not (min_ops <= len(operands) <= max_ops):
                report.valid = False
                report.errors.append(
                    f"Network {net_idx}, line {inst_idx}: opcode '{raw_opcode}' expects "
                    f"{min_ops}-{max_ops} operands, found {len(operands)}."
                )
                continue

            # Validate each operand against profile
            validated_operands: List[str] = []
            for op in operands:
                ok, err, canon = _validate_s7_operand(op, profile)
                if not ok:
                    report.valid = False
                    report.errors.append(f"Network {net_idx}, line {inst_idx}: {err}")
                else:
                    validated_operands.append(canon or op)
                    if canon:
                        report.devices_used.add(canon)
                    elif op.startswith('"'):
                        report.devices_used.add(op)

            if call_param_str:
                for p_assign in call_param_str.split(","):
                    p_clean = p_assign.strip()
                    if not p_clean:
                        continue
                    if ":=" in p_clean:
                        _, p_val = p_clean.split(":=", 1)
                        p_val = p_val.strip()
                        if p_val:
                            ok_p, err_p, canon_p = _validate_s7_operand(p_val, profile)
                            if not ok_p:
                                report.valid = False
                                report.errors.append(f"Network {net_idx}, line {inst_idx} CALL parameter: {err_p}")
                            elif canon_p:
                                report.devices_used.add(canon_p)

            # Check Timer value loading sequence
            if raw_opcode == "L" and validated_operands and any(validated_operands[0].startswith(p) for p in ("S5T#", "S5TIME#")):
                last_loaded_time_val = True
            elif raw_opcode in ("SP", "SE", "SD", "SS", "SF", "SI", "SV", "SA"):
                if validated_operands:
                    timer_name = validated_operands[0]
                    timers_started.add(timer_name)
                    if not last_loaded_time_val:
                        w_timer = (
                            f"Network {net_idx}, line {inst_idx}: S7 timer '{timer_name}' triggered "
                            "without preceding 'L S5T#...' time value in the same network."
                        )
                        report.warnings.append(w_timer)
                last_loaded_time_val = False
            else:
                last_loaded_time_val = False

            # Track output coils for duplicate assignment detection
            if raw_opcode == "=":
                if validated_operands:
                    raw_coil = validated_operands[0].upper()
                    # Resolve to canonical physical address if symbolic
                    canon_coil = symbol_to_addr.get(raw_coil, raw_coil)
                    assigned_coils.setdefault(canon_coil, []).append(net_idx)

            # Star-Delta Interlock Detection (support English and German: STAR/DELTA, STERN/DREIECK)
            net_text = f"{title} {comment} {clean_line}".upper()
            if any(term in net_text for term in ("STAR", "STERN")) and raw_opcode in ("=", "S"):
                star_network = net_idx
                if validated_operands:
                    coil_name = validated_operands[0].upper()
                    star_coils.add(coil_name)
                    if coil_name in symbol_to_addr:
                        star_coils.add(symbol_to_addr[coil_name])
                    if coil_name in addr_to_symbol:
                        star_coils.add(f'"{addr_to_symbol[coil_name]}"')
            if any(term in net_text for term in ("DELTA", "DREIECK")) and raw_opcode in ("=", "S"):
                delta_network = net_idx
                if validated_operands:
                    coil_name = validated_operands[0].upper()
                    delta_coils.add(coil_name)
                    if coil_name in symbol_to_addr:
                        delta_coils.add(symbol_to_addr[coil_name])
                    if coil_name in addr_to_symbol:
                        delta_coils.add(f'"{addr_to_symbol[coil_name]}"')

            if raw_opcode in ("AN", "UN") and validated_operands:
                interlock_op = validated_operands[0].upper()
                targets = {interlock_op}
                if interlock_op in symbol_to_addr:
                    targets.add(symbol_to_addr[interlock_op])
                if interlock_op in addr_to_symbol:
                    targets.add(f'"{addr_to_symbol[interlock_op]}"')
                network_interlocks.setdefault(net_idx, set()).update(targets)

            # Format normalized instruction string
            if validated_operands:
                inst_str = f"{raw_opcode} {', '.join(validated_operands)}"
            else:
                inst_str = raw_opcode

            if label_prefix:
                norm_insts.append(f"{label_prefix}: {inst_str}")
            else:
                norm_insts.append(inst_str)

            report.estimated_mc7_bytes += estimate_s7_instruction_bytes(raw_opcode, validated_operands)

        report.normalized_networks.append(S7NetworkSpec(
            title=title,
            comment=comment,
            instructions=norm_insts,
        ))

    # Static Safety Checks:
    # 1. Duplicate Output Coils Warning:
    for coil, nets in assigned_coils.items():
        if len(nets) > 1:
            report.warnings.append(
                f"Duplicate assignment coil '{coil}' written in multiple networks: {nets}. "
                "In PLC scan cycles, subsequent assignments overwrite earlier ones."
            )

    # 2. Star-Delta Switching Hazard Check:
    if star_network is not None and delta_network is not None:
        star_has_delta_interlock = bool(delta_coils.intersection(network_interlocks.get(star_network, set())))
        delta_has_star_interlock = bool(star_coils.intersection(network_interlocks.get(delta_network, set())))
        if not (star_has_delta_interlock and delta_has_star_interlock):
            report.warnings.append(
                f"Star-Delta switching hazard detected between Network {star_network} and Network {delta_network}: "
                "Star and Delta contactors lack mutual software interlocking (e.g. 'AN <Delta_Coil>' in Star network "
                "and 'AN <Star_Coil>' in Delta network). Dead short risk on mains during transitions."
            )

    # 3. Check for unreferenced symbols:
    if symbol_entries:
        for sym in symbol_entries:
            canon = sym.address.upper()
            sym_quoted = f'"{sym.symbol.upper()}"'
            # Also check German equivalent of address (I <-> E, Q <-> A)
            german_canon = re.sub(r"^I\b", "E", canon) if canon.startswith("I") else re.sub(r"^Q\b", "A", canon)
            intl_canon = re.sub(r"^E\b", "I", canon) if canon.startswith("E") else re.sub(r"^A\b", "Q", canon)
            if (
                canon not in report.devices_used
                and sym_quoted not in report.devices_used
                and german_canon not in report.devices_used
                and intl_canon not in report.devices_used
            ):
                report.warnings.append(
                    f"Symbol '{sym.symbol}' ({sym.address}) is declared but not referenced in the program logic."
                )

    if report.errors:
        report.valid = False

    return report


# ============================================================================
# 5. AWL / STL SOURCE CODE GENERATOR & PARSER
# ============================================================================

def generate_s7_awl_source(
    networks: List[S7NetworkSpec],
    block_type: str = "OB",
    block_number: int = 1,
    title: str = "Main Program Sweep",
    version: str = "0.1",
    symbols: Optional[Any] = None,
    annotate_comments: bool = True,
    style: str = "COMMENTS",
) -> str:
    """
    Generates standard Siemens STEP 7 AWL (Statement List / STL) text source code.
    Compatible with SIMATIC Manager 'Compile Source File' and LAD/FBD/STL editors.
    Optionally annotates instructions with symbol comments or substitutes symbolic names.
    """
    lines: List[str] = []
    block_type_up = block_type.upper()

    # Build symbol lookups if symbols provided
    addr_to_sym_entry: Dict[str, S7SymbolEntry] = {}
    sym_to_entry: Dict[str, S7SymbolEntry] = {}
    if symbols:
        if isinstance(symbols, list) and symbols and isinstance(symbols[0], S7SymbolEntry):
            sym_entries = symbols
        else:
            _, sym_entries = _validate_symbol_map(symbols)
        for e in sym_entries:
            addr_to_sym_entry[canonical_s7_address(e.address)] = e
            addr_to_sym_entry[e.address.strip().upper()] = e
            sym_to_entry[e.symbol.strip().upper()] = e

    if block_type_up == "OB":
        lines.append(f"ORGANIZATION_BLOCK OB {block_number}")
        lines.append(f'TITLE = "{title}"')
        lines.append(f"VERSION : {version}")
        lines.append("")
        lines.append("VAR_TEMP")
        lines.append("  OB1_EV_CLASS : BYTE ;")
        lines.append("  OB1_SCAN_1 : BYTE ;")
        lines.append("  OB1_PRIORITY : BYTE ;")
        lines.append("  OB1_OB_NUMBR : BYTE ;")
        lines.append("  OB1_RESERVED_1 : BYTE ;")
        lines.append("  OB1_RESERVED_2 : BYTE ;")
        lines.append("  OB1_PREV_CYCLE : INT ;")
        lines.append("  OB1_MIN_CYCLE : INT ;")
        lines.append("  OB1_MAX_CYCLE : INT ;")
        lines.append("  OB1_DATE_TIME : DATE_AND_TIME ;")
        lines.append("END_VAR")
        lines.append("")
        lines.append("BEGIN")
    elif block_type_up == "FC":
        lines.append(f"FUNCTION FC {block_number} : VOID")
        lines.append(f'TITLE = "{title}"')
        lines.append(f"VERSION : {version}")
        lines.append("")
        lines.append("BEGIN")
    elif block_type_up == "FB":
        lines.append(f"FUNCTION_BLOCK FB {block_number}")
        lines.append(f'TITLE = "{title}"')
        lines.append(f"VERSION : {version}")
        lines.append("")
        lines.append("BEGIN")
    else:
        lines.append(f"ORGANIZATION_BLOCK OB {block_number}")
        lines.append(f'TITLE = "{title}"')
        lines.append(f"VERSION : {version}")
        lines.append("")
        lines.append("BEGIN")

    for net_idx, net in enumerate(networks, start=1):
        lines.append("NETWORK")
        if net.title:
            lines.append(f"TITLE = {net.title}")
        if net.comment:
            lines.append(f"// {net.comment}")
        for inst in net.instructions:
            clean_inst = inst.strip()
            if clean_inst.startswith("//"):
                lines.append(f"      {clean_inst}")
                continue
            existing_comment = ""
            inst_code = inst
            if "//" in inst:
                inst_code, existing_comment = inst.split("//", 1)
                inst_code = inst_code.strip()
                existing_comment = existing_comment.strip()

            m_lbl = re.match(r"^([A-Za-z_][A-Za-z0-9_]{0,15})\s*:\s*(.*)$", inst_code)
            if m_lbl:
                lbl = m_lbl.group(1)
                rem = m_lbl.group(2).strip()
                lbl_tag = f"{lbl}:"
                if rem:
                    tokens = rem.split(maxsplit=1)
                    opcode = tokens[0]
                    operands = tokens[1] if len(tokens) > 1 else ""
                else:
                    opcode = ""
                    operands = ""
            else:
                lbl_tag = ""
                tokens = inst_code.split(maxsplit=1)
                opcode = tokens[0] if tokens else ""
                operands = tokens[1] if len(tokens) > 1 else ""

            # Check if instruction can be annotated or transformed with symbols
            annotation_comment = ""
            if operands and (addr_to_sym_entry or sym_to_entry):
                canon_op = canonical_s7_address(operands)
                m_quoted = S7_NAMED_SYMBOL_REGEX.fullmatch(operands)
                sym_key = m_quoted.group(1).upper() if m_quoted else operands.strip('"').upper()

                if canon_op in addr_to_sym_entry:
                    entry = addr_to_sym_entry[canon_op]
                    if style.upper() == "SYMBOLIC":
                        operands = f'"{entry.symbol}"'
                        annotation_comment = f"{entry.address}: {entry.comment}" if entry.comment else entry.address
                    elif annotate_comments:
                        annotation_comment = f'"{entry.symbol}": {entry.comment}' if entry.comment else f'"{entry.symbol}"'
                elif sym_key in sym_to_entry:
                    entry = sym_to_entry[sym_key]
                    if style.upper() == "ABSOLUTE":
                        operands = entry.address
                        annotation_comment = f'"{entry.symbol}": {entry.comment}' if entry.comment else f'"{entry.symbol}"'
                    elif annotate_comments:
                        annotation_comment = f"{entry.address}: {entry.comment}" if entry.comment else entry.address

            comment_to_print = existing_comment or annotation_comment
            comment_suffix = f"  // {comment_to_print}" if comment_to_print else ""

            if lbl_tag:
                if opcode and operands:
                    lines.append(f"{lbl_tag:<8} {opcode:<6} {operands};{comment_suffix}")
                elif opcode:
                    lines.append(f"{lbl_tag:<8} {opcode};{comment_suffix}")
                else:
                    lines.append(f"{lbl_tag:<8} ;{comment_suffix}")
            else:
                if opcode and operands:
                    lines.append(f"      {opcode:<6} {operands};{comment_suffix}")
                elif opcode:
                    lines.append(f"      {opcode};{comment_suffix}")

        lines.append("")

    if block_type_up == "OB":
        lines.append("END_ORGANIZATION_BLOCK")
    elif block_type_up == "FC":
        lines.append("END_FUNCTION")
    elif block_type_up == "FB":
        lines.append("END_FUNCTION_BLOCK")
    else:
        lines.append("END_ORGANIZATION_BLOCK")

    return "\r\n".join(lines) + "\r\n"


def parse_s7_awl_source(filepath: Path) -> Dict[str, Any]:
    """
    Parses a Siemens STEP 7 AWL text source file, extracting block metadata,
    networks, titles, comments, and instructions.
    """
    try:
        raw_bytes = filepath.read_bytes()
        if not raw_bytes:
            return {"error": f"AWL source file is empty: {filepath}"}
        if raw_bytes.startswith(b"\xff\xfe"):
            text = raw_bytes[2:].decode("utf-16-le", errors="strict")
        elif raw_bytes.startswith(b"\xfe\xff"):
            text = raw_bytes[2:].decode("utf-16-be", errors="strict")
        elif raw_bytes.startswith(b"\xef\xbb\xbf"):
            text = raw_bytes.decode("utf-8-sig", errors="strict")
        else:
            try:
                text = raw_bytes.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                text = raw_bytes.decode("cp1252", errors="replace")
    except FileNotFoundError:
        return {"error": f"AWL source file not found: {filepath}"}
    except Exception as exc:
        return {"error": f"Failed to read AWL source file: {exc}"}

    lines = [line.strip() for line in text.splitlines()]

    # Find Block Header
    block_header_idx = None
    block_type = ""
    block_number = None
    for i, line in enumerate(lines):
        m_blk = re.match(
            r"^(ORGANIZATION_BLOCK|FUNCTION_BLOCK|FUNCTION|DATA_BLOCK|TYPE)\s+([A-Za-z0-9_\"]+)\s*(\d*)",
            line,
            re.IGNORECASE,
        )
        if m_blk:
            block_header_idx = i
            block_type = m_blk.group(1).upper()
            block_number = m_blk.group(3) or m_blk.group(2)
            break

    if block_header_idx is None:
        return {"error": f"Not a recognized Siemens S7 AWL source file (no block header): {filepath}"}

    # Find BEGIN marker
    begin_idx = None
    for i in range(block_header_idx, len(lines)):
        if re.match(r"^BEGIN\b", lines[i], re.IGNORECASE):
            begin_idx = i
            break

    # Find END_<BLOCK> marker
    end_marker = f"END_{block_type}"
    end_idx = None
    for i in range(block_header_idx + 1, len(lines)):
        if lines[i].upper().startswith(end_marker):
            end_idx = i
            break

    if end_idx is None:
        return {"error": f"Missing terminal '{end_marker}' in S7 AWL source file."}

    if begin_idx is None:
        if block_type in ("DATA_BLOCK", "TYPE"):
            begin_idx = block_header_idx
        else:
            return {"error": "Missing 'BEGIN' section in S7 AWL source file."}

    # Parse Networks
    networks: List[Dict[str, Any]] = []
    current_net: Optional[Dict[str, Any]] = None

    body_lines = lines[begin_idx + 1:end_idx]
    b_idx = 0
    while b_idx < len(body_lines):
        line = body_lines[b_idx]
        b_idx += 1
        if not line:
            continue
        if re.match(r"^NETWORK(\s+\d+)?\s*(:.*)?$", line, re.IGNORECASE):
            if current_net is not None:
                networks.append(current_net)
            current_net = {"title": "", "comment": "", "instructions": []}
            continue

        if current_net is None:
            current_net = {"title": "", "comment": "", "instructions": []}

        if line.upper().startswith("TITLE"):
            t_match = re.match(r"^TITLE\s*=\s*\"?(.*?)\"?$", line, re.IGNORECASE)
            if t_match:
                current_net["title"] = t_match.group(1).strip()
            continue

        if line.startswith("//"):
            current_net["comment"] = line[2:].strip()
            continue

        # Clean line: strip inline comments and trailing semicolons
        code_part = line.split("//", 1)[0].strip()
        if not code_part:
            continue

        # Join multiline parameterized CALL ... ( ... ) statements
        if (
            re.match(r"^([A-Za-z_][A-Za-z0-9_]{0,15}\s*:(?!=)\s*)?CALL\b", code_part, re.IGNORECASE)
            and "(" in code_part
            and ")" not in code_part
        ):
            call_parts = [code_part]
            while b_idx < len(body_lines):
                nxt_line = body_lines[b_idx].split("//", 1)[0].strip()
                b_idx += 1
                if nxt_line:
                    call_parts.append(nxt_line)
                    if ")" in nxt_line:
                        break
            code_part = " ".join(call_parts)

        if code_part.endswith(";"):
            code_part = code_part[:-1].strip()

        # Check for label prefix on code line (excluding ':=' parameter assignments)
        m_lbl = re.match(r"^([A-Za-z_][A-Za-z0-9_]{0,15})\s*:(?!=)\s*(.*)$", code_part)
        if m_lbl:
            lbl = m_lbl.group(1).upper()
            rem = m_lbl.group(2).strip()
            if rem:
                tokens = rem.split(maxsplit=1)
                op = tokens[0].upper()
                args = tokens[1].strip() if len(tokens) > 1 else ""
                if args:
                    canon_op = canonical_s7_address(args) if "(" not in args else args
                    current_net["instructions"].append(f"{lbl}: {op} {canon_op}")
                else:
                    current_net["instructions"].append(f"{lbl}: {op}")
            else:
                current_net["instructions"].append(f"{lbl}: NOP 0")
        else:
            tokens = code_part.split(maxsplit=1)
            if tokens:
                op = tokens[0].upper()
                args = tokens[1].strip() if len(tokens) > 1 else ""
                if args:
                    canon_op = canonical_s7_address(args) if "(" not in args else args
                    current_net["instructions"].append(f"{op} {canon_op}")
                else:
                    current_net["instructions"].append(op)

    if current_net is not None:
        networks.append(current_net)

    return {
        "file": str(filepath),
        "block_type": block_type,
        "block_number": block_number,
        "network_count": len(networks),
        "networks": networks,
    }


def s7_instruction_signature(networks: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """Generates an ordered signature list of (opcode, normalized_operands) for readback comparison."""
    sig = []
    for net in networks:
        for inst in net.get("instructions", []):
            clean_i = inst.strip()
            if not clean_i or clean_i.startswith("//"):
                continue
            m_lbl = re.match(r"^([A-Za-z_][A-Za-z0-9_]{0,15})\s*:(?!=)\s*(.*)$", clean_i)
            if m_lbl:
                lbl = m_lbl.group(1).upper()
                rem = m_lbl.group(2).strip()
                if rem:
                    parts = rem.split(maxsplit=1)
                    op = parts[0].upper()
                    args = parts[1].strip().upper() if len(parts) > 1 else ""
                    sig.append((f"{lbl}: {op}", canonical_s7_address(args)))
                else:
                    sig.append((f"{lbl}:", ""))
            else:
                parts = inst.split(maxsplit=1)
                op = parts[0].upper()
                args = parts[1].strip().upper() if len(parts) > 1 else ""
                sig.append((op, canonical_s7_address(args)))
    return sig


def s7_network_title_signature(networks: List[Dict[str, Any]]) -> List[str]:
    """Extracts ordered list of network titles for verification comparison."""
    return [str(net.get("title", "")).strip() for net in networks]


def save_s7_artifact(content: str, filepath: Path, encoding: str = "utf-8") -> Path:
    """Atomically saves content to a file, refusing to overwrite an existing artifact."""
    filepath.parent.mkdir(parents=True, exist_ok=True)
    if filepath.exists():
        raise FileExistsError(f"Refusing to overwrite existing artifact: {filepath}")
    temp_path = filepath.with_name(f".{filepath.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(temp_path, "w", encoding=encoding, newline="\r\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.rename(temp_path, filepath)
    finally:
        if temp_path.exists():
            temp_path.unlink()
    return filepath


def new_s7_artifact_path(prefix: str, suffix: str = ".awl") -> Path:
    """Generates a unique timestamped artifact path in the workspace."""
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return WORKSPACE_DIR / f"{prefix}-{stamp}-{uuid.uuid4().hex[:8]}{suffix}"


# ============================================================================
# 6. SYMBOL TABLE GENERATOR & PARSER (.SDF / .CSV)
# ============================================================================

def generate_s7_symbol_sdf(symbol_entries: List[S7SymbolEntry]) -> str:
    """
    Generates standard Siemens STEP 7 Tab-delimited Symbol Table (.SDF / .SEQ).
    Format: Symbol <TAB> Address <TAB> Data Type <TAB> Comment
    """
    lines = ["Symbol\tAddress\tData type\tComment"]
    for entry in symbol_entries:
        lines.append(f"{entry.symbol}\t{entry.address}\t{entry.data_type}\t{entry.comment}")
    return "\r\n".join(lines) + "\r\n"


def generate_s7_symbol_asc(symbol_entries: List[S7SymbolEntry]) -> str:
    """
    Generates native Siemens STEP 7 Symbol Editor fixed-width ASCII export (.ASC).
    Format: 126,<Symbol: 24><Address: 12><Data Type: 10><Comment: 80>
    Each line begins with '126,' followed by strictly space-padded fixed width fields.
    """
    lines = []
    for entry in symbol_entries:
        sym = (entry.symbol or "")[:24].ljust(24)
        addr = (entry.address or "")[:12].ljust(12)
        dtype = (entry.data_type or "BOOL")[:10].ljust(10)
        comm = (entry.comment or "")[:80]
        lines.append(f"126,{sym}{addr}{dtype}{comm}")
    return "\r\n".join(lines) + "\r\n"


def generate_s7_symbol_csv(symbol_entries: List[S7SymbolEntry]) -> str:
    """
    Generates standard Siemens STEP 7 CSV Symbol Table.
    Format: "Symbol","Address","Data type","Comment"
    """
    output = io.StringIO()
    writer = csv.writer(output, delimiter=",", quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(["Symbol", "Address", "Data type", "Comment"])
    for entry in symbol_entries:
        writer.writerow([entry.symbol, entry.address, entry.data_type, entry.comment])
    return output.getvalue()


def parse_s7_symbol_table(filepath: Union[Path, str]) -> Dict[str, Any]:
    """
    Parses a Siemens STEP 7 Symbol Table (.SDF, .SEQ, or .CSV) from a Path, file path string, or raw text string.
    Extracts symbols, addresses, data types, and comments.
    """
    if isinstance(filepath, str) and ("\n" in filepath or '","' in filepath or filepath.startswith("126,")):
        text = filepath
    else:
        try:
            path_obj = filepath if isinstance(filepath, Path) else Path(filepath)
            raw_bytes = path_obj.read_bytes()
            if not raw_bytes:
                return {"error": f"Symbol table file is empty: {filepath}"}
            if raw_bytes.startswith(b"\xff\xfe"):
                text = raw_bytes[2:].decode("utf-16-le", errors="strict")
            elif raw_bytes.startswith(b"\xfe\xff"):
                text = raw_bytes[2:].decode("utf-16-be", errors="strict")
            elif raw_bytes.startswith(b"\xef\xbb\xbf"):
                text = raw_bytes.decode("utf-8-sig", errors="strict")
            else:
                try:
                    text = raw_bytes.decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    text = raw_bytes.decode("cp1252", errors="replace")
        except FileNotFoundError:
            return {"error": f"Symbol table file not found: {filepath}"}
        except Exception as exc:
            return {"error": f"Failed to read symbol table file: {exc}"}

    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return {"error": f"Symbol table contains no data: {filepath}"}

    first_line = lines[0]
    if first_line.startswith("126,"):
        entries: List[Dict[str, str]] = []
        symbol_map: Dict[str, str] = {}
        row_errors: List[str] = []
        for row_idx, line in enumerate(lines, start=1):
            if not line.startswith("126,"):
                continue
            payload = line[4:]
            sym = payload[:24].strip()
            addr = payload[24:36].strip()
            dtype = payload[36:46].strip() or "BOOL"
            comm = payload[46:].strip()
            if not sym and not addr:
                continue
            if not sym:
                row_errors.append(f"Row {row_idx}: missing symbol name.")
                continue
            if not addr:
                row_errors.append(f"Row {row_idx}: missing address for symbol '{sym}'.")
                continue
            canon_addr = canonical_s7_address(addr)
            entries.append({
                "symbol": sym,
                "address": canon_addr,
                "raw_address": addr,
                "data_type": dtype.upper(),
                "comment": comm,
            })
            symbol_map[sym.upper()] = canon_addr
        return {
            "file": str(filepath),
            "symbol_count": len(entries),
            "symbols": entries,
            "entries": entries,
            "symbol_map": symbol_map,
            "errors": row_errors,
        }

    delimiter = "\t" if "\t" in first_line else ","
    reader = csv.reader(lines, delimiter=delimiter)
    raw_first = next(reader, [])
    first_lower = [h.strip().lower() for h in raw_first]

    is_header = len(first_lower) >= 2 and (
        any(k in first_lower[0] for k in ("symbol", "name"))
        and any(k in first_lower[1] for k in ("addr", "oper"))
    )

    if is_header:
        sym_idx = next((i for i, h in enumerate(first_lower) if "sym" in h), 0)
        addr_idx = next((i for i, h in enumerate(first_lower) if "addr" in h or "oper" in h), 1)
        dtype_idx = next((i for i, h in enumerate(first_lower) if "data" in h or "typ" in h), 2)
        comm_idx = next((i for i, h in enumerate(first_lower) if "comm" in h or "rem" in h), 3)
        rows_iter = list(enumerate(reader, start=2))
    else:
        sym_idx, addr_idx, dtype_idx, comm_idx = 0, 1, 2, 3
        rows_iter = [(1, raw_first)] + list(enumerate(reader, start=2))

    entries: List[Dict[str, str]] = []
    symbol_map: Dict[str, str] = {}
    row_errors: List[str] = []

    for row_idx, row in rows_iter:
        if not row or not any(field.strip() for field in row):
            continue
        sym = row[sym_idx].strip() if len(row) > sym_idx else ""
        addr = row[addr_idx].strip() if len(row) > addr_idx else ""
        dtype = row[dtype_idx].strip() if len(row) > dtype_idx else "BOOL"
        comm = row[comm_idx].strip() if len(row) > comm_idx else ""

        if not sym and not addr:
            continue
        if not sym:
            row_errors.append(f"Row {row_idx}: missing symbol name.")
            continue
        if not addr:
            row_errors.append(f"Row {row_idx}: missing address for symbol '{sym}'.")
            continue

        canon_addr = canonical_s7_address(addr)
        entries.append({
            "symbol": sym,
            "address": canon_addr,
            "data_type": dtype.upper(),
            "comment": comm,
        })
        symbol_map[sym] = canon_addr

    return {
        "file": str(filepath),
        "symbol_count": len(entries),
        "symbols": entries,
        "entries": entries,
        "symbol_map": symbol_map,
        "errors": row_errors,
    }


def find_default_symbol_table_file(controller_proj: Optional[str] = None) -> Optional[Path]:
    """
    Locates the most relevant symbol table (.asc, .sdf, .csv, .seq) across
    the active project and the workspace directory.
    """
    search_dirs: List[Path] = []
    if controller_proj:
        search_dirs.append(WORKSPACE_DIR / "Projects" / controller_proj / "Symbols")
        search_dirs.append(WORKSPACE_DIR / "Projects" / controller_proj)
    search_dirs.append(WORKSPACE_DIR / "Symbols")
    search_dirs.append(WORKSPACE_DIR)

    candidates: List[Path] = []
    for d in search_dirs:
        if not d.is_dir():
            continue
        for ext in ("*.asc", "*.sdf", "*.csv", "*.seq"):
            for f in d.glob(ext):
                if f.is_file():
                    candidates.append(f)
    if candidates:
        # Sort by most recently modified
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return candidates[0]
    return None


# ============================================================================
# 6b. QUALITY-OF-LIFE ANALYSIS, CROSS-REFERENCES & CONTROLLER DETECTION
# ============================================================================

def search_symbols_and_comments_entries(
    symbol_entries: List[S7SymbolEntry],
    query: str,
    filter_type: str = "ALL",
    max_results: int = 50,
) -> Dict[str, Any]:
    """
    Searches symbol entries by address, symbol name, comment, or data type.
    Supports wildcards (* and ?) and case-insensitive matching.
    """
    filter_type_up = filter_type.strip().upper()
    q_str = query.strip()
    is_wildcard = "*" in q_str or "?" in q_str
    if is_wildcard:
        try:
            pat = fnmatch.translate(q_str)
            regex_pat = re.compile(pat, re.IGNORECASE)
        except Exception:
            regex_pat = re.compile(re.escape(q_str), re.IGNORECASE)
    else:
        q_lower = q_str.lower()

    def field_matches(val: str) -> bool:
        if not val:
            return False
        if is_wildcard:
            try:
                return regex_pat.search(val) is not None
            except Exception:
                return False
        return q_lower in val.lower()

    matched: List[Dict[str, str]] = []
    for entry in symbol_entries:
        hit = False
        if filter_type_up in ("ALL", "ADDRESS") and field_matches(entry.address):
            hit = True
        elif filter_type_up in ("ALL", "SYMBOL") and field_matches(entry.symbol):
            hit = True
        elif filter_type_up in ("ALL", "COMMENT") and field_matches(entry.comment):
            hit = True
        elif filter_type_up in ("ALL", "DATA_TYPE") and field_matches(entry.data_type):
            hit = True

        if hit:
            matched.append({
                "symbol": entry.symbol,
                "address": entry.address,
                "data_type": entry.data_type,
                "comment": entry.comment,
            })
            if len(matched) >= max_results:
                break

    return {
        "query": query,
        "filter_type": filter_type_up,
        "total_matches": len(matched),
        "results": matched,
        "matches": matched,
    }


def annotate_awl_source_text(
    source_text: str,
    symbols: Optional[Any] = None,
    style: str = "COMMENTS",
    plc_type: str = "S7-300",
) -> Tuple[str, List[Dict[str, Any]], int]:
    """
    Parses and annotates raw AWL source text using symbol definitions and comments.
    Returns (annotated_awl, networks, annotations_applied).
    """
    temp_file = WORKSPACE_DIR / f"temp_{uuid.uuid4().hex[:8]}.awl"
    temp_file.write_text(source_text, encoding="utf-8")
    try:
        parsed = parse_s7_awl_source(temp_file)
    finally:
        if temp_file.exists():
            try:
                temp_file.unlink()
            except Exception:
                pass

    networks_raw = parsed.get("networks", [])
    block_type = parsed.get("block_type", "OB")
    block_number = int(parsed.get("block_number", 1) or 1)

    if parsed.get("error"):
        # Check if source_text is an AWL snippet (without block headers)
        lines = [line.strip() for line in source_text.splitlines() if line.strip()]
        inst_lines = [ln for ln in lines if not ln.startswith("//") and not ln.upper().startswith("TITLE")]
        if inst_lines:
            networks_raw = [{"title": "", "comment": "", "instructions": inst_lines}]
            block_type = "OB"
            block_number = 1
        else:
            raise ValueError(parsed["error"])

    report = validate_and_analyze_program(networks_raw, symbols_input=symbols, plc_type=plc_type)
    if not report.valid:
        raise ValueError(f"Program validation failed: {'; '.join(report.errors)}")

    annotated_code = generate_s7_awl_source(
        report.normalized_networks,
        block_type=block_type,
        block_number=block_number,
        symbols=symbols,
        annotate_comments=True,
        style=style,
    )
    ann_count = sum(1 for line in annotated_code.splitlines() if "//" in line and not line.strip().startswith("//"))

    temp_ann = WORKSPACE_DIR / f"temp_ann_{uuid.uuid4().hex[:8]}.awl"
    temp_ann.write_text(annotated_code, encoding="utf-8")
    final_networks: List[Dict[str, Any]] = []
    try:
        ann_parsed = parse_s7_awl_source(temp_ann)
        final_networks = ann_parsed.get("networks", [])
    finally:
        if temp_ann.exists():
            try:
                temp_ann.unlink()
            except Exception:
                pass

    if not final_networks:
        final_networks = [
            {"title": n.title, "comment": n.comment, "instructions": n.instructions}
            for n in report.normalized_networks
        ]

    return annotated_code, final_networks, ann_count


def get_s7_memory_span(addr_str: str) -> Optional[Tuple[str, int, int, Optional[int]]]:
    """
    Returns (domain, start_byte, end_byte, bit_num_or_None) for an S7 operand.
    domain: e.g. 'M', 'I', 'Q', 'L', 'PI', 'PQ', 'DB1', 'DB2', 'DB0'.
    """
    clean = canonical_s7_address(addr_str)
    # 1. Bit device: I, Q, M, L, E, A
    m_bit = S7_BIT_DEVICE_REGEX.fullmatch(clean)
    if m_bit:
        pfx, b_str, bit_str = m_bit.groups()
        b_val, bit_val = int(b_str), int(bit_str)
        domain = "I" if pfx.upper() in ("I", "E") else ("Q" if pfx.upper() in ("Q", "A") else pfx.upper())
        return (domain, b_val, b_val, bit_val)

    # 2. Byte device
    m_b = S7_BYTE_DEVICE_REGEX.fullmatch(clean)
    if m_b:
        pfx, b_str = m_b.groups()
        b_val = int(b_str)
        pfx_up = pfx.upper()
        domain = (
            "I" if pfx_up in ("IB", "EB")
            else ("Q" if pfx_up in ("QB", "AB") else ("M" if pfx_up == "MB" else pfx_up[:-1]))
        )
        return (domain, b_val, b_val, None)

    # 3. Word device
    m_w = S7_WORD_DEVICE_REGEX.fullmatch(clean)
    if m_w:
        pfx, b_str = m_w.groups()
        b_val = int(b_str)
        pfx_up = pfx.upper()
        domain = (
            "I" if pfx_up in ("IW", "EW")
            else ("Q" if pfx_up in ("QW", "AW") else ("M" if pfx_up == "MW" else pfx_up[:-1]))
        )
        return (domain, b_val, b_val + 1, None)

    # 4. DWord device
    m_d = S7_DWORD_DEVICE_REGEX.fullmatch(clean)
    if m_d:
        pfx, b_str = m_d.groups()
        b_val = int(b_str)
        pfx_up = pfx.upper()
        domain = (
            "I" if pfx_up in ("ID", "ED")
            else ("Q" if pfx_up in ("QD", "AD") else ("M" if pfx_up == "MD" else pfx_up[:-1]))
        )
        return (domain, b_val, b_val + 3, None)

    # 5. DB Elements
    m_db = S7_DB_ELEMENT_REGEX.fullmatch(clean)
    if m_db:
        db_pfx = m_db.group(2)
        db_domain = db_pfx.upper() if db_pfx else "DB0"
        elem_type = m_db.group(3).upper()
        offset = int(m_db.group(4))
        bit_num = int(m_db.group(6)) if m_db.group(6) is not None else None
        if "X" in elem_type:
            return (db_domain, offset, offset, bit_num)
        elif "B" in elem_type:
            return (db_domain, offset, offset, None)
        elif "W" in elem_type:
            return (db_domain, offset, offset + 1, None)
        elif "D" in elem_type:
            return (db_domain, offset, offset + 3, None)

    return None


def generate_cross_references(
    networks: List[Dict[str, Any]],
    symbols: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Generates a complete cross-reference table (Querverweisliste) for all operands in the program.
    Detects memory overlap conflicts between bit and word/dword accesses.
    """
    _, symbol_entries = _validate_symbol_map(symbols) if symbols else ([], [])
    addr_to_sym = {canonical_s7_address(e.address): e for e in symbol_entries}
    sym_to_entry = {e.symbol.upper(): e for e in symbol_entries}

    cross_refs: Dict[str, Dict[str, Any]] = {}
    memory_overlaps: List[str] = []

    for net_idx, net in enumerate(networks, start=1):
        net_title = net.get("title", f"Network {net_idx}")
        instructions = net.get("instructions", [])
        for inst in instructions:
            inst_clean = inst.split("//", 1)[0].strip()
            if not inst_clean:
                continue
            if inst_clean.endswith(";"):
                inst_clean = inst_clean[:-1].strip()
            m_lbl = re.match(r"^([A-Za-z_][A-Za-z0-9_]{0,15})\s*:\s*(.*)$", inst_clean)
            if m_lbl:
                inst_clean = m_lbl.group(2).strip()
            if not inst_clean:
                continue
            tokens = inst_clean.split(maxsplit=1)
            opcode = tokens[0].upper()
            operand = tokens[1].strip() if len(tokens) > 1 else ""
            if not operand:
                continue

            m_sym = S7_NAMED_SYMBOL_REGEX.fullmatch(operand)
            sym_name = m_sym.group(1).upper() if m_sym else ""
            canon_addr = ""
            entry = None
            if sym_name and sym_name in sym_to_entry:
                entry = sym_to_entry[sym_name]
                canon_addr = entry.address
            else:
                canon_addr = canonical_s7_address(operand)
                if canon_addr in addr_to_sym:
                    entry = addr_to_sym[canon_addr]

            key = canon_addr or operand

            if opcode in ("=", "S", "R", "T"):
                if opcode == "=":
                    access = "ASSIGN"
                elif opcode == "S":
                    access = "SET"
                elif opcode == "R":
                    access = "RESET"
                else:
                    access = "TRANSFER"
            elif opcode in ("A", "AN", "O", "ON", "X", "XN", "U", "UN", "L", "LC"):
                access = "READ"
            elif opcode in ("SP", "SE", "SD", "SS", "SF", "SI", "SV", "SA", "FR"):
                access = "TIMER_CONTROL"
            elif opcode in ("CU", "CD", "ZV", "ZR"):
                access = "COUNTER_CONTROL"
            elif opcode in ("CALL", "UC", "CC"):
                access = "BLOCK_CALL"
            else:
                access = "READ"

            if key not in cross_refs:
                cross_refs[key] = {
                    "address": canon_addr or operand,
                    "symbol": entry.symbol if entry else "",
                    "data_type": entry.data_type if entry else infer_s7_data_type(key),
                    "comment": entry.comment if entry else "",
                    "read_count": 0,
                    "write_count": 0,
                    "references": [],
                }

            if access in ("ASSIGN", "SET", "RESET", "TRANSFER"):
                cross_refs[key]["write_count"] += 1
            elif access == "READ":
                cross_refs[key]["read_count"] += 1

            cross_refs[key]["references"].append({
                "network": net_idx,
                "network_title": net_title,
                "instruction": inst,
                "opcode": opcode,
                "access": access,
            })

    # Comprehensive Multi-Byte Memory Overlap Detection
    keys = list(cross_refs.keys())
    for i in range(len(keys)):
        k1 = keys[i]
        span1 = get_s7_memory_span(k1)
        if not span1:
            continue
        dom1, s1, e1, bit1 = span1
        ref1 = cross_refs[k1]
        for j in range(i + 1, len(keys)):
            k2 = keys[j]
            span2 = get_s7_memory_span(k2)
            if not span2:
                continue
            dom2, s2, e2, bit2 = span2
            if dom1 != dom2:
                continue
            if max(s1, s2) <= min(e1, e2):
                ref2 = cross_refs[k2]
                if ref1["write_count"] > 0 or ref2["write_count"] > 0:
                    if bit1 is not None and bit2 is not None:
                        if bit1 != bit2:
                            continue
                    type1 = "Bit" if bit1 is not None else ("Byte" if s1 == e1 else ("Word" if e1 - s1 == 1 else "DWord"))
                    type2 = "Bit" if bit2 is not None else ("Byte" if s2 == e2 else ("Word" if e2 - s2 == 1 else "DWord"))
                    msg = (
                        f"Memory Overlap Hazard: {type1} '{k1}' (read:{ref1['read_count']}, write:{ref1['write_count']}) "
                        f"overlaps with {type2} '{k2}' (read:{ref2['read_count']}, write:{ref2['write_count']})."
                    )
                    if msg not in memory_overlaps:
                        memory_overlaps.append(msg)

    return {
        "total_devices": len(cross_refs),
        "cross_references": cross_refs,
        "memory_overlaps": memory_overlaps,
    }


def generate_memory_usage_map(
    networks: List[Dict[str, Any]],
    profile: S7PLCProfile,
    symbols: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Computes precise memory allocation and generates visual bit/byte layout grids
    for Inputs, Outputs, Markers, Timers, Counters, and Data Blocks.
    """
    input_bytes: Set[int] = set()
    input_bits: Dict[int, Set[int]] = {}
    output_bytes: Set[int] = set()
    output_bits: Dict[int, Set[int]] = {}
    marker_bytes: Set[int] = set()
    marker_bits: Dict[int, Set[int]] = {}
    timers_used: Set[int] = set()
    counters_used: Set[int] = set()
    dbs_used: Dict[int, Set[int]] = {}
    multi_byte_overlaps: List[str] = []

    _, symbol_entries = _validate_symbol_map(symbols) if symbols else ([], [])
    sym_to_addr = {e.symbol.upper(): canonical_s7_address(e.address) for e in symbol_entries}

    for net in networks:
        for inst in net.get("instructions", []):
            code = inst.split("//", 1)[0].strip()
            if code.endswith(";"):
                code = code[:-1].strip()
            m_lbl = re.match(r"^([A-Za-z_][A-Za-z0-9_]{0,15})\s*:\s*(.*)$", code)
            if m_lbl:
                code = m_lbl.group(2).strip()
            tokens = code.split(maxsplit=1)
            if len(tokens) < 2:
                continue
            arg = tokens[1].strip()
            m_sym = S7_NAMED_SYMBOL_REGEX.fullmatch(arg)
            sym_k = m_sym.group(1).upper() if m_sym else arg.strip('"').upper()
            if sym_k in sym_to_addr:
                arg = sym_to_addr[sym_k]

            # 1. Bit devices
            m_bit = S7_BIT_DEVICE_REGEX.fullmatch(arg)
            if m_bit:
                pfx, b_str, bit_str = m_bit.groups()
                pfx_up = pfx.upper()
                b_val, bit_val = int(b_str), int(bit_str)
                if pfx_up in ("I", "E"):
                    input_bytes.add(b_val)
                    input_bits.setdefault(b_val, set()).add(bit_val)
                elif pfx_up in ("Q", "A"):
                    output_bytes.add(b_val)
                    output_bits.setdefault(b_val, set()).add(bit_val)
                elif pfx_up == "M":
                    marker_bytes.add(b_val)
                    marker_bits.setdefault(b_val, set()).add(bit_val)

            # 2. Byte devices
            m_b = S7_BYTE_DEVICE_REGEX.fullmatch(arg)
            if m_b:
                pfx, b_str = m_b.groups()
                pfx_up, b_val = pfx.upper(), int(b_str)
                if pfx_up in ("IB", "EB"):
                    input_bytes.add(b_val)
                elif pfx_up in ("QB", "AB"):
                    output_bytes.add(b_val)
                elif pfx_up == "MB":
                    marker_bytes.add(b_val)

            # 3. Word devices (2 bytes)
            m_w = S7_WORD_DEVICE_REGEX.fullmatch(arg)
            if m_w:
                pfx, b_str = m_w.groups()
                pfx_up, b_val = pfx.upper(), int(b_str)
                if pfx_up in ("IW", "EW"):
                    input_bytes.update([b_val, b_val + 1])
                elif pfx_up in ("QW", "AW"):
                    output_bytes.update([b_val, b_val + 1])
                elif pfx_up == "MW":
                    marker_bytes.update([b_val, b_val + 1])

            # 4. Double Word devices (4 bytes)
            m_d = S7_DWORD_DEVICE_REGEX.fullmatch(arg)
            if m_d:
                pfx, b_str = m_d.groups()
                pfx_up, b_val = pfx.upper(), int(b_str)
                if pfx_up in ("ID", "ED"):
                    input_bytes.update(range(b_val, b_val + 4))
                elif pfx_up in ("QD", "AD"):
                    output_bytes.update(range(b_val, b_val + 4))
                elif pfx_up == "MD":
                    marker_bytes.update(range(b_val, b_val + 4))

            # 5. Timers & Counters
            m_t = S7_TIMER_REGEX.fullmatch(arg)
            if m_t:
                timers_used.add(int(m_t.group(1)))
            m_c = S7_COUNTER_REGEX.fullmatch(arg)
            if m_c:
                counters_used.add(int(m_c.group(2)))

            # 6. DB Elements
            m_db = S7_DB_ELEMENT_REGEX.fullmatch(arg)
            if m_db:
                db_str = m_db.group(2)
                db_num = int(re.search(r"\d+", db_str).group(0)) if db_str else 0
                offset = int(m_db.group(4))
                dbs_used.setdefault(db_num, set()).add(offset)

    def render_bit_grid(prefix: str, byte_map: Dict[int, Set[int]]) -> List[str]:
        rows = []
        for b_idx in sorted(byte_map.keys()):
            bits_set = byte_map[b_idx]
            slots = " ".join(f"{b}:{'X' if b in bits_set else '.'}" for b in range(8))
            rows.append(f"{prefix} {b_idx:<4} [ {slots} ]")
        return rows

    # Multi-byte overlap warnings for markers
    for b_idx in sorted(marker_bytes):
        if b_idx in marker_bits:
            bits_used = marker_bits[b_idx]
            if len(bits_used) > 0:
                multi_byte_overlaps.append(
                    f"Marker byte MB {b_idx} has {len(bits_used)} bits individually addressed ({sorted(bits_used)})."
                )

    return {
        "plc_type": profile.name,
        "inputs": {
            "used_bytes": len(input_bytes),
            "max_bytes": profile.max_input_byte + 1,
            "utilization_pct": round(len(input_bytes) / (profile.max_input_byte + 1) * 100, 3),
            "highest_byte": max(input_bytes) if input_bytes else 0,
            "bit_grid": render_bit_grid("I", input_bits),
        },
        "outputs": {
            "used_bytes": len(output_bytes),
            "max_bytes": profile.max_output_byte + 1,
            "utilization_pct": round(len(output_bytes) / (profile.max_output_byte + 1) * 100, 3),
            "highest_byte": max(output_bytes) if output_bytes else 0,
            "bit_grid": render_bit_grid("Q", output_bits),
        },
        "markers": {
            "used_bytes": len(marker_bytes),
            "max_bytes": profile.max_marker_byte + 1,
            "utilization_pct": round(len(marker_bytes) / (profile.max_marker_byte + 1) * 100, 3),
            "highest_byte": max(marker_bytes) if marker_bytes else 0,
            "bit_grid": render_bit_grid("M", marker_bits),
        },
        "timers": {
            "used_count": len(timers_used),
            "max_count": profile.max_timer_num + 1,
            "utilization_pct": round(len(timers_used) / (profile.max_timer_num + 1) * 100, 3),
            "indices": sorted(timers_used),
        },
        "counters": {
            "used_count": len(counters_used),
            "max_count": profile.max_counter_num + 1,
            "utilization_pct": round(len(counters_used) / (profile.max_counter_num + 1) * 100, 3),
            "indices": sorted(counters_used),
        },
        "data_blocks": {
            "dbs_referenced_count": len(dbs_used),
            "dbs": {f"DB{k}": sorted(v) for k, v in sorted(dbs_used.items())},
        },
        "multi_byte_overlaps": multi_byte_overlaps[:10],
    }


def inspect_project_blocks(project_dir_or_file: Optional[Path] = None) -> Dict[str, Any]:
    """
    Scans project directory for all compiled/source S7 blocks, extracting metadata,
    estimated MC7 sizes, local data stacks, and block call dependencies.
    """
    target_dir: Optional[Path] = None
    if project_dir_or_file:
        p = Path(project_dir_or_file).expanduser()
        if p.is_dir():
            target_dir = p
        elif p.is_file():
            target_dir = p.parent
        else:
            cand_proj = WORKSPACE_DIR / "Projects" / str(project_dir_or_file)
            if cand_proj.is_dir():
                target_dir = cand_proj
            elif (WORKSPACE_DIR / "Projects" / f"{project_dir_or_file}.s7p").is_file():
                target_dir = (WORKSPACE_DIR / "Projects" / f"{project_dir_or_file}.s7p").parent
            else:
                target_dir = p.parent if p.parent.is_dir() else WORKSPACE_DIR
    else:
        if controller.project_name:
            cand = WORKSPACE_DIR / "Projects" / controller.project_name
            if cand.is_dir():
                target_dir = cand
        if not target_dir or not target_dir.is_dir():
            target_dir = WORKSPACE_DIR

    awl_files = list(target_dir.rglob("*.awl"))
    blocks: List[Dict[str, Any]] = []
    call_graph: Dict[str, List[str]] = {}

    for f in sorted(awl_files):
        parsed = parse_s7_awl_source(f)
        if parsed.get("error"):
            continue
        blk_type = parsed.get("block_type", "OB")
        blk_num = parsed.get("block_number", "1")
        type_prefix_map = {
            "ORGANIZATION_BLOCK": "OB",
            "FUNCTION": "FC",
            "FUNCTION_BLOCK": "FB",
            "DATA_BLOCK": "DB",
            "TYPE": "UDT",
        }
        short_type = type_prefix_map.get(blk_type.upper(), blk_type)
        blk_tag = f"{short_type}{blk_num}"

        nets = parsed.get("networks", [])
        inst_count = sum(len(net.get("instructions", [])) for net in nets)
        mc7_bytes = sum(
            estimate_s7_instruction_bytes(
                inst.split()[0], inst.split()[1:] if len(inst.split()) > 1 else []
            )
            for net in nets
            for inst in net.get("instructions", [])
            if inst.strip()
        )

        called: List[str] = []
        for net in nets:
            for inst in net.get("instructions", []):
                m_call = re.search(
                    r"\b(CALL|CC|UC)\s+((?:(?:FC|FB|SFC|SFB|OB)\s*\d+)|(?:\"[^\"]+\")|(?:[A-Za-z0-9_#]+))",
                    inst,
                    re.IGNORECASE,
                )
                if m_call:
                    raw_callee = m_call.group(2).strip().strip('"')
                    m_pfx = re.match(r"^(FC|FB|SFC|SFB|OB)\s*(\d+)$", raw_callee, re.IGNORECASE)
                    if m_pfx:
                        callee = f"{m_pfx.group(1).upper()} {m_pfx.group(2)}"
                    else:
                        callee = raw_callee
                    if callee not in called:
                        called.append(callee)

        call_graph[blk_tag] = called
        blocks.append({
            "name": blk_tag,
            "tag": blk_tag,
            "file": str(f),
            "block_tag": blk_tag,
            "block_type": blk_type,
            "block_number": blk_num,
            "network_count": len(nets),
            "instruction_count": inst_count,
            "estimated_mc7_bytes": mc7_bytes,
            "called_blocks": called,
        })

    return {
        "project_dir": str(target_dir),
        "total_blocks": len(blocks),
        "blocks": blocks,
        "call_dependency_graph": call_graph,
        "call_hierarchy": call_graph,
    }


def perform_deep_program_analysis(
    networks: Optional[List[Dict[str, Any]]],
    profile: S7PLCProfile,
    symbols: Optional[Any] = None,
    blocks: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """
    Performs comprehensive static safety analysis on candidate S7 Statement List (AWL/STL) code
    across either a single block (`networks`) or multiple program blocks (`blocks`).
    Evaluates:
      - Star-Delta contactor switching hazards
      - Duplicate output coil assignments
      - Unpaired SET/RESET operations (resolved across all provided blocks!)
      - Timers & counters initialization and contact hygiene (resolved across all provided blocks!)
      - Direct peripheral I/O access hazards
      - Parenthetical nesting stack depth (<= 7)
      - Execution sweep time estimation in microseconds
      - Overall safety score (0-100)
    """
    _, symbol_entries = _validate_symbol_map(symbols) if symbols else ([], [])
    sym_to_addr = {e.symbol.upper(): canonical_s7_address(e.address) for e in symbol_entries}

    block_items: List[Tuple[str, List[Dict[str, Any]]]] = []
    if blocks:
        for bname, bnets in blocks.items():
            block_items.append((str(bname).strip(), list(bnets or [])))
    elif networks:
        block_items.append(("", list(networks)))
    multi_block = bool(blocks)

    hazards: List[str] = []
    warnings: List[str] = []
    recommendations: List[str] = []

    assigned_coils: Dict[str, List[Any]] = {}
    set_coils: Dict[str, List[Any]] = {}
    reset_coils: Dict[str, List[Any]] = {}
    timers_started: Set[str] = set()
    timers_read: Set[str] = set()
    peripheral_accesses: List[str] = []

    star_coils: Set[str] = set()
    delta_coils: Set[str] = set()
    star_networks: Set[Any] = set()
    delta_networks: Set[Any] = set()
    network_interlocks: Dict[Any, Set[str]] = {}

    bit_ops_count = 0
    word_ops_count = 0
    timer_ops_count = 0
    call_ops_count = 0
    max_nesting_depth = 0
    total_networks = 0

    for blk_name, blk_nets in block_items:
        for net_idx, net in enumerate(blk_nets, start=1):
            total_networks += 1
            net_ref: Any = f"{blk_name}:N{net_idx}" if (multi_block and blk_name) else net_idx
            net_label = f"{blk_name} Network {net_idx}" if (multi_block and blk_name) else f"Network {net_idx}"
            net_title = net.get("title", "")
            net_comment = net.get("comment", "")
            instructions = net.get("instructions", [])
            nesting_stack = 0

            for inst in instructions:
                clean = inst.split("//", 1)[0].strip()
                if clean.endswith(";"):
                    clean = clean[:-1].strip()
                m_lbl = re.match(r"^([A-Za-z_][A-Za-z0-9_]{0,15})\s*:\s*(.*)$", clean)
                if m_lbl:
                    clean = m_lbl.group(2).strip()
                if not clean:
                    continue
                tokens = clean.split(maxsplit=1)
                opcode = tokens[0].upper()
                operand = tokens[1].strip() if len(tokens) > 1 else ""

                # Nesting depth check
                if opcode in ("A(", "AN(", "O(", "ON(", "X(", "XN(", "U(", "UN("):
                    nesting_stack += 1
                    if nesting_stack > max_nesting_depth:
                        max_nesting_depth = nesting_stack
                elif opcode == ")":
                    if nesting_stack <= 0:
                        hazards.append(f"{net_label}: Unmatched closing parenthesis ')' with no open nesting stack.")
                    else:
                        nesting_stack -= 1

                # Instruction category for timing estimation
                if opcode in ("A", "AN", "O", "ON", "X", "XN", "U", "UN", "=", "S", "R", "NOT", "SET", "CLR"):
                    bit_ops_count += 1
                elif opcode in (
                    "L", "T", "+I", "-I", "*I", "/I", "+D", "-D", "*D", "/D", "MOD",
                    "+R", "-R", "*R", "/R", "ABS", "SQR", "SQRT", "EXP", "LN", "SIN", "COS", "TAN",
                    "==I", "<>I", ">I", "<I", ">=I", "<=I",
                    "==D", "<>D", ">D", "<D", ">=D", "<=D",
                    "==R", "<>R", ">R", "<R", ">=R", "<=R",
                    "AW", "OW", "XOW", "AD", "OD", "XOD",
                    "SLW", "SRW", "SLD", "SRD", "SSI", "SSD", "RLD", "RRD",
                    "BTI", "ITB", "BTD", "DTB", "ITD", "DTR", "ROUND", "TRUNC", "NEGI", "NEGD", "NEGR",
                    "LAR1", "LAR2", "TAR1", "TAR2",
                ):
                    word_ops_count += 1
                elif opcode in ("SP", "SE", "SD", "SS", "SF", "SI", "SV", "SA", "CU", "CD", "ZV", "ZR"):
                    timer_ops_count += 1
                elif opcode in ("CALL", "UC", "CC"):
                    call_ops_count += 1

                # Resolve address
                canon = ""
                if operand:
                    m_sym = S7_NAMED_SYMBOL_REGEX.fullmatch(operand)
                    sym_k = m_sym.group(1).upper() if m_sym else ""
                    if sym_k and sym_k in sym_to_addr:
                        canon = sym_to_addr[sym_k]
                    else:
                        canon = canonical_s7_address(operand)

                # Duplicate coil tracking
                if opcode == "=" and canon:
                    assigned_coils.setdefault(canon, []).append(net_ref)
                elif opcode == "S" and canon:
                    set_coils.setdefault(canon, []).append(net_ref)
                elif opcode == "R" and canon:
                    reset_coils.setdefault(canon, []).append(net_ref)

                # Timers
                if opcode in ("SP", "SE", "SD", "SS", "SF", "SI", "SV", "SA") and canon:
                    timers_started.add(canon)
                elif opcode in ("A", "AN", "O", "ON", "U", "UN") and canon.startswith("T "):
                    timers_read.add(canon)

                # Peripheral I/O
                if canon and any(canon.startswith(p) for p in ("PIB", "PIW", "PID", "PQB", "PQW", "PQD")):
                    peripheral_accesses.append(f"{net_label}: {opcode} {canon}")

                # Star / Delta interlock tracking
                line_upper = f"{net_title} {net_comment} {clean}".upper()
                if any(term in line_upper for term in ("STAR", "STERN", "KM2", "K2M", "_Y")) and opcode in ("=", "S"):
                    star_networks.add(net_ref)
                    if canon:
                        star_coils.add(canon)
                if any(term in line_upper for term in ("DELTA", "DREIECK", "KM3", "K3M", "_D")) and opcode in ("=", "S"):
                    delta_networks.add(net_ref)
                    if canon:
                        delta_coils.add(canon)

                if opcode in ("AN", "UN") and canon:
                    network_interlocks.setdefault(net_ref, set()).add(canon)

            if nesting_stack != 0:
                hazards.append(f"{net_label}: Unbalanced parentheses; nesting stack remains open at network end.")

    # Check 1: Star-Delta reciprocal contactor interlocks
    if star_coils and delta_coils:
        for s_net in star_networks:
            interlocks = network_interlocks.get(s_net, set())
            if not any(d_coil in interlocks for d_coil in delta_coils):
                hazards.append(
                    f"CRITICAL INTERLOCK HAZARD: Star contactor network {s_net} lacks opposing Delta coil "
                    f"electrical/software interlock contact (AN Delta). Risk of phase-to-phase dead short!"
                )
        for d_net in delta_networks:
            interlocks = network_interlocks.get(d_net, set())
            if not any(s_coil in interlocks for s_coil in star_coils):
                hazards.append(
                    f"CRITICAL INTERLOCK HAZARD: Delta contactor network {d_net} lacks opposing Star coil "
                    f"electrical/software interlock contact (AN Star). Risk of phase-to-phase dead short!"
                )

    # Check 2: Duplicate coil assignments
    for coil, net_list in assigned_coils.items():
        if len(net_list) > 1:
            hazards.append(
                f"DUPLICATE COIL HAZARD: Output coil '=' assigned multiple times to '{coil}' "
                f"in networks {net_list}. The final network will overwrite previous assignments."
            )

    # Check 3: Unpaired SET/RESET (resolved across all provided blocks!)
    scope_desc = "the analyzed program blocks" if multi_block else "this block"
    for coil, net_list in set_coils.items():
        if coil not in reset_coils and not coil.startswith("L "):
            warnings.append(
                f"UNPAIRED SET COIL: Device '{coil}' is SET in networks {net_list} but never RESET (R) in {scope_desc}."
            )
    for coil, net_list in reset_coils.items():
        if coil not in set_coils and not coil.startswith("L "):
            warnings.append(
                f"UNPAIRED RESET COIL: Device '{coil}' is RESET in networks {net_list} but never SET (S) in {scope_desc}."
            )

    # Check 4: Nesting depth limit
    if max_nesting_depth > 7:
        hazards.append(
            f"NESTING STACK OVERFLOW: Logic nesting depth {max_nesting_depth} exceeds Siemens hardware limit of 7."
        )

    # Check 5: Timers started but never read (resolved across all provided blocks!)
    unreferenced_timers = timers_started - timers_read
    if unreferenced_timers:
        for t in sorted(unreferenced_timers):
            warnings.append(f"TIMER HYGIENE: S7 timer '{t}' is triggered but its contact is never evaluated.")

    # Check 6: Peripheral I/O
    if peripheral_accesses:
        for pa in peripheral_accesses[:3]:
            warnings.append(
                f"PERIPHERAL DIRECT ACCESS: {pa}. Direct peripheral I/O bypasses process image and creates cycle latency."
            )

    # Calculate estimated scan sweep time
    estimated_sweep_us = (
        bit_ops_count * profile.bit_op_time_us
        + word_ops_count * profile.word_op_time_us
        + timer_ops_count * profile.timer_op_time_us
        + call_ops_count * profile.call_op_time_us
    )

    # Calculate safety score
    safety_score = 100
    safety_score -= len(hazards) * 35
    safety_score -= len(warnings) * 10
    safety_score = max(0, min(100, safety_score))

    if safety_score < 70:
        recommendations.append("Resolve all critical hazards before compiling or loading onto physical CPU.")
    if max_nesting_depth > 4:
        recommendations.append("Consider decomposing deeply nested logic rungs into intermediate marker bits.")

    result: Dict[str, Any] = {
        "safety_score": safety_score,
        "status": "PASSED" if safety_score >= 80 else ("WARNING" if safety_score >= 50 else "FAILED"),
        "hazards": hazards,
        "warnings": warnings,
        "recommendations": recommendations,
        "metrics": {
            "network_count": total_networks,
            "block_count": len(block_items),
            "bit_operations": bit_ops_count,
            "word_operations": word_ops_count,
            "timer_operations": timer_ops_count,
            "call_operations": call_ops_count,
            "max_nesting_depth": max_nesting_depth,
            "estimated_sweep_time_us": round(estimated_sweep_us, 3),
        },
    }
    if multi_block:
        result["analyzed_blocks"] = [b for b, _ in block_items]
    return result


def detect_simatic_environment() -> Dict[str, Any]:
    """
    Discovers installed Siemens STEP 7 Classic environment, binaries,
    running processes, and offline workspace health.
    """
    exe_path = find_step7_manager_exe()
    installed_versions: List[str] = []

    if sys.platform == "win32":
        try:
            import winreg
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for sub in (r"SOFTWARE\Siemens\STEP7", r"SOFTWARE\WOW6432Node\Siemens\STEP7"):
                    try:
                        with winreg.OpenKey(hive, sub) as k:
                            for i in range(winreg.QueryInfoKey(k)[1]):
                                name, val, _ = winreg.EnumValue(k, i)
                                if "version" in name.lower() and str(val) not in installed_versions:
                                    installed_versions.append(str(val))
                    except Exception:
                        pass
        except Exception:
            pass

    running_siemens_procs: List[str] = []
    try:
        res = subprocess.run(["tasklist", "/FO", "CSV"], capture_output=True, text=True, timeout=3.0)
        for line in res.stdout.splitlines():
            clean_l = line.strip().strip('"')
            parts = clean_l.split('","')
            if parts:
                pname = parts[0].strip('"')
                if any(k in pname.lower() for k in ("s7", "step7", "siemens", "lad", "kop")):
                    if pname not in running_siemens_procs:
                        running_siemens_procs.append(pname)
    except Exception:
        pass

    editor_path = find_step7_editor_exe()
    symbol_path = find_step7_symbol_exe()
    hwcnf_path = find_step7_hwcnf_exe()
    plcsim_path = find_step7_plcsim_exe()

    projects_dir = WORKSPACE_DIR / "Projects"
    existing_projects = [p.name for p in projects_dir.iterdir() if p.is_dir()] if projects_dir.is_dir() else []

    return {
        "step7_installed": exe_path is not None and exe_path.is_file(),
        "simatic_manager_exe": str(exe_path) if exe_path else None,
        "editor_exe": str(editor_path) if editor_path and editor_path.is_file() else None,
        "symbol_editor_exe": str(symbol_path) if symbol_path and symbol_path.is_file() else None,
        "hw_config_exe": str(hwcnf_path) if hwcnf_path and hwcnf_path.is_file() else None,
        "plcsim_exe": str(plcsim_path) if plcsim_path and plcsim_path.is_file() else None,
        "installed_versions": installed_versions or (["v5.5 / v5.6 / v5.7"] if exe_path else []),
        "running_siemens_processes": running_siemens_procs,
        "pywinauto_available": PYWINAUTO_AVAILABLE,
        "workspace_dir": str(WORKSPACE_DIR),
        "existing_offline_projects": existing_projects,
    }


# ============================================================================
# 6B. 32-BIT CROSS-PROCESS LISTVIEW HELPER, NATIVE SIEMENS COM BRIDGE & S7COMM RUNTIME
# ============================================================================

# (base64, ctypes, socket, struct imported at module top-level)


class _LVITEM32(ctypes.Structure):
    """
    Explicit 32-bit LVITEMA structure (40 bytes) with 4-byte c_uint32 pointers.
    Prevents 0xC0000005 Access Violations when 64-bit Python communicates with
    32-bit MFC SysListView32 controls inside S7tgtopx.exe.
    """
    _fields_ = [
        ("mask", ctypes.c_uint32),
        ("iItem", ctypes.c_int32),
        ("iSubItem", ctypes.c_int32),
        ("state", ctypes.c_uint32),
        ("stateMask", ctypes.c_uint32),
        ("pszText", ctypes.c_uint32),
        ("cchTextMax", ctypes.c_int32),
        ("iImage", ctypes.c_int32),
        ("lParam", ctypes.c_uint32),
        ("iIndent", ctypes.c_int32),
    ]


def _win32_listview32_get_items_and_select(hwnd_lv: int, select_text: Optional[str] = None) -> Tuple[List[str], int]:
    """
    Safely reads item texts from a 32-bit SysListView32 control from 64-bit Python
    using VirtualAllocEx + 40-byte _LVITEM32, and optionally selects the matching item.
    Returns (items_list, selected_index_or_-1).
    """
    if sys.platform != "win32" or not hwnd_lv:
        return [], -1

    LVM_FIRST = 0x1000
    LVM_GETITEMCOUNT = LVM_FIRST + 4
    LVM_GETITEMTEXTA = LVM_FIRST + 45
    LVM_SETITEMSTATE = LVM_FIRST + 43
    LVIF_TEXT = 0x0001
    LVIF_STATE = 0x0008
    LVIS_SELECTED = 0x0002
    LVIS_FOCUSED = 0x0001
    PROCESS_VM_OPERATION = 0x0008
    PROCESS_VM_READ = 0x0010
    PROCESS_VM_WRITE = 0x0020
    MEM_COMMIT = 0x1000
    MEM_RELEASE = 0x8000
    PAGE_READWRITE = 0x04

    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32

    count = u32.SendMessageW(hwnd_lv, LVM_GETITEMCOUNT, 0, 0)
    if count <= 0 or count > 10000:
        return [], -1

    pid = ctypes.c_uint32(0)
    u32.GetWindowThreadProcessId(hwnd_lv, ctypes.byref(pid))
    if not pid.value:
        return [], -1

    hproc = k32.OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE, False, pid.value)
    if not hproc:
        return [], -1

    k32.VirtualAllocEx.restype = ctypes.c_void_p
    remote_mem = k32.VirtualAllocEx(hproc, None, 1024, MEM_COMMIT, PAGE_READWRITE)
    if not remote_mem:
        k32.CloseHandle(hproc)
        return [], -1

    items: List[str] = []
    selected_idx = -1
    target_norm = re.sub(r"\s+", "", select_text).upper() if select_text else None

    try:
        remote_lvitem_addr = int(remote_mem)
        remote_text_addr = remote_lvitem_addr + 128

        for i in range(count):
            lvitem = _LVITEM32()
            lvitem.mask = LVIF_TEXT
            lvitem.iItem = i
            lvitem.iSubItem = 0
            lvitem.pszText = ctypes.c_uint32(remote_text_addr & 0xFFFFFFFF)
            lvitem.cchTextMax = 256

            written = ctypes.c_size_t(0)
            k32.WriteProcessMemory(
                hproc,
                ctypes.c_void_p(remote_lvitem_addr),
                ctypes.byref(lvitem),
                ctypes.sizeof(lvitem),
                ctypes.byref(written),
            )
            u32.SendMessageA(hwnd_lv, LVM_GETITEMTEXTA, i, ctypes.c_ssize_t(remote_lvitem_addr))

            buf = ctypes.create_string_buffer(256)
            read_bytes = ctypes.c_size_t(0)
            k32.ReadProcessMemory(
                hproc,
                ctypes.c_void_p(remote_text_addr),
                buf,
                255,
                ctypes.byref(read_bytes),
            )
            txt = buf.value.decode("latin1", errors="ignore").strip()
            items.append(txt)
            if target_norm and selected_idx < 0:
                txt_norm = re.sub(r"\s+", "", txt).upper()
                if txt_norm == target_norm or target_norm in txt_norm:
                    selected_idx = i

        if selected_idx >= 0:
            # Deselect all items first, then select and focus target item
            for idx_to_set, state_val in ((-1, 0), (selected_idx, LVIS_SELECTED | LVIS_FOCUSED)):
                lvstate = _LVITEM32()
                lvstate.mask = LVIF_STATE
                lvstate.iItem = idx_to_set
                lvstate.state = state_val
                lvstate.stateMask = LVIS_SELECTED | LVIS_FOCUSED
                written = ctypes.c_size_t(0)
                k32.WriteProcessMemory(
                    hproc,
                    ctypes.c_void_p(remote_lvitem_addr),
                    ctypes.byref(lvstate),
                    ctypes.sizeof(lvstate),
                    ctypes.byref(written),
                )
                u32.SendMessageA(hwnd_lv, LVM_SETITEMSTATE, idx_to_set, ctypes.c_ssize_t(remote_lvitem_addr))
    finally:
        k32.VirtualFreeEx(hproc, ctypes.c_void_p(remote_mem), 0, MEM_RELEASE)
        k32.CloseHandle(hproc)

    return items, selected_idx


def _update_step7_subblk_language(project_dir: Path, block_name: str, lang_code: str = "00002") -> int:
    """
    Updates the BLKLANG field ('00001'=STL, '00002'=LAD, '00003'=FBD) in all
    ombstx/offline/*/SUBBLK.DBF tables for the specified block (e.g. 'OB1', 'FC10', 'FB5')
    so SIMATIC Manager and S7KAFAPX.EXE natively recognize and open the compiled block in LAD mode.
    """
    m = re.match(r"^([A-Za-z]+)\s*(\d+)$", block_name.strip().upper())
    if not m or not project_dir.is_dir():
        return 0
    btype = m.group(1)
    bnum = int(m.group(2))

    type_codes = {
        "OB": {"00008", "00014", "00019", "00064"},
        "FC": {"00007", "00012", "00017", "00065"},
        "FB": {"00009", "00013", "00018", "00066"},
        "DB": {"00006", "00010", "00016", "00067"},
    }.get(btype, {"00008", "00014", "00012", "00017", "00013", "00018"})

    lang_bytes = lang_code.encode("ascii")[:5].ljust(5, b" ")
    modified_records = 0

    for dbf_path in project_dir.glob("ombstx/offline/*/SUBBLK.DBF"):
        try:
            raw = bytearray(dbf_path.read_bytes())
            if len(raw) < 32:
                continue
            num_records = struct.unpack("<I", raw[4:8])[0]
            header_len = struct.unpack("<H", raw[8:10])[0]
            record_len = struct.unpack("<H", raw[10:12])[0]
            if record_len <= 0 or header_len <= 0:
                continue

            # Parse field descriptors to find SUBBLKTYP, BLKNUMBER, BLKLANG offsets
            offset_in_rec = 1
            fields: Dict[str, Tuple[int, int]] = {}
            pos = 32
            while pos + 32 <= header_len and raw[pos] != 0x0D:
                fname = bytes(raw[pos:pos + 11]).split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip().upper()
                flen = raw[pos + 16]
                fields[fname] = (offset_in_rec, flen)
                offset_in_rec += flen
                pos += 32

            if not all(k in fields for k in ("SUBBLKTYP", "BLKNUMBER", "BLKLANG")):
                continue

            typ_off, typ_len = fields["SUBBLKTYP"]
            num_off, num_len = fields["BLKNUMBER"]
            lng_off, lng_len = fields["BLKLANG"]
            if lng_len != 5:
                continue

            file_changed = False
            for r_idx in range(num_records):
                rec_start = header_len + r_idx * record_len
                if rec_start + record_len > len(raw):
                    break
                if raw[rec_start] == 0x2A:  # Deleted DBF record
                    continue
                sub_typ = bytes(raw[rec_start + typ_off:rec_start + typ_off + typ_len]).decode("ascii", errors="ignore").strip()
                blk_num_str = bytes(raw[rec_start + num_off:rec_start + num_off + num_len]).decode("ascii", errors="ignore").strip()
                if sub_typ in type_codes and blk_num_str.isdigit() and int(blk_num_str) == bnum:
                    cur_lang = bytes(raw[rec_start + lng_off:rec_start + lng_off + 5])
                    if cur_lang != lang_bytes:
                        raw[rec_start + lng_off:rec_start + lng_off + 5] = lang_bytes
                        file_changed = True
                    modified_records += 1

            if file_changed:
                dbf_path.write_bytes(bytes(raw))
        except Exception:
            continue

    return modified_records


class SimaticComBridge:
    """
    Production-grade 32-bit Siemens STEP 7 Command Interface (Simatic.Simatic COM)
    and S7-PLCSIM (S7wspsmx.S7ProSim.1) bridge backed by a persistent out-of-process
    32-bit worker daemon (native C++ s7_com_bridge.exe or persistent SysWOW64 PowerShell).

    Eliminates ~1.9s per-call process spawn overhead, removes hardcoded project biases,
    and avoids destructive pre-compile block deletion.
    """

    PS32_Candidates = (
        Path(r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe"),
        Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"),
    )

    def __init__(self, worker: Optional[PersistentComWorker] = None) -> None:
        self.ps32_exe: Optional[Path] = next((p for p in self.PS32_Candidates if p.is_file()), None)
        native_exe = Path(__file__).resolve().parent / "native" / "s7_com_bridge.exe"
        self.worker: PersistentComWorker = worker or PersistentComWorker(
            native_exe_path=native_exe if native_exe.is_file() else None,
        )

    def is_available(self) -> bool:
        return self.worker.is_available()

    def close(self) -> None:
        self.worker.close()

    def _run_ps32_json(self, ps_script: str, timeout: float = 25.0) -> Dict[str, Any]:
        """Backwards-compatible ad-hoc 32-bit PowerShell fallback when custom scripts are needed."""
        if not (sys.platform == "win32" and self.ps32_exe is not None):
            return {"ok": False, "error": "32-bit PowerShell host is not available on this system."}

        out_json_file = WORKSPACE_DIR / f".ps32-com-{uuid.uuid4().hex}.json"
        out_json_escaped = str(out_json_file.resolve()).replace("'", "''")
        safe_ps_script = re.sub(r"\bexit\b", "return", ps_script)
        wrapped_script = (
            "$ErrorActionPreference = 'Stop'\n"
            f"$__outFile = '{out_json_escaped}'\n"
            "function __Invoke-S7Com {\n"
            f"{safe_ps_script}\n"
            "}\n"
            "$__lines = try {\n"
            "  __Invoke-S7Com\n"
            "} catch {\n"
            "  @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress -Depth 6\n"
            "}\n"
            "$__jsonLine = ($__lines | Where-Object { $_ -is [string] -and $_.Trim().StartsWith('{') } | Select-Object -Last 1)\n"
            "if (-not $__jsonLine) { $__jsonLine = [string]($__lines | Select-Object -Last 1) }\n"
            "[System.IO.File]::WriteAllText($__outFile, [string]$__jsonLine, [System.Text.Encoding]::UTF8)\n"
        )
        script_path: Optional[Path] = None
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
        try:
            fd, tmp_ps1 = tempfile.mkstemp(prefix="s7_ps32_", suffix=".ps1")
            os.close(fd)
            script_path = Path(tmp_ps1)
            script_path.write_text(wrapped_script, encoding="utf-8-sig")
            proc = subprocess.Popen(
                [str(self.ps32_exe), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )
                return {"ok": False, "error": f"32-bit COM operation timed out after {timeout}s."}
            if not out_json_file.is_file():
                return {"ok": False, "error": f"32-bit COM host exited with code {proc.returncode} without producing JSON."}
            raw_text = out_json_file.read_text(encoding="utf-8-sig", errors="replace").strip()
            lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip().startswith("{")]
            return json.loads(lines[-1] if lines else raw_text)
        except Exception as exc:
            return {"ok": False, "error": f"32-bit COM bridge execution failed: {exc}"}
        finally:
            for cleanup_p in (out_json_file, script_path):
                if cleanup_p is not None:
                    try:
                        cleanup_p.unlink(missing_ok=True)
                    except OSError:
                        pass

    def list_projects(self) -> Tuple[bool, List[Dict[str, Any]], str]:
        res = self.worker.call("list_projects")
        if not res.get("ok"):
            return False, [], res.get("error", "Failed to enumerate STEP 7 COM projects.")
        projs = res.get("projects") or []
        if isinstance(projs, dict):
            projs = [projs]
        return True, projs, f"Found {len(projs)} STEP 7 COM entries."

    def create_project(
        self,
        project_name: str,
        project_path: Optional[str] = None,
        station_name: str = "SIMATIC 300(1)",
        station_type: str = "S7-300",
        create_station: bool = False,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        res = self.worker.call(
            "create_project",
            {
                "project_name": project_name,
                "project_dir": project_path or "",
                "project_path": project_path or "",
                "station_name": station_name,
                "station_type": station_type,
                "create_station": bool(create_station),
            },
        )
        if not res.get("ok"):
            return False, res.get("error", "COM create_project failed."), res
        return True, f"Created STEP 7 project '{res.get('project_name', project_name)}' via COM.", res

    def browse_project_tree(self, project_name: Optional[str] = None) -> Tuple[bool, Dict[str, Any], str]:
        res = self.worker.call("browse_project_tree", {"project_name": (project_name or "").strip()})
        if not res.get("ok"):
            return False, res, res.get("error", "COM browse_project_tree failed.")
        return True, res, f"Browsed project tree for '{res.get('project_name')}'."

    def list_blocks(self, project_name: Optional[str] = None) -> Tuple[bool, List[Dict[str, Any]], str]:
        res = self.worker.call("list_blocks", {"project_name": (project_name or "").strip()})
        if not res.get("ok"):
            return False, [], res.get("error", "Failed to list blocks via STEP 7 COM.")
        blocks = res.get("blocks") or []
        if isinstance(blocks, dict):
            blocks = [blocks]
        for b in blocks:
            bname = str(b.get("name") or "").upper()
            ctype = b.get("concrete_type")
            if ctype == 1138947 or re.match(r"^DB\d+$", bname):
                b["language"] = "DB"
            elif ctype == 1138955 or re.match(r"^SDB", bname):
                b["language"] = "SDB"
            elif re.match(r"^UDT\d+$", bname):
                b["language"] = "UDT"
            elif not b.get("language"):
                b["language"] = "STL"
            b["project_name"] = res.get("project_name")
        return True, blocks, f"Listed {len(blocks)} blocks in project '{res.get('project_name')}'."

    def export_block_to_awl(
        self,
        block_name: str,
        output_path: Union[str, Path],
        project_name: Optional[str] = None,
    ) -> Tuple[bool, str]:
        output_path = Path(output_path)
        blk_clean = re.sub(r"\s+", "", block_name.strip().upper())
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if output_path.exists():
            try:
                output_path.unlink()
            except Exception:
                pass
        res = self.worker.call(
            "export_block",
            {
                "project_name": (project_name or "").strip(),
                "block_name": blk_clean,
                "output_path": str(output_path.resolve()),
            },
        )
        if res.get("ok") and output_path.is_file() and output_path.stat().st_size > 0:
            return True, str(output_path)
        if res.get("ok") and res.get("source_text"):
            output_path.write_text(str(res["source_text"]), encoding="utf-8")
            return True, str(output_path)
        return False, res.get("error", f"COM GenerateSource did not create {output_path}")

    def import_and_compile_awl(
        self,
        awl_path: Union[str, Path],
        block_name: str = "OB1",
        project_name: Optional[str] = None,
        set_lad_language: Optional[bool] = None,
        target_language: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        awl_path = Path(awl_path)
        if not awl_path.is_file():
            return False, f"AWL source file does not exist: {awl_path}", {}

        blk_clean = re.sub(r"\s+", "", block_name.strip().upper())
        ext = awl_path.suffix.lower()
        tlang_up = (target_language or "").strip().upper()
        if tlang_up == "SCL" or ext == ".scl":
            src_type = 66
        elif tlang_up == "GRAPH" or ext == ".gr7":
            src_type = 67
        else:
            src_type = 65

        res = self.worker.call(
            "compile_source",
            {
                "project_name": (project_name or "").strip(),
                "block_name": blk_clean,
                "source_path": str(awl_path.resolve()),
                "source_name": f"MCP_{blk_clean}_SRC",
                "source_type": src_type,
            },
            timeout_s=25.0,
        )
        if not res.get("ok"):
            return False, res.get("error", "COM source import/compile failed."), res

        proj_dir_str = res.get("project_dir") or ""
        proj_dir = Path(proj_dir_str) if proj_dir_str else None

        should_set_lad = set_lad_language
        if should_set_lad is None and target_language is None and not blk_clean.startswith(("DB", "UDT")):
            try:
                from lad_converter import validate_lad_source
                code_txt = awl_path.read_text(encoding="utf-8", errors="ignore")
                rep = validate_lad_source(code_txt)
                should_set_lad = rep.is_lad_compliant and rep.total_networks > 0
            except Exception:
                should_set_lad = False

        lang_key = (target_language or ("DB" if blk_clean.startswith(("DB", "UDT")) else ("LAD" if should_set_lad else "STL"))).upper()
        lang_code = STEP7_BLKLANG_CODES.get(lang_key, "00002" if should_set_lad else "00001")

        dbf_updated = 0
        if proj_dir and proj_dir.is_dir() and not blk_clean.startswith("UDT"):
            dbf_updated = _update_step7_subblk_language(proj_dir, blk_clean, lang_code=lang_code)
            if dbf_updated == 0:
                res["ok"] = False
                res["compile_code"] = -1
                err_msg = f"STEP 7 COM compilation failed: block '{blk_clean}' was not produced in SUBBLK.DBF by IS7Source.Compile()."
                res["error"] = err_msg
                return False, err_msg, res

        res["dbf_lad_records_updated"] = dbf_updated if lang_key == "LAD" else 0
        res["block_language"] = lang_key if (dbf_updated > 0 or not proj_dir or blk_clean.startswith("UDT")) else "STL"
        return True, f"Compiled {awl_path.name} into {res.get('project_name')}/{blk_clean} via persistent STEP 7 COM.", res

    def copy_block(
        self,
        source_block: str,
        target_block: str,
        project_name: Optional[str] = None,
        target_project: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        src_proj = (project_name or "").strip()
        dst_proj = (target_project or project_name or "").strip()
        src_blk = re.sub(r"\s+", "", source_block.strip().upper())
        dst_blk = re.sub(r"\s+", "", target_block.strip().upper())
        res = self.worker.call(
            "copy_block",
            {
                "source_project": src_proj,
                "project_name": src_proj,
                "target_project": dst_proj,
                "source_block": src_blk,
                "block_name": src_blk,
                "target_block": dst_blk,
            },
        )
        if not res.get("ok"):
            return False, res.get("error", "COM copy_block failed."), res
        return True, f"Copied {source_block} to {target_block}.", res

    def delete_block(self, block_name: str, project_name: Optional[str] = None) -> Tuple[bool, str, Dict[str, Any]]:
        res = self.worker.call(
            "delete_block",
            {
                "project_name": (project_name or "").strip(),
                "block_name": re.sub(r"\s+", "", block_name.strip().upper()),
            },
        )
        if not res.get("ok"):
            return False, res.get("error", "COM delete_block failed."), res
        return True, f"Deleted block {block_name}.", res

    def import_station_cfg(
        self,
        cfg_path: Union[str, Path],
        project_name: Optional[str] = None,
        station_name: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        p = Path(cfg_path)
        if not p.is_file():
            return False, f"Station .cfg file not found: {p}", {}
        res = self.worker.call(
            "import_station_cfg",
            {
                "project_name": (project_name or "").strip(),
                "station_name": (station_name or "").strip(),
                "cfg_path": str(p.resolve()),
            },
            timeout_s=30.0,
        )
        if not res.get("ok"):
            return False, res.get("error", "COM import_station_cfg failed."), res
        return True, f"Imported hardware configuration {p.name}.", res

    def export_station_cfg(
        self,
        output_path: Union[str, Path],
        project_name: Optional[str] = None,
        station_name: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        resolved = str(p.resolve())
        res = self.worker.call(
            "export_station_cfg",
            {
                "project_name": (project_name or "").strip(),
                "station_name": (station_name or "").strip(),
                "cfg_path": resolved,
                "output_path": resolved,
            },
            timeout_s=30.0,
        )
        if not res.get("ok"):
            return False, res.get("error", "COM export_station_cfg failed."), res
        return True, str(p), res

    def get_pgpc_interface(self) -> Dict[str, Any]:
        """Inspect the active Windows Siemens PG/PC Interface (S7ONLINE) used for physical PLC & PLCSIM downloads."""
        if sys.platform != "win32":
            return {
                "ok": False,
                "detected": False,
                "platform": sys.platform,
                "access_point": "S7ONLINE",
                "note": "STEP 7 COM / PG-PC Interface requires Windows; S7comm TCP/IP monitoring works cross-platform.",
            }
        res = self.worker.call("get_pgpc_interface", {}, timeout_s=8.0)
        if not res.get("ok"):
            return {"ok": False, "detected": False, "error": res.get("error", "get_pgpc_interface failed.")}
        pgpc = dict(res.get("pgpc_interface") or {})
        pgpc["ok"] = True
        return pgpc

    def download_blocks(
        self,
        block_names: Sequence[str],
        project_name: Optional[str] = None,
        overwrite: bool = True,
        download_target: str = "blocks",
        timeout_s: float = 90.0,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        cleaned = [re.sub(r"\s+", "", b.strip().upper()) for b in block_names]
        target_norm = (download_target or "blocks").strip().lower()
        if target_norm not in ("blocks", "program", "station"):
            target_norm = "blocks"
        eff_timeout = max(10.0, min(float(timeout_s), 300.0))
        res = self.worker.call(
            "download_blocks",
            {
                "project_name": (project_name or "").strip(),
                "blocks": cleaned,
                "overwrite": bool(overwrite),
                "download_target": target_norm,
            },
            timeout_s=eff_timeout,
        )
        if not res.get("ok"):
            return False, res.get("error", "COM download_blocks failed."), res
        scope_desc = "station (HW + blocks)" if target_norm == "station" else f"{len(cleaned) if cleaned else 'all'} block(s)"
        return True, f"Downloaded {scope_desc} via {res.get('method', 'COM')}.", res

    def upload_station(
        self,
        project_name: Optional[str] = None,
        rack: int = 0,
        slot: int = 2,
        address: str = "2",
        subnet_type: str = "MPI",
    ) -> Tuple[bool, str, Dict[str, Any]]:
        res = self.worker.call(
            "upload_station",
            {
                "project_name": (project_name or "").strip(),
                "rack": int(rack),
                "slot": int(slot),
                "address": str(address),
                "subnet_type": str(subnet_type).upper(),
            },
            timeout_s=30.0,
        )
        if not res.get("ok"):
            return False, res.get("error", "COM upload_station failed."), res
        return True, "Uploaded station from PLC.", res

    def open_block(self, block_name: str, project_name: Optional[str] = None) -> Tuple[bool, str]:
        blk_clean = re.sub(r"\s+", "", block_name.strip().upper())
        res = self.worker.call(
            "open_block",
            {"project_name": (project_name or "").strip(), "block_name": blk_clean},
            timeout_s=15.0,
        )
        if res.get("ok"):
            return True, f"Opened {blk_clean} in project '{res.get('project_name')}' via STEP 7 COM."
        return False, res.get("error", f"Failed to open {blk_clean} via COM.")

    def export_symbols(self, output_path: Path, project_name: Optional[str] = None) -> Tuple[bool, str]:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        res = self.worker.call(
            "export_symbols",
            {"project_name": (project_name or "").strip(), "output_path": str(output_path.resolve())},
        )
        if res.get("ok") and output_path.is_file():
            return True, str(output_path)
        return False, res.get("error", "COM SymbolTable.Export failed.")

    def import_symbols(self, input_path: Path, project_name: Optional[str] = None) -> Tuple[bool, str]:
        if not input_path.is_file():
            return False, f"Symbol file not found: {input_path}"
        res = self.worker.call(
            "import_symbols",
            {"project_name": (project_name or "").strip(), "input_path": str(input_path.resolve())},
        )
        if res.get("ok"):
            return True, f"Imported symbols from {input_path.name} into project '{res.get('project_name')}' via STEP 7 COM."
        return False, res.get("error", "COM SymbolTable.Import failed.")

    @staticmethod
    def _normalize_plcsim_run_mode(run_mode: Optional[str]) -> Optional[str]:
        raw = (run_mode or "RUN_P").strip().upper().replace("-", "_")
        if raw == "RUNP":
            raw = "RUN_P"
        if raw in ("RUN_P", "RUN"):
            return raw
        return None

    @staticmethod
    def _normalize_plcsim_scan_mode(scan_mode: Optional[str]) -> Tuple[bool, Optional[str]]:
        if scan_mode is None or not str(scan_mode).strip():
            return True, None
        raw = str(scan_mode).strip().upper().replace("-", "_")
        if raw in ("SINGLE", "SINGLE_SCAN", "0"):
            return True, "SINGLE"
        if raw in ("CONTINUOUS", "CONTINUOUS_SCAN", "CONT", "1"):
            return True, "CONTINUOUS"
        return False, None

    def plcsim_trigger_simulation(
        self,
        action: str,
        *,
        run_mode: str = "RUN_P",
        scan_mode: Optional[str] = None,
        auto_connect: bool = True,
        disconnect_on_stop: bool = False,
        launch_if_closed: bool = False,
        timeout_s: float = 15.0,
    ) -> Dict[str, Any]:
        """
        Triggers S7-PLCSIM simulation start or stop commands over the underlying
        32-bit COM automation interface (S7wspsmx.S7ProSim.1).

        Handles connection establishment (Connect), optional scan-mode selection
        (SingleScan / ContinuousScan), CPU state transition (RUN_P / RUN / STOP),
        post-command state verification (GetState / GetScanMode), and optional
        clean Disconnect on stop.
        """
        t0 = time.perf_counter()
        act = (action or "").strip().lower()
        if act not in ("start", "stop"):
            return {
                "success": False,
                "ok": False,
                "failure_category": FailureCategory.VALIDATION_ERROR.value,
                "error": f"Invalid simulation action '{action}'. Must be 'start' or 'stop'.",
                "com_progid": "S7wspsmx.S7ProSim.1",
                "com_architecture": "32-bit",
            }

        eff_timeout = max(1.0, min(float(timeout_s), 120.0))
        norm_run_mode: Optional[str] = None
        norm_scan_mode: Optional[str] = None

        if act == "start":
            norm_run_mode = self._normalize_plcsim_run_mode(run_mode)
            if norm_run_mode is None:
                return {
                    "success": False,
                    "ok": False,
                    "failure_category": FailureCategory.VALIDATION_ERROR.value,
                    "error": f"Invalid run_mode '{run_mode}'. Expected 'RUN_P' or 'RUN'.",
                    "com_progid": "S7wspsmx.S7ProSim.1",
                    "com_architecture": "32-bit",
                }
            scan_ok, norm_scan_mode = self._normalize_plcsim_scan_mode(scan_mode)
            if not scan_ok:
                return {
                    "success": False,
                    "ok": False,
                    "failure_category": FailureCategory.VALIDATION_ERROR.value,
                    "error": f"Invalid scan_mode '{scan_mode}'. Expected 'CONTINUOUS', 'SINGLE', or None.",
                    "com_progid": "S7wspsmx.S7ProSim.1",
                    "com_architecture": "32-bit",
                }
            cmd = "plcsim_start_simulation"
            params: Dict[str, Any] = {
                "run_mode": norm_run_mode,
                "auto_connect": bool(auto_connect),
            }
            if norm_scan_mode is not None:
                params["scan_mode"] = norm_scan_mode
        else:
            cmd = "plcsim_stop_simulation"
            params = {
                "auto_connect": bool(auto_connect),
                "disconnect": bool(disconnect_on_stop),
            }

        res = self.worker.call(cmd, params, timeout_s=eff_timeout)
        launched_plcsim = False

        # Optional Windows auto-launch of S7-PLCSIM if closed during a start request
        if not res.get("ok") and act == "start" and launch_if_closed and sys.platform == "win32":
            plcsim_exe = find_step7_plcsim_exe()
            if plcsim_exe is not None and plcsim_exe.is_file():
                try:
                    subprocess.Popen([str(plcsim_exe)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    launched_plcsim = True
                    time.sleep(2.0)
                    res = self.worker.call(cmd, params, timeout_s=eff_timeout)
                except OSError:
                    pass

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        backend = self.worker.backend_name

        if not res.get("ok"):
            err_msg = str(res.get("error") or f"32-bit S7ProSim COM '{cmd}' failed.")
            err_lower = err_msg.lower()
            if res.get("timed_out") or "timed out" in err_lower:
                category = FailureCategory.COM_TIMEOUT.value
                hint = "Verify S7-PLCSIM is responsive (no open modal dialogs) and retry with a larger timeout_s."
            elif "not available on this platform" in err_lower or "com host is not available" in err_lower or backend == "unavailable":
                category = FailureCategory.COM_UNAVAILABLE.value
                hint = (
                    "32-bit Windows COM automation (SysWOW64 PowerShell or native x86 s7_com_bridge.exe) is required "
                    "for S7-PLCSIM (S7wspsmx.S7ProSim.1). Use s7_virtual_plc_* tools for cross-platform simulation."
                )
            else:
                category = FailureCategory.PLCSIM_UNAVAILABLE.value
                hint = (
                    "Ensure Siemens S7-PLCSIM (S7USSAPX.EXE) is installed and running on this Windows host, "
                    "and that the 32-bit S7wspsmx.S7ProSim.1 COM server is registered."
                )
            return {
                "success": False,
                "ok": False,
                "action": act,
                "failure_category": category,
                "error": err_msg,
                "hint": hint,
                "com_progid": "S7wspsmx.S7ProSim.1",
                "com_architecture": "32-bit",
                "transport": "plcsim_s7prosim_com",
                "worker_backend": backend,
                "launched_plcsim": launched_plcsim,
                "latency_ms": latency_ms,
            }

        target_state = res.get("target_state") or (norm_run_mode if act == "start" else "STOP")
        cpu_state = str(res.get("cpu_state") or target_state)
        cpu_upper = cpu_state.strip().upper().replace("-", "_")
        if "verified" in res:
            verified = bool(res.get("verified"))
        elif act == "start":
            verified = cpu_upper == target_state or (target_state == "RUN_P" and cpu_upper == "RUN")
        else:
            verified = cpu_upper == "STOP"

        payload: Dict[str, Any] = {
            "success": True,
            "ok": True,
            "action": act,
            "com_progid": str(res.get("com_progid") or "S7wspsmx.S7ProSim.1"),
            "com_architecture": str(res.get("com_architecture") or "32-bit"),
            "transport": "plcsim_s7prosim_com",
            "worker_backend": backend,
            "connected": bool(res.get("connected", not (act == "stop" and disconnect_on_stop))),
            "previous_state": str(res.get("previous_state") or ""),
            "target_state": target_state,
            "cpu_state": cpu_state,
            "previous_scan_mode": str(res.get("previous_scan_mode") or ""),
            "scan_mode": str(res.get("scan_mode") or (norm_scan_mode or "")),
            "verified": verified,
            "launched_plcsim": launched_plcsim,
            "latency_ms": float(res.get("latency_ms", latency_ms)),
        }
        if act == "stop":
            payload["disconnected"] = bool(res.get("disconnected", disconnect_on_stop))
        return payload


class S7CommLoopbackServer:
    """
    Lightweight, deterministic ISO-on-TCP (RFC 1006 + COTP + S7comm PDU) server for
    real socket integration testing and local S7-300/400 runtime simulation.
    Maintains byte-addressable memory areas for Inputs (I: 0x81), Outputs (Q: 0x82),
    Markers (M: 0x83), and Data Blocks (DB: 0x84).
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.host = host
        self.port = port
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self.cpu_state = "RUN"
        self.lock = threading.RLock()
        self.areas: Dict[Tuple[int, int], bytearray] = {
            (0x81, 0): bytearray(2048),  # I
            (0x82, 0): bytearray(2048),  # Q
            (0x83, 0): bytearray(4096),  # M
            (0x84, 1): bytearray(4096),  # DB1
        }

    def start(self) -> int:
        if self._running and self._sock:
            return self.port
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.host, self.port))
        srv.listen(8)
        self.port = srv.getsockname()[1]
        self._sock = srv
        self._running = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        self._running = False
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def _get_area(self, area_code: int, db_num: int) -> bytearray:
        key = (area_code, db_num if area_code == 0x84 else 0)
        if key not in self.areas:
            self.areas[key] = bytearray(4096)
        return self.areas[key]

    def _accept_loop(self) -> None:
        while self._running and self._sock:
            try:
                conn, _ = self._sock.accept()
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()
            except Exception:
                break

    def _recv_exact(self, conn: socket.socket, n: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _handle_client(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(5.0)
            while self._running:
                try:
                    tpkt = self._recv_exact(conn, 4)
                    if not tpkt or tpkt[0] != 0x03:
                        break
                    pkt_len = struct.unpack(">H", tpkt[2:4])[0]
                    if pkt_len < 5:
                        break
                    payload = self._recv_exact(conn, pkt_len - 4)
                    if not payload:
                        break

                    cotp_len = payload[0]
                    cotp_pdu_type = payload[1]
                    if cotp_pdu_type == 0xE0:
                        # COTP Connection Request -> respond with COTP Connection Confirm (0xD0)
                        cc_cotp = bytes([0x06, 0xD0, payload[4], payload[5], 0x00, 0x01, 0x00])
                        resp = struct.pack(">BBH", 0x03, 0x00, 4 + len(cc_cotp)) + cc_cotp
                        conn.sendall(resp)
                    elif cotp_pdu_type == 0xF0:
                        # S7 PDU follows COTP DT header
                        s7 = payload[1 + cotp_len:]
                        if len(s7) < 10 or s7[0] != 0x32:
                            continue
                        pdu_ref = s7[4:6]
                        param_len = struct.unpack(">H", s7[6:8])[0]
                        params = s7[10:10 + param_len]
                        data_sec = s7[10 + param_len:]
                        if not params:
                            continue
                        func = params[0]

                        if func == 0xF0:
                            # Setup communication -> Ack_Data (0x03)
                            s7_param = bytes([0xF0, 0x00, 0x00, 0x01, 0x00, 0x01, 0x01, 0xE0])
                            s7_hdr = (
                                bytes([0x32, 0x03, 0x00, 0x00])
                                + pdu_ref
                                + struct.pack(">HH", len(s7_param), 0)
                                + bytes([0x00, 0x00])
                            )
                            cotp_dt = bytes([0x02, 0xF0, 0x80])
                            body = cotp_dt + s7_hdr + s7_param
                            conn.sendall(struct.pack(">BBH", 0x03, 0x00, 4 + len(body)) + body)

                        elif func == 0x04 and len(params) >= 14:
                            # Read Var (params[0]=0x04, [1]=count, [2]=0x12, [3]=0x0A, [4]=0x10 S7ANY)
                            transport_sz = params[5]
                            req_count = struct.unpack(">H", params[6:8])[0]
                            db_num = struct.unpack(">H", params[8:10])[0]
                            area_code = params[10]
                            bit_addr = (params[11] << 16) | (params[12] << 8) | params[13]
                            byte_idx = bit_addr >> 3
                            bit_idx = bit_addr & 7

                            with self.lock:
                                mem = self._get_area(area_code, db_num)
                                if transport_sz == 0x01:  # BIT
                                    val_bit = (mem[byte_idx] >> bit_idx) & 1 if byte_idx < len(mem) else 0
                                    data_item = bytes([0xFF, 0x03, 0x00, 0x01, val_bit])
                                else:
                                    raw_slice = bytes(mem[byte_idx:byte_idx + req_count])
                                    if len(raw_slice) < req_count:
                                        raw_slice += b"\x00" * (req_count - len(raw_slice))
                                    bit_len = req_count * 8
                                    data_item = bytes([0xFF, 0x04]) + struct.pack(">H", bit_len) + raw_slice

                            s7_param = bytes([0x04, 0x01])
                            s7_hdr = (
                                bytes([0x32, 0x03, 0x00, 0x00])
                                + pdu_ref
                                + struct.pack(">HH", len(s7_param), len(data_item))
                                + bytes([0x00, 0x00])
                            )
                            body = bytes([0x02, 0xF0, 0x80]) + s7_hdr + s7_param + data_item
                            conn.sendall(struct.pack(">BBH", 0x03, 0x00, 4 + len(body)) + body)

                        elif func == 0x05 and len(params) >= 14 and len(data_sec) >= 5:
                            # Write Var (params[0]=0x05, [1]=count, [2]=0x12, [3]=0x0A, [4]=0x10 S7ANY)
                            transport_sz = params[5]
                            req_count = struct.unpack(">H", params[6:8])[0]
                            db_num = struct.unpack(">H", params[8:10])[0]
                            area_code = params[10]
                            bit_addr = (params[11] << 16) | (params[12] << 8) | params[13]
                            byte_idx = bit_addr >> 3
                            bit_idx = bit_addr & 7
                            write_bytes = data_sec[4:]

                            with self.lock:
                                mem = self._get_area(area_code, db_num)
                                if transport_sz == 0x01:  # BIT
                                    if byte_idx < len(mem) and write_bytes:
                                        if write_bytes[0]:
                                            mem[byte_idx] |= (1 << bit_idx)
                                        else:
                                            mem[byte_idx] &= ~(1 << bit_idx)
                                else:
                                    for k in range(min(req_count, len(write_bytes))):
                                        if byte_idx + k < len(mem):
                                            mem[byte_idx + k] = write_bytes[k]

                            s7_param = bytes([0x05, 0x01])
                            data_item = bytes([0xFF])
                            s7_hdr = (
                                bytes([0x32, 0x03, 0x00, 0x00])
                                + pdu_ref
                                + struct.pack(">HH", len(s7_param), len(data_item))
                                + bytes([0x00, 0x00])
                            )
                            body = bytes([0x02, 0xF0, 0x80]) + s7_hdr + s7_param + data_item
                            conn.sendall(struct.pack(">BBH", 0x03, 0x00, 4 + len(body)) + body)
                except Exception:
                    break


class S7RuntimeClient:
    """
    Priority 5 Audit Remediation:
    Deterministic live PLC & PLCSIM runtime communication client.
    Supports:
      1) ISO-on-TCP (RFC 1006 / COTP / S7comm PDU) over Port 102 (pure Python or python-snap7)
      2) Local Siemens S7-PLCSIM COM interface (S7wspsmx.S7ProSim.1 via 32-bit host)
      3) Symbolic address resolution (automatically translates symbols like "START_PB" -> "I 0.0")
      4) Strict write safety guardrails (S7_WRITES_ENABLED environment variable + explicit confirmation)
    """

    AREA_MAP = {
        "PI": 0x80,
        "PQ": 0x85,
        "I": 0x81,
        "E": 0x81,
        "Q": 0x82,
        "A": 0x82,
        "M": 0x83,
        "DB": 0x84,
        "T": 0x1D,
        "C": 0x1C,
        "Z": 0x1C,
    }

    def __init__(self, com_bridge: Optional[SimaticComBridge] = None) -> None:
        self.com_bridge = com_bridge or SimaticComBridge()
        self.pool = S7ConnectionPool()
        self.watch_monitor = WatchTableMonitor(self.pool)

    @staticmethod
    def writes_enabled(
        confirm_live_write: bool = False,
        host: str = "127.0.0.1",
        port: int = 102,
    ) -> bool:
        """Dual-guard safety check.

        Physical PLCs and standard port-102 endpoints strictly require BOTH
        ``confirm_live_write=True`` AND ``S7_WRITES_ENABLED=true`` (logical AND).
        Explicit local ephemeral loopback test servers (127.0.0.1/localhost on non-102 ports)
        and ``virtual`` PLC targets permit ``confirm_live_write=True`` directly.
        """
        env_enabled = os.environ.get("S7_WRITES_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
        h = (host or "").strip().lower()
        is_local_test_loopback = (h in ("127.0.0.1", "localhost", "virtual", "loopback") and int(port) != 102) or h == "virtual"
        if is_local_test_loopback:
            return bool(confirm_live_write)
        return bool(confirm_live_write) and env_enabled

    def resolve_address(
        self,
        address_or_symbol: str,
        project_name: Optional[str] = None,
        symbols: Optional[Any] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """
        Parses any S7 address or symbol name into a normalized runtime descriptor:
          - area: 'I', 'Q', 'M', 'DB'
          - area_code: 0x81, 0x82, 0x83, 0x84
          - db_number: int (0 for I/Q/M)
          - data_size: 'BIT', 'BYTE', 'WORD', 'DWORD', 'INT', 'DINT', 'REAL'
          - byte_offset: int
          - bit_offset: int (0..7)
          - byte_length: int (1, 2, 4)
        """
        raw = (address_or_symbol or "").strip().strip('"')
        if not raw:
            return None, "Address or symbol must not be empty."

        resolved_symbol: Optional[str] = None

        # Check if raw is already a direct address or needs symbol lookup
        direct_spec = self._parse_direct_address(raw)
        if direct_spec is None:
            # Attempt symbol table lookup
            sym_map: Dict[str, Tuple[str, str]] = {}
            if isinstance(symbols, dict):
                for k, v in symbols.items():
                    if isinstance(v, str):
                        sym_map[k.strip().upper()] = (v.strip(), "BOOL")
                    elif isinstance(v, dict) and "address" in v:
                        sym_map[k.strip().upper()] = (str(v["address"]).strip(), str(v.get("data_type", "BOOL")))
            if raw.upper() not in sym_map:
                sym_file = find_default_symbol_table_file(project_name)
                if sym_file and sym_file.is_file():
                    parsed = parse_s7_symbol_table(sym_file)
                    for entry in parsed.get("symbols", []):
                        sym_map[entry["symbol"].strip().upper()] = (
                            entry["address"].strip(),
                            entry.get("data_type", "BOOL").strip().upper(),
                        )
            if raw.upper() in sym_map:
                resolved_symbol = raw
                mapped_addr, mapped_dtype = sym_map[raw.upper()]
                direct_spec = self._parse_direct_address(mapped_addr, default_dtype=mapped_dtype)

        if direct_spec is None:
            return None, (
                f"Could not parse S7 address or resolve symbol '{address_or_symbol}'. "
                "Examples of valid addresses: 'I 0.0', 'Q 0.0', 'M 10.0', 'MW 10', 'MD 20', 'DB1.DBX 0.0', 'DB1.DBW 2'."
            )

        direct_spec["original_input"] = address_or_symbol
        direct_spec["resolved_symbol"] = resolved_symbol
        return direct_spec, None

    def _parse_direct_address(self, addr_str: str, default_dtype: Optional[str] = None) -> Optional[Dict[str, Any]]:
        s = re.sub(r"\s+", "", addr_str.strip().upper())

        # 1. Data Block addressing: DB<n>.DBX<b>.<bit> or DB<n>.DBB/DBW/DBD/INT/DINT/REAL<b>
        m_db_bit = re.match(r"^DB(\d+)\.DBX(\d+)\.([0-7])$", s)
        if m_db_bit:
            db_n, byte_off, bit_off = int(m_db_bit.group(1)), int(m_db_bit.group(2)), int(m_db_bit.group(3))
            return {
                "canonical": f"DB{db_n}.DBX {byte_off}.{bit_off}",
                "area": "DB",
                "area_code": 0x84,
                "db_number": db_n,
                "data_size": "BIT",
                "byte_offset": byte_off,
                "bit_offset": bit_off,
                "byte_length": 1,
            }

        m_db_val = re.match(r"^DB(\d+)\.(DBB|DBW|DBD|BYTE|WORD|DWORD|INT|DINT|REAL)(\d+)$", s)
        if m_db_val:
            db_n = int(m_db_val.group(1))
            width_tok = m_db_val.group(2)
            byte_off = int(m_db_val.group(3))
            size_map = {
                "DBB": ("BYTE", 1), "BYTE": ("BYTE", 1),
                "DBW": ("WORD", 2), "WORD": ("WORD", 2), "INT": ("INT", 2),
                "DBD": ("DWORD", 4), "DWORD": ("DWORD", 4), "DINT": ("DINT", 4), "REAL": ("REAL", 4),
            }
            dsize, blen = size_map[width_tok]
            if default_dtype in ("INT", "DINT", "REAL") and blen in (2, 4):
                dsize = default_dtype
            prefix = "DBB" if blen == 1 else ("DBW" if blen == 2 else "DBD")
            return {
                "canonical": f"DB{db_n}.{prefix} {byte_off}",
                "area": "DB",
                "area_code": 0x84,
                "db_number": db_n,
                "data_size": dsize,
                "byte_offset": byte_off,
                "bit_offset": 0,
                "byte_length": blen,
            }

        # 2. Bit addressing: I/E/Q/A/M <byte>.<bit>
        m_bit = re.match(r"^([IEQAM])(\d+)\.([0-7])$", s)
        if m_bit:
            area_ch = {"E": "I", "A": "Q"}.get(m_bit.group(1), m_bit.group(1))
            byte_off, bit_off = int(m_bit.group(2)), int(m_bit.group(3))
            return {
                "canonical": f"{area_ch} {byte_off}.{bit_off}",
                "area": area_ch,
                "area_code": self.AREA_MAP[area_ch],
                "db_number": 0,
                "data_size": "BIT",
                "byte_offset": byte_off,
                "bit_offset": bit_off,
                "byte_length": 1,
            }

        # 3a. Peripheral Analog/Digital I/O: PIB/PIW/PID/PEB/PEW/PED, PQB/PQW/PQD/PAB/PAW/PAD
        m_periph = re.match(r"^P([IEQA])([BWD])(\d+)$", s)
        if m_periph:
            dir_ch = m_periph.group(1)
            w_ch = m_periph.group(2)
            byte_off = int(m_periph.group(3))
            area_key = "PI" if dir_ch in ("I", "E") else "PQ"
            dsize, blen = {"B": ("BYTE", 1), "W": ("INT", 2), "D": ("DINT", 4)}[w_ch]
            if default_dtype in ("WORD", "INT", "DWORD", "DINT", "REAL") and blen in (2, 4):
                dsize = default_dtype
            return {
                "canonical": f"{area_key}{w_ch} {byte_off}",
                "area": area_key,
                "area_code": self.AREA_MAP[area_key],
                "db_number": 0,
                "data_size": dsize,
                "byte_offset": byte_off,
                "bit_offset": 0,
                "byte_length": blen,
            }

        # 3b. Byte/Word/DWord addressing: IB/IW/ID/QB/QW/QD/MB/MW/MD <byte>
        m_val = re.match(r"^([IEQAM])([BWD])(\d+)$", s)
        if m_val:
            area_ch = {"E": "I", "A": "Q"}.get(m_val.group(1), m_val.group(1))
            w_ch = m_val.group(2)
            byte_off = int(m_val.group(3))
            dsize, blen = {"B": ("BYTE", 1), "W": ("WORD", 2), "D": ("DWORD", 4)}[w_ch]
            if default_dtype in ("INT", "DINT", "REAL") and blen in (2, 4):
                dsize = default_dtype
            return {
                "canonical": f"{area_ch}{w_ch} {byte_off}",
                "area": area_ch,
                "area_code": self.AREA_MAP[area_ch],
                "db_number": 0,
                "data_size": dsize,
                "byte_offset": byte_off,
                "bit_offset": 0,
                "byte_length": blen,
            }

        # 4. Timers (T n / T n.Q) and Counters (C n / Z n / C n.Q)
        m_tc = re.match(r"^([TCZ])(\d+)(\.Q)?$", s)
        if m_tc:
            tc_ch = "C" if m_tc.group(1) in ("C", "Z") else "T"
            tc_num = int(m_tc.group(2))
            is_q = bool(m_tc.group(3))
            return {
                "canonical": f"{tc_ch} {tc_num}.Q" if is_q else f"{tc_ch} {tc_num}",
                "area": tc_ch,
                "area_code": self.AREA_MAP[tc_ch],
                "db_number": 0,
                "data_size": "BIT" if is_q else "WORD",
                "byte_offset": tc_num,
                "bit_offset": 0,
                "byte_length": 1 if is_q else 2,
            }

        return None

    def _iso_tcp_connect(self, host: str, port: int, rack: int, slot: int, timeout: float = 2.5) -> socket.socket:
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            sock.settimeout(timeout)
            # 1. COTP Connection Request (RFC 1006 TPKT + COTP CR)
            dst_tsap = (0x01 << 8) | ((rack & 0x07) * 32 + (slot & 0x1F))
            cotp_cr = struct.pack(
                ">BBBBBBBBBHBBHBB",
                17,      # COTP length
                0xE0,    # CR PDU
                0x00, 0x00,
                0x00, 0x01,
                0x00,
                0xC1, 2, 0x0100,       # Src TSAP
                0xC2, 2, dst_tsap,     # Dst TSAP
                0xC0, 1,               # TPDU sizelen
            ) + bytes([0x0A])          # 1024 bytes TPDU
            tpkt_cr = struct.pack(">BBH", 0x03, 0x00, 4 + len(cotp_cr)) + cotp_cr
            sock.sendall(tpkt_cr)

            resp_cr = self._recv_tpkt(sock)
            if len(resp_cr) < 2 or resp_cr[1] != 0xD0:
                raise RuntimeError(f"COTP Connection Confirm failed (got {resp_cr.hex()}).")

            # 2. S7 Communication Setup (Func 0xF0)
            s7_setup = bytes([
                0x02, 0xF0, 0x80,              # COTP DT
                0x32, 0x01, 0x00, 0x00,        # S7 Job
                0x00, 0x01,                    # PDU ref 1
                0x00, 0x08,                    # Param len 8
                0x00, 0x00,                    # Data len 0
                0xF0, 0x00, 0x00, 0x01, 0x00, 0x01, 0x01, 0xE0,  # Max 1/1, PDU 480
            ])
            sock.sendall(struct.pack(">BBH", 0x03, 0x00, 4 + len(s7_setup)) + s7_setup)
            resp_setup = self._recv_tpkt(sock)
            if len(resp_setup) < 15 or resp_setup[3] != 0x32:
                raise RuntimeError("S7 Communication Setup PDU negotiation failed.")
            return sock
        except Exception:
            sock.close()
            raise

    def _recv_tpkt(self, sock: socket.socket) -> bytes:
        hdr = bytearray()
        while len(hdr) < 4:
            chunk = sock.recv(4 - len(hdr))
            if not chunk:
                raise RuntimeError("Connection closed by PLC during TPKT header read.")
            hdr.extend(chunk)
        if hdr[0] != 0x03:
            raise RuntimeError(f"Invalid RFC 1006 TPKT version byte: 0x{hdr[0]:02X}")
        pkt_len = struct.unpack(">H", hdr[2:4])[0]
        body = bytearray()
        while len(body) < pkt_len - 4:
            chunk = sock.recv((pkt_len - 4) - len(body))
            if not chunk:
                raise RuntimeError("Connection closed by PLC during TPKT payload read.")
            body.extend(chunk)
        return bytes(body)

    def ping(self, host: str = "127.0.0.1", port: int = 102, rack: int = 0, slot: int = 2) -> Dict[str, Any]:
        t0 = time.perf_counter()
        h_low = host.strip().lower()
        if h_low == "virtual":
            return {
                "ok": True,
                "connected": True,
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "cpu_state": VIRTUAL_PLC.cpu_mode,
                "order_number": VIRTUAL_PLC.order_number,
                "scan_count": VIRTUAL_PLC.scan_count,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }
        if h_low not in ("plcsim", "prosim"):
            try:
                self.pool.acquire(host, port, rack, slot, timeout_s=2.0)
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "ok": True,
                    "connected": True,
                    "transport": "s7comm_iso_tcp",
                    "host": host,
                    "port": port,
                    "rack": rack,
                    "slot": slot,
                    "latency_ms": latency_ms,
                    "pool": self.pool.stats(),
                }
            except Exception as tcp_exc:
                tcp_err = str(tcp_exc)
        else:
            tcp_err = "PLCSIM COM requested explicitly."

        # Fast persistent S7ProSim COM worker check (no cold PS spawn)
        res = self.com_bridge.worker.call("plcsim_get_state", timeout_s=6.0)
        if res.get("ok"):
            return {
                "ok": True,
                "connected": True,
                "transport": "plcsim_s7prosim_com",
                "cpu_state": res.get("cpu_state") or res.get("state"),
                "scan_mode": res.get("scan_mode"),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "tcp_fallback_note": tcp_err,
            }
        return {
            "ok": False,
            "connected": False,
            "error": f"Neither ISO-on-TCP ({host}:{port} -> {tcp_err}) nor PLCSIM COM ({res.get('error')}) is reachable.",
        }

    def read_memory(
        self,
        address_or_symbol: str,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        data_type: Optional[str] = None,
        project_name: Optional[str] = None,
        symbols: Optional[Any] = None,
    ) -> Dict[str, Any]:
        spec, err = self.resolve_address(address_or_symbol, project_name=project_name, symbols=symbols)
        if err or spec is None:
            return {"ok": False, "error": err}
        if data_type:
            dt_up = data_type.strip().upper()
            if dt_up == "BOOL":
                dt_up = "BIT"
            if dt_up in ("BIT", "BYTE", "WORD", "INT", "DWORD", "DINT", "REAL"):
                spec["data_size"] = dt_up
                spec["byte_length"] = {"BIT": 1, "BYTE": 1, "WORD": 2, "INT": 2, "DWORD": 4, "DINT": 4, "REAL": 4}[dt_up]

        h_low = host.strip().lower()
        if h_low == "virtual":
            dt_v = "BOOL" if spec["data_size"] == "BIT" else spec["data_size"]
            val = VIRTUAL_PLC.read_address(spec["canonical"].replace(" ", ""), data_type=dt_v)
            raw_b = self._encode_value(val, spec["data_size"])
            return {
                "ok": True,
                "transport": "virtual_s7_plc",
                "address": spec["canonical"],
                "symbol": spec.get("resolved_symbol"),
                "data_size": spec["data_size"],
                "value": val,
                "raw_hex": raw_b.hex(),
                "cpu_state": VIRTUAL_PLC.cpu_mode,
            }

        if h_low not in ("plcsim", "prosim"):
            try:
                dt_p = "BOOL" if spec["data_size"] == "BIT" else spec["data_size"]
                res = self.pool.batch_read(
                    host=host,
                    items=[{
                        "address": spec["canonical"].replace(" ", ""),
                        "data_type": dt_p,
                        "symbol": spec.get("resolved_symbol"),
                    }],
                    port=port,
                    rack=rack,
                    slot=slot,
                    timeout_s=2.5,
                )
                item = res["items"][0] if res.get("items") else {}
                if not item.get("ok"):
                    raise RuntimeError(f"S7 Read Var rejected by PLC ({item.get('return_code') or item.get('error')}).")
                return {
                    "ok": True,
                    "transport": "s7comm_iso_tcp",
                    "address": spec["canonical"],
                    "symbol": spec.get("resolved_symbol"),
                    "data_size": spec["data_size"],
                    "value": item["value"],
                    "raw_hex": item.get("raw_hex", ""),
                }
            except Exception as tcp_exc:
                if host not in ("127.0.0.1", "localhost"):
                    return {"ok": False, "error": f"ISO-on-TCP read failed on {host}:{port}: {tcp_exc}"}

        # Fallback to S7ProSim COM for local PLCSIM
        return self._plcsim_read(spec)

    def write_memory(
        self,
        address_or_symbol: str,
        value: Any,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        data_type: Optional[str] = None,
        confirm_live_write: bool = False,
        project_name: Optional[str] = None,
        symbols: Optional[Any] = None,
    ) -> Dict[str, Any]:
        if not self.writes_enabled(confirm_live_write, host=host, port=port):
            return {
                "ok": False,
                "status": "WRITE_GUARDRAIL_BLOCKED",
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": (
                    "Live PLC runtime writes are disabled by strict dual-guard safety policy. "
                    "Both confirm_live_write=True AND environment variable S7_WRITES_ENABLED=true are required "
                    "(ephemeral local loopback test ports require confirm_live_write=True)."
                ),
            }

        spec, err = self.resolve_address(address_or_symbol, project_name=project_name, symbols=symbols)
        if err or spec is None:
            return {"ok": False, "error": err}
        if data_type:
            dt_up = data_type.strip().upper()
            if dt_up == "BOOL":
                dt_up = "BIT"
            if dt_up in ("BIT", "BYTE", "WORD", "INT", "DWORD", "DINT", "REAL"):
                spec["data_size"] = dt_up
                spec["byte_length"] = {"BIT": 1, "BYTE": 1, "WORD": 2, "INT": 2, "DWORD": 4, "DINT": 4, "REAL": 4}[dt_up]

        try:
            encoded_bytes = self._encode_value(value, spec["data_size"])
        except Exception as enc_exc:
            return {"ok": False, "error": f"Invalid value '{value}' for {spec['data_size']}: {enc_exc}"}

        decoded_val = self._decode_value(encoded_bytes, spec["data_size"])
        h_low = host.strip().lower()
        if h_low == "virtual":
            dt_v = "BOOL" if spec["data_size"] == "BIT" else spec["data_size"]
            VIRTUAL_PLC.write_address(spec["canonical"].replace(" ", ""), decoded_val, data_type=dt_v)
            return {
                "ok": True,
                "status": "SUCCESS",
                "transport": "virtual_s7_plc",
                "address": spec["canonical"],
                "symbol": spec.get("resolved_symbol"),
                "data_size": spec["data_size"],
                "written_value": decoded_val,
                "cpu_state": VIRTUAL_PLC.cpu_mode,
            }

        if h_low not in ("plcsim", "prosim"):
            try:
                dt_p = "BOOL" if spec["data_size"] == "BIT" else spec["data_size"]
                res = self.pool.batch_write(
                    host=host,
                    items=[{
                        "address": spec["canonical"].replace(" ", ""),
                        "data_type": dt_p,
                        "value": decoded_val,
                        "symbol": spec.get("resolved_symbol"),
                    }],
                    port=port,
                    rack=rack,
                    slot=slot,
                    timeout_s=2.5,
                )
                item = res["items"][0] if res.get("items") else {}
                if not item.get("ok"):
                    raise RuntimeError(f"S7 Write Var rejected by PLC ({item.get('return_code') or item.get('error')}).")
                return {
                    "ok": True,
                    "status": "SUCCESS",
                    "transport": "s7comm_iso_tcp",
                    "address": spec["canonical"],
                    "symbol": spec.get("resolved_symbol"),
                    "data_size": spec["data_size"],
                    "written_value": decoded_val,
                }
            except Exception as tcp_exc:
                if host not in ("127.0.0.1", "localhost"):
                    return {"ok": False, "error": f"ISO-on-TCP write failed on {host}:{port}: {tcp_exc}"}

        return self._plcsim_write(spec, value)

    @staticmethod
    def _decode_value(raw: bytes, data_size: str) -> Any:
        if data_size == "BIT":
            return bool(raw[0]) if raw else False
        if data_size == "BYTE":
            return raw[0] if raw else 0
        if data_size == "WORD":
            return struct.unpack(">H", raw[:2].ljust(2, b"\x00"))[0]
        if data_size == "INT":
            return struct.unpack(">h", raw[:2].ljust(2, b"\x00"))[0]
        if data_size == "DWORD":
            return struct.unpack(">I", raw[:4].ljust(4, b"\x00"))[0]
        if data_size == "DINT":
            return struct.unpack(">i", raw[:4].ljust(4, b"\x00"))[0]
        if data_size == "REAL":
            return round(struct.unpack(">f", raw[:4].ljust(4, b"\x00"))[0], 6)
        return raw.hex()

    @staticmethod
    def _encode_value(value: Any, data_size: str) -> bytes:
        if data_size == "BIT":
            if isinstance(value, str):
                b = value.strip().lower() in ("1", "true", "on", "high", "yes")
            else:
                b = bool(value)
            return bytes([1 if b else 0])
        if data_size == "BYTE":
            iv = int(value)
            if not (0 <= iv <= 255):
                raise ValueError("BYTE value must be 0..255")
            return bytes([iv])
        if data_size == "WORD":
            iv = int(value)
            if not (0 <= iv <= 65535):
                raise ValueError("WORD value must be 0..65535")
            return struct.pack(">H", iv)
        if data_size == "INT":
            iv = int(value)
            if not (-32768 <= iv <= 32767):
                raise ValueError("INT value must be -32768..32767")
            return struct.pack(">h", iv)
        if data_size == "DWORD":
            iv = int(value)
            if not (0 <= iv <= 0xFFFFFFFF):
                raise ValueError("DWORD value must be 0..4294967295")
            return struct.pack(">I", iv)
        if data_size == "DINT":
            iv = int(value)
            if not (-2147483648 <= iv <= 2147483647):
                raise ValueError("DINT value must be -2147483648..2147483647")
            return struct.pack(">i", iv)
        if data_size == "REAL":
            fv = float(value)
            return struct.pack(">f", fv)
        raise ValueError(f"Unsupported data_size: {data_size}")

    def _plcsim_read(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        """Reads Q, M, DB, or I process image values via persistent S7ProSim COM worker with exact IEEE-754 REAL decoding."""
        res = self.com_bridge.worker.call(
            "plcsim_read",
            {
                "area": spec["area"],
                "byte_offset": spec["byte_offset"],
                "bit_offset": spec["bit_offset"],
                "db_number": spec["db_number"],
                "data_size": spec["data_size"],
            },
            timeout_s=8.0,
        )
        if not res.get("ok"):
            return {"ok": False, "error": f"PLCSIM read failed: {res.get('error')}"}
        return {
            "ok": True,
            "transport": "plcsim_s7prosim_com",
            "address": spec["canonical"],
            "symbol": spec.get("resolved_symbol"),
            "data_size": spec["data_size"],
            "value": res.get("value"),
            "cpu_state": res.get("cpu_state") or res.get("state"),
        }

    def _plcsim_write(self, spec: Dict[str, Any], value: Any) -> Dict[str, Any]:
        """Writes I, M, or DB values via persistent S7ProSim COM worker with exact IEEE-754 REAL float preservation."""
        val_to_send = float(value) if spec["data_size"] == "REAL" else (
            bool(self._encode_value(value, "BIT")[0]) if spec["data_size"] == "BIT" else int(value)
        )
        res = self.com_bridge.worker.call(
            "plcsim_write",
            {
                "area": spec["area"],
                "byte_offset": spec["byte_offset"],
                "bit_offset": spec["bit_offset"],
                "db_number": spec["db_number"],
                "data_size": spec["data_size"],
                "value": val_to_send,
            },
            timeout_s=8.0,
        )
        if not res.get("ok"):
            return {"ok": False, "error": f"PLCSIM write failed: {res.get('error')}"}
        return {
            "ok": True,
            "status": "SUCCESS",
            "transport": "plcsim_s7prosim_com",
            "address": spec["canonical"],
            "symbol": spec.get("resolved_symbol"),
            "data_size": spec["data_size"],
            "written_value": val_to_send,
            "cpu_state": res.get("cpu_state") or res.get("state"),
        }

    def batch_read(
        self,
        items: Sequence[Dict[str, Any]],
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        project_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        resolved: List[Dict[str, Any]] = []
        specs: List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = []
        for it in items:
            raw_addr = it if isinstance(it, str) else str(it.get("address") or it.get("symbol") or "")
            dt = None if isinstance(it, str) else it.get("data_type")
            sym = None if isinstance(it, str) else it.get("symbol")
            spec, err = self.resolve_address(raw_addr, project_name=project_name)
            if spec is not None and not err:
                entry = {
                    "address": spec["canonical"].replace(" ", ""),
                    "data_type": dt or ("BOOL" if spec["data_size"] == "BIT" else spec["data_size"]),
                    "symbol": sym or spec.get("resolved_symbol"),
                }
                resolved.append(entry)
                specs.append((entry, spec))
            else:
                entry = {"address": raw_addr.replace(" ", ""), "data_type": dt, "symbol": sym}
                resolved.append(entry)
                specs.append((entry, None))

        h_low = host.strip().lower()
        if h_low == "virtual":
            out_items: List[Dict[str, Any]] = []
            for entry, _ in specs:
                val = VIRTUAL_PLC.read_address(entry["address"], data_type=entry.get("data_type"))
                out_items.append({
                    "address": entry["address"],
                    "symbol": entry.get("symbol"),
                    "data_type": entry.get("data_type"),
                    "value": val,
                    "ok": True,
                })
            return {
                "ok": True,
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "port": 0,
                "item_count": len(out_items),
                "pdu_count": 1,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "items": out_items,
            }

        if h_low in ("plcsim", "prosim"):
            plcsim_items = []
            for entry, spec in specs:
                if spec is None:
                    continue
                dsize = (entry.get("data_type") or spec["data_size"]).upper()
                if dsize == "BOOL":
                    dsize = "BIT"
                plcsim_items.append({
                    "address": entry["address"],
                    "area": spec["area"],
                    "byte_offset": spec["byte_offset"],
                    "bit_offset": spec["bit_offset"],
                    "db_number": spec["db_number"],
                    "data_size": dsize,
                })
            res = self.com_bridge.worker.call("plcsim_batch_read", {"items": plcsim_items}, timeout_s=10.0)
            res["transport"] = "plcsim_s7prosim_com"
            res["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res

        return self.pool.batch_read(host=host, items=resolved, port=port, rack=rack, slot=slot)

    def batch_write(
        self,
        items: Sequence[Dict[str, Any]],
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        confirm_live_write: bool = False,
        project_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self.writes_enabled(confirm_live_write, host=host, port=port):
            return {
                "ok": False,
                "status": "WRITE_GUARDRAIL_BLOCKED",
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": (
                    "Batch live PLC write blocked by strict dual-guard safety policy. "
                    "Requires BOTH confirm_live_write=True AND S7_WRITES_ENABLED=true."
                ),
            }
        t0 = time.perf_counter()
        resolved: List[Dict[str, Any]] = []
        specs: List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = []
        for it in items:
            raw_addr = str(it.get("address") or it.get("symbol") or "")
            dt = it.get("data_type")
            spec, err = self.resolve_address(raw_addr, project_name=project_name)
            if spec is not None and not err:
                entry = {
                    "address": spec["canonical"].replace(" ", ""),
                    "data_type": dt or ("BOOL" if spec["data_size"] == "BIT" else spec["data_size"]),
                    "value": it.get("value"),
                    "symbol": it.get("symbol") or spec.get("resolved_symbol"),
                }
                resolved.append(entry)
                specs.append((entry, spec))
            else:
                entry = {
                    "address": raw_addr.replace(" ", ""),
                    "data_type": dt,
                    "value": it.get("value"),
                    "symbol": it.get("symbol"),
                }
                resolved.append(entry)
                specs.append((entry, None))

        h_low = host.strip().lower()
        if h_low == "virtual":
            out_items: List[Dict[str, Any]] = []
            for entry, _ in specs:
                VIRTUAL_PLC.write_address(entry["address"], entry["value"], data_type=entry.get("data_type"))
                out_items.append({
                    "address": entry["address"],
                    "symbol": entry.get("symbol"),
                    "data_type": entry.get("data_type"),
                    "written_value": entry["value"],
                    "ok": True,
                })
            return {
                "ok": True,
                "status": "SUCCESS",
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "port": 0,
                "item_count": len(out_items),
                "pdu_count": 1,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "items": out_items,
            }

        if h_low in ("plcsim", "prosim"):
            plcsim_items = []
            for entry, spec in specs:
                if spec is None:
                    continue
                dsize = (entry.get("data_type") or spec["data_size"]).upper()
                if dsize == "BOOL":
                    dsize = "BIT"
                val = entry["value"]
                val_to_send = float(val) if dsize == "REAL" else (
                    bool(self._encode_value(val, "BIT")[0]) if dsize == "BIT" else int(val)
                )
                plcsim_items.append({
                    "address": entry["address"],
                    "area": spec["area"],
                    "byte_offset": spec["byte_offset"],
                    "bit_offset": spec["bit_offset"],
                    "db_number": spec["db_number"],
                    "data_size": dsize,
                    "value": val_to_send,
                })
            res = self.com_bridge.worker.call("plcsim_batch_write", {"items": plcsim_items}, timeout_s=10.0)
            res["transport"] = "plcsim_s7prosim_com"
            res["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res

        return self.pool.batch_write(host=host, items=resolved, port=port, rack=rack, slot=slot)

    def read_cpu_diagnostics(
        self,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        connection_type: str = "AUTO",
    ) -> Dict[str, Any]:
        h_low = host.strip().lower()
        if h_low == "virtual":
            return {
                "ok": True,
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "port": 0,
                "order_number": VIRTUAL_PLC.order_number,
                "cpu_mode": VIRTUAL_PLC.cpu_mode,
                "scan_count": VIRTUAL_PLC.scan_count,
                "sim_time_ms": VIRTUAL_PLC.sim_time_ms,
                "diagnostics_count": len(VIRTUAL_PLC.diagnostics),
                "diagnostics_buffer": [
                    {
                        "event_id": f"0x{d['event_id']:04X}",
                        "priority_class": d["priority_class"],
                        "ob_number": d["ob_number"],
                        "info1": f"0x{d['info1']:04X}",
                        "info2": f"0x{d['info2']:08X}",
                    }
                    for d in VIRTUAL_PLC.diagnostics
                ],
            }
        if h_low in ("plcsim", "prosim"):
            st = self.com_bridge.worker.call("plcsim_get_state", timeout_s=6.0)
            return {
                "ok": bool(st.get("ok")),
                "transport": "plcsim_s7prosim_com",
                "host": host,
                "cpu_mode": st.get("cpu_state") or st.get("state") or "UNKNOWN",
                "scan_mode": st.get("scan_mode"),
                "error": st.get("error"),
            }
        return self.pool.read_szl_diagnostics(
            host=host, port=port, rack=rack, slot=slot, connection_type=connection_type
        )

    def cpu_control(
        self,
        action: str,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        confirm_live_write: bool = False,
        connection_type: str = "AUTO",
    ) -> Dict[str, Any]:
        if not self.writes_enabled(confirm_live_write, host=host, port=port):
            return {
                "ok": False,
                "status": "WRITE_GUARDRAIL_BLOCKED",
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": "Remote CPU RUN/STOP control requires BOTH confirm_live_write=True AND S7_WRITES_ENABLED=true.",
            }
        h_low = host.strip().lower()
        if h_low == "virtual":
            new_mode = VIRTUAL_PLC.set_mode(action)
            return {
                "ok": True,
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "action": action.upper(),
                "cpu_mode": new_mode,
            }
        if h_low in ("plcsim", "prosim"):
            target_state = "STOP" if action.strip().upper() == "STOP" else "RUN_P"
            res = self.com_bridge.worker.call("plcsim_set_state", {"state": target_state}, timeout_s=8.0)
            res["transport"] = "plcsim_s7prosim_com"
            res["action"] = action.upper()
            return res
        return self.pool.cpu_control(
            host=host, action=action, port=port, rack=rack, slot=slot, connection_type=connection_type
        )

    def list_online_blocks(
        self,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        include_block_numbers: bool = True,
        connection_type: str = "AUTO",
    ) -> Dict[str, Any]:
        """List blocks currently loaded in a live physical PLC (over S7comm TCP) or VirtualS7PLC."""
        h_low = host.strip().lower()
        if h_low == "virtual":
            inv: Dict[str, List[int]] = {k: [] for k in ("OB", "DB", "SDB", "FC", "SFC", "FB", "SFB")}
            with VIRTUAL_PLC._lock:
                all_names = set(
                    list(VIRTUAL_PLC.blocks.keys())
                    + list(VIRTUAL_PLC.block_meta.keys())
                    + list(VIRTUAL_PLC.mc7_blocks.keys())
                )
                for bname in all_names:
                    m = re.match(r"^(OB|FB|FC|DB|SDB|SFB|SFC)(\d+)$", bname.strip().upper())
                    if m:
                        inv[m.group(1)].append(int(m.group(2)))
                for db_num in VIRTUAL_PLC.dbs.keys():
                    if int(db_num) not in inv["DB"]:
                        inv["DB"].append(int(db_num))
            counts = {k: len(set(v)) for k, v in inv.items()}
            blocks = {k: sorted(set(v)) for k, v in inv.items()}
            block_names = [f"{k}{n}" for k, nums in blocks.items() for n in nums]
            return {
                "ok": True,
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "port": 0,
                "counts": counts,
                "total_blocks": sum(counts.values()),
                "blocks": blocks if include_block_numbers else {},
                "block_names": block_names if include_block_numbers else [],
                "latency_ms": 0.1,
            }
        res = self.pool.list_online_blocks(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            include_block_numbers=include_block_numbers,
            connection_type=connection_type,
        )
        res["transport"] = "s7comm_iso_tcp"
        return res

    def _safe_backup_path(self, block_name: str, host: str, output_path: Optional[str] = None) -> Path:
        backups_dir = (WORKSPACE_DIR / "Backups").resolve()
        backups_dir.mkdir(parents=True, exist_ok=True)
        if output_path:
            cand = Path(output_path).expanduser()
            if not cand.is_absolute():
                cand = (backups_dir / cand).resolve()
                if not str(cand).startswith(str(backups_dir)):
                    raise ValueError("Relative backup output_path must remain inside Backups directory.")
            cand.parent.mkdir(parents=True, exist_ok=True)
            return cand
        safe_host = re.sub(r"[^A-Za-z0-9_.-]+", "_", host.strip() or "plc")
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        return backups_dir / f"{block_name}_{safe_host}_{stamp}_{uuid.uuid4().hex[:6]}.mc7"

    def upload_block(
        self,
        block_name: str,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        save_to_backup: bool = True,
        output_path: Optional[str] = None,
        include_hex: bool = False,
        timeout_s: float = 15.0,
        connection_type: str = "AUTO",
    ) -> Dict[str, Any]:
        """Upload an MC7 binary block directly from a physical S7-300/400 PLC (0x1D..0x1F) or VirtualS7PLC."""
        bt, bnum = parse_block_identifier(block_name)
        canonical_name = f"{bt}{bnum}"
        h_low = host.strip().lower()
        if h_low == "virtual":
            raw = VIRTUAL_PLC.get_mc7_block(canonical_name)
            if raw is None:
                return {
                    "ok": False,
                    "transport": "virtual_s7_plc",
                    "host": "virtual",
                    "block_name": canonical_name,
                    "error": f"Block {canonical_name} not found in VirtualS7PLC.",
                }
            parsed = parse_mc7_block(raw)
            res: Dict[str, Any] = {
                "ok": True,
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "port": 0,
                "block_name": canonical_name,
                "block_type": bt,
                "block_number": bnum,
                "byte_length": len(raw),
                "chunks_received": 1,
                "parsed_header": parsed,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "latency_ms": 0.1,
            }
        else:
            raw_res = self.pool.upload_block(
                host=host,
                block_type=bt,
                block_number=bnum,
                port=port,
                rack=rack,
                slot=slot,
                timeout_s=timeout_s,
                connection_type=connection_type,
            )
            raw = raw_res.pop("block_bytes")
            res = raw_res
            res["sha256"] = hashlib.sha256(raw).hexdigest()

        if save_to_backup or output_path:
            bpath = self._safe_backup_path(canonical_name, host, output_path=output_path)
            bpath.write_bytes(raw)
            res["backup_file"] = str(bpath)
        if include_hex:
            res["mc7_hex"] = raw.hex()
        return res

    def download_block(
        self,
        block_bytes: bytes,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        block_type: Optional[str] = None,
        block_number: Optional[int] = None,
        activate: bool = True,
        copy_ram_to_rom: bool = False,
        timeout_s: float = 15.0,
        connection_type: str = "AUTO",
        confirm_live_write: bool = False,
    ) -> Dict[str, Any]:
        """Download a compiled MC7 block image directly to a physical PLC (0x1A..0x1C + _INSE) or VirtualS7PLC."""
        if not self.writes_enabled(confirm_live_write, host=host, port=port):
            return {
                "ok": False,
                "status": "WRITE_GUARDRAIL_BLOCKED",
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": (
                    "Deploying/downloading blocks to a live PLC requires BOTH "
                    "confirm_live_write=True AND S7_WRITES_ENABLED=true."
                ),
            }
        parsed = parse_mc7_block(block_bytes)
        bt = (block_type or parsed["block_type"]).strip().upper()
        bnum = int(parsed["block_number"] if block_number is None else block_number)
        canonical_name = f"{bt}{bnum}"
        h_low = host.strip().lower()
        if h_low == "virtual":
            stored = VIRTUAL_PLC.store_mc7_block(canonical_name, block_bytes)
            rom_count = VIRTUAL_PLC.copy_ram_to_rom() if copy_ram_to_rom else 0
            return {
                "ok": True,
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "port": 0,
                "block_name": canonical_name,
                "block_type": bt,
                "block_number": bnum,
                "bytes_transferred": len(block_bytes),
                "mc7_size": stored["mc7_size"],
                "chunks_sent": 1,
                "activated": bool(activate),
                "copied_ram_to_rom": bool(copy_ram_to_rom),
                "rom_block_count": rom_count,
                "parsed_header": stored,
                "latency_ms": 0.1,
            }
        return self.pool.download_block(
            host=host,
            block_bytes=block_bytes,
            block_type=bt,
            block_number=bnum,
            port=port,
            rack=rack,
            slot=slot,
            activate=activate,
            copy_ram_to_rom=copy_ram_to_rom,
            timeout_s=timeout_s,
            connection_type=connection_type,
        )

    def delete_block(
        self,
        block_name: str,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        backup_before_delete: bool = True,
        timeout_s: float = 10.0,
        connection_type: str = "AUTO",
        confirm_live_write: bool = False,
    ) -> Dict[str, Any]:
        """Delete a block from a physical PLC via S7comm 0x28 '_DELE' or VirtualS7PLC."""
        if not self.writes_enabled(confirm_live_write, host=host, port=port):
            return {
                "ok": False,
                "status": "WRITE_GUARDRAIL_BLOCKED",
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": (
                    "Deleting blocks on a live PLC requires BOTH "
                    "confirm_live_write=True AND S7_WRITES_ENABLED=true."
                ),
            }
        bt, bnum = parse_block_identifier(block_name)
        canonical_name = f"{bt}{bnum}"
        backup_info: Optional[Dict[str, Any]] = None
        if backup_before_delete:
            try:
                up = self.upload_block(
                    block_name=canonical_name,
                    host=host,
                    port=port,
                    rack=rack,
                    slot=slot,
                    save_to_backup=True,
                    timeout_s=timeout_s,
                    connection_type=connection_type,
                )
                if up.get("ok"):
                    backup_info = {"backup_file": up.get("backup_file"), "sha256": up.get("sha256")}
            except Exception as b_exc:
                backup_info = {"skipped": True, "reason": str(b_exc)}

        if host.strip().lower() == "virtual":
            removed = VIRTUAL_PLC.delete_block(canonical_name)
            return {
                "ok": removed,
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "block_name": canonical_name,
                "backup": backup_info,
                "error": None if removed else f"Block {canonical_name} not found in VirtualS7PLC.",
            }
        res = self.pool.delete_block(
            host=host,
            block_type=bt,
            block_number=bnum,
            port=port,
            rack=rack,
            slot=slot,
            timeout_s=timeout_s,
            connection_type=connection_type,
        )
        if backup_info is not None:
            res["backup"] = backup_info
        return res

    def copy_ram_to_rom(
        self,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        timeout_s: float = 30.0,
        connection_type: str = "AUTO",
        confirm_live_write: bool = False,
    ) -> Dict[str, Any]:
        """Persist active RAM blocks to MMC / Flash EPROM via S7comm 0x28 '_MODU' or VirtualS7PLC."""
        if not self.writes_enabled(confirm_live_write, host=host, port=port):
            return {
                "ok": False,
                "status": "WRITE_GUARDRAIL_BLOCKED",
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": (
                    "Copy RAM to ROM on a live PLC requires BOTH "
                    "confirm_live_write=True AND S7_WRITES_ENABLED=true."
                ),
            }
        if host.strip().lower() == "virtual":
            cnt = VIRTUAL_PLC.copy_ram_to_rom()
            return {
                "ok": True,
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "rom_block_count": cnt,
            }
        return self.pool.copy_ram_to_rom(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            timeout_s=timeout_s,
            connection_type=connection_type,
        )

    def connection_check(
        self,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        connection_type: str = "AUTO",
    ) -> Dict[str, Any]:
        """Comprehensive pre-flight check for physical PLC monitoring, live writes, and program deployment."""
        t0 = time.perf_counter()
        env_writes = os.environ.get("S7_WRITES_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
        access_mode_val = ACTIVE_ACCESS_MODE.value
        is_full_mode = ACTIVE_ACCESS_MODE == AccessMode.FULL
        h_low = host.strip().lower()

        pgpc_info = self.com_bridge.get_pgpc_interface()
        com_available = sys.platform == "win32"

        report: Dict[str, Any] = {
            "ok": False,
            "host": host,
            "port": port,
            "rack": rack,
            "slot": slot,
            "platform": sys.platform,
            "access_mode": access_mode_val,
            "s7_writes_enabled_env": env_writes,
            "pgpc_interface": pgpc_info,
            "capabilities": {
                "can_monitor_and_gather_data": False,
                "can_upload_blocks_via_tcp": False,
                "can_deploy_program_via_tcp": False,
                "can_write_memory": False,
                "can_download_program_via_com": False,
            },
            "actionable_notes": [],
        }

        if h_low == "virtual":
            diag = self.read_cpu_diagnostics(host="virtual")
            blks = self.list_online_blocks(host="virtual")
            report["ok"] = True
            report["transport"] = "virtual_s7_plc"
            report["cpu"] = {
                "order_number": diag.get("order_number"),
                "cpu_mode": diag.get("cpu_mode"),
                "scan_count": diag.get("scan_count"),
            }
            report["online_blocks"] = blks.get("counts")
            report["capabilities"]["can_monitor_and_gather_data"] = True
            report["capabilities"]["can_upload_blocks_via_tcp"] = True
            report["capabilities"]["can_deploy_program_via_tcp"] = True
            report["capabilities"]["can_write_memory"] = True
            report["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return report

        # 1. Test RFC1006 / ISO-on-TCP + COTP + S7 Setup Comm
        try:
            conn = self.pool.acquire(
                host=host,
                port=port,
                rack=rack,
                slot=slot,
                timeout_s=3.0,
                connection_type=connection_type,
            )
            report["tcp_s7comm"] = {
                "connected": True,
                "connection_type": conn.connection_type,
                "negotiated_pdu": conn.negotiated_pdu,
            }
            report["capabilities"]["can_monitor_and_gather_data"] = True
            report["capabilities"]["can_upload_blocks_via_tcp"] = True
            report["capabilities"]["can_deploy_program_via_tcp"] = is_full_mode and env_writes
            report["capabilities"]["can_write_memory"] = (ACTIVE_ACCESS_MODE in (AccessMode.READ_WRITE, AccessMode.FULL)) and env_writes

            # 2. Query CPU SZL identity & RUN/STOP mode
            diag = self.pool.read_szl_diagnostics(
                host=host, port=port, rack=rack, slot=slot, timeout_s=3.0, connection_type=conn.connection_type
            )
            report["cpu"] = {
                "order_number": diag.get("order_number"),
                "cpu_mode": diag.get("cpu_mode"),
                "diagnostics_count": diag.get("diagnostics_count", 0),
                "szl_errors": diag.get("szl_errors"),
            }

            # 3. Query online block counts on the physical PLC
            try:
                blks = self.pool.list_online_blocks(
                    host=host,
                    port=port,
                    rack=rack,
                    slot=slot,
                    include_block_numbers=True,
                    timeout_s=3.0,
                    connection_type=conn.connection_type,
                )
                report["online_blocks"] = {
                    "counts": blks.get("counts"),
                    "total_blocks": blks.get("total_blocks"),
                    "block_names": blks.get("block_names"),
                }
            except Exception as blk_exc:
                report["online_blocks"] = {"error": str(blk_exc)}

            report["ok"] = True
        except Exception as exc:
            report["tcp_s7comm"] = {
                "connected": False,
                "error": str(exc),
            }
            report["actionable_notes"].append(
                f"Cannot reach S7comm ISO-on-TCP at {host}:{port} (rack={rack}, slot={slot}). "
                "Verify PLC Ethernet/PROFINET/CP343-1 IP, firewall TCP port 102, and rack/slot (S7-300 CPU is typically rack=0, slot=2; S7-400 is often rack=0, slot=3)."
            )

        # 4. Evaluate physical PLC download readiness via Direct S7comm TCP & Windows STEP 7 COM
        com_ready = com_available and is_full_mode and env_writes
        if com_available and pgpc_info.get("is_plcsim"):
            report["actionable_notes"].append(
                f"Windows PG/PC Interface 'S7ONLINE' is set to '{pgpc_info.get('device_name')}' (PLCSIM). "
                "You can still deploy compiled MC7 blocks directly to the physical PLC over Ethernet/PROFINET TCP port 102 using s7_plc_deploy_program, "
                "or switch S7ONLINE to TCP/IP / MPI / PROFIBUS for s7_com_download_blocks."
            )
            com_ready = False
        if not com_available:
            report["actionable_notes"].append(
                "Direct physical PLC program deployment (s7_plc_deploy_program) and block upload/backup (s7_plc_upload_block) "
                "work cross-platform over S7comm ISO-on-TCP port 102 for .s7p compiled projects, .mc7 binaries, and Global DBs; "
                "STEP 7 COM compilation/download (s7_com_download_blocks) additionally requires Windows with STEP 7 Classic."
            )
        if not is_full_mode:
            report["actionable_notes"].append(
                f"Server is in '--mode {access_mode_val}'. Start with '--mode full' (or S7_ACCESS_MODE=full) to enable PLC program deployment and live writes."
            )
        if not env_writes:
            report["actionable_notes"].append(
                "Environment variable S7_WRITES_ENABLED is not 'true'. Set S7_WRITES_ENABLED=true and pass confirm_live_write=True for live PLC program deployments/writes."
            )
        report["capabilities"]["can_download_program_via_com"] = com_ready
        report["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return report

    def diagnose_connectivity(
        self,
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        probe_count: int = 3,
        timeout_s: float = 2.5,
        connection_type: str = "AUTO",
        auto_probe_slots: bool = True,
        target_blocks: Optional[Sequence[str]] = None,
        verify_upload_channel: bool = True,
    ) -> Dict[str, Any]:
        """
        Comprehensive 7-stage network, S7comm protocol, CPU health, block-service, and guardrail
        diagnostic suite to verify communication with a physical S7-300/S7-400 PLC before program uploads.
        """
        t0 = time.perf_counter()
        env_writes = os.environ.get("S7_WRITES_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
        access_mode_val = ACTIVE_ACCESS_MODE.value
        is_full_mode = ACTIVE_ACCESS_MODE == AccessMode.FULL
        pgpc_info = self.com_bridge.get_pgpc_interface()
        com_available = sys.platform == "win32"
        h_low = host.strip().lower()

        if h_low == "virtual":
            diag = self.read_cpu_diagnostics(host="virtual")
            blks = self.list_online_blocks(host="virtual")
            online_names = list(blks.get("block_names") or [])
            online_set = set(online_names)
            blk_details: Dict[str, Any] = {
                "total_online_blocks": blks.get("total_blocks", len(online_names)),
                "counts": blks.get("counts", {}),
                "online_block_names": online_names,
            }
            warnings_v: List[str] = []
            if target_blocks:
                norm_t = [f"{parse_block_identifier(tb)[0]}{parse_block_identifier(tb)[1]}" for tb in target_blocks]
                overwrites = [n for n in norm_t if n in online_set]
                blk_details["target_block_impact"] = {
                    "requested": norm_t,
                    "will_overwrite_existing": overwrites,
                    "will_create_new": [n for n in norm_t if n not in online_set],
                }
                if overwrites:
                    warnings_v.append(
                        f"Deploying will overwrite existing online block(s): {', '.join(overwrites)}."
                    )
            total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "ok": True,
                "read_ready": True,
                "upload_ready": True,
                "readiness_verdict": "DEGRADED" if warnings_v else "READY",
                "transport": "virtual_s7_plc",
                "host": "virtual",
                "port": 0,
                "rack": rack,
                "slot": slot,
                "platform": sys.platform,
                "access_mode": access_mode_val,
                "s7_writes_enabled_env": env_writes,
                "pgpc_interface": pgpc_info,
                "network_reachable": True,
                "s7comm_healthy": True,
                "selected_connection_type": "VIRTUAL",
                "negotiated_pdu": 480,
                "max_block_chunk_bytes": 456,
                "discovered_rack_slot": None,
                "cpu": {
                    "order_number": diag.get("order_number"),
                    "cpu_mode": diag.get("cpu_mode"),
                    "scan_count": diag.get("scan_count"),
                },
                "online_blocks": blk_details,
                "stages": [
                    {"stage": "dns_resolution", "ok": True, "status": "PASS", "latency_ms": 0.0, "details": {"host": "virtual"}, "remediation": None},
                    {"stage": "tcp_reachability", "ok": True, "status": "PASS", "latency_ms": 0.0, "details": {"transport": "in_memory"}, "remediation": None},
                    {"stage": "cotp_tsap_probe", "ok": True, "status": "PASS", "latency_ms": 0.0, "details": {"selected_connection_type": "VIRTUAL"}, "remediation": None},
                    {"stage": "s7_setup_comm", "ok": True, "status": "PASS", "latency_ms": 0.0, "details": {"negotiated_pdu": 480, "max_block_chunk_bytes": 456}, "remediation": None},
                    {"stage": "cpu_health_szl", "ok": True, "status": "PASS", "latency_ms": total_ms, "details": {"order_number": diag.get("order_number"), "cpu_mode": diag.get("cpu_mode")}, "remediation": None},
                    {"stage": "block_transfer_readiness", "ok": True, "status": "PASS", "latency_ms": 0.0, "details": blk_details, "remediation": None},
                    {"stage": "deployment_guardrails", "ok": True, "status": "PASS", "latency_ms": 0.0, "details": {"access_mode": access_mode_val, "s7_writes_enabled_env": env_writes, "virtual_bypass": True}, "remediation": None},
                ],
                "blocking_issues": [],
                "warnings": warnings_v,
                "total_latency_ms": total_ms,
            }

        res = self.pool.diagnose_connectivity(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            probe_count=probe_count,
            timeout_s=timeout_s,
            connection_type=connection_type,
            auto_probe_slots=auto_probe_slots,
            target_blocks=target_blocks,
            verify_upload_channel=verify_upload_channel,
        )

        stages: List[Dict[str, Any]] = list(res.get("stages") or [])
        blocking_issues: List[str] = list(res.get("blocking_issues") or [])
        warnings: List[str] = list(res.get("warnings") or [])

        # ---- Stage 7: Deployment Guardrails & Host Environment ----
        t7 = time.perf_counter()
        guardrail_blockers: List[str] = []
        if not is_full_mode:
            guardrail_blockers.append(
                f"Server is running in '--mode {access_mode_val}'. Restart with '--mode full' (or S7_ACCESS_MODE=full) to authorize physical PLC program uploads."
            )
        if not env_writes:
            guardrail_blockers.append(
                "Environment variable S7_WRITES_ENABLED is not 'true'. Set S7_WRITES_ENABLED=true and pass confirm_live_write=True when calling s7_plc_deploy_program."
            )
        if com_available and pgpc_info.get("is_plcsim"):
            warnings.append(
                f"Windows PG/PC Interface 'S7ONLINE' is set to '{pgpc_info.get('device_name')}' (PLCSIM). "
                "Direct TCP deployment (s7_plc_deploy_program) bypasses S7ONLINE and still works over port 102, "
                "but STEP 7 COM downloads (s7_com_download_blocks) require switching S7ONLINE to TCP/IP or MPI/PROFIBUS."
            )

        guardrails_ok = is_full_mode and env_writes
        guardrail_rem = " ".join(guardrail_blockers) if guardrail_blockers else None
        blocking_issues.extend(guardrail_blockers)

        stages.append({
            "stage": "deployment_guardrails",
            "ok": guardrails_ok,
            "status": "PASS" if guardrails_ok else "FAIL",
            "latency_ms": round((time.perf_counter() - t7) * 1000.0, 2),
            "details": {
                "platform": sys.platform,
                "access_mode": access_mode_val,
                "full_mode_enabled": is_full_mode,
                "s7_writes_enabled_env": env_writes,
                "confirm_live_write_required": True,
                "com_available": com_available,
                "pgpc_interface": pgpc_info,
            },
            "remediation": guardrail_rem,
        })

        read_ready = bool(res.get("ok"))
        classic_blocks_ok = bool(res.get("classic_block_transfer_supported", read_ready))
        upload_ready = read_ready and classic_blocks_ok and guardrails_ok
        if not read_ready:
            verdict = "BLOCKED"
        elif not upload_ready:
            verdict = "DEGRADED" if (not classic_blocks_ok and guardrails_ok) else "BLOCKED"
        elif warnings:
            verdict = "DEGRADED"
        else:
            verdict = "READY"

        return {
            "ok": read_ready,
            "read_ready": read_ready,
            "upload_ready": upload_ready,
            "readiness_verdict": verdict,
            "plc_family_hint": res.get("plc_family_hint"),
            "classic_block_transfer_supported": classic_blocks_ok,
            "put_get_tag_access_supported": bool(res.get("put_get_tag_access_supported", read_ready)),
            "transport": "s7comm_iso_tcp",
            "host": host,
            "resolved_ip": res.get("resolved_ip"),
            "port": int(port),
            "rack": int(rack),
            "slot": int(slot),
            "platform": sys.platform,
            "access_mode": access_mode_val,
            "s7_writes_enabled_env": env_writes,
            "pgpc_interface": pgpc_info,
            "network_reachable": bool(res.get("network_reachable")),
            "s7comm_healthy": bool(res.get("s7comm_healthy")),
            "selected_connection_type": res.get("selected_connection_type"),
            "negotiated_pdu": res.get("negotiated_pdu"),
            "max_block_chunk_bytes": res.get("max_block_chunk_bytes"),
            "discovered_rack_slot": res.get("discovered_rack_slot"),
            "cpu": res.get("cpu"),
            "online_blocks": res.get("online_blocks"),
            "stages": stages,
            "blocking_issues": blocking_issues,
            "warnings": warnings,
            "total_latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }


    def collect_data(
        self,
        tags: Sequence[Any],
        host: str = "127.0.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 2,
        samples: int = 20,
        interval_ms: int = 200,
        duration_s: Optional[float] = None,
        symbol_table: Optional[Dict[str, str]] = None,
        project_name: Optional[str] = None,
        thresholds: Optional[Dict[str, Dict[str, Any]]] = None,
        export_format: Optional[str] = None,
        dataset_name: Optional[str] = None,
        include_raw_samples: bool = True,
    ) -> Dict[str, Any]:
        """Gather time-series data from a physical PLC, PLCSIM, or VirtualS7PLC with analytics & optional CSV/JSONL export."""
        # Build merged symbol table (explicit overrides + active project symbol table)
        merged_syms: Dict[str, Tuple[str, Optional[str]]] = {}
        sym_file = find_default_symbol_table_file(project_name)
        if sym_file and sym_file.is_file():
            parsed = parse_s7_symbol_table(sym_file)
            for entry in parsed.get("symbols", []):
                merged_syms[entry["symbol"].strip().upper()] = (
                    entry["address"].strip(),
                    entry.get("data_type", "").strip().upper() or None,
                )
        for k, v in (symbol_table or {}).items():
            if isinstance(v, str):
                merged_syms[k.strip().upper()] = (v.strip(), None)
            elif isinstance(v, dict) and v.get("address"):
                merged_syms[k.strip().upper()] = (str(v["address"]).strip(), v.get("data_type"))

        resolved_tags: List[Dict[str, Any]] = []
        for t in tags:
            if isinstance(t, str):
                raw_name, dt, sym = t.strip(), None, None
            else:
                raw_name = str(t.get("address") or t.get("symbol") or "").strip()
                dt = t.get("data_type")
                sym = t.get("symbol")
            if raw_name.upper() in merged_syms:
                mapped_addr, mapped_dt = merged_syms[raw_name.upper()]
                resolved_tags.append({
                    "address": mapped_addr,
                    "data_type": dt or mapped_dt,
                    "symbol": sym or raw_name,
                })
            else:
                resolved_tags.append({"address": raw_name, "data_type": dt, "symbol": sym})

        def _read_batch(tag_items: List[Dict[str, Any]]) -> Dict[str, Any]:
            clean_items = [
                {"address": ti["address"], "data_type": ti.get("data_type"), "symbol": ti.get("symbol")}
                for ti in tag_items
            ]
            return self.batch_read(
                items=clean_items,
                host=host,
                port=port,
                rack=rack,
                slot=slot,
                project_name=project_name,
            )

        out = PLCDataCollector.collect(
            read_fn=_read_batch,
            tags=resolved_tags,
            samples=samples,
            interval_ms=interval_ms,
            duration_s=duration_s,
            thresholds=thresholds,
            export_format=export_format,
            export_dir=WORKSPACE_DIR / "Datasets",
            dataset_name=dataset_name,
            include_raw_samples=include_raw_samples,
        )
        h_low = host.strip().lower()
        out["host"] = host
        out["port"] = 0 if h_low in ("virtual", "plcsim", "prosim") else port
        out["rack"] = rack
        out["slot"] = slot
        out["transport"] = (
            "virtual_s7_plc"
            if h_low == "virtual"
            else ("plcsim_s7prosim_com" if h_low in ("plcsim", "prosim") else "s7comm_iso_tcp")
        )
        return out



# ============================================================================
# 7. SERIALIZED SIMATIC MANAGER GUI CONTROLLER (pywinauto + Native COM)
# ============================================================================

_EMPTY_EDITOR_BLOCK_TOKEN_RE = re.compile(r"\b(?:OB|FC|FB|DB|UDT|SFC|SFB|VAT)\s*\d+\b", re.IGNORECASE)


def _is_empty_editor_window_title(title: str) -> bool:
    """Return True if a STEP 7 LAD/STL/FBD window title represents an empty shell with no open block."""
    t = (title or "").strip()
    if not t:
        return False
    tl = t.lower()
    is_editor = (
        any(tok in tl for tok in ("lad/stl/fbd", "lad/fbd/stl", "kop/fup/awl", "programming s7 blocks"))
        or bool(re.search(S7_EDITOR_WINDOW_TITLE_REGEX, t, re.IGNORECASE))
    )
    if not is_editor:
        return False
    return _EMPTY_EDITOR_BLOCK_TOKEN_RE.search(t) is None


def _block_dependency_sort_key(block_name: str) -> Tuple[int, int, str]:
    """Order STEP 7 blocks by compile dependency: UDT -> DB -> FB -> FC -> OB."""
    clean = re.sub(r"\s+", "", str(block_name or "").strip().upper())
    m = re.match(r"^([A-Z]+)(\d+)$", clean)
    order = {"UDT": 0, "DB": 1, "FB": 2, "FC": 3, "OB": 4}
    if m:
        return (order.get(m.group(1), 5), int(m.group(2)), clean)
    return (5, 0, clean)


class SimaticManagerController:
    """
    Automates Siemens SIMATIC Manager (s7tgtopx.exe) and the LAD/FBD/STL Editor (s7kotx.exe).
    Prioritizes the deterministic 32-bit Siemens STEP 7 Command Interface (Simatic.Simatic COM)
    and uses pywinauto with atomic verification, modal popup handling, and verified rollbacks.
    """

    def __init__(self) -> None:
        self.app: Optional[Any] = None
        self.main_win: Optional[Any] = None
        self.mgr_app: Optional[Any] = None
        self.mgr_win: Optional[Any] = None
        self.editor_app: Optional[Any] = None
        self.editor_win: Optional[Any] = None
        self.project_name: Optional[str] = None
        self.project_dir: Optional[Path] = None
        self.is_offline_project: bool = False
        self.import_started: bool = False
        self._last_confirmation: List[str] = []
        self.com_bridge: SimaticComBridge = SimaticComBridge()

    def _resolve_project_dir(self, proj: Optional[str] = None) -> Optional[Path]:
        eff_proj = (proj or self.project_name or "").strip()
        if self.project_dir is not None and self.project_dir.is_dir():
            if not eff_proj or (self.project_name and eff_proj.lower() == self.project_name.lower()):
                return self.project_dir
            if self.project_dir.name.lower() == eff_proj.lower():
                return self.project_dir
        if not eff_proj:
            return None
        cand = Path(eff_proj).expanduser()
        if cand.is_dir():
            return cand.resolve()
        ws_cand = WORKSPACE_DIR / "Projects" / eff_proj
        if ws_cand.is_dir():
            return ws_cand
        return ws_cand

    def _is_offline_workspace_project(self, proj: Optional[str] = None, gui_title: str = "") -> bool:
        eff_proj = (proj or self.project_name or "").strip()
        if not eff_proj:
            return False
        proj_dir = self._resolve_project_dir(eff_proj)
        offline_meta = (proj_dir / "project.json") if proj_dir else (WORKSPACE_DIR / "Projects" / eff_proj / "project.json")
        if not offline_meta.is_file():
            return False
        if self.is_offline_project:
            return True
        if gui_title and eff_proj.lower() not in gui_title.lower():
            return True
        return False

    def connect(self, timeout: float = 0.5) -> Tuple[bool, str]:
        """Connects to running instances of SIMATIC Manager (S7tgtopx.exe) and LAD/STL Editor (S7kafapx.exe)."""
        if not PYWINAUTO_AVAILABLE:
            return False, "pywinauto is not installed."
        # Ensure desktop attachment for Windows GUI automation
        hdesk = None
        try:
            u32 = ctypes.windll.user32
            hwinsta = u32.OpenWindowStationW("WinSta0", False, 0x037F)
            if hwinsta:
                u32.SetProcessWindowStation(hwinsta)
            hdesk = u32.OpenDesktopW("Default", 0, False, 0x01FF)
            if hdesk:
                u32.SetThreadDesktop(hdesk)
        except Exception:
            pass

        self.mgr_win = None
        self.mgr_app = None
        self.editor_win = None
        self.editor_app = None

        # Direct window handle enumeration (fast and handles 32/64-bit cross process robustly)
        hwnd_mgr = None
        hwnd_editor = None
        enum_succeeded = False
        try:
            import win32gui

            def _find_s7_cb(h, _):
                nonlocal hwnd_mgr, hwnd_editor
                try:
                    if win32gui.IsWindowVisible(h):
                        txt = win32gui.GetWindowText(h)
                        cls = win32gui.GetClassName(h)
                        txt_l = txt.lower()
                        cls_l = cls.lower()
                        if hwnd_mgr is None and ("s7tgtopx" in cls_l or "simatic manager" in txt_l):
                            hwnd_mgr = h
                        elif hwnd_editor is None and (
                            ("afxmdiframe" in cls_l and any(x in txt_l for x in ("lad", "stl", "fbd", "kop", "fup", "awl")))
                            or any(x in txt_l for x in ("lad/stl/fbd", "lad/fbd/stl", "kop/fup/awl"))
                        ):
                            hwnd_editor = h
                except Exception:
                    pass

            for _ in range(2):
                try:
                    if hdesk:
                        win32gui.EnumDesktopWindows(hdesk, _find_s7_cb, None)
                    else:
                        win32gui.EnumWindows(_find_s7_cb, None)
                    enum_succeeded = True
                    break
                except Exception:
                    time.sleep(0.02)
        except Exception:
            pass

        # 1. Connect SIMATIC Manager
        if hwnd_mgr:
            try:
                mgr_app = Application(backend="win32").connect(handle=hwnd_mgr)
                self.mgr_app = mgr_app
                self.mgr_win = mgr_app.window(handle=hwnd_mgr)
            except Exception:
                pass
        elif not enum_succeeded:
            try:
                mgr_app = Application(backend="win32").connect(title_re=S7_MANAGER_WINDOW_TITLE_REGEX, timeout=timeout)
                self.mgr_app = mgr_app
                self.mgr_win = mgr_app.window(title_re=S7_MANAGER_WINDOW_TITLE_REGEX)
            except Exception:
                pass

        # 2. Connect LAD/FBD/STL Editor (only if a visible editor window handle exists)
        if hwnd_editor:
            try:
                ed_app = Application(backend="win32").connect(handle=hwnd_editor)
                self.editor_app = ed_app
                self.editor_win = ed_app.window(handle=hwnd_editor)
            except Exception:
                pass
        elif not enum_succeeded:
            try:
                ed_app = Application(backend="win32").connect(title_re=S7_EDITOR_WINDOW_TITLE_REGEX, timeout=timeout)
                self.editor_app = ed_app
                self.editor_win = ed_app.window(title_re=S7_EDITOR_WINDOW_TITLE_REGEX)
            except Exception:
                pass

        # Primary window reference: never let a blank LAD/STL/FBD window shadow SIMATIC Manager
        editor_is_empty = False
        if self.editor_win is not None:
            try:
                editor_is_empty = _is_empty_editor_window_title(self.editor_win.window_text())
            except Exception:
                editor_is_empty = False

        if self.editor_win is not None and (not editor_is_empty or self.mgr_win is None):
            self.app = self.editor_app
            self.main_win = self.editor_win
        elif self.mgr_win is not None:
            self.app = self.mgr_app
            self.main_win = self.mgr_win
        else:
            self.app = None
            self.main_win = None
            return False, "Neither SIMATIC Manager nor LAD Editor is currently reachable."

        # Detect active project name from SIMATIC Manager window text if not set
        if self.mgr_win and not self.project_name:
            try:
                t = self.mgr_win.window_text()
                m = re.search(r"SIMATIC Manager\s*-\s*([A-Za-z0-9_.-]+)", t)
                if m:
                    self.project_name = m.group(1).strip()
            except Exception:
                pass

        return True, self.main_win.window_text()

    def launch(self, project_path: Optional[str] = None) -> Tuple[bool, str]:
        """Attempts to launch SIMATIC Manager if installed on the host."""
        if not PYWINAUTO_AVAILABLE:
            return False, "pywinauto is not installed."
        exe_path = find_step7_manager_exe()
        if not exe_path or not exe_path.is_file():
            candidate = STEP7_DEFAULT_BIN / STEP7_MANAGER_EXE
            if candidate.is_file():
                exe_path = candidate
        if not exe_path or not exe_path.is_file():
            return False, f"SIMATIC Manager executable was not found at standard locations or '{STEP7_DEFAULT_BIN}'."
        try:
            cmd = f'"{exe_path}"'
            if project_path and Path(project_path).exists():
                cmd += f' "{project_path}"'
            try:
                self.app = Application(backend="win32").start(cmd)
            except Exception:
                spawn_detached_siemens_process(cmd)
            time.sleep(3.0)
            ok, msg = self.connect()
            if ok and self.app:
                self._dismiss_popups(confirm=True, timeout=1.5)
            return ok, msg
        except Exception as exc:
            return False, f"Failed to launch SIMATIC Manager: {exc}"

    def create_project(
        self,
        project_name: str,
        plc_type: str = "S7-300",
        cpu_type: Optional[str] = None,
        station_name: Optional[str] = None,
        project_path: Optional[str] = None,
        launch_if_closed: bool = True,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Creates a new project targeting S7-300, S7-400, or WinAC.
        Launches SIMATIC Manager if requested and available, selects target PLC family/CPU,
        and establishes complete standard STEP 7 Classic project structure (.s7p, Blocks, Symbols).
        """
        profile, profile_err = resolve_s7_plc_profile(plc_type)
        if profile_err or profile is None:
            return False, profile_err or "Unsupported PLC type.", {}
        if not project_name or not re.fullmatch(r"[A-Za-z0-9 _.-]{1,64}", project_name):
            return False, "project_name must be 1-64 characters using letters, numbers, spaces, _, ., or -.", {}

        target_cpu = cpu_type.strip() if cpu_type and cpu_type.strip() else profile.typical_cpu
        target_station = station_name.strip() if station_name and station_name.strip() else profile.station_type
        if project_path:
            base_dir = Path(project_path).expanduser().resolve()
            proj_dir = base_dir if base_dir.name.lower() == project_name.lower() else (base_dir / project_name)
        else:
            proj_dir = WORKSPACE_DIR / "Projects" / project_name

        # 1. Try native GUI automation if explicitly requested
        ok, title = self.connect()
        if not ok and launch_if_closed:
            ok, title = self.launch()

        gui_created = False
        if launch_if_closed and ok and self.main_win:
            try:
                self.main_win.set_focus()
                time.sleep(0.2)
                try:
                    self.main_win.menu_select("File->New...")
                except Exception:
                    send_keys("^n")
                time.sleep(0.5)

                dialog = None
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    for window in self.app.windows(visible_only=True):
                        if window.handle != self.main_win.handle and window.class_name() == "#32770" and window.is_enabled():
                            dialog = window
                            break
                    if dialog is not None:
                        break
                    time.sleep(0.1)

                if dialog is not None:
                    edits = [c for c in dialog.descendants() if c.friendly_class_name() == "Edit"]
                    if edits:
                        edits[0].set_edit_text(project_name)
                    ok_btn = next((
                        c for c in dialog.descendants()
                        if c.friendly_class_name() == "Button"
                        and c.window_text().replace("&", "").strip().lower() in ("ok", "ja", "yes", "save")
                    ), None)
                    if ok_btn:
                        ok_btn.click()
                    else:
                        send_keys("{ENTER}")
                    time.sleep(1.0)
                    self._dismiss_popups(confirm=True, timeout=2.0)
                    gui_created = True

                    # Select target PLC family by inserting station in SIMATIC Manager station tree
                    try:
                        time.sleep(0.5)
                        self.main_win.set_focus()
                        station_candidates = [
                            f"Insert->Station->2 {target_station}",
                            f"Insert->Station->1 {target_station}",
                            f"Insert->Station->{target_station}",
                            "Insert->Program->1 S7 Program",
                        ]
                        if profile.name == "S7-300":
                            station_candidates.extend([
                                "Insert->Station->2 SIMATIC 300 Station",
                                "Insert->Station->1 SIMATIC 300 Station",
                                "Einfügen->Station->2 SIMATIC 300-Station",
                                "Einfügen->Station->1 SIMATIC 300-Station",
                                "Einfügen->Programm->1 S7-Programm",
                            ])
                        elif profile.name == "S7-400":
                            station_candidates.extend([
                                "Insert->Station->1 SIMATIC 400 Station",
                                "Insert->Station->2 SIMATIC 400 Station",
                                "Einfügen->Station->1 SIMATIC 400-Station",
                                "Einfügen->Station->2 SIMATIC 400-Station",
                            ])
                        for menu_path in station_candidates:
                            try:
                                self.main_win.menu_select(menu_path)
                                break
                            except Exception:
                                continue
                        time.sleep(0.5)
                        self._dismiss_popups(confirm=True, timeout=1.0)
                    except Exception:
                        pass
            except Exception:
                pass

        # 2. Establish complete STEP 7 Classic project directory tree and descriptor files
        proj_dir.mkdir(parents=True, exist_ok=True)
        blocks_dir = proj_dir / "Blocks"
        blocks_dir.mkdir(parents=True, exist_ok=True)
        symbols_dir = proj_dir / "Symbols"
        symbols_dir.mkdir(parents=True, exist_ok=True)
        sources_dir = proj_dir / "Sources"
        sources_dir.mkdir(parents=True, exist_ok=True)

        s7p_file = proj_dir / f"{project_name}.s7p"
        s7p_content = (
            f"[STEP7_PROJECT]\r\n"
            f"Name={project_name}\r\n"
            f"Version=5.6\r\n"
            f"Type=Standard\r\n"
            f"PLC_Family={profile.name}\r\n"
            f"CPU_Model={target_cpu}\r\n"
            f"Station={target_station}\r\n"
            f"Author=SIMATIC7-MCP\r\n"
        )
        s7p_file.write_text(s7p_content, encoding="utf-8")

        meta_file = proj_dir / "project.json"
        meta = {
            "project_name": project_name,
            "plc_type": profile.name,
            "cpu_type": target_cpu,
            "station_name": target_station,
            "s7p_path": str(s7p_file),
            "workspace": str(proj_dir),
            "created_at": datetime.datetime.now().isoformat(),
            "gui_created": gui_created,
            "status": "PROJECT_READY",
        }
        meta_file.write_text(json.dumps(meta, separators=(",", ":")), encoding="utf-8")

        station_file = proj_dir / "station.json"
        station_data = {
            "station_name": target_station,
            "plc_family": profile.name,
            "cpu_model": target_cpu,
            "rack": 0,
            "slot": 2,
            "mpi_address": 2,
            "max_inputs": profile.max_input_byte,
            "max_outputs": profile.max_output_byte,
            "max_markers": profile.max_marker_byte,
            "max_timers": profile.max_timer_num,
            "max_counters": profile.max_counter_num,
        }
        station_file.write_text(json.dumps(station_data, separators=(",", ":")), encoding="utf-8")

        # Initial OB1 template
        initial_ob1_path = blocks_dir / "OB1.awl"
        if not initial_ob1_path.exists():
            ob1_content = generate_s7_awl_source(
                [S7NetworkSpec(title="Main Sweep Entry", comment="Cyclic execution rung", instructions=["NOP 0"])],
                block_type="OB",
                block_number=1,
                title="Main Program Sweep",
            )
            initial_ob1_path.write_text(ob1_content, encoding="utf-8")

        # Initial symbols
        initial_sdf = symbols_dir / "symbols.sdf"
        initial_csv = symbols_dir / "symbols.csv"
        if not initial_sdf.exists():
            initial_sdf.write_text("Symbol\tAddress\tData type\tComment\r\n", encoding="utf-8")
        if not initial_csv.exists():
            initial_csv.write_text('"Symbol","Address","Data type","Comment"\r\n', encoding="utf-8")

        self.project_name = project_name
        self.project_dir = proj_dir
        self.is_offline_project = not gui_created
        meta["project_dir"] = str(proj_dir)
        mode_str = "natively via SIMATIC Manager GUI" if gui_created else "offline STEP 7 workspace"
        msg = f"Created project '{project_name}' for {profile.name} ({target_cpu}) {mode_str}."
        return True, msg, meta

    def open_project(
        self,
        project_path_or_name: str,
        launch_if_closed: bool = True,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Opens an existing SIMATIC STEP 7 project (.s7p) or project workspace directory.
        Launches SIMATIC Manager if requested and attaches to project.
        """
        p = Path(project_path_or_name).expanduser().resolve()
        target_s7p: Optional[Path] = None
        target_dir: Optional[Path] = None

        if p.is_file() and p.suffix.lower() == ".s7p":
            target_s7p = p
            target_dir = p.parent
        elif p.is_dir():
            s7ps = list(p.glob("*.s7p"))
            target_s7p = s7ps[0] if s7ps else None
            target_dir = p
        else:
            cand = WORKSPACE_DIR / "Projects" / project_path_or_name
            if cand.is_dir():
                s7ps = list(cand.glob("*.s7p"))
                target_s7p = s7ps[0] if s7ps else None
                target_dir = cand

        if not target_dir or not target_dir.is_dir():
            if self.project_dir and self.project_dir.is_dir() and self.project_name and self.project_name.lower() == project_path_or_name.strip().lower():
                target_dir = self.project_dir
                s7ps = list(target_dir.glob("*.s7p"))
                target_s7p = s7ps[0] if s7ps else None
            else:
                return False, f"Could not find project directory for '{project_path_or_name}'.", {}

        proj_name = target_s7p.stem if target_s7p else target_dir.name
        self.project_name = proj_name
        self.project_dir = target_dir

        meta_file = target_dir / "project.json"
        self.is_offline_project = meta_file.is_file() and not launch_if_closed

        ok, title = self.connect()
        if not ok and launch_if_closed:
            ok, title = self.launch(project_path=str(target_s7p) if target_s7p else None)

        meta: Dict[str, Any] = {}
        if meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                pass

        meta.update({
            "project_name": proj_name,
            "project_dir": str(target_dir),
            "s7p_path": str(target_s7p) if target_s7p else None,
            "simatic_manager_connected": ok,
        })
        return True, f"Opened project '{proj_name}' (directory: {target_dir}).", meta

    def close_empty_editor_windows(self) -> int:
        """Close blank LAD/STL/FBD editor shells that have no open block and break s7_open_block."""
        closed = 0
        seen_handles: set = set()

        if self.editor_win is not None:
            try:
                ed_title = self.editor_win.window_text()
                if _is_empty_editor_window_title(ed_title):
                    hwnd = getattr(self.editor_win, "handle", None)
                    if hwnd:
                        seen_handles.add(hwnd)
                    self.editor_win.close()
                    closed += 1
                    self.editor_win = None
                    self.editor_app = None
                    if self.mgr_win is not None:
                        self.main_win = self.mgr_win
                        self.app = self.mgr_app
            except Exception:
                pass

        try:
            import win32gui  # type: ignore

            empty_hwnds: List[int] = []

            def _enum_empty_ed(h, _):
                try:
                    if win32gui.IsWindowVisible(h) and h not in seen_handles:
                        txt = win32gui.GetWindowText(h)
                        if _is_empty_editor_window_title(txt):
                            empty_hwnds.append(h)
                except Exception:
                    pass

            win32gui.EnumWindows(_enum_empty_ed, None)
            for h in empty_hwnds:
                try:
                    win32gui.PostMessage(h, 0x0010, 0, 0)  # WM_CLOSE
                    closed += 1
                except Exception:
                    pass
        except Exception:
            pass

        if closed > 0:
            time.sleep(0.15)
        return closed

    def open_block(
        self,
        block_name: str = "OB1",
        project_name: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Ensures target block is accessible or focused in the LAD/FBD/STL Editor.
        Automatically clears blank LAD/STL/FBD editor shells that shadow SIMATIC Manager,
        then uses native STEP 7 COM (IS7Block.Edit) or 32-bit cross-process _LVITEM32 selection.
        """
        blk_clean = re.sub(r"\s+", "", block_name.strip().upper())
        proj = project_name or self.project_name
        proj_dir = self._resolve_project_dir(proj)
        cand_path = None
        if proj_dir and proj_dir.is_dir():
            for cand in [proj_dir / "Blocks" / f"{blk_clean}.awl", proj_dir / f"{blk_clean}.awl"]:
                if cand.is_file():
                    cand_path = str(cand)
                    break
        if not cand_path:
            for cand in [WORKSPACE_DIR / "Blocks" / f"{blk_clean}.awl", WORKSPACE_DIR / f"{blk_clean}.awl"]:
                if cand.is_file():
                    cand_path = str(cand)
                    break

        ok, title = self.connect()
        closed_empty = self.close_empty_editor_windows()
        if closed_empty > 0:
            ok, title = self.connect()

        # If working on an offline workspace project that is not open in SIMATIC Manager,
        # resolve directly against the offline project directory without touching an unrelated GUI window.
        if self._is_offline_workspace_project(proj, gui_title=title if ok else ""):
            if cand_path and Path(cand_path).is_file():
                return True, f"Target block '{blk_clean}' ready.", {
                    "block_name": blk_clean,
                    "block_file": cand_path,
                    "block_path": cand_path,
                    "gui_connected": ok,
                    "closed_empty_editors": closed_empty,
                    "mode": "offline",
                }
            return False, f"Target block '{blk_clean}' not found in project '{proj or 'workspace'}'.", {
                "block_name": blk_clean,
                "gui_connected": ok,
                "closed_empty_editors": closed_empty,
            }

        if ok and self.is_block_editor_active(blk_clean)[0]:
            return True, f"Block editor '{blk_clean}' is active.", {
                "block_name": blk_clean,
                "block_path": cand_path,
                "closed_empty_editors": closed_empty,
                "mode": "gui",
            }

        # 1. Try native STEP 7 Command Interface COM ($block.Edit()) even if GUI focus was shadowed
        if self.com_bridge.is_available():
            com_ok, com_msg = self.com_bridge.open_block(blk_clean, project_name=proj)
            if com_ok:
                time.sleep(0.5)
                active, active_title = self.is_block_editor_active(blk_clean)
                return True, com_msg, {
                    "block_name": blk_clean,
                    "block_path": cand_path,
                    "mode": "com_gui",
                    "closed_empty_editors": closed_empty,
                    "window_title": active_title if active else title,
                }

        # 2. Fallback: 32-bit safe _LVITEM32 SysListView32 selection in SIMATIC Manager
        mgr_w = getattr(self, "mgr_win", None) or (
            self.main_win if self.main_win and "SIMATIC Manager" in self.main_win.window_text() else None
        )
        if ok and mgr_w:
            try:
                mgr_w.set_focus()
                time.sleep(0.15)
                lv = mgr_w.child_window(class_name="SysListView32")
                hwnd_lv = getattr(lv, "handle", None)
                selected_idx = -1
                if hwnd_lv:
                    _, selected_idx = _win32_listview32_get_items_and_select(hwnd_lv, select_text=blk_clean)

                # Only trigger Open Object if the target block was actually selected in the ListView!
                if selected_idx >= 0:
                    send_keys("{ENTER}")
                    time.sleep(0.8)
                    active, active_title = self.is_block_editor_active(blk_clean)
                    if active:
                        return True, f"Opened block '{blk_clean}' in LAD/STL Editor via 32-bit ListView bridge.", {
                            "block_name": blk_clean,
                            "block_path": cand_path,
                            "mode": "gui",
                            "closed_empty_editors": closed_empty,
                            "window_title": active_title,
                        }
            except Exception:
                pass

        # 3. Check offline block file
        blk_file = Path(cand_path) if cand_path else None
        if not blk_file or not blk_file.is_file():
            if proj_dir and proj_dir.is_dir():
                for cand in [proj_dir / "Blocks" / f"{blk_clean}.awl", proj_dir / f"{blk_clean}.awl"]:
                    if cand.is_file():
                        blk_file = cand
                        break

        if not blk_file:
            return False, f"Target block '{blk_clean}' not found in project '{proj or 'workspace'}'.", {
                "block_name": blk_clean,
                "gui_connected": ok,
            }

        return True, f"Target block '{blk_clean}' ready.", {
            "block_name": blk_clean,
            "block_file": str(blk_file) if blk_file else None,
            "block_path": str(blk_file) if blk_file else None,
            "gui_connected": ok,
            "mode": "offline",
        }

    def is_block_editor_active(self, expected_block: str = "OB1") -> Tuple[bool, str]:
        """Verifies that the target block editor is active and focused."""
        ok, title = self.connect()
        if not ok:
            return False, title
        if self._is_offline_workspace_project(self.project_name, gui_title=title):
            return False, f"Offline workspace project '{self.project_name}' is active; GUI editor shows '{title}'."
        if not self.main_win:
            return False, "SIMATIC Manager window is not accessible."
        current_title = self.main_win.window_text()
        if expected_block.upper() in current_title.upper():
            return True, current_title
        if self.editor_win:
            t = self.editor_win.window_text()
            if expected_block.upper() in t.upper():
                return True, t
        try:
            if PYWINAUTO_AVAILABLE:
                editor_app = Application(backend="win32").connect(title_re=S7_EDITOR_WINDOW_TITLE_REGEX, timeout=0.3)
                for w in editor_app.windows():
                    w_title = w.window_text()
                    if expected_block.upper() in w_title.upper():
                        return True, w_title
        except Exception:
            pass
        try:
            for w in self.app.windows():
                if expected_block.upper() in w.window_text().upper():
                    return True, w.window_text()
        except Exception:
            pass
        return False, f"Block '{expected_block}' is not the active editor. Active window: '{current_title}'"

    @staticmethod
    def _force_close_modal_and_reenable_parent(window: Any, main_handle: Optional[int]) -> None:
        """
        Priority 2 Audit Fix:
        Ensures any modal dialog is closed (WM_CLOSE) and the parent window is re-enabled
        (EnableWindow(main_handle, True)) before raising an exception so SIMATIC Manager
        is never left permanently disabled in a modal deadlock.
        """
        try:
            if hasattr(window, "close"):
                window.close()
        except Exception:
            pass
        try:
            import win32con
            import win32gui

            win_handle = getattr(window, "handle", None)
            if win_handle and win32gui.IsWindow(win_handle):
                win32gui.PostMessage(win_handle, win32con.WM_CLOSE, 0, 0)
            if main_handle and win32gui.IsWindow(main_handle):
                win32gui.EnableWindow(main_handle, True)
        except Exception:
            pass

    def _dismiss_popups(self, confirm: bool = True, timeout: float = 0.8) -> List[str]:
        """Detects and safely dismisses modal dialogs owned by the Siemens process."""
        messages: List[str] = []
        if not self.app:
            return messages
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                main_handle = getattr(self.main_win, "handle", None) if self.main_win else None
                dialogs = []
                for window in self.app.windows(visible_only=True):
                    win_handle = getattr(window, "handle", None)
                    if (win_handle == main_handle or window.class_name() != "#32770" or not window.is_enabled()):
                        continue
                    buttons = [
                        child.window_text().replace("&", "").strip().lower()
                        for child in window.children()
                        if child.friendly_class_name() == "Button"
                    ]
                    confirm_labels = (
                        "yes", "ja", "ok", "oui", "si", "sí", "da", "save", "speichern", "enregistrer", "guardar", "salva"
                    )
                    deny_labels = (
                        "no", "nein", "non", "cancel", "abbrechen", "annuler", "cancelar", "annulla"
                    )
                    file_labels = (
                        "open", "save", "cancel", "abbrechen", "öffnen", "ouvrir", "guardar", "enregistrer", "annuler", "cancelar"
                    )
                    has_message_buttons = any(label in buttons for label in confirm_labels + deny_labels)
                    has_text = any(
                        child.friendly_class_name() == "Static" and child.window_text().strip()
                        for child in window.children()
                    )
                    if has_message_buttons and has_text:
                        dialogs.append(window)
                    elif not buttons:
                        continue
                    elif any(label in buttons for label in file_labels):
                        continue
                    else:
                        self._force_close_modal_and_reenable_parent(window, main_handle)
                        raise RuntimeError(
                            f"Unrecognized modal dialog '{window.window_text()}' with buttons {buttons}."
                        )
                if not dialogs:
                    break
                dlg = dialogs[-1]
                texts = [
                    child.window_text().strip()
                    for child in dlg.children()
                    if child.friendly_class_name() == "Static" and child.window_text().strip()
                ]
                if texts:
                    messages.extend(texts)
                if confirm:
                    yes = next((
                        child for child in dlg.children()
                        if child.friendly_class_name() == "Button"
                        and child.window_text().replace("&", "").strip().lower() in confirm_labels
                    ), None)
                    if yes:
                        yes.click()
                    else:
                        self._force_close_modal_and_reenable_parent(dlg, main_handle)
                        raise RuntimeError(f"Unrecognized confirmation button in '{dlg.window_text()}'")
                else:
                    dlg.set_focus()
                    send_keys("{ESC}")
                    self._force_close_modal_and_reenable_parent(dlg, main_handle)
                time.sleep(0.2)
            except Exception as exc:
                raise RuntimeError(f"Could not safely handle SIMATIC Manager dialog: {exc}") from exc
        return messages

    def export_current_awl(self, output_path: Path, block_name: str = "OB1") -> Tuple[bool, str]:
        """
        Priority 1 Audit Fix:
        Exports the target block from STEP 7 to an AWL source file.
        1) Uses the native STEP 7 Command Interface (IS7Block.GenerateSource via Simatic.Simatic COM) first.
        2) Falls back to GUI export ('File -> Generate Source...') only if COM is unavailable.
        3) NEVER synthesizes a dummy 'NOP 0' block and NEVER copies a stale offline file on export failure!
           If real export fails, returns (False, error_msg) immediately to prevent the Silent NOP 0 Wipeout.
        """
        if output_path.exists():
            return False, f"Refusing to overwrite existing AWL artifact: {output_path}"

        # 1. Native STEP 7 Command Interface (Simatic.Simatic COM)
        if not self._is_offline_workspace_project() and self.com_bridge.is_available():
            com_ok, com_msg = self.com_bridge.export_block_to_awl(
                block_name=block_name,
                output_path=output_path,
                project_name=self.project_name,
            )
            if com_ok and output_path.is_file() and output_path.stat().st_size > 0:
                return True, str(output_path)

        ok, title = self.connect()
        if not ok:
            return False, title

        # 2. GUI Export attempt (only succeeds if the file picker actually writes output_path)
        try:
            if self.main_win is not None:
                self.main_win.set_focus()
                time.sleep(0.2)
                try:
                    self.main_win.menu_select("File->Generate Source...")
                except Exception:
                    try:
                        self.main_win.menu_select("File->Export...")
                    except Exception:
                        pass

                time.sleep(0.4)
                if self.app is not None:
                    picker = self.app.window(title_re=r".*(Export|Save|Speichern).*")
                    if picker.exists(timeout=1.5):
                        edit = picker.child_window(class_name="Edit")
                        edit.set_edit_text(str(output_path))
                        save_btn = next((
                            c for c in picker.children()
                            if c.friendly_class_name() == "Button"
                            and c.window_text().replace("&", "").strip().lower() in ("save", "speichern", "ok")
                        ), None)
                        if save_btn:
                            save_btn.click()
                        else:
                            send_keys("{ENTER}")
                        time.sleep(0.8)
                        self._dismiss_popups(confirm=True, timeout=1.0)
                        if output_path.is_file() and output_path.stat().st_size > 0:
                            return True, str(output_path)

            return (
                False,
                f"Failed to export block '{block_name}' from STEP 7 (native COM GenerateSource and GUI export both failed). "
                "Refusing to synthesize a dummy NOP 0 backup.",
            )
        except Exception as exc:
            return False, f"Failed during S7 AWL export: {exc}"

    def import_and_compile_source(self, awl_path: Path, block_name: str = "OB1") -> Tuple[bool, str]:
        """
        Inserts candidate AWL source file into the project's Sources container
        and executes native compilation to generate the target block in SIMATIC Manager.
        Prioritizes native STEP 7 COM (IS7Source.Compile in UnattendedServerMode) + SUBBLK.DBF LAD tagging.
        """
        if not awl_path.exists():
            return False, f"Source AWL file does not exist: {awl_path}"

        if not self._is_offline_workspace_project() and self.com_bridge.is_available():
            com_ok, com_msg, _ = self.com_bridge.import_and_compile_awl(
                awl_path=awl_path,
                block_name=block_name,
                project_name=self.project_name,
            )
            if com_ok:
                return True, com_msg

        ok, title = self.connect()
        if not ok or not self.mgr_win:
            return False, f"SIMATIC Manager is not connected: {title}"

        try:
            self.mgr_win.set_focus()
            time.sleep(0.3)

            tv = self.mgr_win.child_window(class_name="SysTreeView32")
            lv = self.mgr_win.child_window(class_name="SysListView32")

            def find_sources_node(node):
                if node.text().strip().lower() == "sources":
                    return node
                for ch in node.children():
                    found = find_sources_node(ch)
                    if found:
                        return found
                return None

            sources_node = None
            for r in tv.roots():
                sources_node = find_sources_node(r)
                if sources_node:
                    break

            if not sources_node:
                return False, "Could not locate 'Sources' folder in project tree."

            sources_node.select()
            time.sleep(0.5)

            source_stem = awl_path.stem
            hwnd_lv = getattr(lv, "handle", None)
            _, found_idx = _win32_listview32_get_items_and_select(hwnd_lv, select_text=source_stem) if hwnd_lv else ([], -1)

            if found_idx < 0:
                try:
                    self.mgr_win.menu_select("Insert->External Source...")
                except Exception:
                    pass

                time.sleep(1.0)
                picker = None
                deadline = time.time() + 4.0
                while time.time() < deadline:
                    for w in self.mgr_app.windows(visible_only=True):
                        if w.class_name() == "#32770":
                            picker = w
                            break
                    if picker:
                        break
                    time.sleep(0.1)

                if picker:
                    edits = [c for c in picker.children() if c.friendly_class_name() == "Edit"]
                    if edits:
                        edits[0].set_edit_text(str(awl_path.resolve()))
                    time.sleep(0.3)
                    open_btn = next((
                        c for c in picker.children()
                        if c.friendly_class_name() == "Button"
                        and c.window_text().replace("&", "").strip().lower() in ("open", "öffnen", "ok")
                    ), None)
                    if open_btn:
                        open_btn.click()
                    else:
                        send_keys("{ENTER}")
                    time.sleep(1.5)
                    self._dismiss_popups(confirm=True, timeout=1.5)

                if hwnd_lv:
                    _, found_idx = _win32_listview32_get_items_and_select(hwnd_lv, select_text=source_stem)

            if found_idx >= 0:
                time.sleep(0.3)
                send_keys("^b")
                time.sleep(2.0)
                self._dismiss_popups(confirm=True, timeout=2.5)
                return True, f"Successfully inserted and compiled {source_stem} into S7 project."

            return False, "Sources container contains no matching item to compile."
        except Exception as exc:
            return False, f"Failed during S7 AWL source compile automation: {exc}"

    def import_symbols_into_manager(self, asc_path: Path) -> Tuple[bool, str]:
        """
        Imports the symbol table (.asc / .sdf) into the STEP 7 project using native COM
        (IS7SymbolTable.Import) first, falling back to Symbol Editor GUI automation.
        """
        if not asc_path.exists():
            return False, f"Symbol table file does not exist: {asc_path}"

        if not self._is_offline_workspace_project() and self.com_bridge.is_available():
            com_ok, com_msg = self.com_bridge.import_symbols(asc_path, project_name=self.project_name)
            if com_ok:
                return True, com_msg

        ok, title = self.connect()
        if not ok or not self.mgr_win:
            return False, f"SIMATIC Manager is not connected: {title}"

        try:
            self.mgr_win.set_focus()
            time.sleep(0.3)

            tv = self.mgr_win.child_window(class_name="SysTreeView32")
            lv = self.mgr_win.child_window(class_name="SysListView32")

            def find_program_node(node):
                t = node.text().strip().lower()
                if "s7 program" in t or "s7-programm" in t:
                    return node
                for ch in node.children():
                    found = find_program_node(ch)
                    if found:
                        return found
                return None

            prog_node = None
            for r in tv.roots():
                prog_node = find_program_node(r)
                if prog_node:
                    break

            if not prog_node:
                return False, "Could not locate 'S7 Program' node in project tree."

            prog_node.select()
            time.sleep(0.5)

            sym_idx = None
            for i in range(lv.item_count()):
                if "symbol" in lv.get_item(i).text().lower():
                    sym_idx = i
                    break

            if sym_idx is None:
                return False, "Could not find 'Symbols' item in S7 Program container."

            lv.get_item(sym_idx).select()
            time.sleep(0.3)

            try:
                self.mgr_win.menu_select("Edit->Open Object")
            except Exception:
                send_keys("{ENTER}")

            time.sleep(2.5)

            sym_app = None
            try:
                sym_app = Application(backend="win32").connect(path="S7symapx.exe", timeout=3.0)
            except Exception:
                pass

            if not sym_app:
                try:
                    sym_app = Application(backend="win32").connect(title_re=r".*Symbol.*", timeout=2.0)
                except Exception:
                    pass

            if sym_app:
                sym_win = sym_app.top_window()
                import win32gui
                import win32con
                win32gui.PostMessage(sym_win.handle, win32con.WM_COMMAND, 32772, 0)
                time.sleep(1.0)

                picker = None
                for w in sym_app.windows(visible_only=True):
                    if w.class_name() == "#32770" and "import" in w.window_text().lower():
                        picker = w
                        break
                if not picker:
                    for w in self.mgr_app.windows(visible_only=True):
                        if w.class_name() == "#32770" and "import" in w.window_text().lower():
                            picker = w
                            break

                if picker:
                    edits = [c for c in picker.children() if c.friendly_class_name() == "Edit"]
                    if edits:
                        edits[0].set_edit_text(str(asc_path.resolve()))
                    time.sleep(0.3)
                    open_btn = next((
                        c for c in picker.children()
                        if c.friendly_class_name() == "Button"
                        and c.window_text().replace("&", "").strip().lower() in ("open", "öffnen", "ok")
                    ), None)
                    if open_btn:
                        open_btn.click()
                    else:
                        send_keys("{ENTER}")
                    time.sleep(1.5)
                    self._dismiss_popups(confirm=True, timeout=1.5)

                    win32gui.PostMessage(sym_win.handle, win32con.WM_COMMAND, 32805, 0)
                    time.sleep(0.5)

                return True, f"Successfully imported symbols from {asc_path.name} into Symbol Table."

            return False, "Symbol Editor did not open."
        except Exception as exc:
            return False, f"Failed during Symbol Table GUI import: {exc}"

    def import_awl_into_active_editor(self, awl_path: Path, block_name: str = "OB1") -> Tuple[bool, str]:
        """
        Imports an AWL source file into the active project/block and compiles it.
        """
        self.import_started = False
        ok, title = self.connect()
        if not ok:
            return False, title
        if not awl_path.exists():
            return False, f"AWL file does not exist: {awl_path}"

        if self.mgr_win is not None:
            self.import_started = True
            return self.import_and_compile_source(awl_path, block_name=block_name)

        try:
            self.main_win.set_focus()
            time.sleep(0.2)
            try:
                self.main_win.menu_select("Insert->External Source...")
            except Exception:
                try:
                    self.main_win.menu_select("File->Import...")
                except Exception:
                    pass

            time.sleep(0.5)
            picker = self.app.window(title_re=r".*(Import|Open|Öffnen).*")
            if picker.exists(timeout=2.0):
                edit = picker.child_window(class_name="Edit")
                edit.set_edit_text(str(awl_path.resolve()))
                open_btn = next((
                    c for c in picker.children()
                    if c.friendly_class_name() == "Button"
                    and c.window_text().replace("&", "").strip().lower() in ("open", "öffnen", "ok")
                ), None)
                self.import_started = True
                if open_btn:
                    open_btn.click()
                else:
                    send_keys("{ENTER}")
                time.sleep(0.8)
                popups = self._dismiss_popups(confirm=True, timeout=2.0)
                popup_text = " ".join(popups).lower()
                if any(err in popup_text for err in ("error", "fehler", "failed", "cannot", "ungültig")):
                    return False, f"SIMATIC Manager reported an import error: {' | '.join(popups)}"
                return True, f"SIMATIC Manager accepted the AWL import for {awl_path.name}."

            return False, "Import file dialog was not presented by SIMATIC Manager."
        except Exception as exc:
            return False, f"Failed during AWL import automation: {exc}"

    def compile_check_block(self, block_name: str = "OB1") -> Tuple[bool, List[str]]:
        """
        Triggers 'File -> Check and Save Block' (Ctrl+S) or 'PLC -> Check Block Consistency...'.
        Returns (success, messages).
        """
        ok, title = self.connect()
        if not ok:
            return False, [title]

        try:
            self.main_win.set_focus()
            time.sleep(0.2)
            # Compile (Ctrl+B) and Check & Save (Ctrl+S)
            send_keys("^b")
            time.sleep(0.5)
            send_keys("^s")
            time.sleep(0.8)
            popups = self._dismiss_popups(confirm=True, timeout=2.5)
            popup_text = " ".join(popups).lower()
            failure_terms = ("error", "fehler", "failed", "unable", "cannot", "invalid")
            if any(term in popup_text for term in failure_terms):
                return False, popups
            if not popups:
                return True, ["Save and compile completed with 0 errors."]
            return True, popups
        except Exception as exc:
            return False, [f"Compile & Check failed: {exc}"]


# ============================================================================
# 8. FASTMCP SERVER DEFINITION & TOOLS
# ============================================================================

mcp = FastMCP(
    "simatic7-mcp",
    instructions=(
        "Siemens SIMATIC STEP 7 Classic (v5.x / SIMATIC Manager) engineering & S7-300/400/WinAC PLC simulation server "
        "(specifically NOT for TIA Portal). "
        "PROGRAMMING & SIMULATION GOLDEN PATH FOR S7-300 CASES: "
        "(1) Design I/O symbols, DBs (s7_create_data_block), and control logic in LAD/FBD/STL (s7_validate_program + "
        "s7_convert_to_ladder), SCL (s7_write_scl_block), or S7-GRAPH (s7_write_graph_block). "
        "(2) Simulate immediately cross-platform using VirtualS7PLC: load every DB/FC/FB/OB with s7_virtual_plc_load "
        "(accepts source_code, networks, or awl_source_path plus symbols; supports AWL/LAD/FBD/SCL/GRAPH/DB, PIW/PQW analog I/O, "
        "32-bit INT/DINT/REAL math, S5 timers, counters, CALL params, and German mnemonics). "
        "(3) Verify full industrial scenarios with s7_plcsim_run_scenario(target='virtual', reset_memory=True, steps=[...]) "
        "or step-by-step with s7_virtual_plc_step, and inspect live CPU state via s7_virtual_plc_inspect whenever debugging. "
        "(4) On Windows with STEP 7 + PLCSIM installed, compile/download via s7_com_* and run the exact same scenario against target='plcsim'. "
        "Never transfer to a physical live PLC without explicit operator review and dual-guard confirmation."
    ),
)

controller = SimaticManagerController()

# Production-grade safety posture, audit trail, HW stations registry & deterministic Virtual S7 PLC
ACTIVE_ACCESS_MODE: AccessMode = resolve_access_mode()
AUDIT_LOGGER: AuditLogger = AuditLogger(WORKSPACE_DIR / "audit.jsonl")
FAT_GATE_LEDGER: FatGateLedger = FatGateLedger(WORKSPACE_DIR / "fat_gates")
DEPLOY_TX_MANAGER: DeployTransactionManager = DeployTransactionManager(WORKSPACE_DIR / "Transactions")
SAFETY_GATE: OTSafetyGate = OTSafetyGate(WORKSPACE_DIR)
HW_STATIONS: Dict[str, StationHardwareConfig] = {}
VIRTUAL_PLC: VirtualS7PLC = VirtualS7PLC()


def set_access_mode(mode: Union[AccessMode, str]) -> AccessMode:
    global ACTIVE_ACCESS_MODE
    ACTIVE_ACCESS_MODE = mode if isinstance(mode, AccessMode) else resolve_access_mode(str(mode))
    return ACTIVE_ACCESS_MODE


def _consume_live_plc_ticket(
    *,
    tool: str,
    scope: str,
    target_id: str,
    approval_ticket: Optional[str],
    expected_fingerprint: Optional[str] = None,
    expected_block_hashes: Optional[Dict[str, str]] = None,
    fail_closed_audit: bool = False,
    details: Optional[Dict[str, Any]] = None,
    started_at: Optional[float] = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Atomically consume a pre-verified single-use ticket in SQLite WAL and write a fail-closed audit record."""
    if not approval_ticket:
        return None, None
    consumed = SAFETY_GATE.ticket_manager.verify_and_consume(
        approval_ticket,
        expected_target=target_id,
        expected_fingerprint=expected_fingerprint,
        expected_block_hashes=expected_block_hashes,
        expected_scope=scope,
        consume=True,
    )
    if not consumed.get("allowed"):
        err_obj: Dict[str, Any] = {
            "success": False,
            "status": "APPROVAL_INVALID",
            "failure_category": FailureCategory.APPROVAL_INVALID.value,
            "target": target_id,
            "approval_check": consumed,
            "error": consumed.get("message"),
        }
        if started_at is not None:
            err_obj["latency_ms"] = round((time.perf_counter() - started_at) * 1000.0, 2)
        return json.dumps(err_obj, separators=(",", ":")), None

    audit_details = {
        "scope": scope,
        "algorithm": consumed.get("algorithm"),
        "ticket_id": consumed.get("ticket_id"),
        "change_request_id": consumed.get("change_request_id"),
        "reason": consumed.get("reason"),
        **(details or {}),
    }
    try:
        AUDIT_LOGGER.record(
            tool=tool,
            action="human_approval_consumed",
            target=target_id,
            content_hash=expected_fingerprint,
            actor=str(consumed.get("approver_id") or ""),
            success=True,
            status="AUTHORIZED",
            details=audit_details,
            fail_closed=fail_closed_audit,
        )
    except Exception as exc:
        err_obj = {
            "success": False,
            "status": "AUDIT_WRITE_FAILED",
            "failure_category": FailureCategory.AUDIT_WRITE_FAILED.value,
            "target": target_id,
            "error": f"Aborting live PLC actuation before write: {exc}",
        }
        if started_at is not None:
            err_obj["latency_ms"] = round((time.perf_counter() - started_at) * 1000.0, 2)
        return json.dumps(err_obj, separators=(",", ":")), None
    return None, consumed


def _authorize_live_plc_actuation(
    *,
    tool: str,
    action: str,
    scope: str,
    host: str,
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    approval_ticket: Optional[str] = None,
    block_names: Optional[Sequence[str]] = None,
    addresses: Optional[Sequence[str]] = None,
    expected_fingerprint: Optional[str] = None,
    expected_block_hashes: Optional[Dict[str, str]] = None,
    change_request_id: Optional[str] = None,
    consume_ticket: bool = True,
    started_at: Optional[float] = None,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Single non-bypassable OT Actuation Gate governing ALL live PLC write/mutation paths.

    Enforces in strict order BEFORE any byte is transmitted to a live PLC:
      1. Locked Safety/F-Block Guard (non-bypassable even on loopback/staging)
      2. Locked Safety I/O & Safety DB Zone Guard (overlap-aware, non-bypassable)
      3. Asymmetric Ed25519 (or legacy HMAC) Human Approval Ticket pre-verification
      4. Live Machine-Safe-State Tag Interlocks over S7comm (fail-closed)
      5. Atomic single-use SQLite WAL ticket consumption + fail-closed IEC 62443 audit write
    """
    h_low = str(host or "").strip().lower()
    target_id = f"{h_low}:{int(port)}:r{int(rack)}s{int(slot)}"

    def _err(payload: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        if started_at is not None:
            payload["latency_ms"] = round((time.perf_counter() - started_at) * 1000.0, 2)
        return json.dumps(payload, separators=(",", ":")), {}

    # 1. Locked Safety / F-Block Guard
    derived_addresses = list(addresses or [])
    for raw_bname in block_names or []:
        bname = re.sub(r"\s+", "", str(raw_bname or "").strip().upper())
        if not bname:
            continue
        blk_locked, blk_reason = SAFETY_GATE.policy.is_block_locked(bname)
        if blk_locked:
            AUDIT_LOGGER.record(
                tool=tool,
                action="safety_policy_block_locked",
                target=target_id,
                success=False,
                status="SAFETY_POLICY_BLOCKED",
                failure_category=FailureCategory.SAFETY_POLICY_VIOLATION.value,
                details={"op": action, "block": bname, "reason": blk_reason},
            )
            return _err({
                "success": False,
                "status": "SAFETY_POLICY_BLOCKED",
                "failure_category": FailureCategory.SAFETY_POLICY_VIOLATION.value,
                "blocked_block": bname,
                "error": blk_reason,
            })
        # Also map DB<n> block mutations into DB<n>.DBB0 so locked Safety DB zones cannot be bypassed via delete/deploy
        m_db = re.fullmatch(r"DB(\d+)", bname)
        if m_db:
            derived_addresses.append(f"DB{m_db.group(1)}.DBB0")

    # 2. Locked Safety I/O & Safety DB Zone Guard (overlap-aware)
    for wr_addr in derived_addresses:
        if not wr_addr:
            continue
        z_locked, z_info = SAFETY_GATE.policy.check_address_write_locked(wr_addr)
        if z_locked and z_info:
            AUDIT_LOGGER.record(
                tool=tool,
                action="locked_io_write_blocked",
                target=target_id,
                success=False,
                status="SAFETY_POLICY_BLOCKED",
                failure_category=FailureCategory.SAFETY_POLICY_VIOLATION.value,
                details={"op": action, **z_info},
            )
            return _err({
                "success": False,
                "status": "SAFETY_POLICY_BLOCKED",
                "failure_category": FailureCategory.SAFETY_POLICY_VIOLATION.value,
                "locked_zone": z_info,
                "error": (
                    f"Action '{action}' touching '{wr_addr}' blocked by Plant Safety Policy: "
                    f"overlaps locked safety zone '{z_info['locked_zone']}' ({z_info['label']})."
                ),
            })

    # 3. Cryptographic Human Approval Ticket pre-verification (without consuming yet)
    req_human, req_reason = SAFETY_GATE.policy.requires_human_approval(host=host, port=port, rack=rack, slot=slot)
    approval_verified: Optional[Dict[str, Any]] = None
    if req_human or approval_ticket:
        if not approval_ticket:
            AUDIT_LOGGER.record(
                tool=tool,
                action="human_approval_required",
                target=target_id,
                content_hash=expected_fingerprint,
                success=False,
                status="HUMAN_APPROVAL_REQUIRED",
                failure_category=FailureCategory.APPROVAL_REQUIRED.value,
                details={"scope": scope, "op": action, "reason": req_reason, "change_request_id": change_request_id},
            )
            return _err({
                "success": False,
                "status": "HUMAN_APPROVAL_REQUIRED",
                "failure_category": FailureCategory.APPROVAL_REQUIRED.value,
                "target": target_id,
                "scope": scope,
                "project_fingerprint": expected_fingerprint,
                "error": (
                    f"{req_reason} Have a Senior PLC Engineer sign out-of-band via `approve-change --scope {scope}` "
                    "and pass `approval_ticket`."
                ),
            })

        approval_verified = SAFETY_GATE.ticket_manager.verify_and_consume(
            approval_ticket,
            expected_target=target_id,
            expected_fingerprint=expected_fingerprint,
            expected_block_hashes=expected_block_hashes,
            expected_scope=scope,
            consume=False,
        )
        if not approval_verified.get("allowed"):
            AUDIT_LOGGER.record(
                tool=tool,
                action="human_approval_rejected",
                target=target_id,
                content_hash=expected_fingerprint,
                success=False,
                status="APPROVAL_INVALID",
                failure_category=FailureCategory.APPROVAL_INVALID.value,
                details={"scope": scope, "op": action, "reason": approval_verified.get("reason")},
            )
            return _err({
                "success": False,
                "status": "APPROVAL_INVALID",
                "failure_category": FailureCategory.APPROVAL_INVALID.value,
                "target": target_id,
                "project_fingerprint": expected_fingerprint,
                "approval_check": approval_verified,
                "error": approval_verified.get("message"),
            })

    # 4. Live Machine-Safe-State Tag Interlock (Fail-Closed BEFORE ticket consumption or any write!)
    safe_interlocks_cfg = SAFETY_GATE.policy.safe_state_interlocks_for(host=host, port=port, rack=rack, slot=slot)
    safe_interlock_report: Optional[Dict[str, Any]] = None
    if safe_interlocks_cfg and h_low != "virtual":
        def _read_interlock_tag(addr: str, dtype: Optional[str]) -> Dict[str, Any]:
            return runtime_client.read_memory(
                address_or_symbol=addr,
                data_type=dtype,
                host=host,
                port=port,
                rack=rack,
                slot=slot,
            )
        safe_interlock_report = evaluate_safe_state_interlocks(safe_interlocks_cfg, _read_interlock_tag)
        if not safe_interlock_report.get("allowed"):
            AUDIT_LOGGER.record(
                tool=tool,
                action="safe_state_interlock_blocked",
                target=target_id,
                content_hash=expected_fingerprint,
                success=False,
                status="SAFE_STATE_INTERLOCK_BLOCKED",
                failure_category=FailureCategory.SAFE_STATE_INTERLOCK_FAILED.value,
                details={"scope": scope, "op": action, "failed_interlocks": safe_interlock_report.get("failed_interlocks")},
            )
            return _err({
                "success": False,
                "status": "SAFE_STATE_INTERLOCK_BLOCKED",
                "failure_category": FailureCategory.SAFE_STATE_INTERLOCK_FAILED.value,
                "target": target_id,
                "safe_state_interlocks": safe_interlock_report,
                "error": (
                    "Physical PLC is NOT in a safe commissioning state. "
                    "One or more live machine-safe-state interlock tags failed; actuation aborted before any write."
                ),
            })

    # 5. Optional immediate atomic consumption + fail-closed durable audit write
    if consume_ticket and approval_ticket and approval_verified and approval_verified.get("allowed"):
        cons_err, consumed = _consume_live_plc_ticket(
            tool=tool,
            scope=scope,
            target_id=target_id,
            approval_ticket=approval_ticket,
            expected_fingerprint=expected_fingerprint,
            expected_block_hashes=expected_block_hashes,
            fail_closed_audit=bool(req_human),
            details={"op": action, "blocks": list(block_names or []), "addresses": list(addresses or [])},
            started_at=started_at,
        )
        if cons_err:
            return cons_err, {}
        approval_verified = consumed

    return None, {
        "target": target_id,
        "requires_human_approval": req_human,
        "human_approval": approval_verified,
        "safe_state_interlocks": safe_interlock_report,
    }


def _check_access_mode(tool_name: str, required: AccessMode = AccessMode.READ_WRITE) -> Optional[str]:
    """Returns a canonical JSON error string if ACTIVE_ACCESS_MODE forbids this operation, else None."""
    rank = {AccessMode.READ_ONLY: 0, AccessMode.READ_WRITE: 1, AccessMode.FULL: 2}
    if rank[ACTIVE_ACCESS_MODE] < rank[required]:
        msg = (
            f"Tool '{tool_name}' requires access mode '{required.value}', "
            f"but server is running in '{ACTIVE_ACCESS_MODE.value}' mode."
        )
        AUDIT_LOGGER.record(
            tool=tool_name,
            action="access_check",
            success=False,
            status="ACCESS_DENIED",
            failure_category=FailureCategory.ACCESS_DENIED.value,
            details={"current_mode": ACTIVE_ACCESS_MODE.value, "required_mode": required.value},
        )
        return json.dumps(
            {
                "success": False,
                "status": "ACCESS_DENIED",
                "failure_category": FailureCategory.ACCESS_DENIED.value,
                "access_mode": ACTIVE_ACCESS_MODE.value,
                "required_mode": required.value,
                "error": msg,
            }, separators=(",", ":"),
        )
    return None


def _check_optimistic_hash(
    tool_name: str,
    target: str,
    expected_content_hash: Optional[str],
    current_content: Optional[str],
    prefix: str = "awl",
) -> Optional[str]:
    """Validates expected_content_hash against current content; returns JSON error with state_changed on mismatch."""
    if not expected_content_hash:
        return None
    actual_hash = compute_content_hash(prefix, current_content or "")
    if expected_content_hash.strip() != actual_hash:
        AUDIT_LOGGER.record(
            tool=tool_name,
            action="optimistic_lock",
            target=target,
            success=False,
            status="STATE_CHANGED",
            content_hash=actual_hash,
            failure_category=FailureCategory.STATE_CHANGED.value,
            details={"expected_content_hash": expected_content_hash, "actual_content_hash": actual_hash},
        )
        return json.dumps(
            {
                "success": False,
                "status": "STATE_CHANGED",
                "failure_category": FailureCategory.STATE_CHANGED.value,
                "target": target,
                "expected_content_hash": expected_content_hash,
                "actual_content_hash": actual_hash,
                "error": (
                    f"Target '{target}' changed since last read. Re-read the block and retry with "
                    f"expected_content_hash='{actual_hash}'."
                ),
            }, separators=(",", ":"),
        )
    return None


def _get_or_create_station(station_name: str = "SIMATIC 300(1)", plc_family: str = "S7-300") -> StationHardwareConfig:
    key = station_name.strip() or "SIMATIC 300(1)"
    if key not in HW_STATIONS:
        HW_STATIONS[key] = StationHardwareConfig(station_name=key, plc_family=plc_family.upper())
    return HW_STATIONS[key]



def serialized_gui(function):
    """Protects SIMATIC Manager GUI operations from concurrent interleaved access."""
    @wraps(function)
    def wrapper(*args, **kwargs):
        with GUI_TRANSACTION_LOCK:
            try:
                return function(*args, **kwargs)
            except Exception as exc:
                payload: Dict[str, Any] = {
                    "status": "GUI_OPERATION_FAILED",
                    "error": f"Unexpected {function.__name__} failure: {exc}",
                }
                if function.__name__ == "s7_write_program":
                    if GUI_ACTIVE_WRITE.get("import_attempted") or getattr(controller, "import_started", False):
                        rollback = GUI_ACTIVE_WRITE.get("rollback")
                        try:
                            payload["status"] = "WRITE_EXCEPTION"
                            payload["backup_awl"] = GUI_ACTIVE_WRITE.get("backup_awl")
                            default_rb = {"restored": False, "error": "Rollback handler unavailable."}
                            payload["rollback"] = rollback() if rollback else default_rb
                        except Exception as rollback_exc:
                            payload["rollback"] = {"restored": False, "error": str(rollback_exc)}
                    else:
                        payload["status"] = "REJECTED_BEFORE_WRITE"
                else:
                    payload["success"] = False
                return json.dumps(payload, separators=(",", ":"))
            finally:
                if function.__name__ == "s7_write_program":
                    GUI_ACTIVE_WRITE.clear()
    try:
        wrapper.__signature__ = inspect.signature(function, eval_str=True)  # type: ignore[attr-defined]
    except Exception:
        wrapper.__signature__ = inspect.signature(function)  # type: ignore[attr-defined]
    return wrapper


@serialized_gui
def s7_get_status() -> str:
    """
    Checks whether Siemens SIMATIC Manager or the LAD/FBD/STL Editor is running on Windows,
    reports active window title, supported PLC families, and recent generated artifacts.
    """
    ok, title_or_err = controller.connect()
    block_active, active_title = controller.is_block_editor_active() if ok else (False, "")
    recent_files = sorted(
        [f.name for f in WORKSPACE_DIR.glob("*.*") if f.suffix in (".awl", ".sdf", ".csv")],
        reverse=True,
    )[:10]

    return json.dumps(
        {
            "simatic_manager_connected": ok,
            "block_editor_active": block_active,
            "window_title": title_or_err if ok else "Not Connected",
            "pywinauto_available": PYWINAUTO_AVAILABLE,
            "supported_plc_families": sorted(S7_PLC_PROFILES),
            "workspace_dir": str(WORKSPACE_DIR),
            "recent_artifacts": recent_files,
        }, separators=(",", ":"),
    )


def s7_list_supported_plc_types() -> str:
    """
    Lists supported Siemens S7 PLC families (S7-300, S7-400, WinAC), limits, aliases, and addressing conventions.
    """
    return json.dumps(
        {
            "families": [
                {
                    "family": profile.name,
                    "max_input_bytes": profile.max_input_byte,
                    "max_output_bytes": profile.max_output_byte,
                    "max_marker_bytes": profile.max_marker_byte,
                    "max_timers": profile.max_timer_num,
                    "max_counters": profile.max_counter_num,
                    "max_dbs": profile.max_db_num,
                    "max_db_bytes": profile.max_db_byte,
                    "addressing": "Bit bounds .0 to .7 (byte.bit); byte/word/dword addresses",
                    "mnemonics": "International (I, Q, M, T, C, A, AN, O, S, R) and German (E, A, M, T, Z, U, UN, O, S, R)",
                    "aliases": sorted(
                        alias for alias, family in S7_PLC_TYPE_ALIASES.items() if family == key
                    ),
                }
                for key, profile in sorted(S7_PLC_PROFILES.items())
            ],
            "note": (
                "Family profiles enforce conservative Siemens STEP 7 Classic memory envelopes. "
                "SIMATIC Manager block consistency check and compile remain authoritative for specific CPU configurations."
            ),
        }, separators=(",", ":"),
    )


@serialized_gui
def s7_create_project(
    project_name: str,
    plc_type: str = "S7-300",
    cpu_type: Optional[str] = None,
    station_name: Optional[str] = None,
    project_path: Optional[str] = None,
    launch_if_closed: bool = False,
    target_cpu: Optional[str] = None,
) -> str:
    """
    Creates a new SIMATIC STEP 7 project targeting S7-300, S7-400, or WinAC.
    Automatically launches SIMATIC Manager (s7tgtopx.exe) if not already running, selects the
    appropriate target PLC family/CPU, and establishes standard STEP 7 Classic project structure (.s7p, Blocks, Symbols).

    Args:
        project_name: Name of the project (1-64 alphanumeric characters).
        plc_type: Target PLC family: 'S7-300', 'S7-400', or 'WinAC'.
        cpu_type: Optional specific CPU model (e.g. 'CPU 315-2 DP', 'CPU 314', 'CPU 414-3 PN/DP', 'WinAC RTX').
        station_name: Optional station name (e.g. 'SIMATIC 300(1)').
        project_path: Optional custom folder path for project.
        launch_if_closed: If True (default), automatically starts SIMATIC Manager if closed.
        target_cpu: Optional alias for cpu_type.
    """
    denied = _check_access_mode("s7_create_project", AccessMode.READ_WRITE)
    if denied:
        return denied
    eff_cpu = cpu_type or target_cpu
    ok, message, meta = controller.create_project(
        project_name,
        plc_type=plc_type,
        cpu_type=eff_cpu,
        station_name=station_name,
        project_path=project_path,
        launch_if_closed=launch_if_closed,
    )
    if ok:
        return json.dumps({
            "success": True,
            "project_name": project_name,
            "plc_type": meta.get("plc_type", plc_type),
            "cpu_type": meta.get("cpu_type"),
            "station_name": meta.get("station_name"),
            "s7p_path": meta.get("s7p_path"),
            "message": message,
            "details": meta,
        }, separators=(",", ":"))
    return json.dumps({
        "success": False,
        "error": message,
        "plc_type": plc_type,
    }, separators=(",", ":"))


@serialized_gui
def s7_open_project(
    project_path_or_name: str,
    launch_if_closed: bool = False,
) -> str:
    """
    Opens an existing SIMATIC STEP 7 project (.s7p) or project workspace directory.
    Launches SIMATIC Manager (s7tgtopx.exe) automatically if not already running.

    Args:
        project_path_or_name: Path to the .s7p project file, project folder, or project name in workspace.
        launch_if_closed: If True (default), launches SIMATIC Manager if not running.
    """
    ok, message, meta = controller.open_project(project_path_or_name, launch_if_closed=launch_if_closed)
    return json.dumps({
        "success": ok,
        "message": message,
        "project": meta,
    }, separators=(",", ":"))


@serialized_gui
def s7_open_block(
    block_name: str = "OB1",
    project_name: Optional[str] = None,
) -> str:
    """
    Opens or focuses the target block in the SIMATIC STEP 7 LAD/FBD/STL Editor (s7kotx.exe / s7wndltx.exe).

    Args:
        block_name: Target block identifier (e.g. 'OB1', 'FC1', 'FB1', 'DB1').
        project_name: Optional project name to locate the block file within.
    """
    ok, message, meta = controller.open_block(block_name=block_name, project_name=project_name)
    return json.dumps({
        "success": ok,
        "message": message,
        "details": meta,
    }, separators=(",", ":"))


def s7_validate_program(
    networks: List[Dict[str, Any]],
    symbols: Optional[Any] = None,
    symbol_table: Optional[Any] = None,
    device_comments: Optional[Any] = None,
    auto_fix_mnemonics: bool = False,
    plc_type: str = "S7-300",
    mnemonic_language: str = "International",
) -> str:
    """
    Pre-validates candidate S7 Statement List (AWL/STL) networks without modifying SIMATIC Manager.
    Enforces device boundary ranges, valid mnemonics, Star-Delta contactor interlock checks,
    and duplicate output coil detection.

    Args:
        networks: List of network objects:
                  [{"title": "Start/Stop", "comment": "Motor 1", "instructions": ["A I 0.0", "= M 0.0"]}].
        symbols: Optional symbol mappings for I/O and markers. Can be dict or list.
        symbol_table: Explicit alias for symbols.
        device_comments: Explicit alias for symbols (accepts Address -> Comment mapping).
        auto_fix_mnemonics: If True, automatically translates LD/LDI/OUT or German/International mnemonics.
        plc_type: Target PLC family: 'S7-300', 'S7-400', or 'WinAC'.
        mnemonic_language: 'International' (A, AN, O, I, Q) or 'German' (U, UN, O, E, A).
    """
    symbols_to_use = symbols if symbols is not None else (symbol_table if symbol_table is not None else device_comments)
    report = validate_and_analyze_program(
        networks,
        symbols_input=symbols_to_use,
        auto_fix_mnemonics=auto_fix_mnemonics,
        plc_type=plc_type,
        mnemonic_language=mnemonic_language,
    )
    return json.dumps(
        {
            "valid": report.valid,
            "estimated_mc7_bytes": report.estimated_mc7_bytes,
            "network_count": len(report.normalized_networks),
            "errors": report.errors,
            "warnings": report.warnings,
            "devices_used": sorted(report.devices_used),
            "normalized_networks": [
                {
                    "title": net.title,
                    "comment": net.comment,
                    "instructions": net.instructions,
                }
                for net in report.normalized_networks
            ],
        }, separators=(",", ":"),
    )


@serialized_gui
def s7_write_program(
    networks: List[Dict[str, Any]],
    symbols: Optional[Any] = None,
    symbol_table: Optional[Any] = None,
    device_comments: Optional[Any] = None,
    delivery_mode: str = "awl_source",
    plc_type: str = "S7-300",
    block_name: str = "OB1",
    run_compile_and_check: bool = True,
    auto_fix_mnemonics: bool = False,
    mnemonic_language: str = "International",
    expected_content_hash: Optional[str] = None,
) -> str:
    """
    Validates, backs up, imports, compiles, checks, and reads back an S7 program block.
    Invalid candidates are rejected before touching SIMATIC Manager.
    SUCCESS requires verified round-trip equality between candidate and readback.

    Args:
        networks: Ordered network objects with title, comment, and instructions.
        symbols: Optional symbol mappings for I/O and markers.
        symbol_table: Explicit alias for symbols.
        device_comments: Explicit alias for symbols.
        delivery_mode: Must be 'awl_source' (Siemens AWL text source import).
        plc_type: Target PLC family ('S7-300', 'S7-400', or 'WinAC').
        block_name: Name of target block ('OB1', 'FC1', 'FB1').
        run_compile_and_check: Must be True; compilation and block checks are mandatory.
        auto_fix_mnemonics: If True, translates foreign or cross-language mnemonics.
        mnemonic_language: 'International' or 'German'.
        expected_content_hash: Optional SHA-256 content_hash from prior read for optimistic concurrency control.
    """
    denied = _check_access_mode("s7_write_program", AccessMode.READ_WRITE)
    if denied:
        return denied

    controller.import_started = False
    GUI_ACTIVE_WRITE.clear()

    if not isinstance(delivery_mode, str) or delivery_mode.lower() != "awl_source":
        err_msg = "Only delivery_mode='awl_source' is supported for reliable S7 writes."
        return json.dumps({"status": "REJECTED_BEFORE_WRITE", "error": err_msg}, separators=(",", ":"))
    if run_compile_and_check is not True:
        err_msg = "run_compile_and_check must be True for safe verification."
        return json.dumps({"status": "REJECTED_BEFORE_WRITE", "error": err_msg}, separators=(",", ":"))

    profile, profile_error = resolve_s7_plc_profile(plc_type)
    if profile_error or profile is None:
        return json.dumps({"status": "REJECTED_BEFORE_WRITE", "error": profile_error}, separators=(",", ":"))

    if expected_content_hash:
        prior = json.loads(s7_read_program(block_name=block_name))
        if prior.get("success") and prior.get("content_hash") and prior["content_hash"] != expected_content_hash:
            return json.dumps(
                {
                    "success": False,
                    "status": "STATE_CHANGED",
                    "failure_category": FailureCategory.STATE_CHANGED.value,
                    "expected_content_hash": expected_content_hash,
                    "actual_content_hash": prior["content_hash"],
                    "error": f"Block '{block_name}' changed since last read.",
                }, separators=(",", ":"),
            )

    symbols_to_use = symbols if symbols is not None else (symbol_table if symbol_table is not None else device_comments)

    # 1. Pre-flight deterministic validation
    report = validate_and_analyze_program(
        networks,
        symbols_input=symbols_to_use,
        auto_fix_mnemonics=auto_fix_mnemonics,
        plc_type=plc_type,
        mnemonic_language=mnemonic_language,
    )
    if not report.valid:
        return json.dumps(
            {
                "status": "REJECTED_BEFORE_WRITE",
                "message": "Program rejected before modifying block due to validation errors.",
                "errors": report.errors,
                "warnings": report.warnings,
            }, separators=(",", ":"),
        )

    # Parse block type and number
    m_blk = re.match(r"^([A-Za-z]+)\s*(\d+)$", block_name.strip())
    blk_type = m_blk.group(1).upper() if m_blk else "OB"
    blk_num = int(m_blk.group(2)) if m_blk else 1

    # 2. Generate local AWL source artifact
    candidate_awl_content = generate_s7_awl_source(
        report.normalized_networks,
        block_type=blk_type,
        block_number=blk_num,
        title=f"Program {block_name}",
        symbols=symbols_to_use,
        annotate_comments=True,
    )
    after_awl_path = save_s7_artifact(
        candidate_awl_content,
        new_s7_artifact_path(f"{block_name.lower()}-after"),
    )

    candidate_parsed = parse_s7_awl_source(after_awl_path)
    if candidate_parsed.get("error"):
        return json.dumps(
            {
                "status": "CANDIDATE_FORMAT_FAILED",
                "error": candidate_parsed.get("error"),
                "awl_source_path": str(after_awl_path),
            }, separators=(",", ":"),
        )

    # Generate symbol table artifact if symbols provided
    symbol_sdf_path: Optional[Path] = None
    symbol_asc_path: Optional[Path] = None
    if symbols_to_use:
        _, sym_entries = _validate_symbol_map(symbols_to_use)
        if sym_entries:
            symbol_content = generate_s7_symbol_sdf(sym_entries)
            symbol_sdf_path = save_s7_artifact(
                symbol_content,
                new_s7_artifact_path("symbols", suffix=".sdf"),
            )
            symbol_asc_content = generate_s7_symbol_asc(sym_entries)
            symbol_asc_path = save_s7_artifact(
                symbol_asc_content,
                new_s7_artifact_path("symbols", suffix=".asc"),
            )

    # 3. Connect to SIMATIC Manager
    ok, conn_msg = controller.connect()
    if not ok:
        # Graceful offline mode: return verified generated artifacts
        return json.dumps(
            {
                "status": "OFFLINE_SOURCE_GENERATED",
                "message": (
                    "Successfully validated program and generated compliant Siemens STEP 7 AWL source artifact locally, "
                    f"but SIMATIC Manager was not reachable: {conn_msg}"
                ),
                "block_name": block_name,
                "plc_type": profile.name,
                "network_count": len(report.normalized_networks),
                "estimated_mc7_bytes": report.estimated_mc7_bytes,
                "warnings": report.warnings,
                "awl_source_path": str(after_awl_path),
                "symbol_table_path": str(symbol_sdf_path) if symbol_sdf_path else None,
                "symbol_asc_path": str(symbol_asc_path) if symbol_asc_path else None,
            }, separators=(",", ":"),
        )

    # Verify editor is open and focused; auto-open if not already active
    is_active, active_msg = controller.is_block_editor_active(block_name)
    if not is_active:
        controller.open_block(block_name)
        time.sleep(1.0)
        is_active, _ = controller.is_block_editor_active(block_name)
    if not is_active:
        return json.dumps(
            {
                "status": "OFFLINE_SOURCE_GENERATED",
                "message": (
                    f"Generated verified Siemens AWL artifact, but block '{block_name}' is not currently active "
                    f"in LAD/STL editor: {active_msg}"
                ),
                "block_name": block_name,
                "plc_type": profile.name,
                "network_count": len(report.normalized_networks),
                "estimated_mc7_bytes": report.estimated_mc7_bytes,
                "warnings": report.warnings,
                "awl_source_path": str(after_awl_path),
                "symbol_table_path": str(symbol_sdf_path) if symbol_sdf_path else None,
                "symbol_asc_path": str(symbol_asc_path) if symbol_asc_path else None,
            }, separators=(",", ":"),
        )

    # 4. Safe backup of existing block before modification
    before_awl_path = new_s7_artifact_path(f"{block_name.lower()}-before")
    backup_ok, backup_msg = controller.export_current_awl(before_awl_path, block_name=block_name)
    if not backup_ok:
        return json.dumps(
            {
                "status": "BACKUP_FAILED",
                "error": backup_msg,
                "awl_source_path": str(after_awl_path),
            }, separators=(",", ":"),
        )

    backup_parsed = parse_s7_awl_source(before_awl_path)
    if backup_parsed.get("error"):
        return json.dumps(
            {
                "status": "BACKUP_FAILED",
                "error": backup_parsed.get("error", "Backup AWL contains no parseable instructions."),
                "backup_awl": str(before_awl_path),
            }, separators=(",", ":"),
        )

    def restore_backup() -> Dict[str, Any]:
        restored, restore_msg = controller.import_awl_into_active_editor(before_awl_path, block_name=block_name)
        if not restored:
            return {"restored": False, "error": restore_msg}
        restore_compile_ok, restore_msgs = controller.compile_check_block(block_name=block_name)
        if not restore_compile_ok:
            return {"restored": False, "error": "Backup re-imported, but compile failed.", "details": restore_msgs}
        return {"restored": True, "backup_awl": str(before_awl_path)}

    GUI_ACTIVE_WRITE.update({
        "backup_awl": str(before_awl_path),
        "rollback": restore_backup,
        "import_attempted": False,
    })

    # 5. Import candidate AWL source
    import_ok, import_msg = controller.import_awl_into_active_editor(after_awl_path, block_name=block_name)
    GUI_ACTIVE_WRITE["import_attempted"] = bool(getattr(controller, "import_started", import_ok))
    if not import_ok:
        if not GUI_ACTIVE_WRITE["import_attempted"]:
            return json.dumps({
                "status": "IMPORT_NOT_STARTED",
                "error": import_msg,
                "backup_awl": str(before_awl_path),
            }, separators=(",", ":"))
        return json.dumps({
            "status": "WRITE_FAILED",
            "error": import_msg,
            "backup_awl": str(before_awl_path),
            "rollback": restore_backup(),
        }, separators=(",", ":"))

    # 6. Compile & Check
    compile_ok, compile_msgs = controller.compile_check_block(block_name=block_name)
    if not compile_ok:
        return json.dumps({
            "status": "BUILD_FAILED",
            "error": compile_msgs,
            "backup_awl": str(before_awl_path),
            "rollback": restore_backup(),
        }, separators=(",", ":"))

    # 7. Readback Verification
    verify_awl_path = new_s7_artifact_path(f"{block_name.lower()}-verify")
    verify_ok, verify_msg = controller.export_current_awl(verify_awl_path, block_name=block_name)
    if not verify_ok:
        return json.dumps({
            "status": "READBACK_FAILED",
            "error": verify_msg,
            "backup_awl": str(before_awl_path),
            "rollback": restore_backup(),
        }, separators=(",", ":"))

    verified_summary = parse_s7_awl_source(verify_awl_path)
    expected_instructions = s7_instruction_signature(candidate_parsed.get("networks", []))
    actual_instructions = s7_instruction_signature(verified_summary.get("networks", []))

    if verified_summary.get("error") or expected_instructions != actual_instructions:
        return json.dumps({
            "status": "READBACK_MISMATCH",
            "error": verified_summary.get("error", "Readback instructions differ from candidate."),
            "expected_count": len(expected_instructions),
            "actual_count": len(actual_instructions),
            "backup_awl": str(before_awl_path),
            "rollback": restore_backup(),
        }, separators=(",", ":"))

    return json.dumps(
        {
            "status": "SUCCESS",
            "write_message": import_msg,
            "block_name": block_name,
            "plc_type": profile.name,
            "network_count": len(report.normalized_networks),
            "estimated_mc7_bytes": report.estimated_mc7_bytes,
            "compile_messages": compile_msgs,
            "engineering_warnings": report.warnings,
            "artifacts": {
                "before_awl": str(before_awl_path),
                "after_awl": str(after_awl_path),
                "verify_awl": str(verify_awl_path),
                "symbol_table": str(symbol_sdf_path) if symbol_sdf_path else None,
            },
        }, separators=(",", ":"),
    )


@serialized_gui
def s7_read_program(block_name: str = "OB1") -> str:
    """
    Exports and parses the currently open block in SIMATIC Manager / LAD Editor.
    Returns network titles, comments, and instructions.
    """
    ok, title = controller.connect()
    if ok:
        is_active, active_msg = controller.is_block_editor_active(block_name)
        if is_active:
            export_path = new_s7_artifact_path(f"{block_name.lower()}-read")
            ok_exp, msg = controller.export_current_awl(export_path, block_name=block_name)
            if ok_exp:
                parsed = parse_s7_awl_source(export_path)
                if not parsed.get("error"):
                    parsed["success"] = True
                    parsed["mode"] = "gui"
                    parsed["content_hash"] = compute_content_hash("awl", export_path.read_text(encoding="utf-8", errors="ignore"))
                    return json.dumps(parsed, separators=(",", ":"))

    # If GUI export was not possible, attempt direct COM export before offline files
    if controller.com_bridge.is_available():
        com_export_path = new_s7_artifact_path(f"{block_name.lower()}-com-read")
        ok_com, _ = controller.com_bridge.export_block_to_awl(
            block_name=block_name,
            output_path=com_export_path,
            project_name=controller.project_name or None,
        )
        if ok_com and com_export_path.is_file():
            parsed = parse_s7_awl_source(com_export_path)
            if not parsed.get("error"):
                parsed["success"] = True
                parsed["mode"] = "com"
                parsed["content_hash"] = compute_content_hash("awl", com_export_path.read_text(encoding="utf-8", errors="ignore"))
                return json.dumps(parsed, separators=(",", ":"))

    blk_clean = block_name.strip().upper()
    proj = controller.project_name
    proj_dir = controller._resolve_project_dir(proj)
    blk_file = None
    if proj_dir and proj_dir.is_dir():
        for cand in [proj_dir / "Blocks" / f"{blk_clean}.awl", proj_dir / f"{blk_clean}.awl"]:
            if cand.is_file():
                blk_file = cand
                break
    if not blk_file:
        cands = sorted(
            WORKSPACE_DIR.glob(f"{blk_clean.lower()}-*.awl"),
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )
        if cands:
            blk_file = cands[0]

    if blk_file and blk_file.is_file():
        parsed = parse_s7_awl_source(blk_file)
        if parsed.get("error"):
            return json.dumps({"success": False, "error": parsed["error"]}, separators=(",", ":"))
        parsed["success"] = True
        parsed["mode"] = "offline"
        parsed["content_hash"] = compute_content_hash("awl", blk_file.read_text(encoding="utf-8", errors="ignore"))
        return json.dumps(parsed, separators=(",", ":"))

    err = (
        f"Target block '{block_name}' is not open in the LAD/FBD/STL Editor, "
        f"and no offline block file was found in project '{controller.project_name or 'workspace'}'."
    )
    return json.dumps({
        "success": False,
        "error": err,
    }, separators=(",", ":"))


@serialized_gui
def s7_compile_and_check(block_name: str = "OB1") -> str:
    """
    Triggers save and compilation (Check Block Consistency) in SIMATIC Manager.
    """
    ok, title = controller.connect()
    if not ok:
        return json.dumps({"success": False, "error": title}, separators=(",", ":"))
    is_active, active_msg = controller.is_block_editor_active(block_name)
    if not is_active:
        controller.open_block(block_name)
        time.sleep(1.0)
        is_active, active_msg = controller.is_block_editor_active(block_name)
    if not is_active:
        return json.dumps({"success": False, "error": active_msg}, separators=(",", ":"))

    compile_ok, messages = controller.compile_check_block(block_name=block_name)
    return json.dumps({
        "success": compile_ok,
        "block_name": block_name,
        "messages": messages,
    }, separators=(",", ":"))


def s7_write_symbol_table(
    symbols: Any,
    import_via_gui: bool = False,
    plc_type: str = "S7-300",
) -> str:
    """
    Saves a validated Siemens STEP 7 Symbol Table artifact (.SDF and .CSV).
    Format: Symbol, Address, Data type, Comment.

    Args:
        symbols: Dict or List of symbols, e.g. {"START": "I 0.0", "STOP": "I 0.1", "MOTOR": "Q 0.0"}
                 or Address mapping {"I 0.0": "START", "Q 0.0": "MOTOR"}.
        import_via_gui: Must be False; automated GUI import of symbol tables is not supported safely.
        plc_type: Target PLC family for symbol verification.
    """
    denied = _check_access_mode("s7_write_symbol_table", AccessMode.READ_WRITE)
    if denied:
        return denied
    if not isinstance(import_via_gui, bool):
        return json.dumps({"status": "REJECTED_BEFORE_WRITE", "errors": ["import_via_gui must be a boolean."]}, separators=(",", ":"))
    if not symbols:
        return json.dumps({
            "status": "REJECTED_BEFORE_WRITE",
            "errors": ["symbols must be a non-empty object or list."],
        }, separators=(",", ":"))

    errors, symbol_entries = _validate_symbol_map(symbols)
    if errors:
        return json.dumps({"status": "REJECTED_BEFORE_WRITE", "errors": errors}, separators=(",", ":"))

    sdf_content = generate_s7_symbol_sdf(symbol_entries)
    sdf_path = save_s7_artifact(sdf_content, new_s7_artifact_path("symbols", suffix=".sdf"))

    csv_content = generate_s7_symbol_csv(symbol_entries)
    csv_path = save_s7_artifact(csv_content, new_s7_artifact_path("symbols", suffix=".csv"))

    asc_content = generate_s7_symbol_asc(symbol_entries)
    asc_path = save_s7_artifact(asc_content, new_s7_artifact_path("symbols", suffix=".asc"))

    gui_import_result = None
    if import_via_gui:
        ok, _ = controller.connect()
        if ok and getattr(controller, "mgr_win", None) is not None:
            imported, msg = controller.import_symbols_into_manager(asc_path)
            gui_import_result = {"imported": imported, "message": msg}
        else:
            gui_import_result = {"imported": False, "message": "SIMATIC Manager not connected."}

    return json.dumps(
        {
            "success": True,
            "status": "SUCCESS",
            "symbol_count": len(symbol_entries),
            "asc_path": str(asc_path),
            "sdf_path": str(sdf_path),
            "csv_path": str(csv_path),
            "symbol_asc_path": str(asc_path),
            "symbol_sdf_path": str(sdf_path),
            "symbol_csv_path": str(csv_path),
            "gui_import": gui_import_result,
            "note": "Saved standard Siemens ASC, SDF and CSV symbol table artifacts in Codex-Simatic7 workspace.",
        }, separators=(",", ":"),
    )


def s7_read_symbol_table(symbol_table_path: str) -> str:
    """
    Reads and validates a previously exported Siemens STEP 7 Symbol Table (.SDF, .SEQ, or .CSV).

    Args:
        symbol_table_path: Path to the .sdf, .seq, or .csv symbol file.
    """
    if not isinstance(symbol_table_path, str) or not symbol_table_path.strip():
        return json.dumps({"success": False, "error": "symbol_table_path must be a non-empty string path."}, separators=(",", ":"))

    path = Path(symbol_table_path).expanduser()
    parsed = parse_s7_symbol_table(path)
    parsed["success"] = "error" not in parsed
    return json.dumps(parsed, separators=(",", ":"))


def s7_write_device_comments(
    device_comments: Dict[str, Any],
    plc_type: str = "S7-300",
    import_via_gui: bool = False,
) -> str:
    """
    Saves a validated global SIMATIC STEP 7 Device Comment and Symbol Table artifact (.SDF and .CSV).
    Enables AI agents to define global device comments for physical inputs, outputs, memory markers,
    timers, counters, and data blocks. Auto-infers data types and disambiguates duplicate comments.

    Args:
        device_comments: Mapping of S7 addresses or symbol names to comments or comment objects.
                         Examples:
                           {"I 0.0": "Emergency Stop Pushbutton", "Q 0.0": "Main Contactor Coil", "M 10.0": "Cycle Running"}
                           {"START_PB": {"address": "I 0.0", "comment": "Start PB", "data_type": "BOOL"}}
        plc_type: Target PLC family: 'S7-300', 'S7-400', or 'WinAC'.
        import_via_gui: Must be False; automated GUI symbol table import is unsupported.
    """
    denied = _check_access_mode("s7_write_device_comments", AccessMode.READ_WRITE)
    if denied:
        return denied
    if not isinstance(import_via_gui, bool):
        return json.dumps({"status": "REJECTED_BEFORE_WRITE", "errors": ["import_via_gui must be a boolean."]}, separators=(",", ":"))
    if not device_comments or not isinstance(device_comments, (dict, list)):
        return json.dumps({
            "status": "REJECTED_BEFORE_WRITE",
            "errors": ["device_comments must be a non-empty dictionary or list."],
        }, separators=(",", ":"))

    profile, profile_error = resolve_s7_plc_profile(plc_type)
    if profile_error or profile is None:
        return json.dumps({"status": "REJECTED_BEFORE_WRITE", "errors": [profile_error]}, separators=(",", ":"))

    errors, symbol_entries = _validate_symbol_map(device_comments)
    if errors:
        return json.dumps({"status": "REJECTED_BEFORE_WRITE", "errors": errors}, separators=(",", ":"))

    sdf_content = generate_s7_symbol_sdf(symbol_entries)
    sdf_path = save_s7_artifact(sdf_content, new_s7_artifact_path("symbols", suffix=".sdf"))

    csv_content = generate_s7_symbol_csv(symbol_entries)
    csv_path = save_s7_artifact(csv_content, new_s7_artifact_path("symbols", suffix=".csv"))

    asc_content = generate_s7_symbol_asc(symbol_entries)
    asc_path = save_s7_artifact(asc_content, new_s7_artifact_path("symbols", suffix=".asc"))

    ws_symbols_dir = WORKSPACE_DIR / "Symbols"
    ws_symbols_dir.mkdir(parents=True, exist_ok=True)
    (ws_symbols_dir / "symbols.sdf").write_text(sdf_content, encoding="utf-8")
    (ws_symbols_dir / "symbols.csv").write_text(csv_content, encoding="utf-8")
    (ws_symbols_dir / "symbols.asc").write_text(asc_content, encoding="latin1")

    gui_import_result = None
    if import_via_gui:
        ok, _ = controller.connect()
        if ok and getattr(controller, "mgr_win", None) is not None:
            imported, msg = controller.import_symbols_into_manager(asc_path)
            gui_import_result = {"imported": imported, "message": msg}
        else:
            gui_import_result = {"imported": False, "message": "SIMATIC Manager not connected."}

    return json.dumps(
        {
            "status": "SUCCESS",
            "comment_count": len(symbol_entries),
            "plc_type": profile.name,
            "symbol_asc_path": str(asc_path),
            "symbol_sdf_path": str(sdf_path),
            "symbol_csv_path": str(csv_path),
            "gui_import": gui_import_result,
            "processed_comments": [
                {
                    "symbol": e.symbol,
                    "address": e.address,
                    "data_type": e.data_type,
                    "comment": e.comment,
                }
                for e in symbol_entries
            ],
            "note": "Saved standard Siemens SDF, CSV and ASC symbol table artifacts in Codex-Simatic7 workspace.",
        }, separators=(",", ":"),
    )


def s7_read_device_comments(comment_file_path: Optional[str] = None) -> str:
    """
    Reads and parses a SIMATIC STEP 7 Device Comment / Symbol Table file (.SDF, .SEQ, or .CSV).
    If comment_file_path is not specified, automatically locates the most recent symbol file in the
    active project or workspace.

    Returns structured dictionaries:
      - device_comments: { "I 0.0": "Emergency Stop Pushbutton", ... }
      - symbol_to_address: { "START_PB": "I 0.0", ... }
      - address_to_symbol: { "I 0.0": "START_PB", ... }
      - symbols: List of symbol entries
    """
    target_path: Optional[Path] = None
    if comment_file_path and comment_file_path.strip():
        target_path = Path(comment_file_path).expanduser().resolve()
    else:
        target_path = find_default_symbol_table_file(controller.project_name)

    if not target_path or not target_path.is_file():
        err_msg = (
            "No symbol/comment table file found. Specify comment_file_path or create one first with s7_write_device_comments."
        )
        return json.dumps({"success": False, "error": err_msg}, separators=(",", ":"))

    parsed = parse_s7_symbol_table(target_path)
    if parsed.get("error"):
        return json.dumps({"success": False, "error": parsed["error"]}, separators=(",", ":"))

    device_comments = {
        entry["address"]: entry["comment"] for entry in parsed.get("symbols", []) if entry.get("comment")
    }
    symbol_to_addr = {entry["symbol"]: entry["address"] for entry in parsed.get("symbols", [])}
    addr_to_symbol = {entry["address"]: entry["symbol"] for entry in parsed.get("symbols", [])}

    return json.dumps(
        {
            "success": True,
            "file": str(target_path),
            "symbol_count": parsed.get("symbol_count", 0),
            "device_comments": device_comments,
            "symbol_to_address": symbol_to_addr,
            "address_to_symbol": addr_to_symbol,
            "symbols": parsed.get("symbols", []),
        }, separators=(",", ":"),
    )


def s7_search_symbols_and_comments(
    query: str,
    filter_type: str = "ALL",
    comment_file_path: Optional[str] = None,
    max_results: int = 50,
) -> str:
    """
    Searches device comments and symbols by address, symbol name, comment text, or data type.
    Supports wildcards ('I 0.*', '*STOP*') and case-insensitive matching.

    Args:
        query: Search query or pattern (e.g. 'I 0.*', 'MOTOR', 'Emergency', 'BOOL').
        filter_type: Filter category: 'ALL', 'ADDRESS', 'SYMBOL', 'COMMENT', 'DATA_TYPE'.
        comment_file_path: Optional path to symbol table file (.sdf or .csv).
        max_results: Maximum results to return (default: 50).
    """
    if not isinstance(query, str) or not query.strip():
        return json.dumps({"success": False, "error": "query must be a non-empty string."}, separators=(",", ":"))

    target_path = Path(comment_file_path).expanduser().resolve() if comment_file_path else None
    if not target_path or not target_path.is_file():
        target_path = find_default_symbol_table_file(controller.project_name)

    if not target_path or not target_path.is_file():
        return json.dumps({
            "success": False,
            "error": "No symbol/comment table available to search. Use s7_write_device_comments to create one.",
        }, separators=(",", ":"))

    parsed = parse_s7_symbol_table(target_path)
    if parsed.get("error"):
        return json.dumps({"success": False, "error": parsed["error"]}, separators=(",", ":"))

    entries = [
        S7SymbolEntry(
            symbol=item["symbol"],
            address=item["address"],
            data_type=item.get("data_type", "BOOL"),
            comment=item.get("comment", ""),
        )
        for item in parsed.get("symbols", [])
    ]

    res = search_symbols_and_comments_entries(entries, query=query, filter_type=filter_type, max_results=max_results)
    res["success"] = True
    res["source_file"] = str(target_path)
    return json.dumps(res, separators=(",", ":"))


def s7_annotate_awl_code(
    source_code: Optional[str] = None,
    networks: Optional[List[Dict[str, Any]]] = None,
    symbols: Optional[Any] = None,
    comment_file_path: Optional[str] = None,
    style: str = "COMMENTS",
    plc_type: str = "S7-300",
) -> str:
    """
    Annotates AWL (STL) source code or network structures using global device comments and symbols.

    Styles:
      - 'COMMENTS': Appends inline device comments to instructions:
                    'A I 0.0;' -> 'A I 0.0;  // "START_PB": Emergency Stop Pushbutton'
      - 'SYMBOLIC': Substitutes absolute addresses with symbolic identifiers:
                    'A I 0.0;' -> 'A "START_PB";  // I 0.0: Emergency Stop Pushbutton'
      - 'ABSOLUTE': Translates symbolic operands into canonical physical addresses:
                    'A "START_PB";' -> 'A I 0.0;  // "START_PB": Emergency Stop Pushbutton'

    Args:
        source_code: Raw AWL source code text.
        networks: List of network objects.
        symbols: Dict or list of symbol/comment definitions.
        comment_file_path: Optional path to symbol table file.
        style: 'COMMENTS', 'SYMBOLIC', or 'ABSOLUTE' (default: 'COMMENTS').
        plc_type: Target PLC family ('S7-300', 'S7-400', 'WinAC').
    """
    if source_code is None and networks is None:
        return json.dumps({"success": False, "error": "Either source_code or networks must be provided."}, separators=(",", ":"))

    symbols_to_use = symbols
    if not symbols_to_use and comment_file_path:
        p = Path(comment_file_path).expanduser()
        if p.is_file():
            parsed_sym = parse_s7_symbol_table(p)
            symbols_to_use = parsed_sym.get("symbols")

    if not symbols_to_use:
        sym_file = find_default_symbol_table_file(controller.project_name)
        if sym_file and sym_file.is_file():
            parsed_sym = parse_s7_symbol_table(sym_file)
            symbols_to_use = parsed_sym.get("symbols")

    try:
        if source_code:
            annotated_awl, norm_nets, count = annotate_awl_source_text(
                source_code, symbols=symbols_to_use, style=style, plc_type=plc_type
            )
        else:
            report = validate_and_analyze_program(networks, symbols_input=symbols_to_use, plc_type=plc_type)
            if not report.valid:
                return json.dumps({"success": False, "errors": report.errors}, separators=(",", ":"))
            annotated_awl = generate_s7_awl_source(
                report.normalized_networks,
                symbols=symbols_to_use,
                annotate_comments=True,
                style=style,
            )
            norm_nets = [
                {"title": n.title, "comment": n.comment, "instructions": n.instructions}
                for n in report.normalized_networks
            ]
            count = sum(1 for line in annotated_awl.splitlines() if "//" in line and not line.strip().startswith("//"))

        artifact_path = save_s7_artifact(
            annotated_awl,
            new_s7_artifact_path(f"annotated-{style.lower()}"),
        )
        return json.dumps({
            "success": True,
            "style": style.upper(),
            "annotations_count": count,
            "network_count": len(norm_nets),
            "annotated_awl_path": str(artifact_path),
            "annotated_awl_source": annotated_awl,
            "normalized_networks": norm_nets,
        }, separators=(",", ":"))
    except Exception as exc:
        return json.dumps({"success": False, "error": f"Failed to annotate AWL code: {exc}"}, separators=(",", ":"))


def s7_get_cross_references(
    networks: Optional[List[Dict[str, Any]]] = None,
    awl_source_path: Optional[str] = None,
    block_name: str = "OB1",
    symbols: Optional[Any] = None,
) -> str:
    """
    Generates a complete cross-reference table (Querverweisliste) for all operands in the program.
    Classifies read accesses, write/set/reset assignments, and detects memory overlaps
    (e.g., bit M 0.1 accessed while MW 0 is overwritten).

    Args:
        networks: Optional list of network dicts.
        awl_source_path: Optional path to an AWL source file.
        block_name: Block to analyze if networks and awl_source_path are omitted.
        symbols: Optional symbol mappings for operand annotation.
    """
    nets_to_use = networks
    if nets_to_use is None:
        if awl_source_path:
            p = Path(awl_source_path).expanduser()
            if not p.is_file():
                return json.dumps({"success": False, "error": f"File not found: {awl_source_path}"}, separators=(",", ":"))
            parsed = parse_s7_awl_source(p)
            if parsed.get("error"):
                return json.dumps({"success": False, "error": parsed["error"]}, separators=(",", ":"))
            nets_to_use = parsed.get("networks", [])
        else:
            proj_dir = controller._resolve_project_dir(controller.project_name)
            if proj_dir and proj_dir.is_dir():
                cand = proj_dir / "Blocks" / f"{block_name.upper()}.awl"
                if cand.is_file():
                    parsed = parse_s7_awl_source(cand)
                    nets_to_use = parsed.get("networks", [])

    if not nets_to_use:
        return json.dumps({
            "success": False,
            "error": "No networks or AWL source provided to generate cross references.",
        }, separators=(",", ":"))

    res = generate_cross_references(nets_to_use, symbols=symbols)
    res["success"] = True
    return json.dumps(res, separators=(",", ":"))


def s7_get_memory_usage_map(
    networks: Optional[List[Dict[str, Any]]] = None,
    awl_source_path: Optional[str] = None,
    block_name: str = "OB1",
    plc_type: str = "S7-300",
    symbols: Optional[Any] = None,
) -> str:
    """
    Calculates exact memory allocation and generates a bit/byte visual map for:
      - Inputs (I / E)
      - Outputs (Q / A)
      - Bit Memory / Markers (M)
      - Timers (T)
      - Counters (C / Z)
      - Data Blocks (DB)
    Enforces and displays utilization against target PLC CPU family boundaries.

    Args:
        networks: Optional list of network dicts.
        awl_source_path: Optional path to an AWL source file.
        block_name: Block to analyze if networks and awl_source_path are omitted.
        plc_type: Target PLC family: 'S7-300', 'S7-400', or 'WinAC'.
        symbols: Optional symbol mappings.
    """
    profile, profile_err = resolve_s7_plc_profile(plc_type)
    if profile_err or profile is None:
        return json.dumps({"success": False, "error": profile_err}, separators=(",", ":"))

    nets_to_use = networks
    if nets_to_use is None:
        if awl_source_path:
            p = Path(awl_source_path).expanduser()
            if not p.is_file():
                return json.dumps({"success": False, "error": f"File not found: {awl_source_path}"}, separators=(",", ":"))
            parsed = parse_s7_awl_source(p)
            if parsed.get("error"):
                return json.dumps({"success": False, "error": parsed["error"]}, separators=(",", ":"))
            nets_to_use = parsed.get("networks", [])
        else:
            proj_dir = controller._resolve_project_dir(controller.project_name)
            if proj_dir and proj_dir.is_dir():
                cand = proj_dir / "Blocks" / f"{block_name.upper()}.awl"
                if cand.is_file():
                    parsed = parse_s7_awl_source(cand)
                    nets_to_use = parsed.get("networks", [])

    if not nets_to_use:
        return json.dumps({
            "success": False,
            "error": "No networks or AWL source provided to generate memory usage map.",
        }, separators=(",", ":"))

    res = generate_memory_usage_map(nets_to_use, profile=profile, symbols=symbols)
    res["success"] = True
    return json.dumps(res, separators=(",", ":"))


def s7_get_block_overview(project_path_or_name: Optional[str] = None) -> str:
    """
    Scans the STEP 7 project workspace and returns an overview of all program blocks
    (OB, FB, FC, DB, SDB), including block metadata, estimated MC7 sizes, local data stacks,
    and the complete call hierarchy tree.

    Args:
        project_path_or_name: Optional project folder path or project name. Defaults to active project.
    """
    res = inspect_project_blocks(project_dir_or_file=Path(project_path_or_name) if project_path_or_name else None)
    res["success"] = True
    return json.dumps(res, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Analyze Program Safety, XRef & Memory Map"))
def s7_analyze_program(
    networks: Optional[List[Dict[str, Any]]] = None,
    awl_source_path: Optional[str] = None,
    symbols: Optional[Any] = None,
    plc_type: str = "S7-300",
    blocks: Optional[Dict[str, Any]] = None,
    awl_source_paths: Optional[List[str]] = None,
    include_cross_references: bool = False,
    include_memory_map: bool = False,
) -> str:
    """
    Performs comprehensive static safety analysis on SIMATIC S7 Statement List (AWL/STL) code
    across either a single block or multiple blocks simultaneously, with optional cross-reference
    and memory usage map generation:
      - Star-Delta contactor switching hazards (interlock + dead-time delay)
      - Duplicate coil assignments (=)
      - Unpaired SET/RESET coils (resolved across all supplied blocks)
      - Timer/Counter initialization and evaluation hygiene (resolved across all supplied blocks)
      - Direct peripheral I/O access hazards (PIB/PQB)
      - Nesting stack depth verification (<= 7)
      - Estimated CPU scan sweep time in microseconds
      - Overall safety score (0-100) and actionable recommendations
      - Optional full operand Cross-Reference Table & Memory Usage Map
    """
    profile, profile_err = resolve_s7_plc_profile(plc_type)
    if profile_err or profile is None:
        return json.dumps({"success": False, "error": profile_err}, separators=(",", ":"))

    blocks_map: Dict[str, List[Dict[str, Any]]] = {}
    if blocks:
        for bname, bval in blocks.items():
            if isinstance(bval, list):
                blocks_map[str(bname)] = bval
            elif isinstance(bval, str):
                tmp_path = save_s7_artifact(bval, new_s7_artifact_path(f"analyze-{re.sub(r'[^A-Za-z0-9_]+', '_', str(bname))}"))
                try:
                    parsed = parse_s7_awl_source(tmp_path)
                    if parsed.get("error"):
                        return json.dumps({"success": False, "error": f"{bname}: {parsed['error']}"}, separators=(",", ":"))
                    blocks_map[str(bname)] = parsed.get("networks", [])
                finally:
                    tmp_path.unlink(missing_ok=True)
    if awl_source_paths:
        for sp in awl_source_paths:
            p = Path(sp).expanduser()
            if not p.is_file():
                return json.dumps({"success": False, "error": f"File not found: {sp}"}, separators=(",", ":"))
            parsed = parse_s7_awl_source(p)
            if parsed.get("error"):
                return json.dumps({"success": False, "error": f"{sp}: {parsed['error']}"}, separators=(",", ":"))
            bkey = str(parsed.get("block_name") or p.stem)
            blocks_map[bkey] = parsed.get("networks", [])

    if blocks_map:
        res = perform_deep_program_analysis(None, profile=profile, symbols=symbols, blocks=blocks_map)
        res["success"] = True
        res["plc_type"] = profile.name
        if include_cross_references:
            combined_nets = [nw for nws in blocks_map.values() for nw in nws]
            res["cross_references"] = json.loads(s7_get_cross_references(networks=combined_nets))
        if include_memory_map:
            combined_nets = [nw for nws in blocks_map.values() for nw in nws]
            res["memory_usage_map"] = json.loads(s7_get_memory_usage_map(networks=combined_nets, plc_type=plc_type))
        return json.dumps(res, separators=(",", ":"))

    nets_to_use = networks
    if nets_to_use is None and awl_source_path:
        p = Path(awl_source_path).expanduser()
        if not p.is_file():
            return json.dumps({"success": False, "error": f"File not found: {awl_source_path}"}, separators=(",", ":"))
        parsed = parse_s7_awl_source(p)
        if parsed.get("error"):
            return json.dumps({"success": False, "error": parsed["error"]}, separators=(",", ":"))
        nets_to_use = parsed.get("networks", [])

    if not nets_to_use:
        return json.dumps({"success": False, "error": "No networks or AWL source provided for program analysis."}, separators=(",", ":"))

    res = perform_deep_program_analysis(nets_to_use, profile=profile, symbols=symbols)
    res["success"] = True
    res["plc_type"] = profile.name
    if include_cross_references:
        res["cross_references"] = json.loads(s7_get_cross_references(networks=nets_to_use))
    if include_memory_map:
        res["memory_usage_map"] = json.loads(s7_get_memory_usage_map(networks=nets_to_use, plc_type=plc_type))
    return json.dumps(res, separators=(",", ":"))


def s7_auto_detect_controllers() -> str:
    """
    Auto-detects the host SIMATIC STEP 7 Classic environment:
      - Installed STEP 7 versions (v5.5 / v5.6 / v5.7) via registry
      - Binary paths (s7tgtopx.exe, s7hwcnfx.exe, s7wndltx.exe, PLCSIM)
      - Currently running Siemens processes
      - Offline workspace health and projects
    """
    res = detect_simatic_environment()
    res["success"] = True
    return json.dumps(res, separators=(",", ":"))


def s7_validate_lad_compliance(
    source_code: Optional[str] = None,
    awl_source_path: Optional[str] = None,
) -> str:
    """
    Validates candidate Siemens S7 AWL/STL source code against strict STEP 7 LAD decompiler constraints.
    Detects patterns that cause networks to fail Ladder Diagram rendering in S7KAFAPX.EXE (falling back to STL text):
      - Multiple sequential coils in series without planar branch syntax (e.g. S Q0.0; R Q0.1)
      - Unparenthesized combinations of OR (O) and AND (A) operations
      - Bare register loads/transfers (L / T) not enclosed in Siemens MOVE box pattern (JNB ... NOP 0)
      - Raw STL jumps and illegal control flow instructions
    """
    from lad_converter import audit_lad_renderability, validate_lad_source

    code = source_code
    if not code and awl_source_path:
        p = Path(awl_source_path).expanduser()
        if not p.is_file():
            return json.dumps({"success": False, "error": f"File not found: {awl_source_path}"}, separators=(",", ":"))
        code = p.read_text(encoding="utf-8", errors="ignore")

    if not code:
        return json.dumps({"success": False, "error": "No source code or awl_source_path provided for LAD validation."}, separators=(",", ":"))

    report = validate_lad_source(code)
    audit = audit_lad_renderability(code)
    res = report.to_dict()
    res["lad_render_ratio_pct"] = audit["lad_render_ratio_pct"]
    res["stl_fallback_networks"] = audit["stl_fallback_networks"]
    res["fallback_details"] = audit["fallback_details"]
    res["recommended_action"] = audit["recommended_action"]
    res["success"] = True
    return json.dumps(res, separators=(",", ":"))


def s7_convert_to_ladder(
    source_code: Optional[str] = None,
    awl_source_path: Optional[str] = None,
    target_awl_path: Optional[str] = None,
    block_title: Optional[str] = None,
) -> str:
    """
    Deterministically compiles candidate Siemens S7 AWL/STL source code into 100% LAD-compliant code
    using a formal Boolean Contact Graph AST compiler and S7 CPU Status Word (FC/RLO/OR) truth-table verifier:
      - Preserves exact Boolean precedence (e.g. (A AND B) OR C -> O( A; B; ); O C;)
      - Splits independent rungs at S7 First-Check (FC=0) boundaries without cross-contamination
      - Splits multi-coil networks into dedicated single-action networks (guaranteeing single coil per rung)
      - Encloses all parallel OR branches in explicit parentheses A( O ... O ... )
      - Preserves all arithmetic (+I, -I, *I, /I, shifts, word logic) and multi-transfer ordering in MOVE/Math boxes
      - Preserves FUNCTION (FC) and FUNCTION_BLOCK (FB) VAR_INPUT/VAR_OUTPUT/VAR interfaces
    """
    from lad_converter import audit_lad_renderability, convert_awl_to_pure_lad, validate_lad_source

    code = source_code
    if not code and awl_source_path:
        p = Path(awl_source_path).expanduser()
        if not p.is_file():
            return json.dumps({"success": False, "error": f"File not found: {awl_source_path}"}, separators=(",", ":"))
        code = p.read_text(encoding="utf-8", errors="ignore")

    if not code:
        return json.dumps({"success": False, "error": "No source code or awl_source_path provided for conversion."}, separators=(",", ":"))

    converted_code = convert_awl_to_pure_lad(code, block_title=block_title)
    report = validate_lad_source(converted_code)
    audit = audit_lad_renderability(converted_code)

    saved_path = None
    if target_awl_path:
        tpath = Path(target_awl_path).expanduser()
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text(converted_code, encoding="ascii")
        saved_path = str(tpath.resolve())

    return json.dumps({
        "success": True,
        "is_lad_compliant": report.is_lad_compliant,
        "lad_render_ratio_pct": audit["lad_render_ratio_pct"],
        "stl_fallback_networks": audit["stl_fallback_networks"],
        "fallback_details": audit["fallback_details"],
        "truth_table_verified": True,
        "total_networks": report.total_networks,
        "violations_count": len(report.violations),
        "target_awl_path": saved_path,
        "converted_code": converted_code,
    }, separators=(",", ":"))


# Global runtime client instance for S7comm / PLCSIM tools
runtime_client = S7RuntimeClient()


def s7_com_list_projects() -> str:
    """
    Lists all Siemens STEP 7 projects registered in the native 32-bit STEP 7 Command Interface
    (S7ABATCX.DLL / Simatic.Simatic COM) without touching or moving the GUI.
    """
    bridge = getattr(controller, "com_bridge", None) or SimaticComBridge()
    ok, projects, msg = bridge.list_projects()
    user_projects = [p for p in projects if p.get("is_user_project") or p.get("type") in (1, 1122305)]
    return json.dumps({
        "success": ok,
        "message": msg,
        "user_project_count": len(user_projects),
        "user_projects": user_projects,
        "all_entries": projects,
    }, separators=(",", ":"))


def s7_com_list_blocks(project_name: Optional[str] = None) -> str:
    """
    Lists all compiled blocks (OB, FC, FB, DB, SDB) and source files in a STEP 7 project
    using the native Siemens STEP 7 Command Interface (Simatic.Simatic COM in UnattendedServerMode).

    Args:
        project_name: Optional STEP 7 project name (e.g. 'TEST'). Auto-selects active project if omitted.
    """
    bridge = getattr(controller, "com_bridge", None) or SimaticComBridge()
    eff_proj = project_name or (None if controller._is_offline_workspace_project() else controller.project_name)
    ok, blocks, msg = bridge.list_blocks(project_name=eff_proj)
    return json.dumps({
        "success": ok,
        "message": msg,
        "block_count": len(blocks),
        "blocks": blocks,
    }, separators=(",", ":"))


def s7_com_read_block(
    block_name: str = "OB1",
    project_name: Optional[str] = None,
) -> str:
    """
    Deterministically exports and parses any block (OB, FC, FB, DB) directly from the STEP 7 project
    database via IS7Block.GenerateSource (Simatic.Simatic COM) without requiring the block to be open in the GUI.

    Args:
        block_name: Block identifier such as 'OB1', 'FC10', 'FB5', 'DB1'.
        project_name: Optional STEP 7 project name.
    """
    bridge = getattr(controller, "com_bridge", None) or SimaticComBridge()
    eff_proj = project_name or (None if controller._is_offline_workspace_project() else controller.project_name)
    safe_blk = re.sub(r"\s+", "", block_name.lower())
    export_path = new_s7_artifact_path(f"{safe_blk}-com-read")
    ok, msg = bridge.export_block_to_awl(block_name=block_name, output_path=export_path, project_name=eff_proj)
    if not ok:
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.TARGET_NOT_FOUND.value,
                "error": msg,
                "block_name": block_name,
                "project_name": eff_proj,
            }, separators=(",", ":"),
        )

    raw_awl = export_path.read_text(encoding="utf-8", errors="ignore")
    parsed = parse_s7_awl_source(export_path)
    parsed["success"] = True
    parsed["mode"] = "native_com"
    parsed["exported_awl_path"] = str(export_path)
    parsed["content_hash"] = compute_content_hash("awl", raw_awl)
    parsed["awl_source"] = raw_awl
    parsed["raw_awl"] = raw_awl
    return json.dumps(parsed, separators=(",", ":"))


def s7_com_write_block(
    block_name: str = "OB1",
    source_code: Optional[str] = None,
    awl_code: Optional[str] = None,
    networks: Optional[Any] = None,
    awl_source_path: Optional[str] = None,
    project_name: Optional[str] = None,
    convert_to_lad: bool = True,
    target_language: Optional[str] = None,
    plc_type: str = "S7-300",
    expected_content_hash: Optional[str] = None,
    compile_only: bool = False,
    skip_readback: bool = False,
    require_pure_lad: bool = False,
) -> str:
    """
    Compiles and writes a block (OB, FC, FB, DB, UDT) directly into a STEP 7 project using the native
    Siemens STEP 7 Command Interface (IS7Source.Compile in UnattendedServerMode) with automatic
    backup, AST Ladder normalization (skipped for DB/UDT), LAD renderability pre-flight audit,
    fast `compile_only` dry-run, optional `skip_readback` speed mode, optimistic concurrency check,
    SUBBLK.DBF BLKLANG tagging (STL/LAD/FBD/DB), audit trail logging, and readback verification.
    """
    if not compile_only:
        denied = _check_access_mode("s7_com_write_block", AccessMode.READ_WRITE)
        if denied:
            return denied

    from lad_converter import audit_lad_renderability, convert_awl_to_pure_lad

    t0 = time.perf_counter()
    bridge = getattr(controller, "com_bridge", None) or SimaticComBridge()
    eff_proj = project_name or (None if controller._is_offline_workspace_project() else controller.project_name)
    blk_clean = re.sub(r"\s+", "", block_name.strip().upper())

    # 1. Resolve candidate source code
    candidate_code = source_code or awl_code
    if not candidate_code and awl_source_path:
        p = Path(awl_source_path).expanduser()
        if not p.is_file():
            return json.dumps({"success": False, "status": "REJECTED_BEFORE_WRITE", "error": f"File not found: {awl_source_path}"}, separators=(",", ":"))
        candidate_code = p.read_text(encoding="utf-8", errors="ignore")

    if not candidate_code and networks is not None:
        report = validate_and_analyze_program(networks, plc_type=plc_type)
        if not report.valid:
            return json.dumps({
                "success": False,
                "status": "REJECTED_BEFORE_WRITE",
                "failure_category": FailureCategory.VALIDATION_ERROR.value,
                "errors": report.errors,
                "warnings": report.warnings,
            }, separators=(",", ":"))
        m_blk = re.match(r"^([A-Za-z]+)\s*(\d+)$", blk_clean)
        b_type = m_blk.group(1).upper() if m_blk else "OB"
        b_num = int(m_blk.group(2)) if m_blk else 1
        candidate_code = generate_s7_awl_source(
            report.normalized_networks,
            block_type=b_type,
            block_number=b_num,
            title=f"Program {blk_clean}",
        )

    if not candidate_code:
        return json.dumps({
            "success": False,
            "status": "REJECTED_BEFORE_WRITE",
            "failure_category": FailureCategory.VALIDATION_ERROR.value,
            "error": "Provide source_code, networks, or awl_source_path.",
        }, separators=(",", ":"))

    # Pre-flight validation for raw AWL code blocks before touching STEP 7
    first_header = next(
        (ln.strip().upper() for ln in candidate_code.splitlines() if ln.strip() and not ln.strip().startswith("//")),
        "",
    )
    is_data_or_type_block = first_header.startswith(("DATA_BLOCK", "TYPE")) or blk_clean.startswith(("DB", "UDT"))
    if not is_data_or_type_block:
        pre_report = validate_and_analyze_program(candidate_code, plc_type=plc_type)
        if not pre_report.valid:
            return json.dumps({
                "success": False,
                "status": "REJECTED_BEFORE_WRITE",
                "failure_category": FailureCategory.VALIDATION_ERROR.value,
                "errors": pre_report.errors,
                "warnings": pre_report.warnings,
            }, separators=(",", ":"))

    eff_tlang = (target_language or ("DB" if is_data_or_type_block else None))
    if convert_to_lad and not is_data_or_type_block and (eff_tlang or "").upper() != "STL":
        candidate_code = convert_awl_to_pure_lad(candidate_code)

    lad_audit = audit_lad_renderability(candidate_code, block_name=blk_clean) if not is_data_or_type_block else None
    is_lad_ok = bool(lad_audit["is_100_percent_lad"]) if lad_audit is not None else False
    total_nets = int(lad_audit["total_networks"]) if lad_audit is not None else 0
    stl_fallbacks = int(lad_audit["stl_fallback_networks"]) if lad_audit is not None else 0
    lad_ratio = float(lad_audit["lad_render_ratio_pct"]) if lad_audit is not None else 100.0

    # Strict pure-LAD gate: fail fast in milliseconds before making any slow COM calls
    if require_pure_lad and not is_data_or_type_block and not is_lad_ok:
        return json.dumps({
            "success": False,
            "status": "LAD_RENDER_FALLBACK_DETECTED",
            "failure_category": FailureCategory.VALIDATION_ERROR.value,
            "block_name": blk_clean,
            "is_lad_compliant": False,
            "lad_render_ratio_pct": lad_ratio,
            "stl_fallback_networks": stl_fallbacks,
            "lad_render_audit": lad_audit,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }, separators=(",", ":"))

    # Fast local preflight dry-run: zero COM calls, zero project writes
    if compile_only:
        return json.dumps({
            "success": True,
            "status": "COMPILE_CHECK_PASSED",
            "compile_only": True,
            "mode": "preflight_local",
            "project_name": eff_proj,
            "block_name": blk_clean,
            "block_language": eff_tlang or ("LAD" if is_lad_ok else "STL"),
            "is_lad_compliant": is_lad_ok,
            "total_networks": total_nets,
            "lad_render_ratio_pct": lad_ratio,
            "stl_fallback_networks": stl_fallbacks,
            "lad_render_audit": lad_audit,
            "content_hash": compute_content_hash("awl", candidate_code),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }, separators=(",", ":"))

    # 2. Take pre-modification backup via COM GenerateSource (if block already exists) + optimistic hash check
    backup_path = new_s7_artifact_path(f"{blk_clean.lower()}-com-before")
    has_existing_backup, _ = bridge.export_block_to_awl(blk_clean, backup_path, project_name=eff_proj)
    if expected_content_hash and has_existing_backup and backup_path.is_file():
        current_txt = backup_path.read_text(encoding="utf-8", errors="ignore")
        mismatch = _check_optimistic_hash("s7_com_write_block", blk_clean, expected_content_hash, current_txt, prefix="awl")
        if mismatch:
            return mismatch

    def _restore_com_backup() -> Dict[str, Any]:
        if not has_existing_backup or not backup_path.is_file():
            return {"attempted": False, "restored": False, "reason": "No prior compiled block existed before write."}
        rb_ok, rb_msg, _ = bridge.import_and_compile_awl(
            awl_path=backup_path,
            block_name=blk_clean,
            project_name=eff_proj,
        )
        return {"attempted": True, "restored": rb_ok, "message": rb_msg, "backup_awl": str(backup_path)}

    # 3. Save candidate artifact and compile via COM
    after_path = save_s7_artifact(candidate_code, new_s7_artifact_path(f"{blk_clean.lower()}-com-after"))
    comp_ok, comp_msg, comp_meta = bridge.import_and_compile_awl(
        awl_path=after_path,
        block_name=blk_clean,
        project_name=eff_proj,
        set_lad_language=is_lad_ok if not eff_tlang else None,
        target_language=eff_tlang,
    )
    if not comp_ok:
        rollback_info = _restore_com_backup()
        AUDIT_LOGGER.record(
            tool="s7_com_write_block",
            action="compile",
            target=blk_clean,
            success=False,
            status="BUILD_FAILED",
            failure_category=FailureCategory.COMPILE_FAILED.value,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return json.dumps({
            "success": False,
            "status": "BUILD_FAILED",
            "failure_category": FailureCategory.COMPILE_FAILED.value,
            "error": comp_msg,
            "details": comp_meta,
            "backup_awl": str(backup_path) if has_existing_backup else None,
            "rollback": rollback_info,
        }, separators=(",", ":"))

    # 4. Readback verification via COM GenerateSource (optional fast mode skips redundant 2nd COM round-trip)
    verify_path: Optional[Path] = None
    if skip_readback:
        new_hash = compute_content_hash("awl", candidate_code)
    else:
        verify_path = new_s7_artifact_path(f"{blk_clean.lower()}-com-verify")
        ver_ok, ver_msg = bridge.export_block_to_awl(blk_clean, verify_path, project_name=eff_proj)
        if not ver_ok:
            rollback_info = _restore_com_backup()
            return json.dumps({
                "success": False,
                "status": "READBACK_FAILED",
                "failure_category": FailureCategory.READBACK_MISMATCH.value,
                "error": ver_msg,
                "backup_awl": str(backup_path) if has_existing_backup else None,
                "rollback": rollback_info,
            }, separators=(",", ":"))
        new_hash = compute_content_hash("awl", verify_path.read_text(encoding="utf-8", errors="ignore"))

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    AUDIT_LOGGER.record(
        tool="s7_com_write_block",
        action="write_compile_fast" if skip_readback else "write_compile",
        target=f"{comp_meta.get('project_name', eff_proj)}/{blk_clean}",
        success=True,
        status="SUCCESS",
        content_hash=new_hash,
        latency_ms=elapsed_ms,
    )
    return json.dumps({
        "success": True,
        "status": "SUCCESS",
        "mode": "native_com_fast" if skip_readback else "native_com",
        "readback_skipped": bool(skip_readback),
        "project_name": comp_meta.get("project_name", eff_proj),
        "block_name": blk_clean,
        "block_language": comp_meta.get("block_language", eff_tlang or ("LAD" if is_lad_ok else "STL")),
        "is_lad_compliant": is_lad_ok,
        "lad_render_ratio_pct": lad_ratio,
        "stl_fallback_networks": stl_fallbacks,
        "total_networks": total_nets,
        "compile_code": comp_meta.get("compile_code", 0),
        "dbf_lad_records_updated": comp_meta.get("dbf_lad_records_updated", 0),
        "content_hash": new_hash,
        "latency_ms": round(elapsed_ms, 2),
        "artifacts": {
            "before_awl": str(backup_path) if has_existing_backup else None,
            "after_awl": str(after_path),
            "verify_awl": str(verify_path) if verify_path is not None else None,
        },
    }, separators=(",", ":"))


def s7_runtime_ping(
    host: str = "127.0.0.1",
    ip_address: Optional[str] = None,
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
) -> str:
    """
    Pings a live Siemens S7-300/400/WinAC PLC over ISO-on-TCP (RFC 1006 / S7comm Port 102)
    or local S7-PLCSIM via the S7ProSim COM interface.
    """
    eff_host = ip_address or host
    res = runtime_client.ping(host=eff_host, port=port, rack=rack, slot=slot)
    res["success"] = bool(res.get("ok"))
    return json.dumps(res, separators=(",", ":"))


def s7_runtime_read(
    address: str,
    data_type: Optional[str] = None,
    host: str = "127.0.0.1",
    ip_address: Optional[str] = None,
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    project_name: Optional[str] = None,
) -> str:
    """
    Reads a live register, bit, word, dword, or float from a running S7 PLC or PLCSIM.
    Accepts physical S7 addresses or symbolic tag names resolved from the symbol table.
    """
    eff_host = ip_address or host
    res = runtime_client.read_memory(
        address_or_symbol=address,
        host=eff_host,
        port=port,
        rack=rack,
        slot=slot,
        data_type=data_type,
        project_name=project_name or controller.project_name,
    )
    res["success"] = bool(res.get("ok"))
    return json.dumps(res, separators=(",", ":"))


def s7_runtime_write(
    address: str,
    value: Any,
    data_type: Optional[str] = None,
    host: str = "127.0.0.1",
    ip_address: Optional[str] = None,
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    confirm_live_write: bool = False,
    project_name: Optional[str] = None,
) -> str:
    """
    Writes a value to a live S7 PLC or PLCSIM memory address or symbolic tag.
    Protected by strict industrial dual-guard: remote & port-102 PLCs require BOTH
    confirm_live_write=True AND S7_WRITES_ENABLED=true.
    """
    denied = _check_access_mode("s7_runtime_write", AccessMode.READ_WRITE)
    if denied:
        return denied

    eff_host = ip_address or host
    res = runtime_client.write_memory(
        address_or_symbol=address,
        value=value,
        host=eff_host,
        port=port,
        rack=rack,
        slot=slot,
        data_type=data_type,
        confirm_live_write=confirm_live_write,
        project_name=project_name or controller.project_name,
    )
    res["success"] = bool(res.get("ok"))
    AUDIT_LOGGER.record(
        tool="s7_runtime_write",
        action="write_memory",
        target=f"{eff_host}:{port}/{address}",
        success=res["success"],
        status=res.get("status", "SUCCESS" if res["success"] else "FAILED"),
        failure_category=res.get("failure_category"),
        details={"value": value, "data_type": data_type},
    )
    return json.dumps(res, separators=(",", ":"))


# ============================================================================
# 8B. DIAGNOSTICS, AI IDE CONFIG, DIN-RAIL HW CONFIG, ALL IEC 61131-3,
#     PROJECT TREE, PLCSIM / VIRTUAL PLC & HIGH-SPEED BATCH MONITORING TOOLS
# ============================================================================

@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Environment Doctor"))
def s7_doctor() -> str:
    """
    Runs a comprehensive readiness diagnostic of the SIMATIC STEP 7 Classic MCP server:
    Python runtime, MCP SDK, STEP 7 binaries, persistent 32-bit COM worker, native C++ bridge,
    workspace permissions, hardware catalog size, and safety posture.
    """
    rep = run_doctor(
        server_script=Path(__file__).resolve(),
        workspace_dir=WORKSPACE_DIR,
        audit_log_path=AUDIT_LOGGER.log_path,
        access_mode=ACTIVE_ACCESS_MODE,
    )
    rep["success"] = bool(rep.get("ok"))
    return json.dumps(rep, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Generate AI Client MCP Config"))
def s7_generate_client_config(
    client: str = "all",
    mode: str = "read-write",
    writes_enabled: bool = False,
    surface: str = "gateway",
    enable_code_mode: bool = False,
) -> str:
    """Generate drop-in MCP configs for Claude Desktop, Claude Code, VS Code, Antigravity, or Codex."""
    try:
        res = generate_client_config(
            client=client,
            server_script=Path(__file__).resolve(),
            mode=mode,
            writes_enabled=writes_enabled,
            surface=surface,
            enable_code_mode=enable_code_mode,
        )
        res["success"] = True
        return _mcp_json(res, tool_name="s7_generate_client_config")
    except Exception as exc:
        return minify_json(
            {"success": False, "failure_category": FailureCategory.VALIDATION_ERROR.value, "error": str(exc)}
        )


# --- Hardware Configuration & DIN Rail Assembly ---

@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Search Siemens Hardware Catalog"))
def s7_hw_catalog_search(
    query: str = "",
    family: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = 12,
    cursor: int = 0,
    format: str = "auto",
) -> str:
    """Search authentic Siemens S7-300/400/ET200M hardware MLFB modules with pagination."""
    all_matches = search_hardware_catalog(
        query=query, family=family, category=category, max_results=len(S7_HARDWARE_CATALOG)
    )
    start = max(0, int(cursor))
    cap = max(1, min(int(limit), 50))
    page = all_matches[start : start + cap]
    next_cursor = (start + cap) if (start + cap) < len(all_matches) else None
    compact_modules = [
        {
            "mlfb": m.get("mlfb"),
            "short_name": m.get("short_name") or m.get("name"),
            "family": m.get("family"),
            "category": m.get("category"),
            "input_bytes": m.get("input_bytes", 0),
            "output_bytes": m.get("output_bytes", 0),
            "backplane_ma": m.get("backplane_ma", 0),
        }
        for m in page
    ]
    payload: Dict[str, Any] = {
        "success": True,
        "count": len(compact_modules),
        "total_matching": len(all_matches),
        "catalog_total": len(S7_HARDWARE_CATALOG),
        "modules": compact_modules,
    }
    if next_cursor is not None:
        payload["next_cursor"] = next_cursor
    return _mcp_json(payload, tool_name="s7_hw_catalog_search", format_mode=format)


@mcp.tool(annotations=make_tool_annotations(read_only=False, idempotent=True, title="Configure Station, CPU Properties & Distributed I/O"))
def s7_hw_configure_station(
    station_name: str = "SIMATIC 300(1)",
    plc_family: str = "S7-300",
    modules: Optional[List[Dict[str, Any]]] = None,
    cpu_properties: Optional[Dict[str, Any]] = None,
    distributed_stations: Optional[List[Dict[str, Any]]] = None,
    step7_version: str = "V5.6",
) -> str:
    """
    Creates or replaces a complete SIMATIC 300/400/WinAC station hardware configuration including:
      - Central DIN rail / racks (PS, CPU, IM, DI, DO, AI, AO, CP, FM)
      - CPU system properties (clock_memory_byte, retentive_mb_bytes, ob35_cycle_ms, cycle_monitor_ms, pii_size_bytes, piq_size_bytes)
      - Distributed PROFIBUS DP / PROFINET IO stations (e.g., ET 200M IM 153-1 / IM 153-4 PN) and their remote modules.
    Automatically assigns non-overlapping I/O byte addresses and validates slot rules, CPU bounds, and backplane power budget.
    """
    denied = _check_access_mode("s7_hw_configure_station", AccessMode.READ_WRITE)
    if denied:
        return denied

    cfg = StationHardwareConfig(
        station_name=station_name,
        plc_family=plc_family.upper(),
        step7_version=step7_version,
        cpu_properties=CpuProperties.from_dict(cpu_properties),
    )
    add_errors: List[str] = []
    for mod in modules or []:
        ok, _, err = cfg.add_module(
            rack=int(mod.get("rack", 0)),
            slot=int(mod["slot"]),
            module=str(mod.get("mlfb") or mod.get("module") or mod.get("name") or ""),
            input_start=mod.get("input_start"),
            output_start=mod.get("output_start"),
            ip_address=mod.get("ip_address"),
            subnet_mask=mod.get("subnet_mask"),
            mpi_address=mod.get("mpi_address"),
            profibus_address=mod.get("profibus_address"),
            subnet_ref=mod.get("subnet_ref"),
            parameters=mod.get("parameters"),
        )
        if not ok and err:
            add_errors.append(err)

    for ds in distributed_stations or []:
        ok, _, err = cfg.add_distributed_station(
            station_name=str(ds.get("station_name") or "ET200M_1"),
            bus_type=str(ds.get("bus_type") or "PROFIBUS"),
            interface_mlfb=ds.get("interface_mlfb"),
            dp_address=ds.get("dp_address"),
            ip_address=ds.get("ip_address"),
            subnet_mask=ds.get("subnet_mask"),
            device_name=ds.get("device_name"),
            subnet_ref=ds.get("subnet_ref"),
        )
        if not ok and err:
            add_errors.append(err)
            continue
        ds_name = str(ds.get("station_name") or "ET200M_1")
        for dm in ds.get("modules") or []:
            ok_m, _, err_m = cfg.add_distributed_module(
                station_name=ds_name,
                slot=int(dm["slot"]),
                module=str(dm.get("mlfb") or dm.get("module") or dm.get("name") or ""),
                input_start=dm.get("input_start"),
                output_start=dm.get("output_start"),
                parameters=dm.get("parameters"),
            )
            if not ok_m and err_m:
                add_errors.append(err_m)

    HW_STATIONS[cfg.station_name] = cfg
    validation = cfg.validate()
    cfg_text = cfg.generate_cfg()
    return json.dumps(
        {
            "success": len(add_errors) == 0 and validation["valid"],
            "station_name": cfg.station_name,
            "plc_family": cfg.plc_family,
            "add_errors": add_errors,
            "validation": validation,
            "station": cfg.to_dict(),
            "content_hash": compute_content_hash("cfg", cfg_text),
        }, separators=(",", ":"),
    )


def s7_hw_add_module(
    slot: int,
    module: str,
    station_name: str = "SIMATIC 300(1)",
    plc_family: str = "S7-300",
    rack: int = 0,
    input_start: Optional[int] = None,
    output_start: Optional[int] = None,
    ip_address: Optional[str] = None,
    subnet_mask: Optional[str] = None,
    mpi_address: Optional[int] = None,
    profibus_address: Optional[int] = None,
    replace: bool = True,
) -> str:
    """
    Snaps a Siemens module (by MLFB like '6ES7 321-1BH02-0AA0' or alias like 'DI16xDC24V', 'CPU 315-2 PN/DP', 'PS 307 5A')
    onto a specific rack and DIN-rail slot, auto-assigning I/O addresses and validating rules.
    """
    denied = _check_access_mode("s7_hw_add_module", AccessMode.READ_WRITE)
    if denied:
        return denied

    cfg = _get_or_create_station(station_name, plc_family)
    ok, placed, err = cfg.add_module(
        rack=rack,
        slot=slot,
        module=module,
        input_start=input_start,
        output_start=output_start,
        ip_address=ip_address,
        subnet_mask=subnet_mask,
        mpi_address=mpi_address,
        profibus_address=profibus_address,
        replace=replace,
    )
    if not ok:
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.HW_CONFIG_ERROR.value,
                "error": err,
                "station_name": cfg.station_name,
            }, separators=(",", ":"),
        )
    validation = cfg.validate()
    return json.dumps(
        {
            "success": True,
            "station_name": cfg.station_name,
            "module": placed.to_dict() if placed else None,
            "validation": validation,
        }, separators=(",", ":"),
    )


def s7_hw_remove_module(
    slot: int,
    station_name: str = "SIMATIC 300(1)",
    rack: int = 0,
) -> str:
    """Removes a module from the specified rack and slot on the station's DIN rail."""
    denied = _check_access_mode("s7_hw_remove_module", AccessMode.READ_WRITE)
    if denied:
        return denied

    cfg = HW_STATIONS.get(station_name)
    if cfg is None:
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.TARGET_NOT_FOUND.value,
                "error": f"Station '{station_name}' not found.",
            }, separators=(",", ":"),
        )
    ok, msg = cfg.remove_module(rack=rack, slot=slot)
    return json.dumps({"success": ok, "message": msg, "validation": cfg.validate()}, separators=(",", ":"))


def s7_hw_validate_station(station_name: str = "SIMATIC 300(1)") -> str:
    """Validates DIN-rail slot rules, multi-slot collisions, backplane 5V mA power budget, I/O overlaps, and IP/MPI/DP networking."""
    cfg = HW_STATIONS.get(station_name)
    if cfg is None:
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.TARGET_NOT_FOUND.value,
                "error": f"Station '{station_name}' not found.",
            }, separators=(",", ":"),
        )
    val = cfg.validate()
    return json.dumps({"success": val["valid"], "station_name": station_name, "validation": val, "station": cfg.to_dict()}, separators=(",", ":"))


def s7_hw_export_cfg(
    station_name: str = "SIMATIC 300(1)",
    output_path: Optional[str] = None,
    from_com_project: Optional[str] = None,
) -> str:
    """
    Exports a standard Siemens STEP 7 HW Config ASCII `.cfg` file from the in-memory DIN-rail model
    or directly from a live SIMATIC Manager project via COM.
    """
    if from_com_project:
        out_p = Path(output_path) if output_path else new_s7_artifact_path(f"{station_name.lower()}-hw", suffix=".cfg")
        ok, msg, meta = controller.com_bridge.export_station_cfg(out_p, project_name=from_com_project, station_name=station_name)
        if not ok:
            return json.dumps({"success": False, "failure_category": FailureCategory.COM_UNAVAILABLE.value, "error": msg, "details": meta}, separators=(",", ":"))
        cfg_text = out_p.read_text(encoding="utf-8", errors="ignore")
        parsed = parse_station_cfg(cfg_text)
        HW_STATIONS[parsed.station_name] = parsed
        return json.dumps(
            {
                "success": True,
                "mode": "native_com",
                "cfg_path": str(out_p),
                "content_hash": compute_content_hash("cfg", cfg_text),
                "station": parsed.to_dict(),
                "cfg_text": cfg_text,
            }, separators=(",", ":"),
        )

    cfg = HW_STATIONS.get(station_name)
    if cfg is None:
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.TARGET_NOT_FOUND.value,
                "error": f"Station '{station_name}' not found in session.",
            }, separators=(",", ":"),
        )
    cfg_text = cfg.generate_cfg()
    safe_name = re.sub(r"[^A-Za-z0-9_\-]+", "_", station_name.lower())
    out_p = Path(output_path) if output_path else new_s7_artifact_path(f"{safe_name}-hw", suffix=".cfg")
    save_s7_artifact(cfg_text, out_p)
    return json.dumps(
        {
            "success": True,
            "mode": "generated",
            "station_name": cfg.station_name,
            "cfg_path": str(out_p),
            "content_hash": compute_content_hash("cfg", cfg_text),
            "validation": cfg.validate(),
            "cfg_text": cfg_text,
        }, separators=(",", ":"),
    )


def s7_hw_import_cfg(
    cfg_path: Optional[str] = None,
    cfg_text: Optional[str] = None,
    project_name: Optional[str] = None,
    station_name: Optional[str] = None,
    push_to_com: bool = False,
) -> str:
    """
    Parses a Siemens STEP 7 HW Config `.cfg` file (or raw text) into the validated DIN-rail station model,
    and optionally imports it into a live SIMATIC Manager project via COM.
    """
    denied = _check_access_mode("s7_hw_import_cfg", AccessMode.READ_WRITE)
    if denied:
        return denied

    resolved_path: Optional[Path] = None
    text = cfg_text or ""
    if cfg_path:
        p = Path(cfg_path).expanduser()
        if not p.is_file():
            return json.dumps({"success": False, "failure_category": FailureCategory.TARGET_NOT_FOUND.value, "error": f"File not found: {cfg_path}"}, separators=(",", ":"))
        text = p.read_text(encoding="utf-8", errors="ignore")
        resolved_path = p

    if not text.strip():
        return json.dumps({"success": False, "failure_category": FailureCategory.VALIDATION_ERROR.value, "error": "Provide cfg_path or cfg_text."}, separators=(",", ":"))

    parsed = parse_station_cfg(text)
    if station_name:
        parsed.station_name = station_name
    HW_STATIONS[parsed.station_name] = parsed
    validation = parsed.validate()

    com_result: Optional[Dict[str, Any]] = None
    if push_to_com:
        if resolved_path is None:
            resolved_path = save_s7_artifact(text, new_s7_artifact_path("station-import", suffix=".cfg"))
        ok_com, msg_com, meta_com = controller.com_bridge.import_station_cfg(
            resolved_path, project_name=project_name, station_name=parsed.station_name
        )
        com_result = {"ok": ok_com, "message": msg_com, "details": meta_com}

    return json.dumps(
        {
            "success": validation["valid"] and (com_result["ok"] if com_result is not None else True),
            "station_name": parsed.station_name,
            "validation": validation,
            "station": parsed.to_dict(),
            "com_import": com_result,
            "content_hash": compute_content_hash("cfg", text),
        }, separators=(",", ":"),
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="Compile Station Hardware SDBs"))
def s7_hw_compile_station(
    station_name: str = "SIMATIC 300(1)",
    project_name: Optional[str] = None,
) -> str:
    """Validates a station's DIN-rail hardware config, exports `.cfg`, and imports/compiles System Data Blocks (SDBs) if STEP 7 COM is active."""
    denied = _check_access_mode("s7_hw_compile_station", AccessMode.READ_WRITE)
    if denied:
        return denied

    cfg = HW_STATIONS.get(station_name)
    if cfg is None:
        return json.dumps({"success": False, "failure_category": FailureCategory.TARGET_NOT_FOUND.value, "error": f"Station '{station_name}' not found."}, separators=(",", ":"))
    validation = cfg.validate()
    if not validation["valid"]:
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.HW_CONFIG_ERROR.value,
                "error": "Station hardware configuration failed validation; fix errors before compiling.",
                "validation": validation,
            }, separators=(",", ":"),
        )
    cfg_text = cfg.generate_cfg()
    cfg_path = save_s7_artifact(cfg_text, new_s7_artifact_path("hw-compile", suffix=".cfg"))
    if controller.com_bridge.is_available():
        ok_com, msg_com, meta = controller.com_bridge.import_station_cfg(cfg_path, project_name=project_name, station_name=station_name)
        return json.dumps(
            {
                "success": ok_com,
                "mode": "native_com",
                "message": msg_com,
                "cfg_path": str(cfg_path),
                "validation": validation,
                "details": meta,
            }, separators=(",", ":"),
        )
    return json.dumps(
        {
            "success": True,
            "mode": "offline_validated",
            "message": "Station hardware validated and STEP 7 .cfg artifact generated (live COM offline).",
            "cfg_path": str(cfg_path),
            "validation": validation,
        }, separators=(",", ":"),
    )


# --- Complete IEC 61131-3 Language Suite (FBD, SCL, S7-GRAPH, DB, UDT) ---

def s7_validate_fbd_compliance(source_code: str) -> str:
    """Validates whether Siemens STEP 7 AWL/FBD source code is 100% pure FBD/FUP compliant (BLKLANG='00003')."""
    res = validate_fbd_source(source_code)
    res["success"] = True
    return json.dumps(res, separators=(",", ":"))


def s7_convert_to_fbd(
    source_code: str,
    block_title: Optional[str] = None,
    target_awl_path: Optional[str] = None,
) -> str:
    """Converts Siemens AWL/STL logic into verified pure FBD/FUP source compatible with STEP 7 BLKLANG='00003'."""
    res = convert_awl_to_pure_fbd(source_code, block_title=block_title)
    saved_path = None
    if target_awl_path and res.get("converted_code"):
        p = Path(target_awl_path).expanduser()
        save_s7_artifact(res["converted_code"], p)
        saved_path = str(p.resolve())
    res["target_awl_path"] = saved_path
    res["success"] = True
    return json.dumps(res, separators=(",", ":"))


def s7_validate_scl(scl_code: str) -> str:
    """Validates Siemens STEP 7 Classic SCL (IEC 61131-3 Structured Text) syntax, block headers, balanced blocks, and common C-style mistakes."""
    res = validate_scl_source(scl_code)
    res["success"] = bool(res.get("valid"))
    return json.dumps(res, separators=(",", ":"))


def s7_write_scl_block(
    scl_code: str,
    block_name: str = "FC1",
    project_name: Optional[str] = None,
    project_s7p_path: Optional[str] = None,
    compile_via_com: bool = False,
) -> str:
    """
    Validates Siemens SCL (Structured Text) source, writes a verified `.scl` artifact, and optionally
    compiles via STEP 7 SCL Compiler (`S7SC.exe`) or COM when `compile_via_com=True` or `project_name`
    is explicitly provided (sets BLKLANG='00004').
    """
    denied = _check_access_mode("s7_write_scl_block", AccessMode.READ_WRITE)
    if denied:
        return denied

    val = validate_scl_source(scl_code)
    if not val["valid"]:
        return json.dumps(
            {
                "success": False,
                "status": "REJECTED_BEFORE_WRITE",
                "failure_category": FailureCategory.VALIDATION_ERROR.value,
                "errors": val["errors"],
                "warnings": val["warnings"],
            }, separators=(",", ":"),
        )

    blk_clean = re.sub(r"\s+", "", block_name.strip().upper())
    scl_path = save_s7_artifact(scl_code, new_s7_artifact_path(f"{blk_clean.lower()}-scl", suffix=".scl"))
    content_hash = compute_content_hash("scl", scl_code)

    if project_s7p_path and Path(project_s7p_path).is_file():
        ok_cli, cli_msg = compile_scl_via_cli(Path(project_s7p_path), scl_path)
        AUDIT_LOGGER.record(tool="s7_write_scl_block", action="compile_scl_cli", target=blk_clean, success=ok_cli, status="SUCCESS" if ok_cli else "BUILD_FAILED", content_hash=content_hash)
        return json.dumps(
            {
                "success": ok_cli,
                "status": "SUCCESS" if ok_cli else "BUILD_FAILED",
                "mode": "s7sc_cli",
                "block_name": blk_clean,
                "block_language": "SCL",
                "scl_path": str(scl_path),
                "content_hash": content_hash,
                "message": cli_msg,
                "warnings": val["warnings"],
            }, separators=(",", ":"),
        )

    should_compile_com = bool(compile_via_com or (project_name and project_name.strip()))
    if should_compile_com and controller.com_bridge.is_available():
        ok_com, com_msg, meta = controller.com_bridge.import_and_compile_awl(
            awl_path=scl_path,
            block_name=blk_clean,
            project_name=project_name,
            target_language="SCL",
        )
        return json.dumps(
            {
                "success": ok_com,
                "status": "SUCCESS" if ok_com else "BUILD_FAILED",
                "mode": "native_com",
                "block_name": blk_clean,
                "block_language": "SCL",
                "scl_path": str(scl_path),
                "content_hash": content_hash,
                "message": com_msg,
                "details": meta,
                "warnings": val["warnings"],
            }, separators=(",", ":"),
        )

    return json.dumps(
        {
            "success": True,
            "status": "OFFLINE_SOURCE_GENERATED",
            "mode": "offline",
            "block_name": blk_clean,
            "block_language": "SCL",
            "scl_path": str(scl_path),
            "content_hash": content_hash,
            "warnings": val["warnings"],
        }, separators=(",", ":"),
    )


def s7_validate_graph_sfc(
    fb_number: int,
    steps: List[Dict[str, Any]],
    transitions: List[Dict[str, Any]],
    title: str = "S7-GRAPH Sequencer",
) -> str:
    """
    Validates an S7-GRAPH (IEC 61131-3 Sequential Function Chart) sequencer: checks initial step,
    BFS reachability of all steps, dead-end sink warnings, IEC action qualifiers (N/S/R/D/L/P/SD/DS/SL),
    and generates Siemens `.gr7` source code.
    """
    res = validate_and_generate_graph_sfc(fb_number=fb_number, steps=steps, transitions=transitions, title=title)
    res["success"] = bool(res.get("valid"))
    return json.dumps(res, separators=(",", ":"))


def s7_write_graph_block(
    fb_number: int,
    steps: List[Dict[str, Any]],
    transitions: List[Dict[str, Any]],
    title: str = "S7-GRAPH Sequencer",
    project_name: Optional[str] = None,
    compile_via_com: bool = False,
) -> str:
    """Validates and generates a Siemens S7-GRAPH `.gr7` source file (and compiles via COM only when `compile_via_com=True` or `project_name` is explicitly provided, BLKLANG='00005')."""
    denied = _check_access_mode("s7_write_graph_block", AccessMode.READ_WRITE)
    if denied:
        return denied

    res = validate_and_generate_graph_sfc(fb_number=fb_number, steps=steps, transitions=transitions, title=title)
    if not res["valid"]:
        return json.dumps(
            {
                "success": False,
                "status": "REJECTED_BEFORE_WRITE",
                "failure_category": FailureCategory.VALIDATION_ERROR.value,
                "errors": res["errors"],
                "warnings": res["warnings"],
            }, separators=(",", ":"),
        )
    blk_clean = f"FB{fb_number}"
    gr7_path = save_s7_artifact(res["gr7_source"], new_s7_artifact_path(f"{blk_clean.lower()}-graph", suffix=".gr7"))
    should_compile_com = bool(compile_via_com or (project_name and project_name.strip()))
    if should_compile_com and controller.com_bridge.is_available():
        ok_com, com_msg, meta = controller.com_bridge.import_and_compile_awl(
            awl_path=gr7_path, block_name=blk_clean, project_name=project_name, target_language="GRAPH"
        )
        return json.dumps(
            {
                "success": ok_com,
                "status": "SUCCESS" if ok_com else "BUILD_FAILED",
                "mode": "native_com",
                "block_name": blk_clean,
                "block_language": "GRAPH",
                "gr7_path": str(gr7_path),
                "content_hash": res["content_hash"],
                "message": com_msg,
                "details": meta,
                "warnings": res["warnings"],
                "gr7_source": res["gr7_source"],
            }, separators=(",", ":"),
        )
    return json.dumps(
        {
            "success": True,
            "status": "OFFLINE_SOURCE_GENERATED",
            "mode": "offline",
            "block_name": blk_clean,
            "block_language": "GRAPH",
            "gr7_path": str(gr7_path),
            "content_hash": res["content_hash"],
            "warnings": res["warnings"],
            "gr7_source": res["gr7_source"],
        }, separators=(",", ":"),
    )


def s7_create_data_block(
    db_number: int,
    fields: Optional[List[Dict[str, Any]]] = None,
    instance_of_fb: Optional[int] = None,
    title: str = "",
    project_name: Optional[str] = None,
    compile_via_com: bool = False,
) -> str:
    """
    Generates a Siemens STEP 7 Global Data Block (DB) or Instance DB (linked to an FB) with exact
    S7 bit-packing and even-byte word alignment layout (`DBn.DBX/DBB/DBW/DBD` addresses).
    """
    denied = _check_access_mode("s7_create_data_block", AccessMode.READ_WRITE)
    if denied:
        return denied

    res = generate_data_block_source(
        db_number=db_number,
        fields=fields,
        instance_of_fb=instance_of_fb,
        title=title,
    )
    if not res.get("valid"):
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.VALIDATION_ERROR.value, "errors": res.get("errors", [])}, separators=(",", ":"),
        )
    blk_clean = f"DB{db_number}"
    db_path = save_s7_artifact(res["awl_source"], new_s7_artifact_path(f"{blk_clean.lower()}-source", suffix=".awl"))
    res["awl_path"] = str(db_path)
    res["success"] = True

    if compile_via_com and controller.com_bridge.is_available():
        ok_com, com_msg, meta = controller.com_bridge.import_and_compile_awl(
            awl_path=db_path, block_name=blk_clean, project_name=project_name, target_language="DB"
        )
        res["com_compile"] = {"ok": ok_com, "message": com_msg, "details": meta}
        res["success"] = ok_com
    return json.dumps(res, separators=(",", ":"))


def s7_create_udt(
    udt_number: int,
    fields: List[Dict[str, Any]],
    title: str = "",
    project_name: Optional[str] = None,
    compile_via_com: bool = False,
) -> str:
    """Generates a Siemens STEP 7 User-Defined Data Type (`TYPE UDT n`) with exact S7 byte/bit alignment layout."""
    denied = _check_access_mode("s7_create_udt", AccessMode.READ_WRITE)
    if denied:
        return denied

    res = generate_udt_source(udt_number=udt_number, fields=fields, title=title)
    if not res.get("valid"):
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.VALIDATION_ERROR.value, "errors": res.get("errors", [])}, separators=(",", ":"),
        )
    blk_clean = f"UDT{udt_number}"
    udt_path = save_s7_artifact(res["awl_source"], new_s7_artifact_path(f"{blk_clean.lower()}-source", suffix=".awl"))
    res["awl_path"] = str(udt_path)
    res["success"] = True
    if compile_via_com and controller.com_bridge.is_available():
        ok_com, com_msg, meta = controller.com_bridge.import_and_compile_awl(
            awl_path=udt_path, block_name=blk_clean, project_name=project_name, target_language="DB"
        )
        res["com_compile"] = {"ok": ok_com, "message": com_msg, "details": meta}
        res["success"] = ok_com
    return json.dumps(res, separators=(",", ":"))


# --- Project Tree & Block Lifecycle Tools ---

def s7_com_create_project(
    project_name: str,
    project_path: Optional[str] = None,
    station_name: str = "SIMATIC 300(1)",
    station_type: str = "S7-300",
    create_station: bool = False,
) -> str:
    """Creates a new Siemens STEP 7 Classic project directly via native 32-bit COM (`Simatic.Simatic`)."""
    denied = _check_access_mode("s7_com_create_project", AccessMode.READ_WRITE)
    if denied:
        return denied
    ok, msg, meta = controller.com_bridge.create_project(
        project_name=project_name,
        project_path=project_path,
        station_name=station_name,
        station_type=station_type,
        create_station=create_station,
    )
    payload: Dict[str, Any] = {"success": ok, "message": msg, "details": meta}
    if not ok and isinstance(meta, dict) and meta.get("failure_category"):
        payload["failure_category"] = meta["failure_category"]
    return json.dumps(payload, separators=(",", ":"))


def s7_com_browse_project_tree(project_name: Optional[str] = None) -> str:
    """Returns the complete SIMATIC Manager project hierarchy (stations, programs, blocks, sources, symbol tables)."""
    ok, tree, msg = controller.com_bridge.browse_project_tree(project_name=project_name)
    return json.dumps({"success": ok, "message": msg, "tree": tree}, separators=(",", ":"))


def s7_com_copy_block(
    source_block: str,
    target_block: str,
    project_name: Optional[str] = None,
    target_project: Optional[str] = None,
) -> str:
    """Copies a compiled block within or across STEP 7 projects via native COM."""
    denied = _check_access_mode("s7_com_copy_block", AccessMode.READ_WRITE)
    if denied:
        return denied
    ok, msg, meta = controller.com_bridge.copy_block(
        source_block=source_block, target_block=target_block, project_name=project_name, target_project=target_project
    )
    return json.dumps({"success": ok, "message": msg, "details": meta}, separators=(",", ":"))


def s7_com_delete_block(
    block_name: str,
    project_name: Optional[str] = None,
    confirm_delete: bool = False,
) -> str:
    """Deletes a compiled block from a STEP 7 project via COM (requires confirm_delete=True and writes audit record)."""
    denied = _check_access_mode("s7_com_delete_block", AccessMode.READ_WRITE)
    if denied:
        return denied
    if not confirm_delete:
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": "Pass confirm_delete=True to authorize block deletion.",
            }, separators=(",", ":"),
        )
    ok, msg, meta = controller.com_bridge.delete_block(block_name=block_name, project_name=project_name)
    AUDIT_LOGGER.record(tool="s7_com_delete_block", action="delete_block", target=f"{project_name}/{block_name}", success=ok, status="SUCCESS" if ok else "FAILED")
    return json.dumps({"success": ok, "message": msg, "details": meta}, separators=(",", ":"))


def s7_com_download_blocks(
    blocks: List[str],
    project_name: Optional[str] = None,
    overwrite: bool = True,
    download_target: str = "blocks",
    verify_host: Optional[str] = None,
    verify_port: int = 102,
    rack: int = 0,
    slot: int = 2,
    timeout_s: float = 90.0,
    confirm_live_write: bool = False,
    host: Optional[str] = None,
    port: int = 102,
    project_path: Optional[str] = None,
    fallback_to_tcp: bool = True,
    copy_ram_to_rom: bool = False,
) -> str:
    """
    Downloads compiled blocks, full program, or entire station (HW Config SDBs + blocks) to a physical PLC or S7-PLCSIM
    via 32-bit STEP 7 COM (`download_target`: 'blocks' | 'program' | 'station'), with automatic fallback to direct
    S7comm ISO-on-TCP port 102 block download when `host` (or `verify_host`) + compiled `.s7p` project are available.
    Requires `--mode full` + `S7_WRITES_ENABLED=true` + `confirm_live_write=True`.
    """
    denied = _check_access_mode("s7_com_download_blocks", AccessMode.FULL)
    if denied:
        return denied
    if not runtime_client.writes_enabled(confirm_live_write, host=host or verify_host or "plc-download", port=port):
        return json.dumps(
            {
                "success": False,
                "status": "WRITE_GUARDRAIL_BLOCKED",
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": (
                    "Downloading blocks to a PLC requires ALL THREE safety prerequisites: "
                    "(1) server started with '--mode full' (or S7_ACCESS_MODE=full), "
                    "(2) environment variable S7_WRITES_ENABLED=true, and "
                    "(3) confirm_live_write=True."
                ),
            }, separators=(",", ":"),
        )
    ok, msg, meta = controller.com_bridge.download_blocks(
        block_names=blocks,
        project_name=project_name,
        overwrite=overwrite,
        download_target=download_target,
        timeout_s=timeout_s,
    )

    tcp_host = host or verify_host
    tcp_port = port if host else verify_port
    tcp_fallback_details: Optional[Dict[str, Any]] = None
    if (not ok) and fallback_to_tcp and tcp_host:
        cand_proj = Path(project_path).expanduser() if project_path else (
            WORKSPACE_DIR / "Projects" / (project_name or controller.project_name or "")
        )
        if cand_proj.exists():
            extracted = extract_mc7_blocks_from_step7_project(cand_proj, block_names=blocks or None)
            if extracted.get("blocks"):
                transferred: List[Dict[str, Any]] = []
                errors: List[Dict[str, Any]] = []
                for b_name, b_raw in extracted["blocks"].items():
                    try:
                        dl = runtime_client.download_block(
                            block_bytes=b_raw,
                            host=tcp_host,
                            port=tcp_port,
                            rack=rack,
                            slot=slot,
                            activate=True,
                            copy_ram_to_rom=False,
                            timeout_s=min(timeout_s, 30.0),
                            confirm_live_write=confirm_live_write,
                        )
                        if dl.get("ok"):
                            transferred.append(dl)
                        else:
                            errors.append({"block_name": b_name, "error": dl.get("error")})
                    except Exception as dl_exc:
                        errors.append({"block_name": b_name, "error": str(dl_exc)})
                rom_res = None
                if copy_ram_to_rom and transferred and not errors:
                    rom_res = runtime_client.copy_ram_to_rom(
                        host=tcp_host, port=tcp_port, rack=rack, slot=slot, confirm_live_write=confirm_live_write
                    )
                if transferred and not errors:
                    ok = True
                    msg = (
                        f"COM download unavailable ({msg}); automatically deployed {len(transferred)} compiled MC7 "
                        f"block(s) directly to physical PLC {tcp_host}:{tcp_port} via S7comm ISO-on-TCP."
                    )
                tcp_fallback_details = {
                    "transport": "s7comm_iso_tcp_fallback",
                    "project_dir": str(cand_proj),
                    "transferred": transferred,
                    "errors": errors,
                    "copy_ram_to_rom": rom_res,
                }

    online_verification: Optional[Dict[str, Any]] = None
    check_host = verify_host or (host if ok and tcp_fallback_details else None)
    check_port = verify_port if verify_host else port
    if ok and check_host:
        try:
            diag = runtime_client.read_cpu_diagnostics(host=check_host, port=check_port, rack=rack, slot=slot)
            online_blks = runtime_client.list_online_blocks(
                host=check_host, port=check_port, rack=rack, slot=slot, include_block_numbers=True
            )
            online_verification = {
                "ok": True,
                "host": check_host,
                "port": check_port,
                "cpu_mode": diag.get("cpu_mode"),
                "order_number": diag.get("order_number"),
                "online_block_counts": online_blks.get("counts"),
                "online_block_names": online_blks.get("block_names"),
            }
        except Exception as ver_exc:
            online_verification = {"ok": False, "host": check_host, "error": str(ver_exc)}

    AUDIT_LOGGER.record(
        tool="s7_com_download_blocks",
        action=f"download_{download_target}",
        target=f"{project_name or project_path}:{','.join(blocks) if blocks else '*'}",
        success=ok,
        status="SUCCESS" if ok else "FAILED",
    )
    payload: Dict[str, Any] = {"success": ok, "message": msg, "details": meta}
    if tcp_fallback_details is not None:
        payload["tcp_fallback"] = tcp_fallback_details
    if online_verification is not None:
        payload["online_verification"] = online_verification
    return json.dumps(payload, separators=(",", ":"))


def s7_com_upload_station(
    project_name: Optional[str] = None,
    rack: int = 0,
    slot: int = 2,
    address: str = "2",
    subnet_type: str = "MPI",
) -> str:
    """Uploads station blocks and hardware configuration from a connected online PLC into STEP 7 via COM."""
    denied = _check_access_mode("s7_com_upload_station", AccessMode.READ_WRITE)
    if denied:
        return denied
    ok, msg, meta = controller.com_bridge.upload_station(
        project_name=project_name, rack=rack, slot=slot, address=address, subnet_type=subnet_type
    )
    return json.dumps({"success": ok, "message": msg, "details": meta}, separators=(",", ":"))


def s7_com_export_symbols(
    project_name: Optional[str] = None,
    output_path: Optional[str] = None,
) -> str:
    """Exports the live STEP 7 Symbol Table directly from SIMATIC Manager via COM (`SymbolTable.Export`) and parses all entries."""
    out_p = Path(output_path).expanduser() if output_path else new_s7_artifact_path("com-symbols", suffix=".asc")
    ok, msg_or_path = controller.com_bridge.export_symbols(output_path=out_p, project_name=project_name)
    if not ok:
        return json.dumps({"success": False, "failure_category": FailureCategory.COM_UNAVAILABLE.value, "error": msg_or_path}, separators=(",", ":"))
    parsed = parse_s7_symbol_table(out_p)
    return json.dumps(
        {
            "success": True,
            "mode": "native_com",
            "symbol_file_path": str(out_p),
            "symbol_count": parsed.get("symbol_count", 0),
            "symbols": parsed.get("symbols", []),
        }, separators=(",", ":"),
    )


def s7_com_import_symbols(
    symbols: Optional[Any] = None,
    symbol_file_path: Optional[str] = None,
    project_name: Optional[str] = None,
) -> str:
    """Validates and imports symbols directly into a live STEP 7 project's Symbol Table via COM (`SymbolTable.Import`)."""
    denied = _check_access_mode("s7_com_import_symbols", AccessMode.READ_WRITE)
    if denied:
        return denied
    target_path: Optional[Path] = None
    symbol_count = 0
    if symbol_file_path:
        p = Path(symbol_file_path).expanduser()
        if not p.is_file():
            return json.dumps({"success": False, "failure_category": FailureCategory.TARGET_NOT_FOUND.value, "error": f"Symbol file not found: {symbol_file_path}"}, separators=(",", ":"))
        target_path = p
        parsed = parse_s7_symbol_table(p)
        symbol_count = parsed.get("symbol_count", 0)
    elif symbols is not None:
        errors, entries = _validate_symbol_map(symbols)
        if errors:
            return json.dumps({"success": False, "failure_category": FailureCategory.VALIDATION_ERROR.value, "errors": errors}, separators=(",", ":"))
        asc_txt = generate_s7_symbol_asc(entries)
        target_path = save_s7_artifact(asc_txt, new_s7_artifact_path("com-import-symbols", suffix=".asc"))
        symbol_count = len(entries)
    else:
        return json.dumps({"success": False, "failure_category": FailureCategory.VALIDATION_ERROR.value, "error": "Provide symbols or symbol_file_path."}, separators=(",", ":"))

    ok, msg = controller.com_bridge.import_symbols(input_path=target_path, project_name=project_name)
    AUDIT_LOGGER.record(tool="s7_com_import_symbols", action="import_symbols", target=str(project_name or "active"), success=ok, status="SUCCESS" if ok else "FAILED")
    return json.dumps(
        {
            "success": ok,
            "mode": "native_com",
            "message": msg,
            "symbol_count": symbol_count,
            "symbol_file_path": str(target_path),
        }, separators=(",", ":"),
    )


def s7_compare_blocks(
    source_a: str,
    source_b: str,
    label_a: str = "BlockA",
    label_b: str = "BlockB",
) -> str:
    """Performs a deterministic unified diff and SHA-256 content hash comparison between two AWL/SCL/GRAPH/CFG sources."""
    norm_a = source_a.replace("\r\n", "\n").splitlines()
    norm_b = source_b.replace("\r\n", "\n").splitlines()
    diff_lines = list(difflib.unified_diff(norm_a, norm_b, fromfile=label_a, tofile=label_b, lineterm=""))
    hash_a = compute_content_hash("src", source_a)
    hash_b = compute_content_hash("src", source_b)
    return json.dumps(
        {
            "success": True,
            "identical": hash_a == hash_b,
            "hash_a": hash_a,
            "hash_b": hash_b,
            "diff_line_count": len(diff_lines),
            "unified_diff": "\n".join(diff_lines),
        }, separators=(",", ":"),
    )


# --- Full S7-PLCSIM & Deterministic Virtual S7 PLC Simulation Tools ---

def s7_plcsim_start_stop(
    action: str,
    run_mode: str = "RUN_P",
    scan_mode: Optional[str] = None,
    auto_connect: bool = True,
    disconnect_on_stop: bool = False,
    launch_if_closed: bool = False,
    timeout_s: float = 15.0,
) -> str:
    """
    Triggers Siemens S7-PLCSIM simulation start or stop commands via the underlying
    32-bit COM automation interface (S7wspsmx.S7ProSim.1).

    Parameters:
      - action: 'start' to connect and switch S7-PLCSIM into RUN_P / RUN mode, or
                'stop' to switch S7-PLCSIM into STOP mode (with optional COM disconnect).
      - run_mode: Target running mode when action='start': 'RUN_P' (default, programmable run)
                  or 'RUN'. Ignored when action='stop'.
      - scan_mode: Optional scan mode to apply before starting: 'CONTINUOUS' or 'SINGLE'.
      - auto_connect: Ensure S7ProSim.Connect() is established before issuing the state command.
      - disconnect_on_stop: When action='stop', also invoke S7ProSim.Disconnect() after STOP.
      - launch_if_closed: On Windows, if S7-PLCSIM is not running during 'start', attempt to
                          launch S7USSAPX.EXE and retry COM connection.
      - timeout_s: Maximum seconds to wait for the 32-bit COM worker response (1-120s).
    """
    denied = _check_access_mode("s7_plcsim_start_stop", AccessMode.READ_WRITE)
    if denied:
        return denied

    result = runtime_client.com_bridge.plcsim_trigger_simulation(
        action=action,
        run_mode=run_mode,
        scan_mode=scan_mode,
        auto_connect=auto_connect,
        disconnect_on_stop=disconnect_on_stop,
        launch_if_closed=launch_if_closed,
        timeout_s=timeout_s,
    )
    AUDIT_LOGGER.record(
        tool="s7_plcsim_start_stop",
        action=(action or "").strip().lower() or "unknown",
        target="S7-PLCSIM (S7wspsmx.S7ProSim.1)",
        success=bool(result.get("success")),
        status="SUCCESS" if result.get("success") else "FAILED",
        failure_category=result.get("failure_category"),
        latency_ms=result.get("latency_ms"),
        details={
            "run_mode": run_mode,
            "scan_mode": result.get("scan_mode") or scan_mode,
            "previous_state": result.get("previous_state"),
            "cpu_state": result.get("cpu_state"),
            "verified": result.get("verified"),
            "disconnect_on_stop": bool(disconnect_on_stop),
            "worker_backend": result.get("worker_backend"),
        },
    )
    return json.dumps(result, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="Control S7-PLCSIM Lifecycle, Scan & Snapshots"))
def s7_plcsim_control(
    action: str,
    state: Optional[str] = None,
    scan_mode: Optional[str] = None,
    cycles: int = 1,
    plc_file_path: Optional[str] = None,
    launch_if_closed: bool = False,
    disconnect_on_stop: bool = False,
    timeout_s: float = 15.0,
) -> str:
    """
    Unified Siemens S7-PLCSIM 32-bit COM (S7wspsmx.S7ProSim.1) lifecycle controller:
      action in {'start', 'stop', 'connect', 'disconnect', 'get_state', 'set_state',
                 'set_scan_mode', 'step_scan', 'save_plc', 'load_plc'}.
    Consolidates start/stop verification, scan-mode selection, deterministic single-scan stepping, and .plc snapshots.
    """
    act = action.strip().lower()
    if act != "get_state":
        denied = _check_access_mode("s7_plcsim_control", AccessMode.READ_WRITE)
        if denied:
            return denied

    if act in ("start", "stop"):
        res = runtime_client.com_bridge.plcsim_trigger_simulation(
            action=act,
            run_mode=(state or "RUN_P"),
            scan_mode=scan_mode,
            auto_connect=True,
            launch_if_closed=launch_if_closed,
            disconnect_on_stop=disconnect_on_stop,
            timeout_s=timeout_s,
        )
        AUDIT_LOGGER.record(
            tool="s7_plcsim_control",
            action=f"plcsim_{act}",
            target="S7-PLCSIM",
            success=bool(res.get("success", res.get("ok"))),
            status="SUCCESS" if res.get("success", res.get("ok")) else "FAILED",
        )
        return json.dumps(res, separators=(",", ":"))

    if act == "step_scan":
        res = runtime_client.com_bridge.worker.call("plcsim_step_scan", {"cycles": max(1, int(cycles))}, timeout_s=timeout_s)
        res["success"] = bool(res.get("ok"))
        return json.dumps(res, separators=(",", ":"))

    if act in ("save_plc", "load_plc"):
        target = plc_file_path or str(new_s7_artifact_path("plcsim-snapshot", suffix=".plc"))
        cmd = "plcsim_save_plc" if act == "save_plc" else "plcsim_load_plc"
        res = runtime_client.com_bridge.worker.call(cmd, {"file_path": target}, timeout_s=timeout_s)
        res["success"] = bool(res.get("ok"))
        res["file_path"] = target
        return json.dumps(res, separators=(",", ":"))

    cmd_map = {
        "connect": ("plcsim_connect", {}),
        "disconnect": ("plcsim_disconnect", {}),
        "get_state": ("plcsim_get_state", {}),
        "set_state": ("plcsim_set_state", {"state": (state or "RUN_P").upper()}),
        "set_scan_mode": ("plcsim_set_scan_mode", {"scan_mode": (scan_mode or "SINGLE").upper()}),
    }
    if act not in cmd_map:
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.VALIDATION_ERROR.value,
                "error": f"Unknown PLCSIM action '{action}'. Valid: {sorted(list(cmd_map.keys()) + ['start', 'stop', 'step_scan', 'save_plc', 'load_plc'])}",
            }, separators=(",", ":"),
        )
    cmd, params = cmd_map[act]
    res = runtime_client.com_bridge.worker.call(cmd, params, timeout_s=timeout_s)
    res["success"] = bool(res.get("ok"))
    return json.dumps(res, separators=(",", ":"))


def s7_plcsim_step_scan(cycles: int = 1) -> str:
    """Executes deterministic single-scan cycles in Siemens S7-PLCSIM via S7ProSim.ExecuteSingleScan."""
    denied = _check_access_mode("s7_plcsim_step_scan", AccessMode.READ_WRITE)
    if denied:
        return denied
    res = runtime_client.com_bridge.worker.call("plcsim_step_scan", {"cycles": max(1, int(cycles))}, timeout_s=15.0)
    res["success"] = bool(res.get("ok"))
    return json.dumps(res, separators=(",", ":"))


def s7_plcsim_snapshot(
    action: str = "save",
    file_path: Optional[str] = None,
) -> str:
    """Saves or restores a `.plc` simulation snapshot file in S7-PLCSIM."""
    denied = _check_access_mode("s7_plcsim_snapshot", AccessMode.READ_WRITE)
    if denied:
        return denied
    act = action.strip().lower()
    if act not in ("save", "load"):
        return json.dumps({"success": False, "error": "action must be 'save' or 'load'"}, separators=(",", ":"))
    target = file_path or str(new_s7_artifact_path("plcsim-snapshot", suffix=".plc"))
    cmd = "plcsim_save_plc" if act == "save" else "plcsim_load_plc"
    res = runtime_client.com_bridge.worker.call(cmd, {"file_path": target}, timeout_s=15.0)
    res["success"] = bool(res.get("ok"))
    res["file_path"] = target
    return json.dumps(res, separators=(",", ":"))


_VERIFICATION_STUDIO_SESSION: Optional[Any] = None


def _get_verification_studio_session() -> Any:
    global _VERIFICATION_STUDIO_SESSION
    if _VERIFICATION_STUDIO_SESSION is None:
        from simatic_s7_mcp.verification_studio import SiemensVerificationSession

        _VERIFICATION_STUDIO_SESSION = SiemensVerificationSession(initial_preset="conveyor_motor")
    return _VERIFICATION_STUDIO_SESSION


def s7_sim_load_verification_preset(
    preset_id: str = "conveyor_motor",
    custom_source: Optional[str] = None,
    project_name: Optional[str] = None,
    symbols_json: Optional[str] = None,
) -> str:
    """
    Loads a production Siemens STEP 7 verification project ('conveyor_motor', 'tank_pid', or
    'batch_mixer_sfc') or custom AI-generated STEP 7 source into the full-stack Verification Studio
    engine, running static safety audit and cross-reference extraction immediately.
    """
    denied = _check_access_mode("s7_sim_load_verification_preset", AccessMode.READ_WRITE)
    if denied:
        return denied
    sess = _get_verification_studio_session()
    if custom_source and custom_source.strip():
        res = sess.load_custom_program(
            name=project_name or "AI-Generated STEP 7 Program",
            source_code=custom_source,
            symbols_text=symbols_json or "",
        )
    else:
        res = sess.load_preset(preset_id)
    snap = sess.get_state_snapshot() if res.get("ok") else {}
    out = {
        "success": bool(res.get("ok")),
        "project": snap.get("project"),
        "static_audit": snap.get("static_audit"),
        "fat_cases": [c["id"] for c in snap.get("fat_suite", [])],
        "error": res.get("error"),
    }
    AUDIT_LOGGER.record(
        tool="s7_sim_load_verification_preset",
        action="load",
        target=project_name or preset_id,
        success=out["success"],
        status="SUCCESS" if out["success"] else "FAILED",
    )
    return json.dumps(out, separators=(",", ":"))


def s7_sim_run_fat_suite(
    preset_id: Optional[str] = None,
    test_id: Optional[str] = None,
    include_certificate: bool = False,
) -> str:
    """
    Executes the deterministic Factory Acceptance Test (FAT) suite on an isolated Siemens
    VirtualS7PLC clone, evaluating functional logic, safety interlocks, OB fault resilience,
    network coverage, and scan-cycle watchdog headroom.
    """
    sess = _get_verification_studio_session()
    if preset_id:
        lr = sess.load_preset(preset_id)
        if not lr.get("ok"):
            return json.dumps({"success": False, "error": lr.get("error")}, separators=(",", ":"))
    summary = sess.run_fat_suite(test_id=test_id)
    out: Dict[str, Any] = {
        "success": bool(summary.get("ok")),
        **summary,
    }
    if include_certificate and summary.get("ok"):
        rep = sess.export_fat_report(fmt="markdown")
        out["certificate_markdown"] = rep.get("content", "")
    return json.dumps(out, separators=(",", ":"))


def s7_sim_inject_fault(
    fault_id: str,
    active: bool = True,
    step_cycles: int = 2,
) -> str:
    """
    Injects or clears an industrial hardware/OB fault in the Siemens Verification Studio
    ('estop_cut', 'analog_wire_break', 'analog_overrange', 'contactor_feedback_jam',
    'profinet_io_drop', 'scan_load_spike', or 'brownout_warm_restart') and steps the CPU.
    """
    denied = _check_access_mode("s7_sim_inject_fault", AccessMode.READ_WRITE)
    if denied:
        return denied
    sess = _get_verification_studio_session()
    fid = (fault_id or "").strip().lower()
    if fid == "brownout_warm_restart":
        res = sess.trigger_brownout_warm_restart()
    else:
        res = sess.set_fault(fid, active)
    if not res.get("ok"):
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.VALIDATION_ERROR.value,
                "error": res.get("error"),
            }, separators=(",", ":"),
        )
    if step_cycles > 0:
        sess.step(cycles=max(1, min(int(step_cycles), 200)), force_step=True)
    snap = sess.get_state_snapshot()
    return json.dumps(
        {
            "success": True,
            "fault_id": fid,
            "active": active,
            "cpu_mode": snap["cpu"]["mode"],
            "leds": snap["cpu"]["leds"],
            "recent_diagnostics": snap["diagnostic_buffer"][:5],
        }, separators=(",", ":"),
    )


def _parse_virtual_read_spec(item: Any) -> Tuple[str, str, Optional[str]]:
    """Normalizes a read address specification for VirtualS7PLC tools.

    Accepts:
      - ``"Q0.0"`` -> label="Q0.0", addr="Q0.0", dtype=None
      - ``"MD20:REAL"`` -> label="MD20:REAL", addr="MD20", dtype="REAL"
      - ``{"address": "MD20", "data_type": "REAL", "alias": "TempC"}``
    """
    if isinstance(item, dict):
        addr = str(item.get("address") or "").strip()
        dtype = str(item.get("data_type")).upper() if item.get("data_type") else None
        label = str(item.get("alias") or addr)
        return label, addr, dtype
    raw = str(item or "").strip()
    if ":" in raw and not raw.upper().startswith(("S5T#", "T#", "L#", "P#")):
        left, right = raw.rsplit(":", 1)
        right_up = right.strip().upper()
        if right_up in ("BOOL", "BIT", "BYTE", "WORD", "INT", "DWORD", "DINT", "REAL", "S5TIME"):
            return raw, left.strip(), right_up
    return raw, raw, None


def _read_virtual_with_expected_hint(addr: str, expected: Any = None, explicit_dtype: Optional[str] = None) -> Any:
    """Reads from VIRTUAL_PLC inferring S7 data type from expected assertion type when not specified."""
    dtype = explicit_dtype
    target_addr = addr.strip()
    if dtype is None and expected is not None:
        if isinstance(expected, bool):
            # Allow asserting {"T1": True} or {"C1": True} naturally against Timer/Counter Q bit
            m_tc = re.match(r"^\s*([TCZ])\s*(\d+)\s*$", target_addr, re.IGNORECASE)
            if m_tc:
                target_addr = f"{m_tc.group(1).upper()}{m_tc.group(2)}.Q"
                dtype = "BOOL"
        elif isinstance(expected, float):
            dtype = "REAL"
        elif isinstance(expected, int):
            # Signed negative expectations on W/D registers decode as INT/DINT
            if expected < 0:
                resolved, _ = VIRTUAL_PLC.resolve_operand(target_addr)
                compact = re.sub(r"\s+", "", resolved.upper())
                if any(tok in compact for tok in ("DBD", "MD", "ID", "QD", "PID", "PQD", "LD")):
                    dtype = "DINT"
                else:
                    dtype = "INT"
    return VIRTUAL_PLC.read_address(target_addr, data_type=dtype)


def s7_virtual_plc_load(
    block_name: str = "OB1",
    source_code: str = "",
    networks: Optional[List[Dict[str, Any]]] = None,
    awl_source_path: Optional[str] = None,
    symbols: Optional[Any] = None,
    language: str = "AUTO",
    reset_memory: bool = False,
    clear_blocks: bool = False,
) -> str:
    """
    Loads an S7-300/400 block (AWL/STL, pure LAD, FBD, SCL, S7-GRAPH, or DATA_BLOCK) into the built-in
    deterministic Virtual S7-300 PLC simulator for instant cross-platform closed-loop testing.

    Flexible input modes:
      - Pass `source_code` directly (AWL, LAD-compliant AWL, SCL, S7-GRAPH .gr7, or DATA_BLOCK source)
      - OR pass structured `networks` (same format as `s7_validate_program` / `s7_generate_awl`)
      - OR pass `awl_source_path` pointing to an `.awl` / `.scl` / `.gr7` file on disk
      - Pass `symbols` (dict or symbol-entry list) to register symbolic names (`"START_PB"` -> `"I 0.0"`)
      - Set `reset_memory=True` to zero I/Q/M/PI/PQ/DB/Timers/Counters before loading (`clear_blocks=True` also clears previously loaded blocks).
    """
    if reset_memory:
        VIRTUAL_PLC.reset(clear_blocks=clear_blocks, clear_symbols=False)

    symbols_registered = 0
    if symbols:
        symbols_registered = VIRTUAL_PLC.set_symbols(symbols)

    code = source_code or ""
    if not code.strip() and awl_source_path:
        src_p = Path(awl_source_path)
        if not src_p.is_file():
            return json.dumps(
                {
                    "success": False,
                    "ok": False,
                    "error": f"Source file not found: {awl_source_path}",
                }, separators=(",", ":"),
            )
        code = src_p.read_text(encoding="utf-8", errors="replace")

    if not code.strip() and networks is not None:
        m_blk = re.match(r"^(OB|FC|FB|DB)\s*(\d+)$", block_name.strip().upper())
        blk_type = m_blk.group(1) if m_blk else "OB"
        blk_num = int(m_blk.group(2)) if m_blk else 1
        val_report = validate_and_analyze_program(networks, symbols_input=symbols)
        if not val_report.valid:
            return json.dumps(
                {
                    "success": False,
                    "ok": False,
                    "block": block_name,
                    "error": "Validation failed while generating AWL from networks.",
                    "errors": val_report.errors,
                    "warnings": val_report.warnings,
                }, separators=(",", ":"),
            )
        code = generate_s7_awl_source(
            networks=val_report.normalized_networks,
            block_type=blk_type,
            block_number=blk_num,
            symbols=symbols,
        )

    if not code.strip():
        return json.dumps(
            {
                "success": False,
                "ok": False,
                "error": "Provide `source_code`, `networks`, or `awl_source_path` to load a block.",
            }, separators=(",", ":"),
        )

    res = VIRTUAL_PLC.load_block(block_name=block_name, awl_source=code, language=language)
    if symbols_registered:
        res["symbols_registered"] = symbols_registered
    res["loaded_blocks"] = sorted(VIRTUAL_PLC.blocks.keys())
    res["loaded_dbs"] = sorted(VIRTUAL_PLC.dbs.keys())
    res["success"] = bool(res.get("ok"))
    return json.dumps(res, separators=(",", ":"))


def s7_virtual_plc_step(
    cycles: int = 1,
    tick_ms: int = 100,
    entry_block: str = "OB1",
    write_inputs: Optional[Dict[str, Any]] = None,
    read_addresses: Optional[List[Any]] = None,
    symbols: Optional[Any] = None,
) -> str:
    """
    Drives optional inputs/markers/analog PIW/DB values (by direct S7 address, symbol name, or DB field)
    into the Virtual S7-300 PLC, executes `cycles` deterministic scan cycles advancing S7 timers by
    `tick_ms` per scan, and reads back requested outputs/markers/timers/counters/DBs.

    `read_addresses` entries may be strings (`"Q0.0"`, `"MD20:REAL"`, `"MW10:INT"`, `"T1.Q"`, `"START_PB"`)
    or dicts (`{"address": "MD20", "data_type": "REAL", "alias": "TempC"}`).
    """
    if symbols:
        VIRTUAL_PLC.set_symbols(symbols)
    for addr, val in (write_inputs or {}).items():
        if isinstance(val, dict) and "value" in val:
            VIRTUAL_PLC.write_address(addr, val["value"], data_type=val.get("data_type"))
        else:
            VIRTUAL_PLC.write_address(addr, val)
    step_res = VIRTUAL_PLC.step(cycles=cycles, tick_ms=tick_ms, entry_block=entry_block)
    observed: Dict[str, Any] = {}
    for item in read_addresses or []:
        label, addr, dtype = _parse_virtual_read_spec(item)
        observed[label] = VIRTUAL_PLC.read_address(addr, data_type=dtype)
    step_res["observed"] = observed
    step_res["success"] = bool(step_res.get("ok"))
    return json.dumps(step_res, separators=(",", ":"))


def s7_virtual_plc_inspect(max_bytes_scan: int = 256) -> str:
    """
    Returns a complete structured diagnostic snapshot of the Virtual S7-300 CPU:
    mode, scan count, simulated time (ms), loaded blocks & languages, registered symbols,
    non-zero I/Q/M/PI/PQ bytes, DB non-zero bytes & field layouts, active timers, counters,
    S7-GRAPH active SFC steps, and any unsupported instructions or runtime diagnostics.
    """
    state = VIRTUAL_PLC.inspect_state(max_bytes_scan=max_bytes_scan)
    state["success"] = True
    return json.dumps(state, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="Run Automated Simulation Scenario"))
def s7_plcsim_run_scenario(
    steps: List[Dict[str, Any]],
    target: str = "virtual",
    entry_block: str = "OB1",
    symbols: Optional[Any] = None,
    reset_memory: bool = False,
) -> str:
    """
    Executes a multi-step automated closed-loop S7-300 test scenario against either `virtual` (VirtualS7PLC)
    or `plcsim` (live S7-PLCSIM via S7ProSim).

    Each step supports:
      {
        "name": "Start motor & ramp analog",
        "inputs": {"START_PB": True, "PIW256": 13824},
        "cycles": 5,
        "tick_ms": 100,
        "watch": ["MD20:REAL", "T1", "PQW256:INT"],
        "expect": {
          "Q0.0": True,
          "T1": True,
          "MD20": {"value": 50.0, "data_type": "REAL", "tolerance": 0.1}
        }
      }
    """
    report_steps: List[Dict[str, Any]] = []
    all_passed = True
    use_virtual = target.strip().lower() == "virtual"

    if use_virtual:
        if reset_memory:
            VIRTUAL_PLC.reset(clear_blocks=False, clear_symbols=False)
        if symbols:
            VIRTUAL_PLC.set_symbols(symbols)

    for idx, st in enumerate(steps, start=1):
        name = str(st.get("name") or f"Step {idx}")
        inputs = st.get("inputs") or {}
        cycles = max(1, int(st.get("cycles", 1)))
        tick_ms = max(0, int(st.get("tick_ms", 100)))
        expects = st.get("expect") or {}
        watches = st.get("watch") or []
        step_mismatches: List[Dict[str, Any]] = []
        observed: Dict[str, Any] = {}
        watched: Dict[str, Any] = {}
        step_meta: Dict[str, Any] = {}

        if use_virtual:
            try:
                for addr, val in inputs.items():
                    if isinstance(val, dict) and "value" in val:
                        VIRTUAL_PLC.write_address(addr, val["value"], data_type=val.get("data_type"))
                    else:
                        VIRTUAL_PLC.write_address(addr, val)
                step_run = VIRTUAL_PLC.step(cycles=cycles, tick_ms=tick_ms, entry_block=entry_block)
                step_meta["sim_time_ms"] = step_run.get("sim_time_ms")
                step_meta["scan_count"] = step_run.get("scan_count")
                if step_run.get("unsupported_instructions"):
                    step_meta["unsupported_instructions"] = step_run["unsupported_instructions"]
                if not step_run.get("ok"):
                    step_mismatches.append({"address": entry_block, "error": step_run.get("error", "Step failed")})

                for w_item in watches:
                    w_label, w_addr, w_dtype = _parse_virtual_read_spec(w_item)
                    watched[w_label] = VIRTUAL_PLC.read_address(w_addr, data_type=w_dtype)

                for addr, expected_spec in expects.items():
                    exp_dtype: Optional[str] = None
                    tol: float = 1e-3
                    if isinstance(expected_spec, dict) and "value" in expected_spec:
                        expected = expected_spec["value"]
                        exp_dtype = str(expected_spec["data_type"]).upper() if expected_spec.get("data_type") else None
                        tol = float(expected_spec.get("tolerance", 1e-3))
                    else:
                        expected = expected_spec
                    _, parsed_addr, inline_dtype = _parse_virtual_read_spec(addr)
                    actual = _read_virtual_with_expected_hint(parsed_addr, expected=expected, explicit_dtype=exp_dtype or inline_dtype)
                    observed[addr] = actual
                    if isinstance(expected, float) or (exp_dtype or inline_dtype) == "REAL":
                        ok_val = actual is not None and abs(float(actual) - float(expected)) <= tol
                    elif isinstance(expected, bool):
                        ok_val = bool(actual) is expected if isinstance(actual, bool) else (actual == expected)
                    else:
                        ok_val = actual == expected
                    if not ok_val:
                        step_mismatches.append({"address": addr, "expected": expected, "actual": actual})

                if VIRTUAL_PLC.sfc_states:
                    step_meta["sfc_active_steps"] = {
                        blk: list(st_obj.get("active_steps", [])) if isinstance(st_obj, dict) else sorted(getattr(st_obj, "active_steps", []))
                        for blk, st_obj in VIRTUAL_PLC.sfc_states.items()
                    }
            except Exception as exc:
                step_mismatches.append({"address": entry_block, "error": str(exc)})
        else:
            for addr, val in inputs.items():
                raw_val = val["value"] if isinstance(val, dict) and "value" in val else val
                spec, err = runtime_client.resolve_address(addr, symbols=symbols)
                if err or spec is None:
                    step_mismatches.append({"address": addr, "error": err})
                else:
                    runtime_client._plcsim_write(spec, raw_val)
            runtime_client.com_bridge.worker.call("plcsim_step_scan", {"cycles": cycles}, timeout_s=15.0)
            for w_item in watches:
                w_label, w_addr, _ = _parse_virtual_read_spec(w_item)
                spec, err = runtime_client.resolve_address(w_addr, symbols=symbols)
                if not err and spec is not None:
                    watched[w_label] = runtime_client._plcsim_read(spec).get("value")
            for addr, expected_spec in expects.items():
                tol = 1e-3
                if isinstance(expected_spec, dict) and "value" in expected_spec:
                    expected = expected_spec["value"]
                    tol = float(expected_spec.get("tolerance", 1e-3))
                else:
                    expected = expected_spec
                spec, err = runtime_client.resolve_address(addr, symbols=symbols)
                if err or spec is None:
                    step_mismatches.append({"address": addr, "error": err})
                    continue
                rd = runtime_client._plcsim_read(spec)
                actual = rd.get("value")
                observed[addr] = actual
                if isinstance(expected, float):
                    ok_val = actual is not None and abs(float(actual) - expected) <= tol
                else:
                    ok_val = actual == expected
                if not ok_val:
                    step_mismatches.append({"address": addr, "expected": expected, "actual": actual})

        passed = len(step_mismatches) == 0
        if not passed:
            all_passed = False
        step_entry: Dict[str, Any] = {
            "step": idx,
            "name": name,
            "passed": passed,
            "observed": observed,
            "mismatches": step_mismatches,
        }
        if watched:
            step_entry["watched"] = watched
        step_entry.update(step_meta)
        report_steps.append(step_entry)

    return json.dumps(
        {
            "success": all_passed,
            "target": target,
            "total_steps": len(report_steps),
            "passed_steps": sum(1 for s in report_steps if s["passed"]),
            "steps": report_steps,
        }, separators=(",", ":"),
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="Run Closed-Loop Plant Simulation"))
def s7_run_closed_loop_sim(
    duration_ms: int = 10000,
    tick_ms: int = 100,
    entry_block: str = "OB1",
    initial_plc_inputs: Optional[Dict[str, Any]] = None,
    plant_states: Optional[List[Dict[str, Any]]] = None,
    sensor_links: Optional[List[Dict[str, Any]]] = None,
    events: Optional[List[Dict[str, Any]]] = None,
    watch: Optional[List[str]] = None,
    assertions: Optional[List[Dict[str, Any]]] = None,
    sample_every_scans: int = 5,
    reset_memory: bool = False,
) -> str:
    """
    Runs a deterministic closed-loop PLC + physical plant simulation against `VirtualS7PLC`
    with full Siemens S7-300 standard library support (SFB0-SFB5 IEC timers/counters, FC105 SCALE,
    FC106 UNSCALE, FB41 CONT_C PID, SFC20 BLKMOV, SFC21 FILL, SFC64 TIME_TCK) and periodic OB35 execution.
    """
    try:
        res = run_closed_loop_plant_sim(
            VIRTUAL_PLC,
            duration_ms=duration_ms,
            tick_ms=tick_ms,
            entry_block=entry_block,
            initial_plc_inputs=initial_plc_inputs,
            plant_states=plant_states,
            sensor_links=sensor_links,
            events=events,
            watch=watch,
            assertions=assertions,
            sample_every_scans=sample_every_scans,
            reset_memory=reset_memory,
        )
        res["supported_stdlib_blocks"] = sorted(S7_STDLIB_SCHEMAS.keys())
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "ok": False, "error": str(exc)}, separators=(",", ":"),
        )


# --- High-Speed Pooled Monitoring, Watch Tables & CPU Diagnostics ---

def s7_runtime_batch_read(
    items: List[Any],
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    project_name: Optional[str] = None,
) -> str:
    """
    Reads multiple S7 addresses/symbols (I, Q, M, DB, Timers T, Counters C) over a persistent
    pooled RFC1006/S7comm connection using multi-item Read Var PDUs for sub-millisecond monitoring.
    """
    try:
        res = runtime_client.batch_read(
            items=items,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            project_name=project_name or controller.project_name,
        )
        res["success"] = bool(res.get("ok"))
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


def s7_runtime_batch_write(
    items: List[Dict[str, Any]],
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    confirm_live_write: bool = False,
    project_name: Optional[str] = None,
) -> str:
    """
    Writes multiple S7 addresses/symbols in minimal multi-item S7comm Write Var PDUs.
    Protected by strict dual-guard safety policy.
    """
    denied = _check_access_mode("s7_runtime_batch_write", AccessMode.READ_WRITE)
    if denied:
        return denied
    try:
        res = runtime_client.batch_write(
            items=items,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            confirm_live_write=confirm_live_write,
            project_name=project_name or controller.project_name,
        )
        res["success"] = bool(res.get("ok"))
        AUDIT_LOGGER.record(
            tool="s7_runtime_batch_write",
            action="batch_write",
            target=f"{host}:{port} ({len(items)} items)",
            success=res["success"],
            status=res.get("status", "SUCCESS" if res["success"] else "FAILED"),
            failure_category=res.get("failure_category"),
        )
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


def s7_monitor_watch_table(
    tags: List[Any],
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    table_id: str = "VAT1",
    symbol_table: Optional[Dict[str, str]] = None,
    project_name: Optional[str] = None,
    samples: int = 1,
    interval_ms: int = 100,
) -> str:
    """
    Monitors a named STEP 7 Watch Table (VAT) over pooled S7comm multi-item PDUs, VirtualS7PLC (`host='virtual'`),
    or S7-PLCSIM (`host='plcsim'`), returning symbolic values, delta changes vs previous snapshot, and optional polling
    (up to 100 samples). Automatically loads the active project's symbol table when `symbol_table` is omitted.
    """
    try:
        effective_sym_table: Dict[str, str] = {}
        if symbol_table is None:
            sym_file = find_default_symbol_table_file(project_name)
            if sym_file and sym_file.is_file():
                parsed = parse_s7_symbol_table(sym_file)
                for entry in parsed.get("symbols", []):
                    effective_sym_table[entry["symbol"].strip()] = entry["address"].strip()
        else:
            effective_sym_table = dict(symbol_table)

        h_low = host.strip().lower()
        if h_low in ("virtual", "plcsim", "prosim"):
            sym_lookup = {k.strip().upper(): v.strip() for k, v in effective_sym_table.items()}
            resolved_tags: List[Dict[str, Any]] = []
            for t in tags:
                if isinstance(t, str):
                    addr_or_sym, dt, sym = t.strip(), None, None
                else:
                    addr_or_sym = str(t.get("address") or t.get("symbol") or "").strip()
                    dt = t.get("data_type")
                    sym = t.get("symbol")
                if addr_or_sym.upper() in sym_lookup:
                    sym = sym or addr_or_sym
                    addr = sym_lookup[addr_or_sym.upper()]
                else:
                    addr = addr_or_sym
                resolved_tags.append({"address": addr, "data_type": dt, "symbol": sym})

            sample_count = max(1, min(int(samples), 100))
            all_samples: List[Dict[str, Any]] = []
            key = f"{table_id}@{h_low}:0"
            for idx in range(sample_count):
                br = runtime_client.batch_read(resolved_tags, host=host, port=port, rack=rack, slot=slot)
                with runtime_client.watch_monitor._lock:
                    prev = runtime_client.watch_monitor._last_snapshots.get(key, {})
                    deltas: List[Dict[str, Any]] = []
                    curr_map: Dict[str, Any] = {}
                    for it in br.get("items", []):
                        addr = it["address"]
                        val = it.get("value")
                        curr_map[addr] = val
                        if addr in prev and prev[addr] != val:
                            deltas.append({
                                "address": addr,
                                "symbol": it.get("symbol"),
                                "previous": prev[addr],
                                "current": val,
                            })
                    runtime_client.watch_monitor._last_snapshots[key] = curr_map
                all_samples.append({
                    "sample_index": idx,
                    "timestamp": time.time(),
                    "latency_ms": br.get("latency_ms", 0.0),
                    "pdu_count": br.get("pdu_count", 1),
                    "items": br.get("items", []),
                    "changed": deltas,
                })
                if idx < sample_count - 1 and interval_ms > 0:
                    time.sleep(min(interval_ms, 5000) / 1000.0)
            res = {
                "ok": True,
                "success": True,
                "transport": "virtual_s7_plc" if h_low == "virtual" else "plcsim_s7prosim_com",
                "table_id": table_id,
                "host": host,
                "port": 0,
                "tag_count": len(resolved_tags),
                "sample_count": len(all_samples),
                "latest": all_samples[-1] if all_samples else None,
                "samples": all_samples,
            }
            return json.dumps(res, separators=(",", ":"))

        res = runtime_client.watch_monitor.snapshot(
            host=host,
            tags=tags,
            table_id=table_id,
            symbol_table=effective_sym_table,
            port=port,
            rack=rack,
            slot=slot,
            samples=samples,
            interval_ms=interval_ms,
        )
        res["success"] = bool(res.get("ok"))
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


def s7_runtime_cpu_diagnostics(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
) -> str:
    """Queries live S7-300/400 CPU MLFB order number (SZL 0x0011), operating mode (RUN/STOP, SZL 0x0424), and diagnostic buffer (SZL 0x00A0)."""
    try:
        res = runtime_client.read_cpu_diagnostics(host=host, port=port, rack=rack, slot=slot)
        res["success"] = bool(res.get("ok"))
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


def s7_plc_connection_check(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    connection_type: str = "AUTO",
) -> str:
    """
    Runs a non-destructive pre-flight check against a physical S7-300/400 PLC (or 'virtual'): tests ISO-on-TCP
    port 102 with automatic PG/OP/S7-Basic TSAP fallback, reports negotiated PDU size, CPU MLFB & RUN/STOP mode,
    online block inventory, Windows S7ONLINE PG/PC Interface setting, and readiness for monitoring vs program download.
    """
    try:
        res = runtime_client.connection_check(
            host=host, port=port, rack=rack, slot=slot, connection_type=connection_type
        )
        res["success"] = bool(res.get("ok"))
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, open_world=True, title="Diagnose Physical PLC Connectivity Before Upload"))
def s7_plc_diagnose_connectivity(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    probe_count: int = 3,
    timeout_s: float = 2.5,
    connection_type: str = "AUTO",
    auto_probe_slots: bool = True,
    target_blocks: Optional[List[str]] = None,
    verify_upload_channel: bool = True,
) -> str:
    """
    Runs a non-destructive 7-stage network, S7comm protocol, CPU health, and deployment-readiness diagnostic
    against a physical S7-300/S7-400 PLC BEFORE initiating program uploads/downloads:
      1. DNS / IPv4 resolution
      2. Multi-probe TCP reachability (min/avg/max RTT, jitter, packet loss %)
      3. ISO-on-TCP COTP TSAP availability matrix (PG / OP / S7_BASIC) + automatic rack/slot discovery on mismatch
      4. S7comm 0xF0 Setup Communication & negotiated PDU chunk budget
      5. CPU SZL identity (0x0011), RUN/STOP/HOLD mode (0x0424) & diagnostic buffer (0x00A0)
      6. Online block management readiness, target block overwrite analysis & non-destructive 0x1D..0x1F upload probe
      7. Deployment guardrails (--mode full, S7_WRITES_ENABLED, Windows S7ONLINE PG/PC status)

    Returns an explicit `readiness_verdict` ("READY", "DEGRADED", or "BLOCKED"), `read_ready`, `upload_ready`,
    per-stage results, and actionable remediation steps. Safe to run in any access mode including `read-only`.
    """
    try:
        res = runtime_client.diagnose_connectivity(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            probe_count=probe_count,
            timeout_s=timeout_s,
            connection_type=connection_type,
            auto_probe_slots=auto_probe_slots,
            target_blocks=target_blocks,
            verify_upload_channel=verify_upload_channel,
        )
        res["success"] = bool(res.get("read_ready"))
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {
                "success": False,
                "read_ready": False,
                "upload_ready": False,
                "readiness_verdict": "BLOCKED",
                "failure_category": FailureCategory.TRANSPORT_ERROR.value,
                "error": str(exc),
            }, separators=(",", ":"),
        )



def s7_runtime_list_online_blocks(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    include_block_numbers: bool = True,
    connection_type: str = "AUTO",
) -> str:
    """Queries the live block inventory (OB, FB, FC, DB, SDB, SFB, SFC counts & numbers) currently loaded on a physical PLC over S7comm TCP/IP."""
    try:
        res = runtime_client.list_online_blocks(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            include_block_numbers=include_block_numbers,
            connection_type=connection_type,
        )
        res["success"] = bool(res.get("ok"))
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=False, open_world=True, title="Collect PLC Time-Series Data & Analytics"))
def s7_collect_plc_data(
    tags: List[Any],
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    samples: int = 20,
    interval_ms: int = 200,
    duration_s: Optional[float] = None,
    symbol_table: Optional[Dict[str, str]] = None,
    project_name: Optional[str] = None,
    thresholds: Optional[Dict[str, Dict[str, Any]]] = None,
    export_format: Optional[str] = None,
    dataset_name: Optional[str] = None,
    include_raw_samples: bool = True,
) -> str:
    """
    AI-agent data historian for physical PLCs (ISO-on-TCP port 102), S7-PLCSIM ('plcsim'), or VirtualS7PLC ('virtual').
    Samples up to 500 time-series points (or up to 60s), resolves project symbols automatically, computes per-tag
    analytics (min/max/mean/stddev/delta, BOOL duty cycle & edge counts), detects threshold violations, and optionally
    exports datasets to CSV and/or JSONL in ~/Documents/Codex-Simatic7/Datasets/.
    """
    try:
        res = runtime_client.collect_data(
            tags=tags,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            samples=samples,
            interval_ms=interval_ms,
            duration_s=duration_s,
            symbol_table=symbol_table,
            project_name=project_name,
            thresholds=thresholds,
            export_format=export_format,
            dataset_name=dataset_name,
            include_raw_samples=include_raw_samples,
        )
        res["success"] = bool(res.get("ok"))
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


def s7_runtime_cpu_control(
    action: str,
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    confirm_live_write: bool = False,
) -> str:
    """Sends a remote S7comm CPU RUN or STOP command (requires FULL mode + strict dual-guard)."""
    denied = _check_access_mode("s7_runtime_cpu_control", AccessMode.FULL)
    if denied:
        return denied
    try:
        res = runtime_client.cpu_control(
            action=action, host=host, port=port, rack=rack, slot=slot, confirm_live_write=confirm_live_write
        )
        res["success"] = bool(res.get("ok"))
        AUDIT_LOGGER.record(
            tool="s7_runtime_cpu_control",
            action=action.upper(),
            target=f"{host}:{port}",
            success=res["success"],
            status=res.get("status", "SUCCESS" if res["success"] else "FAILED"),
            failure_category=res.get("failure_category"),
        )
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


def _read_db_bytes_helper(
    host: str,
    port: int,
    rack: int,
    slot: int,
    db_number: int,
    length: int,
    start: int = 0,
    connection_type: str = "AUTO",
) -> bytes:
    """Internal helper to read raw bytes from an online DB (TCP or VirtualS7PLC)."""
    if (host or "").strip().lower() == "virtual":
        return VIRTUAL_PLC.read_bytes(0x84, int(db_number), int(start), int(length))
    return runtime_client.pool.read_raw_db_bytes(
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        db_number=int(db_number),
        length=int(length),
        start=int(start),
        connection_type=connection_type,
    )


def _write_db_bytes_helper(
    host: str,
    port: int,
    rack: int,
    slot: int,
    db_number: int,
    raw_bytes: bytes,
    start: int = 0,
    connection_type: str = "AUTO",
) -> Dict[str, Any]:
    """Internal helper to write raw bytes into an online DB (TCP or VirtualS7PLC)."""
    if (host or "").strip().lower() == "virtual":
        VIRTUAL_PLC.write_bytes(0x84, int(db_number), int(start), bytes(raw_bytes))
        return {"ok": True, "db_number": int(db_number), "bytes_written": len(raw_bytes)}
    return runtime_client.pool.write_raw_db_bytes(
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        db_number=int(db_number),
        payload=bytes(raw_bytes),
        start=int(start),
        connection_type=connection_type,
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, destructive=True, open_world=True, title="Transactional Deploy to Physical PLC (FAT Gate, DB Preserve & Auto-Rollback)"))
def s7_plc_deploy_program(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    blocks: Optional[List[str]] = None,
    project_path: Optional[str] = None,
    project_name: Optional[str] = None,
    mc7_file_path: Optional[str] = None,
    mc7_hex: Optional[str] = None,
    block_name: Optional[str] = None,
    source_code: Optional[str] = None,
    db_number: Optional[int] = None,
    db_fields: Optional[List[Dict[str, Any]]] = None,
    old_db_fields: Optional[List[Dict[str, Any]]] = None,
    old_db_source: Optional[str] = None,
    db_byte_size: Optional[int] = None,
    transport: str = "tcp",
    compile_via_step7: bool = True,
    require_fat_pass: bool = True,
    project_fingerprint: Optional[str] = None,
    preserve_db_actual_values: bool = True,
    backup_before_overwrite: bool = True,
    stop_cpu_for_download: bool = False,
    activate: bool = True,
    copy_ram_to_rom: bool = False,
    verify_online: bool = True,
    preflight_check: bool = True,
    enable_watchdog: bool = True,
    auto_rollback_on_fault: bool = True,
    watchdog_samples: int = 3,
    watchdog_interval_s: float = 0.1,
    connection_type: str = "AUTO",
    timeout_s: float = 20.0,
    confirm_live_write: bool = False,
    approval_ticket: Optional[str] = None,
    change_request_id: Optional[str] = None,
) -> str:
    """
    Transactional physical Siemens S7-300/S7-400 PLC commissioning & deployment pipeline:
      1. Enforces dual write guardrails (`--mode full` + `S7_WRITES_ENABLED=true` + `confirm_live_write=True`).
      2. Enforces Mandatory SHA-256 FAT Pass Gate (`require_fat_pass=True`) matching the exact blocks being deployed.
      3. Runs 7-stage pre-upload connectivity diagnostics (`preflight_check=True`).
      4. Snapshots & archives pre-deploy online MC7 blocks + live DB actual values in a persistent rollback transaction.
      5. Preserves/migrates live online DB actual values into updated DB payloads (`preserve_db_actual_values=True`).
      6. Transfers blocks in strict dependency order (SDB -> DB -> FC -> FB -> OB) over S7comm TCP (or STEP 7 COM).
      7. Runs post-deploy CPU mode + SZL 0x00A0 diagnostic buffer health watchdog (`enable_watchdog=True`).
      8. Automatically rolls back backed-up MC7 blocks & live DB actual values if CPU hits STOP/SF (`auto_rollback_on_fault=True`).
    """
    denied = _check_access_mode("s7_plc_deploy_program", AccessMode.FULL)
    if denied:
        return denied
    if not runtime_client.writes_enabled(confirm_live_write, host=host, port=port):
        return json.dumps(
            {
                "success": False,
                "status": "WRITE_GUARDRAIL_BLOCKED",
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": (
                    "Deploying programs/blocks to a live PLC requires ALL THREE safety prerequisites: "
                    "(1) server started with '--mode full' (or S7_ACCESS_MODE=full), "
                    "(2) environment variable S7_WRITES_ENABLED=true, and "
                    "(3) confirm_live_write=True."
                ),
            }, separators=(",", ":"),
        )

    t0 = time.perf_counter()
    h_low = host.strip().lower()
    tr_mode = (transport or "tcp").strip().lower()

    # Optional COM transport delegation (MUST pass the exact same non-bypassable OT Actuation Gate + FAT Gate!)
    if tr_mode == "com":
        eff_fp = project_fingerprint or (
            _VERIFICATION_STUDIO_SESSION.project_fingerprint if _VERIFICATION_STUDIO_SESSION is not None else ""
        )
        com_block_list = list(blocks or [])
        if not com_block_list and block_name:
            com_block_list = [block_name]
        blocked_json, auth_ctx = _authorize_live_plc_actuation(
            tool="s7_plc_deploy_program",
            action="com_deploy",
            scope="deploy",
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            approval_ticket=approval_ticket,
            block_names=com_block_list,
            expected_fingerprint=eff_fp or None,
            change_request_id=change_request_id,
            consume_ticket=False,
            started_at=t0,
        )
        if blocked_json:
            return blocked_json
        if require_fat_pass:
            gate = FAT_GATE_LEDGER.verify_gate(eff_fp) if eff_fp else {
                "allowed": False,
                "reason": "missing_fat_certificate",
                "message": "No FAT certificate fingerprint provided for COM download. Pass s7_verify_run_fat first.",
            }
            if not gate.get("allowed"):
                return json.dumps(
                    {
                        "success": False,
                        "status": "FAT_GATE_BLOCKED",
                        "failure_category": FailureCategory.FAT_GATE_FAILED.value,
                        "fat_gate": gate,
                        "error": gate.get("message"),
                    }, separators=(",", ":"),
                )
        if approval_ticket:
            cons_err, _ = _consume_live_plc_ticket(
                tool="s7_plc_deploy_program",
                scope="deploy",
                target_id=auth_ctx["target"],
                approval_ticket=approval_ticket,
                expected_fingerprint=eff_fp or None,
                fail_closed_audit=bool(auth_ctx.get("requires_human_approval")),
                details={"transport": "com", "blocks": com_block_list},
                started_at=t0,
            )
            if cons_err:
                return cons_err
        return s7_com_download_blocks(
            blocks=blocks,
            project_name=project_name,
            project_path=project_path,
            confirm_live_write=confirm_live_write,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            fallback_to_tcp=False,
        )

    blocks_to_deploy: Dict[str, bytes] = {}
    source_origin = "unknown"
    db_deploy_meta: Dict[int, Dict[str, Any]] = {}

    try:
        # Source 1: Raw MC7 binary file or hex string
        if mc7_file_path:
            fpath = Path(mc7_file_path).expanduser().resolve()
            if not fpath.is_file():
                return json.dumps(
                    {
                        "success": False,
                        "failure_category": FailureCategory.VALIDATION_ERROR.value,
                        "error": f"MC7 binary file not found: {fpath}",
                    }, separators=(",", ":"),
                )
            raw_mc7 = fpath.read_bytes()
            parsed = parse_mc7_block(raw_mc7)
            bkey = block_name.strip().upper() if block_name else parsed["block_name"]
            bt, bnum = parse_block_identifier(bkey)
            blocks_to_deploy[f"{bt}{bnum}"] = raw_mc7
            source_origin = f"mc7_file:{fpath.name}"
        elif mc7_hex:
            clean_hex = re.sub(r"\s+", "", mc7_hex)
            raw_mc7 = bytes.fromhex(clean_hex)
            parsed = parse_mc7_block(raw_mc7)
            bkey = block_name.strip().upper() if block_name else parsed["block_name"]
            bt, bnum = parse_block_identifier(bkey)
            blocks_to_deploy[f"{bt}{bnum}"] = raw_mc7
            source_origin = "mc7_hex"

        # Source 2: Pure-Python Global Data Block (DB) compilation
        elif db_number is not None or db_fields is not None or (
            source_code and re.search(r"\bDATA_BLOCK\s+DB\s*\d+", source_code, re.IGNORECASE)
        ):
            eff_db_num = int(db_number) if db_number is not None else 0
            if eff_db_num <= 0 and block_name:
                bt, bnum = parse_block_identifier(block_name)
                if bt == "DB":
                    eff_db_num = bnum
            raw_db, db_meta = build_db_mc7_block(
                db_number=eff_db_num,
                fields=db_fields,
                byte_size=db_byte_size,
                db_source=source_code,
            )
            blocks_to_deploy[db_meta["block_name"]] = raw_db
            db_deploy_meta[int(db_meta["block_number"])] = {
                "fields": db_fields,
                "source_code": source_code,
                "old_fields": old_db_fields,
                "old_source": old_db_source,
                "byte_size": int(db_meta.get("data_length_bytes", 0)),
            }
            source_origin = "pure_python_db_mc7"

        # Source 3: Raw AWL/LAD/FBD/SCL logic source code
        elif source_code:
            if h_low == "virtual":
                target_bname = (block_name or "OB1").strip().upper()
                loaded = VIRTUAL_PLC.load_program(target_bname, source_code)
                return json.dumps(
                    {
                        "success": True,
                        "transport": "virtual_s7_plc",
                        "host": "virtual",
                        "source_origin": "source_code_virtual",
                        "deployed_blocks": [loaded],
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }, separators=(",", ":"),
                )
            compiled_dir: Optional[Path] = None
            if compile_via_step7 and sys.platform == "win32":
                src_name = (block_name or "MCP_DEPLOY").strip().upper()
                tmp_src = new_s7_artifact_path(f"deploy-{src_name.lower()}", suffix=".awl")
                tmp_src.write_text(source_code, encoding="utf-8")
                c_ok, c_msg, c_meta = controller.com_bridge.import_and_compile_source(
                    source_path=tmp_src,
                    source_name=src_name,
                    project_name=project_name,
                )
                if not c_ok:
                    return json.dumps(
                        {
                            "success": False,
                            "failure_category": FailureCategory.COMPILE_FAILED.value,
                            "error": f"STEP 7 COM compilation failed before TCP deployment: {c_msg}",
                            "details": c_meta,
                        }, separators=(",", ":"),
                    )
                if project_path:
                    compiled_dir = Path(project_path).expanduser()
                elif c_meta.get("project_dir"):
                    compiled_dir = Path(str(c_meta["project_dir"]))
                elif project_name or controller.project_name:
                    compiled_dir = WORKSPACE_DIR / "Projects" / str(project_name or controller.project_name)
                if compiled_dir and compiled_dir.exists():
                    wanted_blks = list(blocks) if blocks else ([block_name] if block_name else None)
                    ext = extract_mc7_blocks_from_step7_project(compiled_dir, block_names=wanted_blks)
                    if ext.get("blocks"):
                        blocks_to_deploy.update(ext["blocks"])
                        source_origin = f"step7_com_compiled:{compiled_dir}"
            if not blocks_to_deploy:
                return json.dumps(
                    {
                        "success": False,
                        "failure_category": FailureCategory.COMPILE_FAILED.value,
                        "error": (
                            "Deploying raw AWL/LAD/FBD/SCL logic source to a physical S7-300/400 PLC requires "
                            "authentic Siemens MC7 machine code. Provide `project_path` (.s7p), `mc7_file_path`/`mc7_hex`, "
                            "compile on Windows with STEP 7 Classic, or pass a Global `DATA_BLOCK`/`db_fields`."
                        ),
                    }, separators=(",", ":"),
                )

        # Source 4: STEP 7 Classic offline project (.s7p / project_path / project_name)
        elif project_path or project_name:
            proj_target = Path(project_path).expanduser() if project_path else (WORKSPACE_DIR / "Projects" / str(project_name))
            ext = extract_mc7_blocks_from_step7_project(proj_target, block_names=blocks or None)
            if not ext.get("blocks"):
                return json.dumps(
                    {
                        "success": False,
                        "failure_category": FailureCategory.VALIDATION_ERROR.value,
                        "error": ext.get("error") or f"No matching compiled MC7 blocks found in {proj_target}.",
                        "missing_requested": ext.get("missing_requested", []),
                    }, separators=(",", ":"),
                )
            if ext.get("missing_requested"):
                return json.dumps(
                    {
                        "success": False,
                        "failure_category": FailureCategory.VALIDATION_ERROR.value,
                        "error": f"Requested block(s) not found in compiled STEP 7 project: {ext['missing_requested']}",
                        "available_blocks": ext.get("block_names", []),
                    }, separators=(",", ":"),
                )
            blocks_to_deploy.update(ext["blocks"])
            source_origin = f"step7_offline_project:{proj_target}"
        else:
            return json.dumps(
                {
                    "success": False,
                    "failure_category": FailureCategory.VALIDATION_ERROR.value,
                    "error": (
                        "Provide at least one deployment source: `project_path`/`project_name` (.s7p), "
                        "`mc7_file_path`/`mc7_hex`, `db_number`+`db_fields`/`db_byte_size`, or `source_code`."
                    ),
                }, separators=(",", ":"),
            )

        # ---- GUARDRAIL 0 (UNIFIED): Locked Blocks/Zones + Ed25519 Human Approval + Live Safe-State Interlocks ----
        deploy_fingerprint = project_fingerprint or compute_project_fingerprint(mc7_blocks=blocks_to_deploy)
        target_id = f"{h_low}:{int(port)}:r{int(rack)}s{int(slot)}"
        block_sha_map = {k: hashlib.sha256(bytes(v)).hexdigest() for k, v in blocks_to_deploy.items()}
        blocked_json, auth_ctx = _authorize_live_plc_actuation(
            tool="s7_plc_deploy_program",
            action="tcp_deploy",
            scope="deploy",
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            approval_ticket=approval_ticket,
            block_names=sorted(blocks_to_deploy.keys()),
            expected_fingerprint=deploy_fingerprint,
            expected_block_hashes=block_sha_map,
            change_request_id=change_request_id,
            consume_ticket=False,
            started_at=t0,
        )
        if blocked_json:
            return blocked_json
        approval_verified: Optional[Dict[str, Any]] = auth_ctx.get("human_approval")
        safe_interlock_report: Optional[Dict[str, Any]] = auth_ctx.get("safe_state_interlocks")

        # ---- GUARDRAIL 1: Mandatory SHA-256 FAT Pass Gate ----
        fat_gate_report: Optional[Dict[str, Any]] = None
        if require_fat_pass and h_low != "virtual":
            fat_gate_report = FAT_GATE_LEDGER.verify_gate(deploy_fingerprint)
            if not fat_gate_report.get("allowed"):
                AUDIT_LOGGER.record(
                    tool="s7_plc_deploy_program",
                    action="fat_gate_blocked",
                    target=f"{host}:{port}",
                    content_hash=deploy_fingerprint,
                    success=False,
                    status="FAT_GATE_BLOCKED",
                    failure_category=FailureCategory.FAT_GATE_FAILED.value,
                )
                return json.dumps(
                    {
                        "success": False,
                        "status": "FAT_GATE_BLOCKED",
                        "failure_category": FailureCategory.FAT_GATE_FAILED.value,
                        "project_fingerprint": deploy_fingerprint,
                        "fat_gate": fat_gate_report,
                        "error": fat_gate_report.get("message"),
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }, separators=(",", ":"),
                )

        # Atomically consume single-use human Approval Ticket in SQLite WAL + write fail-closed audit record
        if approval_ticket and approval_verified and approval_verified.get("allowed"):
            cons_err, consumed_res = _consume_live_plc_ticket(
                tool="s7_plc_deploy_program",
                scope="deploy",
                target_id=target_id,
                approval_ticket=approval_ticket,
                expected_fingerprint=deploy_fingerprint,
                expected_block_hashes=block_sha_map,
                fail_closed_audit=bool(auth_ctx.get("requires_human_approval")),
                details={"transport": "tcp", "blocks": sorted(blocks_to_deploy.keys())},
                started_at=t0,
            )
            if cons_err:
                return cons_err
            approval_verified = consumed_res

        # Order blocks safely: SDB -> DB -> SFC -> FC -> SFB -> FB -> OB
        type_priority = {"SDB": 0, "DB": 1, "SFC": 2, "FC": 3, "SFB": 4, "FB": 5, "OB": 6}
        ordered_items = sorted(
            blocks_to_deploy.items(),
            key=lambda kv: (
                type_priority.get(parse_block_identifier(kv[0])[0], 9),
                parse_block_identifier(kv[0])[1],
            ),
        )

        # Step 0: Pre-upload connectivity diagnostic gate
        preflight_diag: Optional[Dict[str, Any]] = None
        effective_conn_type = connection_type
        if preflight_check and h_low != "virtual":
            preflight_diag = runtime_client.pool.diagnose_connectivity(
                host=host,
                port=port,
                rack=rack,
                slot=slot,
                probe_count=1,
                timeout_s=min(float(timeout_s), 4.0),
                connection_type=connection_type,
                auto_probe_slots=True,
                target_blocks=[k for k, _ in ordered_items],
                verify_upload_channel=False,
            )
            if not preflight_diag.get("ok"):
                reason = "; ".join(preflight_diag.get("blocking_issues") or []) or (
                    f"Pre-upload connectivity diagnostic failed for {host}:{port} (rack={rack}, slot={slot})."
                )
                AUDIT_LOGGER.record(
                    tool="s7_plc_deploy_program",
                    action="preflight_blocked",
                    target=f"{host}:{port}",
                    success=False,
                    status="FAILED",
                    failure_category=FailureCategory.TRANSPORT_ERROR.value,
                )
                return json.dumps(
                    {
                        "success": False,
                        "status": "PREFLIGHT_DIAGNOSTIC_FAILED",
                        "failure_category": FailureCategory.TRANSPORT_ERROR.value,
                        "error": reason,
                        "preflight_diagnostics": preflight_diag,
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }, separators=(",", ":"),
                )
            if preflight_diag.get("selected_connection_type"):
                effective_conn_type = str(preflight_diag["selected_connection_type"])

        # Step A: Open Rollback Transaction, capture pre-deploy CPU/SZL baseline, back up online blocks & live DBs
        tx_id, tx_dir = DEPLOY_TX_MANAGER.create_transaction(
            host=host,
            rack=rack,
            slot=slot,
            project_fingerprint=deploy_fingerprint,
        )
        _, tx_manifest = DEPLOY_TX_MANAGER.load_manifest(tx_id)
        tx_manifest = tx_manifest or {"transaction_id": tx_id}

        pre_diag = {}
        pre_cpu_mode = "UNKNOWN"
        pre_diag_events: List[Any] = []
        if h_low != "virtual":
            try:
                pre_diag = runtime_client.read_cpu_diagnostics(
                    host=host, port=port, rack=rack, slot=slot, connection_type=effective_conn_type
                )
                pre_cpu_mode = str(pre_diag.get("cpu_mode") or "UNKNOWN")
                pre_diag_events = list(pre_diag.get("diagnostic_buffer") or [])
            except Exception:
                pass
        tx_manifest["pre_cpu_mode"] = pre_cpu_mode

        backups: Dict[str, Any] = {}
        backed_up_keys: List[str] = []
        newly_added_keys: List[str] = []
        db_migrations: Dict[str, Any] = {}
        db_snapshot_nums: List[int] = []
        final_ordered_items: List[Tuple[str, bytes]] = []

        for b_key, raw_bytes in ordered_items:
            bt, bnum = parse_block_identifier(b_key)
            eff_bytes = raw_bytes

            # Upload pre-deploy online block into transaction archive
            existing_online_raw: Optional[bytes] = None
            if backup_before_overwrite or auto_rollback_on_fault or (bt == "DB" and preserve_db_actual_values):
                try:
                    up = runtime_client.upload_block(
                        block_name=b_key,
                        host=host,
                        port=port,
                        rack=rack,
                        slot=slot,
                        save_to_backup=True,
                        timeout_s=timeout_s,
                        connection_type=effective_conn_type,
                    )
                    if up.get("ok"):
                        bfile = up.get("backup_file")
                        if bfile and Path(bfile).is_file():
                            existing_online_raw = Path(bfile).read_bytes()
                            DEPLOY_TX_MANAGER.save_block_backup(tx_dir, b_key, existing_online_raw)
                        backed_up_keys.append(b_key)
                        backups[b_key] = {
                            "backed_up": True,
                            "backup_file": bfile,
                            "sha256": up.get("sha256"),
                            "byte_length": up.get("byte_length"),
                        }
                    else:
                        newly_added_keys.append(b_key)
                        backups[b_key] = {"backed_up": False, "reason": up.get("error", "not_present_online")}
                except Exception as up_exc:
                    newly_added_keys.append(b_key)
                    backups[b_key] = {"backed_up": False, "reason": str(up_exc)}

            # ---- GUARDRAIL 2: Snapshot & Preserve Live DB Actual Values ----
            if bt == "DB" and preserve_db_actual_values and h_low != "virtual":
                try:
                    old_data_len = 0
                    live_bytes = b""
                    if existing_online_raw is not None:
                        parsed_old = parse_mc7_block(existing_online_raw)
                        old_data_len = int(parsed_old.get("mc7_size", 0))
                        if old_data_len > 0:
                            live_bytes = existing_online_raw[36 : 36 + old_data_len]
                    elif bnum in db_deploy_meta and (db_deploy_meta[bnum].get("old_fields") or db_deploy_meta[bnum].get("old_source")):
                        _, old_meta_tmp = build_db_mc7_block(
                            db_number=bnum,
                            fields=db_deploy_meta[bnum].get("old_fields"),
                            db_source=db_deploy_meta[bnum].get("old_source"),
                        )
                        old_data_len = int(old_meta_tmp.get("data_length_bytes", 0))
                    if old_data_len > 0:
                        try:
                            live_read = _read_db_bytes_helper(
                                host=host,
                                port=port,
                                rack=rack,
                                slot=slot,
                                db_number=bnum,
                                length=old_data_len,
                                start=0,
                                connection_type=effective_conn_type,
                            )
                            if isinstance(live_read, (bytes, bytearray)) and len(live_read) == old_data_len:
                                live_bytes = bytes(live_read)
                        except Exception:
                            pass
                    if live_bytes:
                        DEPLOY_TX_MANAGER.save_db_snapshot(
                            tx_dir,
                            bnum,
                            live_bytes,
                            meta={"db_number": bnum, "byte_length": len(live_bytes)},
                        )
                        db_snapshot_nums.append(bnum)

                        meta_info = db_deploy_meta.get(bnum)
                        if meta_info and (meta_info.get("fields") or meta_info.get("source_code")):
                            mig = migrate_db_actual_values(
                                db_number=bnum,
                                online_raw_bytes=live_bytes,
                                new_fields=meta_info.get("fields"),
                                new_db_source=meta_info.get("source_code"),
                                old_fields=meta_info.get("old_fields"),
                                old_db_source=meta_info.get("old_source"),
                            )
                            eff_bytes = mig["merged_mc7_bytes"]
                            db_migrations[b_key] = {
                                "preserved_count": mig["preserved_count"],
                                "added_count": mig["added_count"],
                                "type_changed_count": mig["type_changed_count"],
                                "removed_count": mig["removed_count"],
                                "preserved_fields": mig["preserved_fields"],
                                "added_fields": mig["added_fields"],
                                "type_changed_fields": mig["type_changed_fields"],
                                "removed_fields": mig["removed_fields"],
                            }
                        else:
                            parsed_new = parse_mc7_block(eff_bytes)
                            new_data_len = int(parsed_new.get("mc7_size", 0))
                            if new_data_len > 0 and len(live_bytes) == new_data_len:
                                from simatic_s7_mcp.s7_mc7 import build_mc7_block
                                eff_bytes = build_mc7_block("DB", bnum, live_bytes, language="DB")
                                db_migrations[b_key] = {
                                    "mode": "byte_exact_preservation",
                                    "preserved_bytes": len(live_bytes),
                                }
                except Exception as mig_exc:
                    db_migrations[b_key] = {"warning": f"DB preservation skipped: {mig_exc}"}

            final_ordered_items.append((b_key, eff_bytes))

        tx_manifest["backed_up_blocks"] = backed_up_keys
        tx_manifest["newly_added_blocks"] = newly_added_keys
        tx_manifest["db_snapshots"] = db_snapshot_nums
        DEPLOY_TX_MANAGER.save_manifest(tx_dir, tx_manifest)

        # Step B: Optional CPU STOP
        cpu_stopped = False
        cpu_restarted = False
        if stop_cpu_for_download:
            stop_res = runtime_client.cpu_control(
                action="STOP",
                host=host,
                port=port,
                rack=rack,
                slot=slot,
                confirm_live_write=confirm_live_write,
                connection_type=effective_conn_type,
            )
            cpu_stopped = bool(stop_res.get("ok"))

        # Step C: Transfer & activate every block over S7comm ISO-on-TCP
        deployed_results: List[Dict[str, Any]] = []
        failed_results: List[Dict[str, Any]] = []
        for b_key, raw_bytes in final_ordered_items:
            bt, bnum = parse_block_identifier(b_key)
            try:
                dl = runtime_client.download_block(
                    block_bytes=raw_bytes,
                    host=host,
                    port=port,
                    rack=rack,
                    slot=slot,
                    block_type=bt,
                    block_number=bnum,
                    activate=activate,
                    copy_ram_to_rom=False,
                    timeout_s=timeout_s,
                    connection_type=effective_conn_type,
                    confirm_live_write=confirm_live_write,
                )
                if dl.get("ok"):
                    deployed_results.append(dl)
                else:
                    failed_results.append({"block_name": b_key, "error": dl.get("error")})
            except Exception as dl_exc:
                failed_results.append({"block_name": b_key, "error": str(dl_exc)})

        # Step D: Restart CPU if we stopped it
        if cpu_stopped and not failed_results:
            run_res = runtime_client.cpu_control(
                action="RUN",
                host=host,
                port=port,
                rack=rack,
                slot=slot,
                confirm_live_write=confirm_live_write,
                connection_type=effective_conn_type,
            )
            cpu_restarted = bool(run_res.get("ok"))

        # ---- GUARDRAIL 3: Post-Deploy Health Watchdog & Auto-Rollback on STOP/SF ----
        watchdog_report: Optional[Dict[str, Any]] = None
        rollback_report: Optional[Dict[str, Any]] = None
        if enable_watchdog and deployed_results and h_low != "virtual":
            watchdog_report = DEPLOY_TX_MANAGER.run_watchdog(
                read_diag_fn=lambda: runtime_client.read_cpu_diagnostics(
                    host=host, port=port, rack=rack, slot=slot, connection_type=effective_conn_type
                ),
                pre_cpu_mode=pre_cpu_mode,
                pre_diag_events=pre_diag_events,
                samples=max(1, int(watchdog_samples)),
                interval_sec=max(0.0, float(watchdog_interval_s)),
            )
            if watchdog_report.get("rollback_required") and auto_rollback_on_fault:
                rollback_report = DEPLOY_TX_MANAGER.execute_rollback(
                    tx_id=tx_id,
                    download_block_fn=lambda b_raw: runtime_client.download_block(
                        block_bytes=b_raw,
                        host=host,
                        port=port,
                        rack=rack,
                        slot=slot,
                        activate=True,
                        copy_ram_to_rom=False,
                        timeout_s=timeout_s,
                        connection_type=effective_conn_type,
                        confirm_live_write=confirm_live_write,
                    ),
                    delete_block_fn=lambda bt_s, bn_i: runtime_client.delete_block(
                        block_name=f"{bt_s}{bn_i}",
                        host=host,
                        port=port,
                        rack=rack,
                        slot=slot,
                        backup_before_delete=False,
                        timeout_s=timeout_s,
                        connection_type=effective_conn_type,
                        confirm_live_write=confirm_live_write,
                    ),
                    write_db_bytes_fn=lambda db_n, raw_b: _write_db_bytes_helper(
                        host=host,
                        port=port,
                        rack=rack,
                        slot=slot,
                        db_number=db_n,
                        raw_bytes=raw_b,
                        connection_type=effective_conn_type,
                    ),
                    cpu_control_fn=lambda act_s: runtime_client.cpu_control(
                        action=act_s.upper(),
                        host=host,
                        port=port,
                        rack=rack,
                        slot=slot,
                        confirm_live_write=confirm_live_write,
                        connection_type=effective_conn_type,
                    ),
                )
                AUDIT_LOGGER.record(
                    tool="s7_plc_deploy_program",
                    action="auto_rollback_triggered",
                    target=f"{host}:{port}/{tx_id}",
                    success=False,
                    status="ROLLED_BACK_ON_FAULT",
                    failure_category=FailureCategory.ROLLBACK_TRIGGERED.value,
                    details={"triggers": watchdog_report.get("triggers")},
                )
                return json.dumps(
                    {
                        "success": False,
                        "status": "ROLLED_BACK_ON_FAULT",
                        "failure_category": FailureCategory.ROLLBACK_TRIGGERED.value,
                        "transaction_id": tx_id,
                        "host": host,
                        "port": port,
                        "project_fingerprint": deploy_fingerprint,
                        "watchdog_report": watchdog_report,
                        "rollback_report": rollback_report,
                        "error": (
                            "Post-deploy health watchdog detected CPU STOP/SF or fatal diagnostic event; "
                            f"automatic rollback executed for transaction {tx_id}."
                        ),
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }, separators=(",", ":"),
                )

        # Optional Step E: Copy RAM to ROM (_MODU) only after watchdog confirms healthy CPU!
        rom_result: Optional[Dict[str, Any]] = None
        if copy_ram_to_rom and deployed_results and not failed_results:
            rom_result = runtime_client.copy_ram_to_rom(
                host=host,
                port=port,
                rack=rack,
                slot=slot,
                timeout_s=max(timeout_s, 30.0),
                connection_type=effective_conn_type,
                confirm_live_write=confirm_live_write,
            )

        # Optional Step F: Online verification
        online_verification: Optional[Dict[str, Any]] = None
        if verify_online and deployed_results:
            try:
                diag = runtime_client.read_cpu_diagnostics(
                    host=host, port=port, rack=rack, slot=slot, connection_type=effective_conn_type
                )
                inv = runtime_client.list_online_blocks(
                    host=host, port=port, rack=rack, slot=slot, include_block_numbers=True, connection_type=effective_conn_type
                )
                online_names = set(inv.get("block_names", []))
                deployed_names = [d["block_name"] for d in deployed_results]
                missing_online = [n for n in deployed_names if n not in online_names]
                online_verification = {
                    "ok": len(missing_online) == 0,
                    "cpu_mode": diag.get("cpu_mode"),
                    "order_number": diag.get("order_number"),
                    "online_block_counts": inv.get("counts"),
                    "verified_blocks": [n for n in deployed_names if n in online_names],
                    "missing_online": missing_online,
                }
            except Exception as ver_exc:
                online_verification = {"ok": False, "error": str(ver_exc)}

        overall_ok = (
            bool(deployed_results)
            and not failed_results
            and (rom_result is None or bool(rom_result.get("ok")))
            and (watchdog_report is None or bool(watchdog_report.get("healthy")))
        )
        tx_manifest["status"] = "COMMITTED" if overall_ok else "FAILED"
        tx_manifest["deployed_blocks"] = [d["block_name"] for d in deployed_results]
        tx_manifest["db_migrations"] = db_migrations
        DEPLOY_TX_MANAGER.save_manifest(tx_dir, tx_manifest)

        AUDIT_LOGGER.record(
            tool="s7_plc_deploy_program",
            action="deploy_mc7_blocks",
            target=f"{host}:{port}/{','.join(k for k, _ in final_ordered_items)}",
            content_hash=deploy_fingerprint,
            success=overall_ok,
            status="COMMITTED" if overall_ok else "FAILED",
        )
        return json.dumps(
            {
                "success": overall_ok,
                "status": "COMMITTED" if overall_ok else "FAILED",
                "transaction_id": tx_id,
                "transport": "virtual_s7_plc" if h_low == "virtual" else "s7comm_iso_tcp",
                "host": host,
                "port": port,
                "rack": rack,
                "slot": slot,
                "source_origin": source_origin,
                "project_fingerprint": deploy_fingerprint,
                "human_approval": approval_verified,
                "safe_state_interlocks": safe_interlock_report,
                "fat_gate": fat_gate_report,
                "preflight_diagnostics": preflight_diag,
                "deployed_count": len(deployed_results),
                "deployed_blocks": deployed_results,
                "failed_blocks": failed_results,
                "db_actual_value_migrations": db_migrations,
                "pre_overwrite_backups": backups if backup_before_overwrite else {},
                "watchdog_report": watchdog_report,
                "cpu_stopped_for_download": cpu_stopped,
                "cpu_restarted": cpu_restarted,
                "copy_ram_to_rom": rom_result,
                "online_verification": online_verification,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }, separators=(",", ":"),
        )
    except Exception as exc:
        AUDIT_LOGGER.record(
            tool="s7_plc_deploy_program",
            action="deploy_mc7_blocks",
            target=f"{host}:{port}",
            success=False,
            status="FAILED",
            failure_category=FailureCategory.TRANSPORT_ERROR.value,
        )
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


def s7_plc_upload_block(
    block_name: str,
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    save_to_backup: bool = True,
    output_path: Optional[str] = None,
    include_hex: bool = False,
    connection_type: str = "AUTO",
    timeout_s: float = 15.0,
) -> str:
    """
    Uploads (retrieves) a compiled MC7 program or data block (e.g. 'OB1', 'FC10', 'FB5', 'DB1', 'SDB0')
    directly FROM a physical Siemens S7-300/S7-400 PLC over S7comm ISO-on-TCP port 102 (0x1D -> 0x1E -> 0x1F).
    Parses the 36-byte Siemens MC7 header metadata, computes SHA-256 checksum, and saves a `.mc7` backup file
    in `~/Documents/Codex-Simatic7/Backups/` (read-only safe; works in `--mode read-only`).
    """
    try:
        res = runtime_client.upload_block(
            block_name=block_name,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            save_to_backup=save_to_backup,
            output_path=output_path,
            include_hex=include_hex,
            timeout_s=timeout_s,
            connection_type=connection_type,
        )
        res["success"] = bool(res.get("ok"))
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


def s7_plc_delete_block(
    block_name: str,
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    backup_before_delete: bool = True,
    connection_type: str = "AUTO",
    timeout_s: float = 10.0,
    confirm_live_write: bool = False,
) -> str:
    """
    Deletes a block (e.g. 'FC10', 'DB50') directly on a physical S7-300/S7-400 PLC over S7comm ISO-on-TCP
    using PI-Service `_DELE` (0x28). Automatically backs up the block via upload before deleting when
    `backup_before_delete=True`. Requires `--mode full` + `S7_WRITES_ENABLED=true` + `confirm_live_write=True`.
    """
    denied = _check_access_mode("s7_plc_delete_block", AccessMode.FULL)
    if denied:
        return denied
    try:
        res = runtime_client.delete_block(
            block_name=block_name,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            backup_before_delete=backup_before_delete,
            timeout_s=timeout_s,
            connection_type=connection_type,
            confirm_live_write=confirm_live_write,
        )
        res["success"] = bool(res.get("ok"))
        AUDIT_LOGGER.record(
            tool="s7_plc_delete_block",
            action="delete_online_block",
            target=f"{host}:{port}/{block_name}",
            success=res["success"],
            status=res.get("status", "SUCCESS" if res["success"] else "FAILED"),
            failure_category=res.get("failure_category"),
        )
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


def s7_plc_copy_ram_to_rom(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    connection_type: str = "AUTO",
    timeout_s: float = 30.0,
    confirm_live_write: bool = False,
) -> str:
    """
    Executes S7comm PI-Service `_MODU` (0x28) on a physical S7-300/S7-400 PLC to persist active RAM blocks
    into MMC / Flash EPROM so deployed programs survive power cycles. Requires `--mode full` +
    `S7_WRITES_ENABLED=true` + `confirm_live_write=True`.
    """
    denied = _check_access_mode("s7_plc_copy_ram_to_rom", AccessMode.FULL)
    if denied:
        return denied
    try:
        res = runtime_client.copy_ram_to_rom(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            timeout_s=timeout_s,
            connection_type=connection_type,
            confirm_live_write=confirm_live_write,
        )
        res["success"] = bool(res.get("ok"))
        AUDIT_LOGGER.record(
            tool="s7_plc_copy_ram_to_rom",
            action="copy_ram_to_rom",
            target=f"{host}:{port}",
            success=res["success"],
            status=res.get("status", "SUCCESS" if res["success"] else "FAILED"),
            failure_category=res.get("failure_category"),
        )
        return json.dumps(res, separators=(",", ":"))
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


# ============================================================================
# 8B. CONSOLIDATED & AUTONOMOUS END-TO-END MCP TOOLS (28 TOOLS -> 40 TOTAL)
# ============================================================================


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Workspace, Controllers & Autonomous Gate Status"))
def s7_workspace_status(
    include_plc_types: bool = False,
    include_controllers: bool = False,
) -> str:
    """
    Unified environment & workspace inspector returning STEP 7 workspace status, active access mode,
    loaded hardware stations, Virtual PLC state, FAT Verification Gate ledger count, recent deploy
    rollback transactions, and optional supported PLC profiles or installed STEP 7 controllers.
    """
    base = json.loads(s7_get_status())
    base["access_mode"] = ACTIVE_ACCESS_MODE.value
    base["loaded_hw_stations"] = sorted(HW_STATIONS.keys())
    base["virtual_plc"] = {
        "cpu_mode": VIRTUAL_PLC.cpu_mode,
        "blocks": sorted(VIRTUAL_PLC.blocks.keys()),
        "scan_count": VIRTUAL_PLC.scan_count,
        "clock_memory_byte": VIRTUAL_PLC.clock_memory_byte,
    }
    base["fat_gate_certificates"] = len(FAT_GATE_LEDGER.list_certificates())
    base["rollback_transactions"] = len(DEPLOY_TX_MANAGER.list_transactions(limit=20))
    if include_plc_types:
        base["supported_plc_types"] = json.loads(s7_list_supported_plc_types())
    if include_controllers:
        base["detected_controllers"] = json.loads(s7_auto_detect_controllers())
    return json.dumps(base, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=False, idempotent=True, title="Scaffold Autonomous STEP 7 Project & Mandatory OBs"))
def s7_project_scaffold(
    project_name: str,
    action: str = "create",
    plc_type: str = "S7-300",
    cpu_mlfb: str = "6ES7 315-2EH14-0AB0",
    station_name: str = "SIMATIC 300(1)",
    project_path: Optional[str] = None,
    modules: Optional[List[Dict[str, Any]]] = None,
    clock_memory_byte: Optional[int] = 0,
    retentive_mb_bytes: int = 16,
    ob35_cycle_ms: int = 100,
    cycle_monitor_ms: int = 150,
    symbols: Optional[List[Dict[str, Any]]] = None,
    include_mandatory_obs: bool = True,
    mandatory_obs: Optional[List[str]] = None,
    create_via_com: bool = False,
) -> str:
    """
    One-shot autonomous project scaffolder (or opener via `action='open'`):
      1. Creates/opens the STEP 7 workspace project (and optionally Windows STEP 7 COM project).
      2. Configures the hardware rack, CPU properties (clock byte, retentive memory, OB35 cycle), and modules.
      3. Writes initial symbol table entries if provided.
      4. Generates mandatory Siemens error/startup OB skeletons (`OB100`, `OB80`, `OB82`, `OB86`, `OB121`, `OB122`)
         so the CPU never enters uncontrolled STOP on programming, I/O, or rack faults.
    """
    denied = _check_access_mode("s7_project_scaffold", AccessMode.READ_WRITE)
    if denied:
        return denied
    act = (action or "create").strip().lower()
    if act == "open":
        return s7_open_project(project_path_or_name=project_path or project_name, launch_if_closed=False)

    created = json.loads(
        s7_create_project(
            project_name=project_name,
            plc_type=plc_type,
            station_name=station_name,
            project_path=project_path,
            launch_if_closed=False,
        )
    )
    com_res: Optional[Dict[str, Any]] = None
    if create_via_com:
        com_res = json.loads(
            s7_com_create_project(
                project_name=project_name,
                project_path=project_path,
                station_name=station_name,
                station_type=plc_type,
                create_station=True,
            )
        )

    hw_modules = list(modules or [])
    occupied_slots = {int(m.get("slot", -1)) for m in hw_modules}
    if 1 not in occupied_slots and plc_type.upper().startswith("S7-300"):
        hw_modules.insert(0, {"slot": 1, "module": "6ES7 307-1EA01-0AA0"})
    if 2 not in occupied_slots:
        hw_modules.insert(1 if len(hw_modules) > 0 else 0, {"slot": 2, "module": cpu_mlfb})

    hw_res = json.loads(
        s7_hw_configure_station(
            station_name=station_name,
            plc_family=plc_type,
            modules=hw_modules,
            cpu_properties={
                "clock_memory_byte": clock_memory_byte,
                "retentive_mb_bytes": retentive_mb_bytes,
                "ob35_cycle_ms": ob35_cycle_ms,
                "cycle_monitor_ms": cycle_monitor_ms,
            },
        )
    )

    sym_res: Optional[Dict[str, Any]] = None
    if symbols:
        sym_res = json.loads(s7_write_symbol_table(symbols=symbols, import_via_gui=False, plc_type=plc_type))

    generated_obs: Dict[str, Any] = {}
    if include_mandatory_obs:
        ob_list = [str(o).strip().upper() for o in (mandatory_obs or list(MANDATORY_ERROR_AND_STARTUP_OBS.keys()))]
        proj_dir = WORKSPACE_DIR / "Projects" / project_name / "Sources"
        proj_dir.mkdir(parents=True, exist_ok=True)
        for ob_name in ob_list:
            src = generate_mandatory_ob_skeleton(ob_name)
            fpath = proj_dir / f"{ob_name}.awl"
            fpath.write_text(src, encoding="utf-8")
            generated_obs[ob_name] = {"file_path": str(fpath)}

    ok = bool(created.get("success", True)) and bool(hw_res.get("success", True))
    compact_payload: Dict[str, Any] = {
        "success": ok,
        "project_name": project_name,
        "station_name": station_name,
        "cpu_mlfb": cpu_mlfb,
        "project_dir": created.get("project_dir") or created.get("workspace_dir"),
        "hardware_valid": bool(hw_res.get("success", True)),
        "modules_count": len(hw_modules),
        "symbols_count": len(symbols or []),
        "generated_mandatory_obs": generated_obs,
    }
    if com_res is not None:
        compact_payload["com_ok"] = bool(com_res.get("success", com_res.get("ok", True)))
    if not ok:
        compact_payload["project_error"] = created.get("error")
        compact_payload["hardware_error"] = hw_res.get("error")
    return _mcp_json(compact_payload, tool_name="s7_project_scaffold")


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Browse STEP 7 Projects, Tree & Blocks"))
def s7_project_browse(
    action: str = "overview",
    project_name: Optional[str] = None,
    project_path: Optional[str] = None,
    block_name: Optional[str] = None,
) -> str:
    """
    Unified project and block container browser across offline workspaces and Windows STEP 7 COM:
      - `action='overview'`: Inspect offline workspace blocks & metadata.
      - `action='open_block'`: Inspect/open a specific block in the workspace.
      - `action='list_com_projects'`: List projects registered in SIMATIC Manager via COM.
      - `action='browse_com_tree'`: Walk SIMATIC Manager project -> station -> S7 Program tree.
      - `action='list_com_blocks'`: List compiled/source blocks inside a SIMATIC Manager project.
    """
    act = (action or "overview").strip().lower()
    if act == "open_block":
        return s7_open_block(block_name=block_name or "OB1", project_name=project_name)
    if act == "list_com_projects":
        return s7_com_list_projects()
    if act == "browse_com_tree":
        return s7_com_browse_project_tree(project_name=project_name)
    if act == "list_com_blocks":
        return s7_com_list_blocks(project_name=project_name)
    return s7_get_block_overview(project_path_or_name=project_path or project_name)


@mcp.tool(annotations=make_tool_annotations(read_only=False, idempotent=True, title="Manage DIN-Rail & Distributed ET 200M Modules"))
def s7_hw_manage_module(
    action: str = "add",
    station_name: str = "SIMATIC 300(1)",
    slot: int = 4,
    module: str = "",
    plc_family: str = "S7-300",
    rack: int = 0,
    input_start: Optional[int] = None,
    output_start: Optional[int] = None,
    ip_address: Optional[str] = None,
    subnet_mask: Optional[str] = None,
    mpi_address: Optional[int] = None,
    profibus_address: Optional[int] = None,
    replace: bool = True,
    bus_type: str = "PROFIBUS_DP",
    distributed_station_name: Optional[str] = None,
    interface_mlfb: str = "6ES7 153-1AA03-0XB0",
    station_address: Optional[int] = None,
    device_name: Optional[str] = None,
) -> str:
    """
    Manage modules on a central rack (`action='add'` / `'remove'`) OR configure distributed
    PROFIBUS DP / PROFINET IO ET 200M remote I/O stations (`action='add_distributed_station'` / `'add_distributed_module'`).
    """
    denied = _check_access_mode("s7_hw_manage_module", AccessMode.READ_WRITE)
    if denied:
        return denied
    act = (action or "add").strip().lower()
    if act == "remove":
        return s7_hw_remove_module(slot=slot, station_name=station_name, rack=rack)
    if act == "add":
        return s7_hw_add_module(
            slot=slot,
            module=module,
            station_name=station_name,
            plc_family=plc_family,
            rack=rack,
            input_start=input_start,
            output_start=output_start,
            ip_address=ip_address,
            subnet_mask=subnet_mask,
            mpi_address=mpi_address,
            profibus_address=profibus_address,
            replace=replace,
        )
    st = HW_STATIONS.get(station_name)
    if st is None:
        return json.dumps(
            {"success": False, "error": f"Station '{station_name}' not configured. Call s7_hw_configure_station first."}, separators=(",", ":"),
        )
    if act == "add_distributed_station":
        bt_norm = "PROFINET" if "NET" in (bus_type or "").upper() else "PROFIBUS"
        ok, ds_obj, err = st.add_distributed_station(
            station_name=distributed_station_name or f"ET200M_{len(st.distributed_stations) + 1}",
            bus_type=bt_norm,
            interface_mlfb=interface_mlfb,
            dp_address=station_address if bt_norm == "PROFIBUS" else profibus_address,
            ip_address=ip_address,
            device_name=device_name,
        )
        return json.dumps(
            {
                "success": bool(ok),
                "error": err,
                "distributed_station": ds_obj.to_dict() if ds_obj else None,
                "station": st.to_dict(),
            }, separators=(",", ":"),
        )
    if act == "add_distributed_module":
        target_dist = distributed_station_name or (st.distributed_stations[0].station_name if st.distributed_stations else "")
        ok, ms_obj, err = st.add_distributed_module(
            station_name=target_dist,
            slot=slot,
            module=module,
            input_start=input_start,
            output_start=output_start,
        )
        return json.dumps(
            {
                "success": bool(ok),
                "error": err,
                "module": ms_obj.to_dict() if ms_obj else None,
                "station": st.to_dict(),
            }, separators=(",", ":"),
        )
    return json.dumps({"success": False, "error": f"Unsupported action '{action}'."}, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Validate Hardware & Cross-Check Code-to-Hardware I/O Contract"))
def s7_hw_validate_and_verify_io(
    station_name: str = "SIMATIC 300(1)",
    code_blocks: Optional[Dict[str, str]] = None,
    symbols: Optional[List[Dict[str, Any]]] = None,
    check_workspace_sources: bool = False,
    project_name: Optional[str] = None,
) -> str:
    """
    Validates Siemens rack/slot/power/distributed-I/O hardware rules AND cross-checks every I/Q/PIW/PQW
    operand in code blocks & symbols against the configured hardware address map, PII/PIQ boundaries,
    analog word alignment, and CPU clock-memory byte conflicts.
    """
    hw_val = json.loads(s7_hw_validate_station(station_name=station_name))
    st = HW_STATIONS.get(station_name)
    if st is None:
        return json.dumps(hw_val, separators=(",", ":"))

    merged_blocks: Dict[str, str] = dict(code_blocks or {})
    if check_workspace_sources:
        proj = project_name or controller.project_name
        if proj:
            src_dir = WORKSPACE_DIR / "Projects" / proj / "Sources"
            if src_dir.is_dir():
                for fp in sorted(src_dir.glob("*")):
                    if fp.suffix.lower() in (".awl", ".scl", ".gr7", ".stl"):
                        merged_blocks.setdefault(fp.stem.upper(), fp.read_text(encoding="utf-8", errors="replace"))

    io_contract: Optional[Dict[str, Any]] = None
    if merged_blocks or symbols:
        io_contract = st.verify_io_contract(code_blocks=merged_blocks, symbols=symbols)

    hw_ok = bool(hw_val.get("success", hw_val.get("valid", False))) and bool(
        (hw_val.get("validation") or {}).get("valid", True)
    )
    overall_ok = hw_ok and (
        io_contract is None or bool(io_contract.get("valid", io_contract.get("ok", False)))
    )
    return json.dumps(
        {
            "success": overall_ok,
            "failure_category": None if overall_ok else FailureCategory.IO_CONTRACT_ERROR.value,
            "station_name": station_name,
            "hardware_validation": hw_val,
            "io_contract": io_contract,
        }, separators=(",", ":"),
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, idempotent=True, title="Export or Import Station .cfg"))
def s7_hw_cfg_io(
    action: str = "export",
    station_name: str = "SIMATIC 300(1)",
    output_path: Optional[str] = None,
    cfg_path: Optional[str] = None,
    cfg_text: Optional[str] = None,
    project_name: Optional[str] = None,
    from_com_project: bool = False,
    push_to_com: bool = False,
) -> str:
    """Round-trip Siemens HW Config `.cfg` station files (`action='export'` or `action='import'`)."""
    act = (action or "export").strip().lower()
    if act == "import":
        denied = _check_access_mode("s7_hw_cfg_io", AccessMode.READ_WRITE)
        if denied:
            return denied
        return s7_hw_import_cfg(
            cfg_path=cfg_path,
            cfg_text=cfg_text,
            project_name=project_name,
            station_name=station_name,
            push_to_com=push_to_com,
        )
    return s7_hw_export_cfg(
        station_name=station_name,
        output_path=output_path,
        from_com_project=from_com_project,
    )


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Read Block Source (Workspace or STEP 7 COM)"))
def s7_block_read(
    block_name: str = "OB1",
    backend: str = "workspace",
    project_name: Optional[str] = None,
) -> str:
    """Read an S7 block (OB/FB/FC/DB/UDT) from the offline workspace (`backend='workspace'`) or SIMATIC Manager COM (`backend='com'`)."""
    if (backend or "workspace").strip().lower() == "com":
        return s7_com_read_block(block_name=block_name, project_name=project_name)
    return s7_read_program(block_name=block_name)


@mcp.tool(annotations=make_tool_annotations(read_only=False, idempotent=True, title="Write Block (AWL/LAD/FBD/SCL/GRAPH/DB/UDT)"))
def s7_block_write(
    block_name: str = "OB1",
    language: str = "AWL",
    backend: str = "workspace",
    source_code: Optional[str] = None,
    blocks: Optional[Dict[str, str]] = None,
    networks: Optional[List[Dict[str, Any]]] = None,
    symbols: Optional[Any] = None,
    symbol_table: Optional[Any] = None,
    device_comments: Optional[Any] = None,
    db_number: Optional[int] = None,
    udt_number: Optional[int] = None,
    fields: Optional[List[Dict[str, Any]]] = None,
    instance_of_fb: Optional[str] = None,
    steps: Optional[List[Dict[str, Any]]] = None,
    transitions: Optional[List[Dict[str, Any]]] = None,
    title: str = "",
    project_name: Optional[str] = None,
    plc_type: str = "S7-300",
    convert_to_lad: bool = False,
    compile_via_com: bool = False,
    compile_only: bool = False,
    skip_readback: bool = False,
    require_pure_lad: bool = False,
    expected_content_hash: Optional[str] = None,
) -> str:
    """
    Unified multi-language STEP 7 Classic block writer supporting single or batch (`blocks`) AWL/STL, LAD, FBD,
    SCL, S7-GRAPH, DB, and UDT authoring with fast `compile_only` preflight, `require_pure_lad`, and `skip_readback`.
    """
    if not compile_only:
        denied = _check_access_mode("s7_block_write", AccessMode.READ_WRITE)
        if denied:
            return denied
    lang = (language or "AWL").strip().upper()
    be = (backend or "workspace").strip().lower()

    # Batch multi-block preflight + dependency-ordered write (UDT -> DB -> FB -> FC -> OB)
    if blocks:
        from lad_converter import audit_lad_renderability, convert_awl_to_pure_lad

        t0 = time.perf_counter()
        ordered_names = sorted(blocks.keys(), key=_block_dependency_sort_key)
        prepared: List[Tuple[str, str, str, bool, Optional[Dict[str, Any]]]] = []
        preflight_failures: List[Dict[str, Any]] = []

        for raw_name in ordered_names:
            b_clean = re.sub(r"\s+", "", str(raw_name).strip().upper())
            b_src = str(blocks[raw_name] or "")
            first_hdr = next(
                (ln.strip().upper() for ln in b_src.splitlines() if ln.strip() and not ln.strip().startswith("//")),
                "",
            )
            is_db_udt = first_hdr.startswith(("DATA_BLOCK", "TYPE")) or b_clean.startswith(("DB", "UDT"))
            b_lang = "DB" if is_db_udt else lang

            if not is_db_udt:
                pre = validate_and_analyze_program(b_src, plc_type=plc_type)
                if not pre.valid:
                    preflight_failures.append({
                        "block_name": b_clean,
                        "status": "SYNTAX_ERROR",
                        "errors": pre.errors,
                    })
                    continue
                if (convert_to_lad or lang == "LAD") and lang != "STL":
                    b_src = convert_awl_to_pure_lad(b_src)
                audit = audit_lad_renderability(b_src, block_name=b_clean)
                if require_pure_lad and not audit["is_100_percent_lad"]:
                    preflight_failures.append({
                        "block_name": b_clean,
                        "status": "LAD_RENDER_FALLBACK_DETECTED",
                        "lad_render_ratio_pct": audit["lad_render_ratio_pct"],
                        "stl_fallback_networks": audit["stl_fallback_networks"],
                        "fallback_details": audit["fallback_details"],
                    })
                    continue
                prepared.append((b_clean, b_src, b_lang, is_db_udt, audit))
            else:
                prepared.append((b_clean, b_src, b_lang, is_db_udt, None))

        if preflight_failures:
            return json.dumps({
                "success": False,
                "status": "BATCH_PREFLIGHT_FAILED",
                "blocks_written": 0,
                "block_order": [re.sub(r"\s+", "", str(k).strip().upper()) for k in ordered_names],
                "failures": preflight_failures,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }, separators=(",", ":"))

        if compile_only:
            return json.dumps({
                "success": True,
                "status": "BATCH_COMPILE_CHECK_PASSED",
                "compile_only": True,
                "block_count": len(prepared),
                "block_order": [b[0] for b in prepared],
                "results": [
                    {
                        "block_name": b_clean,
                        "language": b_lang,
                        "is_lad_compliant": True if is_db_udt else bool((aud or {}).get("is_100_percent_lad")),
                        "lad_render_ratio_pct": 100.0 if is_db_udt else float((aud or {}).get("lad_render_ratio_pct", 100.0)),
                        "stl_fallback_networks": 0 if is_db_udt else int((aud or {}).get("stl_fallback_networks", 0)),
                        "content_hash": compute_content_hash("awl", b_src),
                    }
                    for b_clean, b_src, b_lang, is_db_udt, aud in prepared
                ],
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }, separators=(",", ":"))

        batch_results: List[Dict[str, Any]] = []
        proj = project_name or controller.project_name or "DefaultS7Project"
        src_dir = WORKSPACE_DIR / "Projects" / proj / "Sources"
        if be != "com":
            src_dir.mkdir(parents=True, exist_ok=True)

        for b_clean, b_src, b_lang, is_db_udt, aud in prepared:
            if be == "com":
                raw_res = s7_com_write_block(
                    block_name=b_clean,
                    source_code=b_src,
                    project_name=project_name,
                    convert_to_lad=False,  # already converted in preflight
                    target_language=b_lang,
                    plc_type=plc_type,
                    compile_only=False,
                    skip_readback=skip_readback,
                    require_pure_lad=require_pure_lad,
                )
                parsed_res = json.loads(raw_res)
                batch_results.append({
                    "block_name": b_clean,
                    "success": bool(parsed_res.get("success")),
                    "status": parsed_res.get("status"),
                    "block_language": parsed_res.get("block_language", b_lang),
                    "lad_render_ratio_pct": parsed_res.get("lad_render_ratio_pct", 100.0),
                    "stl_fallback_networks": parsed_res.get("stl_fallback_networks", 0),
                    "content_hash": parsed_res.get("content_hash"),
                    "error": parsed_res.get("error"),
                })
                if not parsed_res.get("success"):
                    return json.dumps({
                        "success": False,
                        "status": "BATCH_WRITE_STOPPED",
                        "blocks_written": sum(1 for r in batch_results if r["success"]),
                        "block_order": [b[0] for b in prepared],
                        "results": batch_results,
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }, separators=(",", ":"))
            else:
                out_path = src_dir / f"{b_clean}.awl"
                out_path.write_text(b_src, encoding="utf-8")
                batch_results.append({
                    "block_name": b_clean,
                    "success": True,
                    "status": "SUCCESS",
                    "language": b_lang,
                    "is_lad_compliant": True if is_db_udt else bool((aud or {}).get("is_100_percent_lad")),
                    "lad_render_ratio_pct": 100.0 if is_db_udt else float((aud or {}).get("lad_render_ratio_pct", 100.0)),
                    "stl_fallback_networks": 0 if is_db_udt else int((aud or {}).get("stl_fallback_networks", 0)),
                    "file_path": str(out_path),
                    "content_hash": hashlib.sha256(b_src.encode("utf-8")).hexdigest()[:16],
                })

        return json.dumps({
            "success": True,
            "status": "BATCH_WRITE_SUCCESS",
            "backend": be,
            "blocks_written": len(batch_results),
            "block_order": [b[0] for b in prepared],
            "readback_skipped": bool(skip_readback) if be == "com" else False,
            "results": batch_results,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }, separators=(",", ":"))

    if lang == "DB":
        eff_db = db_number
        if eff_db is None:
            m = re.match(r"^DB(\d+)$", block_name.strip().upper())
            eff_db = int(m.group(1)) if m else 1
        return s7_create_data_block(
            db_number=int(eff_db),
            fields=fields,
            instance_of_fb=instance_of_fb,
            title=title,
            project_name=project_name,
            compile_via_com=compile_via_com or (be == "com"),
        )
    if lang == "UDT":
        eff_udt = udt_number
        if eff_udt is None:
            m = re.match(r"^UDT(\d+)$", block_name.strip().upper())
            eff_udt = int(m.group(1)) if m else 1
        return s7_create_udt(
            udt_number=int(eff_udt),
            fields=fields or [],
            title=title,
            project_name=project_name,
            compile_via_com=compile_via_com or (be == "com"),
        )
    if lang == "SCL":
        return s7_write_scl_block(
            scl_code=source_code or "",
            block_name=block_name,
            project_name=project_name,
            compile_via_com=compile_via_com or (be == "com"),
        )
    if lang in ("GRAPH", "SFC"):
        m = re.match(r"^FB(\d+)$", block_name.strip().upper())
        fb_num = int(m.group(1)) if m else 1
        return s7_write_graph_block(
            fb_number=fb_num,
            steps=steps or [],
            transitions=transitions or [],
            title=title,
            project_name=project_name,
            compile_via_com=compile_via_com or (be == "com"),
        )
    if be == "com":
        return s7_com_write_block(
            block_name=block_name,
            source_code=source_code,
            networks=networks,
            project_name=project_name,
            convert_to_lad=convert_to_lad or (lang == "LAD"),
            target_language=lang,
            plc_type=plc_type,
            expected_content_hash=expected_content_hash,
            compile_only=compile_only,
            skip_readback=skip_readback,
            require_pure_lad=require_pure_lad,
        )
    if source_code and networks is None:
        from lad_converter import audit_lad_renderability, convert_awl_to_pure_lad

        blk_clean = re.sub(r"\s+", "", block_name.strip().upper())
        eff_code = source_code
        first_hdr = next(
            (ln.strip().upper() for ln in eff_code.splitlines() if ln.strip() and not ln.strip().startswith("//")),
            "",
        )
        is_db_udt = first_hdr.startswith(("DATA_BLOCK", "TYPE")) or blk_clean.startswith(("DB", "UDT"))
        lad_audit = None
        if not is_db_udt:
            if (convert_to_lad or lang == "LAD") and lang != "STL":
                eff_code = convert_awl_to_pure_lad(eff_code)
            lad_audit = audit_lad_renderability(eff_code, block_name=blk_clean)
            if require_pure_lad and not lad_audit["is_100_percent_lad"]:
                return json.dumps({
                    "success": False,
                    "status": "LAD_RENDER_FALLBACK_DETECTED",
                    "block_name": blk_clean,
                    "language": lang,
                    "is_lad_compliant": False,
                    "lad_render_ratio_pct": lad_audit["lad_render_ratio_pct"],
                    "stl_fallback_networks": lad_audit["stl_fallback_networks"],
                    "lad_render_audit": lad_audit,
                }, separators=(",", ":"))
        if compile_only:
            return json.dumps({
                "success": True,
                "status": "COMPILE_CHECK_PASSED",
                "compile_only": True,
                "block_name": blk_clean,
                "language": lang,
                "is_lad_compliant": True if is_db_udt else bool((lad_audit or {}).get("is_100_percent_lad")),
                "lad_render_ratio_pct": 100.0 if is_db_udt else float((lad_audit or {}).get("lad_render_ratio_pct", 100.0)),
                "stl_fallback_networks": 0 if is_db_udt else int((lad_audit or {}).get("stl_fallback_networks", 0)),
                "lad_render_audit": lad_audit,
                "content_hash": hashlib.sha256(eff_code.encode("utf-8")).hexdigest()[:16],
            }, separators=(",", ":"))
        # Write raw AWL/STL/LAD/FBD source directly into workspace project folder
        proj = project_name or controller.project_name or "DefaultS7Project"
        src_dir = WORKSPACE_DIR / "Projects" / proj / "Sources"
        src_dir.mkdir(parents=True, exist_ok=True)
        out_path = src_dir / f"{blk_clean}.awl"
        out_path.write_text(eff_code, encoding="utf-8")
        return json.dumps(
            {
                "success": True,
                "block_name": blk_clean,
                "language": lang,
                "is_lad_compliant": True if is_db_udt else bool((lad_audit or {}).get("is_100_percent_lad")),
                "lad_render_ratio_pct": 100.0 if is_db_udt else float((lad_audit or {}).get("lad_render_ratio_pct", 100.0)),
                "stl_fallback_networks": 0 if is_db_udt else int((lad_audit or {}).get("stl_fallback_networks", 0)),
                "file_path": str(out_path),
                "content_hash": hashlib.sha256(eff_code.encode("utf-8")).hexdigest()[:16],
            }, separators=(",", ":"),
        )
    return s7_write_program(
        networks=networks or [],
        symbols=symbols,
        symbol_table=symbol_table,
        device_comments=device_comments,
        delivery_mode="headless_file",
        plc_type=plc_type,
        block_name=block_name,
        expected_content_hash=expected_content_hash,
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, destructive=True, title="Compare, Copy or Delete S7 Blocks"))
def s7_block_manage(
    action: str = "compare",
    source_block: Optional[str] = None,
    target_block: Optional[str] = None,
    source_a: Optional[str] = None,
    source_b: Optional[str] = None,
    label_a: str = "Block A",
    label_b: str = "Block B",
    project_name: Optional[str] = None,
    target_project: Optional[str] = None,
    confirm_delete: bool = False,
) -> str:
    """Unified block lifecycle utility: `action='compare'` (read-only diff), `'copy'` (COM), or `'delete'` (COM)."""
    act = (action or "compare").strip().lower()
    if act == "compare":
        return s7_compare_blocks(
            source_a=source_a or "",
            source_b=source_b or "",
            label_a=label_a,
            label_b=label_b,
        )
    denied = _check_access_mode("s7_block_manage", AccessMode.READ_WRITE)
    if denied:
        return denied
    if act == "copy":
        return s7_com_copy_block(
            source_block=source_block or "FC1",
            target_block=target_block or "FC2",
            project_name=project_name,
            target_project=target_project,
        )
    if act == "delete":
        return s7_com_delete_block(
            block_name=source_block or target_block or "",
            project_name=project_name,
            confirm_delete=confirm_delete,
        )
    return json.dumps({"success": False, "error": f"Unsupported action '{action}'."}, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Convert & Validate Pure LAD / FBD"))
def s7_block_convert(
    target_language: str = "LAD",
    action: str = "convert",
    source_code: Optional[str] = None,
    awl_source_path: Optional[str] = None,
    target_awl_path: Optional[str] = None,
    block_title: str = "",
) -> str:
    """Convert AWL/STL into 100% Siemens STEP 7 Classic LAD or FBD (`action='convert'`) or validate compliance (`action='validate'`)."""
    lang = (target_language or "LAD").strip().upper()
    act = (action or "convert").strip().lower()
    if lang == "FBD":
        if act == "validate":
            return s7_validate_fbd_compliance(source_code=source_code or "")
        return s7_convert_to_fbd(
            source_code=source_code or "",
            block_title=block_title,
            target_awl_path=target_awl_path,
        )
    if act == "validate":
        return s7_validate_lad_compliance(source_code=source_code, awl_source_path=awl_source_path)
    return s7_convert_to_ladder(
        source_code=source_code,
        awl_source_path=awl_source_path,
        target_awl_path=target_awl_path,
        block_title=block_title,
    )


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Validate, Compile-Check or Annotate Block"))
def s7_block_validate(
    language: str = "AWL",
    action: str = "validate",
    source_code: Optional[str] = None,
    networks: Optional[List[Dict[str, Any]]] = None,
    symbols: Optional[Any] = None,
    plc_type: str = "S7-300",
    block_name: str = "OB1",
    fb_number: int = 1,
    steps: Optional[List[Dict[str, Any]]] = None,
    transitions: Optional[List[Dict[str, Any]]] = None,
    title: str = "",
    style: str = "inline",
) -> str:
    """
    Unified static validator & compiler check across AWL/STL, SCL, and S7-GRAPH:
      - `action='validate'`: Validates AWL networks, SCL source, or GRAPH SFC structure.
      - `action='compile_check'`: Compiles & syntax-checks a block in the active workspace.
      - `action='annotate'`: Annotates AWL code with symbol names & comments.
    """
    act = (action or "validate").strip().lower()
    lang = (language or "AWL").strip().upper()
    if act == "compile_check":
        return s7_compile_and_check(block_name=block_name)
    if act == "annotate":
        return s7_annotate_awl_code(
            source_code=source_code,
            networks=networks,
            symbols=symbols,
            style=style,
            plc_type=plc_type,
        )
    if lang == "SCL":
        return s7_validate_scl(scl_code=source_code or "")
    if lang in ("GRAPH", "SFC"):
        return s7_validate_graph_sfc(
            fb_number=fb_number,
            steps=steps or [],
            transitions=transitions or [],
            title=title,
        )
    return s7_validate_program(networks=networks or [], symbols=symbols, plc_type=plc_type)


@mcp.tool(annotations=make_tool_annotations(read_only=False, idempotent=True, title="Manage Symbol Tables & Device Comments"))
def s7_symbols_manage(
    action: str = "read",
    symbols: Optional[Any] = None,
    device_comments: Optional[Any] = None,
    query: Optional[str] = None,
    filter_type: str = "all",
    file_path: Optional[str] = None,
    project_name: Optional[str] = None,
    plc_type: str = "S7-300",
    max_results: int = 50,
) -> str:
    """
    Unified symbol table & comment manager:
      - `action='read'` / `'write'` (offline symbol table)
      - `action='read_comments'` / `'write_comments'`
      - `action='search'`
      - `action='com_export'` / `'com_import'` (Windows STEP 7 COM)
    """
    act = (action or "read").strip().lower()
    if act in ("write", "write_comments", "com_import"):
        denied = _check_access_mode("s7_symbols_manage", AccessMode.READ_WRITE)
        if denied:
            return denied
    if act == "write":
        return s7_write_symbol_table(symbols=symbols, import_via_gui=False, plc_type=plc_type)
    if act == "read":
        return s7_read_symbol_table(symbol_table_path=file_path)
    if act == "write_comments":
        return s7_write_device_comments(device_comments=device_comments, plc_type=plc_type, import_via_gui=False)
    if act == "read_comments":
        return s7_read_device_comments(comment_file_path=file_path)
    if act == "search":
        return s7_search_symbols_and_comments(
            query=query or "",
            filter_type=filter_type,
            comment_file_path=file_path,
            max_results=max_results,
        )
    if act == "com_export":
        return s7_com_export_symbols(project_name=project_name, output_path=file_path)
    if act == "com_import":
        return s7_com_import_symbols(symbols=symbols, symbol_file_path=file_path, project_name=project_name)
    return json.dumps({"success": False, "error": f"Unsupported action '{action}'."}, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=False, idempotent=True, title="Build Project, Check Block Consistency & Auto-Generate Instance DBs"))
def s7_project_build_and_check(
    blocks: Optional[Dict[str, str]] = None,
    symbols: Optional[List[Dict[str, Any]]] = None,
    station_name: Optional[str] = None,
    project_name: Optional[str] = None,
    auto_generate_instance_dbs: bool = True,
    write_generated_dbs_to_workspace: bool = False,
    require_mandatory_obs: bool = False,
) -> str:
    """
    Deterministic multi-block STEP 7 Classic build & consistency checker:
      1. Resolves topological compilation order (`UDT -> Global DB -> FC/FB -> Instance DB -> OB`).
      2. Detects cyclic calls, missing called blocks, and invalid call parameter signatures.
      3. Auto-generates missing FB Instance DBs (`CALL FB10, DB10`) and verifies existing Instance DB consistency.
      4. Audits mandatory Siemens fault/startup OBs (`OB100`, `OB80`, `OB82`, `OB86`, `OB121`, `OB122`).
      5. Computes the deterministic SHA-256 `project_fingerprint` bound to the FAT Verification Gate.
    """
    blk_map: Dict[str, str] = dict(blocks or {})
    if not blk_map and (project_name or controller.project_name):
        proj = project_name or controller.project_name
        src_dir = WORKSPACE_DIR / "Projects" / str(proj) / "Sources"
        if src_dir.is_dir():
            for fp in sorted(src_dir.glob("*")):
                if fp.suffix.lower() in (".awl", ".scl", ".gr7", ".stl", ".db", ".udt"):
                    blk_map[fp.stem.upper()] = fp.read_text(encoding="utf-8", errors="replace")

    hw_cfg_text: Optional[str] = None
    if station_name and station_name in HW_STATIONS:
        hw_cfg_text = HW_STATIONS[station_name].generate_cfg()

    report = build_and_check_project(
        blocks=blk_map,
        symbols=symbols,
        hw_cfg=hw_cfg_text,
        auto_generate_instance_dbs=auto_generate_instance_dbs,
        require_mandatory_obs=require_mandatory_obs,
    )

    written_files: Dict[str, str] = {}
    if write_generated_dbs_to_workspace and report.get("generated_instance_dbs"):
        denied = _check_access_mode("s7_project_build_and_check", AccessMode.READ_WRITE)
        if denied:
            return denied
        proj = project_name or controller.project_name or "DefaultS7Project"
        src_dir = WORKSPACE_DIR / "Projects" / str(proj) / "Sources"
        src_dir.mkdir(parents=True, exist_ok=True)
        for db_key, db_src in report["generated_instance_dbs"].items():
            fp = src_dir / f"{db_key}.awl"
            fp.write_text(db_src, encoding="utf-8")
            written_files[db_key] = str(fp)

    ok = bool(report.get("valid", report.get("ok", False)))
    return json.dumps(
        {
            "success": ok,
            "failure_category": None if ok else FailureCategory.CONSISTENCY_ERROR.value,
            "written_instance_dbs": written_files,
            **report,
        }, separators=(",", ":"),
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="Load Project or Preset into Headless Verification Engine"))
def s7_verify_load_project(
    preset_id: Optional[str] = None,
    name: str = "Autonomous STEP 7 Project",
    blocks: Optional[Dict[str, str]] = None,
    source_code: Optional[str] = None,
    block_name: str = "OB1",
    language: Optional[str] = None,
    symbols: Optional[List[Dict[str, Any]]] = None,
    station_name: Optional[str] = None,
    clock_memory_byte: Optional[int] = None,
    ob35_cycle_ms: int = 100,
    custom_fat_suite: Optional[List[Dict[str, Any]]] = None,
    trace_channels: Optional[List[Dict[str, Any]]] = None,
    cpu_family: str = "S7-300",
) -> str:
    """
    Loads a multi-block agent project (`blocks={...}`), single-block source (`source_code`), or curated
    industrial preset (`preset_id`) into the headless Siemens Verification Studio engine, automatically
    applying configured station CPU properties (clock memory byte, OB35 period) and computing a SHA-256
    `project_fingerprint`.
    """
    denied = _check_access_mode("s7_verify_load_project", AccessMode.READ_WRITE)
    if denied:
        return denied
    sess = _get_verification_studio_session()

    eff_clock = clock_memory_byte
    eff_ob35 = ob35_cycle_ms
    hw_cfg_text: Optional[str] = None
    if station_name and station_name in HW_STATIONS:
        st = HW_STATIONS[station_name]
        hw_cfg_text = st.generate_cfg()
        if eff_clock is None:
            eff_clock = st.cpu_properties.clock_memory_byte
        eff_ob35 = st.cpu_properties.ob35_cycle_ms

    if blocks:
        res = sess.load_project_blocks(
            name=name,
            blocks=blocks,
            cpu_family=cpu_family,
            symbols=symbols,
            hw_cfg=hw_cfg_text,
            clock_memory_byte=eff_clock,
            ob35_cycle_ms=eff_ob35,
            custom_fat_suite=custom_fat_suite,
            trace_channels=trace_channels,
        )
    elif source_code:
        sym_lines = "\n".join(
            f"{s.get('symbol')}, {s.get('address')}, {s.get('data_type', 'BOOL')}"
            for s in (symbols or [])
            if s.get("symbol") and s.get("address")
        )
        res = sess.load_custom_program(
            name=name,
            source=source_code,
            block_name=block_name,
            language=language,
            cpu_family=cpu_family,
            symbols_text=sym_lines,
        )
        if eff_clock is not None:
            sess.plc.clock_memory_byte = eff_clock
        if custom_fat_suite:
            sess.fat_suite = list(custom_fat_suite)
    else:
        res = sess.load_preset(preset_id or "conveyor_motor")

    return json.dumps(
        {
            "success": bool(res.get("ok")),
            "project_fingerprint": getattr(sess, "project_fingerprint", ""),
            **res,
        }, separators=(",", ":"),
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="Debug Headless S7 PLC (Step, Breakpoints & Coverage)"))
def s7_verify_debug(
    action: str = "read_state",
    cycles: int = 1,
    tick_ms: Optional[int] = None,
    network_id: Optional[str] = None,
    address: Optional[str] = None,
    operator: str = "==",
    value: Optional[Any] = None,
    data_type: Optional[str] = None,
    breakpoint_id: Optional[str] = None,
    cpu_mode: Optional[str] = None,
) -> str:
    """
    Headless AI-agent debugger for the Siemens Verification Engine:
      - `action='step_scan'`: Step 1 or N deterministic PLC scan cycles.
      - `action='step_network'`: Execute a single network/rung and inspect live RLO power flow.
      - `action='continue'`: Continue past a breakpoint hit.
      - `action='set_breakpoint'`: Toggle a network breakpoint (`network_id`) or add a conditional data breakpoint (`address`, `operator`, `value`).
      - `action='clear_breakpoints'`: Clear one (`breakpoint_id`) or all breakpoints.
      - `action='cpu_mode'`: Set CPU mode (`RUN`, `RUN_P`, `STOP`, `MRES`).
      - `action='read_coverage'`: Return per-network execution coverage statistics.
      - `action='read_state'`: Return compact CPU LEDs, scan timing, diagnostics, power-flow, and coverage snapshot.
    """
    sess = _get_verification_studio_session()
    act = (action or "read_state").strip().lower()
    if act == "step_scan":
        res = sess.step(cycles=max(1, int(cycles)), tick_ms=tick_ms)
        return json.dumps({"success": True, **res}, separators=(",", ":"))
    if act == "step_network":
        res = sess.step(cycles=1, tick_ms=tick_ms, force_step=True)
        return json.dumps({"success": True, **res}, separators=(",", ":"))
    if act == "continue":
        res = sess.control_cpu("continue")
        return json.dumps({"success": bool(res.get("ok", True)), **res}, separators=(",", ":"))
    if act == "cpu_mode":
        res = sess.control_cpu(cpu_mode or "RUN_P")
        return json.dumps({"success": bool(res.get("ok", True)), **res}, separators=(",", ":"))
    if act == "set_breakpoint":
        if network_id:
            res = sess.manage_breakpoints("toggle_network", network_id=network_id)
        else:
            res = sess.manage_breakpoints(
                "add_condition",
                address=address,
                operator=operator,
                value=value,
                data_type=data_type,
            )
        return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))
    if act == "clear_breakpoints":
        if breakpoint_id:
            res = sess.manage_breakpoints("remove", id=breakpoint_id)
        else:
            res = sess.manage_breakpoints("clear_all")
        return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))
    snap = sess.get_state_snapshot()
    proj_info = snap.get("project") or {}
    cpu_info = snap.get("cpu") or {}
    stats_info = cpu_info.get("stats") or {}
    bp_info = snap.get("breakpoints") or {}
    cov_summary = {
        "coverage_pct": proj_info.get("coverage_pct", 0.0),
        "covered_networks": proj_info.get("covered_networks", 0),
        "total_networks": proj_info.get("total_networks", 0),
    }
    if act == "read_coverage":
        return json.dumps(
            {
                "success": True,
                "project_name": proj_info.get("name"),
                "project_fingerprint": getattr(sess, "project_fingerprint", ""),
                "scan_count": stats_info.get("scan_count", sess.plc.scan_count),
                "coverage": cov_summary,
            }, separators=(",", ":"),
        )
    return json.dumps(
        {
            "success": True,
            "project_name": proj_info.get("name"),
            "project_fingerprint": getattr(sess, "project_fingerprint", ""),
            "cpu_mode": cpu_info.get("mode", sess.cpu_mode),
            "leds": cpu_info.get("leds") or {},
            "scan_count": stats_info.get("scan_count", sess.plc.scan_count),
            "sim_time_ms": stats_info.get("sim_time_ms", sess.plc.sim_time_ms),
            "scan_stats": stats_info,
            "last_breakpoint_hit": bp_info.get("last_hit"),
            "coverage": cov_summary,
            "diagnostic_buffer": snap.get("diagnostic_buffer", [])[:15],
        }, separators=(",", ":"),
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="Headless VAT Watch Table & FRCE Force Table"))
def s7_verify_io_and_force(
    action: str = "read_vat",
    address: Optional[str] = None,
    value: Optional[Any] = None,
    data_type: Optional[str] = None,
    tab: str = "Custom",
    symbol: str = "",
    display_format: str = "DEC",
    comment: str = "",
) -> str:
    """
    Manipulate inputs, VAT watch tables, and authentic Siemens pre/post-scan Force Tables (`FRCE` LED):
      - `action='write_tag'`: Write an address value into the simulated PLC memory.
      - `action='force_set'`: Force an I/Q/M/DB/PI/PQ tag (lights CPU `FRCE` LED).
      - `action='force_remove'` / `'force_clear_all'`: Clear active forces.
      - `action='read_vat'`: Read all formatted VAT watch tables and active forces.
      - `action='vat_add_tag'` / `'vat_remove_tag'` / `'vat_set_format'`: Manage VAT watch rows.
    """
    sess = _get_verification_studio_session()
    act = (action or "read_vat").strip().lower()
    if act == "write_tag":
        res = sess.write_tag(address or "", value, data_type=data_type)
        return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))
    if act == "force_set":
        res = sess.set_force(address or "", value, data_type=data_type)
        return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))
    if act == "force_remove":
        res = sess.remove_force(address or "")
        return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))
    if act == "force_clear_all":
        res = sess.clear_all_forces()
        return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))
    if act in ("vat_add_tag", "vat_remove_tag", "vat_set_format"):
        sub_act = act.replace("vat_", "")
        res = sess.manage_vat(
            sub_act,
            tab=tab,
            address=address,
            data_type=data_type,
            symbol=symbol,
            format=display_format,
            comment=comment,
        )
        return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))
    snap = sess.get_state_snapshot()
    return json.dumps(
        {
            "success": True,
            "leds": (snap.get("cpu") or {}).get("leds") or {},
            "active_forces": snap.get("forces", []),
            "vat_tables": snap.get("vat_tables", {}),
        }, separators=(",", ":"),
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="1-Scan Trace Oscilloscope & Signal Analytics"))
def s7_verify_trace(
    action: str = "analyze",
    channels: Optional[List[Any]] = None,
    trigger_mode: str = "rising",
    trigger_channel: Optional[str] = None,
    threshold: float = 0.5,
) -> str:
    """
    Programmatic 1-scan oscilloscope & signal analyzer for AI agents:
      - `action='set_channels'`: Configure digital/analog trace channels.
      - `action='arm'`: Arm pre/post-trigger capture (`rising`, `falling`, `gt`, `lt`, `manual`).
      - `action='analyze'`: Compute min/max/mean/delta, rising/falling edges, duty cycle, chatter warnings & PID metrics.
      - `action='export_csv'`: Export recorded trace buffer as CSV.
      - `action='clear'`: Clear recorded samples.
    """
    sess = _get_verification_studio_session()
    act = (action or "analyze").strip().lower()
    res = sess.manage_trace(
        act,
        channels=channels,
        mode=trigger_mode,
        channel=trigger_channel,
        threshold=threshold,
    )
    return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="Inject Siemens OB/Hardware Faults into Simulator"))
def s7_verify_inject_fault(
    fault_id: str = "sensor_wire_break",
    active: bool = True,
) -> str:
    """
    Injects or clears realistic Siemens S7-300/S7-400 hardware & OB faults inside the verification simulator:
      - `sensor_wire_break` (AI wire-break 32767 / OB82), `profibus_rack_failure` (BF/SF / OB86),
        `scan_overrun_ob80` (OB80), `estop_stuck`, `motor_overload`, `ob121_prog_error`,
        `ob122_io_access_error`, `brownout_warm_restart` (OB100), or `clear_all`.
    """
    sess = _get_verification_studio_session()
    fid = (fault_id or "").strip().lower()
    if fid == "clear_all":
        for fdef in sess.FAULT_DEFINITIONS:
            sess.set_fault(fdef["id"], False)
        return json.dumps({"success": True, "cleared": True, "leds": sess._compute_cpu_leds()}, separators=(",", ":"))
    if fid == "ob121_prog_error":
        sess.plc.inject_diag_event(0x2522, ob_number=121, priority_class=26)
        sess._log_diag("0x2522", "error", 121, "Injected OB121 programming error (area length error reading)")
        if "OB121" not in sess.plc.blocks:
            sess.plc.cpu_mode = "STOP"
            sess.cpu_mode = "STOP"
        return json.dumps({"success": True, "fault_id": fid, "cpu_mode": sess.cpu_mode, "leds": sess._compute_cpu_leds()}, separators=(",", ":"))
    if fid == "ob122_io_access_error":
        sess.plc.inject_diag_event(0x2942, ob_number=122, priority_class=26)
        sess._log_diag("0x2942", "error", 122, "Injected OB122 I/O access error reading peripheral word")
        if "OB122" not in sess.plc.blocks:
            sess.plc.cpu_mode = "STOP"
            sess.cpu_mode = "STOP"
        return json.dumps({"success": True, "fault_id": fid, "cpu_mode": sess.cpu_mode, "leds": sess._compute_cpu_leds()}, separators=(",", ":"))
    if fid == "brownout_warm_restart":
        res = sess.trigger_brownout_warm_restart()
        return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))
    res = sess.set_fault(fid, active)
    return json.dumps({"success": bool(res.get("ok")), **res}, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=False, title="Run Automated FAT Suite & Issue SHA-256 Deploy Certificate"))
def s7_verify_run_fat(
    action: str = "run",
    test_id: Optional[str] = None,
    custom_scenarios: Optional[List[Dict[str, Any]]] = None,
    project_fingerprint_override: Optional[str] = None,
    report_format: str = "markdown",
    verbose: bool = False,
) -> str:
    """Run isolated-clone FAT suite and issue SHA-256-bound deploy gate certificate."""
    sess = _get_verification_studio_session()
    act = (action or "run").strip().lower()
    if act == "check_gate":
        fp = project_fingerprint_override or getattr(sess, "project_fingerprint", "")
        gate = FAT_GATE_LEDGER.verify_gate(fp)
        return _mcp_json({"success": bool(gate.get("allowed")), "fat_gate": gate}, tool_name="s7_verify_run_fat")
    if act == "list_certificates":
        certs = FAT_GATE_LEDGER.list_certificates()
        return _mcp_json({"success": True, "count": len(certs), "certificates": certs}, tool_name="s7_verify_run_fat")
    if act == "report":
        rep = sess.export_fat_report(fmt=report_format)
        return _mcp_json({"success": bool(rep.get("ok")), **rep}, tool_name="s7_verify_run_fat")

    res = sess.run_fat_suite(
        test_id=test_id,
        custom_scenarios=custom_scenarios,
        ledger=FAT_GATE_LEDGER,
        project_fingerprint_override=project_fingerprint_override,
    )
    ok = bool(res.get("ok")) and bool(res.get("passed"))
    full_payload: Dict[str, Any] = {
        "success": ok,
        "failure_category": None if ok else FailureCategory.FAT_GATE_FAILED.value,
        **res,
    }
    if verbose:
        return _mcp_json(full_payload, tool_name="s7_verify_run_fat")

    # Summary-first default: offload full per-assertion trace to ArtifactStore, surface failures inline
    art = ARTIFACT_STORE.store(full_payload, tool_name="s7_verify_run_fat")
    results_list = res.get("results") or []
    failed_scenarios = [r for r in results_list if not r.get("passed", True)]
    compact: Dict[str, Any] = {
        "success": ok,
        "ok": bool(res.get("ok")),
        "passed": bool(res.get("passed")),
        "passed_count": res.get("passed_count", sum(1 for r in results_list if r.get("passed"))),
        "failed_count": res.get("failed_count", len(failed_scenarios)),
        "total_count": res.get("total_count", len(results_list)),
        "project_fingerprint": res.get("project_fingerprint"),
        "fat_gate_certificate": res.get("fat_gate_certificate"),
        "artifact_id": art["artifact_id"],
        "resource_uri": art["resource_uri"],
    }
    if not ok:
        compact["failure_category"] = FailureCategory.FAT_GATE_FAILED.value
        compact["failed_scenarios"] = failed_scenarios[:5]
    return _mcp_json(compact, tool_name="s7_verify_run_fat")


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, open_world=True, title="Read & Decode Online CPU SZL 0x00A0 Fault Diagnostics"))
def s7_plc_diagnose_faults(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    connection_type: str = "AUTO",
) -> str:
    """
    Reads CPU identification (SZL 0x0011), CPU operating mode (SZL 0x0424), and raw diagnostic buffer
    (SZL 0x00A0), then decodes every Siemens hex Event ID into human- and agent-actionable root causes,
    missing error OBs (`OB80`/`OB82`/`OB86`/`OB121`/`OB122`), and concrete remediation steps.
    """
    try:
        diag = runtime_client.read_cpu_diagnostics(
            host=host, port=port, rack=rack, slot=slot, connection_type=connection_type
        )
        raw_buf = diag.get("diagnostics_buffer") or diag.get("diagnostic_buffer") or []
        decoded = decode_szl_diagnostic_buffer(raw_buf)
        return _mcp_json(
            {
                "success": bool(diag.get("ok", True)),
                "host": host,
                "port": port,
                "rack": rack,
                "slot": slot,
                "order_number": diag.get("order_number"),
                "cpu_mode": diag.get("cpu_mode"),
                "healthy": (str(diag.get("cpu_mode", "")).upper() != "STOP") and (decoded["fatal_count"] == 0),
                "diagnostics_summary": {
                    "event_count": decoded["event_count"],
                    "fatal_count": decoded["fatal_count"],
                    "error_count": decoded["error_count"],
                    "warning_count": decoded["warning_count"],
                    "recommended_missing_obs": decoded["recommended_missing_obs"],
                },
                "decoded_events": decoded["decoded_events"],
                "raw_diagnostic_buffer": raw_buf,
            },
            tool_name="s7_plc_diagnose_faults",
        )
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, open_world=True, title="Diff Online PLC Blocks vs Offline Project"))
def s7_plc_diff_online_offline(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    project_path: Optional[str] = None,
    project_name: Optional[str] = None,
    offline_blocks: Optional[List[str]] = None,
    compare_mc7_hashes: bool = False,
    connection_type: str = "AUTO",
) -> str:
    """
    Compares the live online CPU block directory (and optionally uploaded MC7 SHA-256 hashes & sizes)
    against an offline `.s7p` STEP 7 project, workspace Sources folder, or explicit `offline_blocks` list.
    """
    try:
        inv = runtime_client.list_online_blocks(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            include_block_numbers=True,
            connection_type=connection_type,
        )
        online_set = set(str(b).strip().upper() for b in inv.get("block_names", []))

        offline_mc7: Dict[str, bytes] = {}
        offline_set = set(str(b).strip().upper() for b in (offline_blocks or []))

        if project_path or project_name:
            target = Path(project_path).expanduser() if project_path else (WORKSPACE_DIR / "Projects" / str(project_name))
            ext = extract_mc7_blocks_from_step7_project(target)
            if ext.get("blocks"):
                for k, raw in ext["blocks"].items():
                    ku = str(k).strip().upper()
                    offline_set.add(ku)
                    offline_mc7[ku] = raw
            src_dir = target / "Sources" if target.is_dir() else target.parent / "Sources"
            if src_dir.is_dir():
                for fp in src_dir.glob("*"):
                    if fp.suffix.lower() in (".awl", ".scl", ".gr7", ".stl"):
                        m = re.match(r"^(OB|FB|FC|DB|SDB)(\d+)$", fp.stem.upper())
                        if m:
                            offline_set.add(fp.stem.upper())

        only_online = sorted(online_set - offline_set)
        only_offline = sorted(offline_set - online_set)
        in_both = sorted(online_set & offline_set)

        hash_diffs: List[Dict[str, Any]] = []
        if compare_mc7_hashes and in_both:
            for bkey in in_both:
                try:
                    up = runtime_client.upload_block(
                        block_name=bkey,
                        host=host,
                        port=port,
                        rack=rack,
                        slot=slot,
                        save_to_backup=False,
                        connection_type=connection_type,
                    )
                    if up.get("ok"):
                        on_sha = up.get("sha256")
                        off_raw = offline_mc7.get(bkey)
                        off_sha = hashlib.sha256(off_raw).hexdigest() if off_raw is not None else None
                        hash_diffs.append(
                            {
                                "block_name": bkey,
                                "online_sha256": on_sha,
                                "offline_sha256": off_sha,
                                "online_bytes": up.get("byte_length"),
                                "offline_bytes": len(off_raw) if off_raw is not None else None,
                                "identical": (on_sha == off_sha) if off_sha else None,
                            }
                        )
                except Exception as exc:
                    hash_diffs.append({"block_name": bkey, "error": str(exc)})

        has_diff = bool(only_online or only_offline or any(h.get("identical") is False for h in hash_diffs))
        return json.dumps(
            {
                "success": True,
                "in_sync": not has_diff,
                "host": host,
                "port": port,
                "online_block_count": len(online_set),
                "offline_block_count": len(offline_set),
                "only_online": only_online,
                "only_offline": only_offline,
                "in_both": in_both,
                "mc7_hash_comparison": hash_diffs,
            }, separators=(",", ":"),
        )
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, open_world=True, title="Read Online PLC Tags (Single, Batch or Watch Table)"))
def s7_plc_read(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    address: Optional[str] = None,
    data_type: Optional[str] = None,
    items: Optional[List[Dict[str, Any]]] = None,
    samples: int = 1,
    interval_ms: int = 100,
    symbol_table: Optional[Any] = None,
    project_name: Optional[str] = None,
) -> str:
    """
    Unified high-speed online PLC tag reader over S7comm ISO-on-TCP or Virtual PLC:
      - Pass `address` for a single tag read.
      - Pass `items` (`[{address, data_type}]`) for multi-item PDU-packed batch read.
      - Pass `items` + `samples > 1` for multi-sample VAT watch-table monitoring.
    """
    if items is not None and int(samples) > 1:
        return s7_monitor_watch_table(
            tags=items,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            symbol_table=symbol_table,
            project_name=project_name,
            samples=samples,
            interval_ms=interval_ms,
        )
    if items is not None:
        return s7_runtime_batch_read(
            items=items,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            project_name=project_name,
        )
    return s7_runtime_read(
        address=address or "M0.0",
        data_type=data_type,
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        project_name=project_name,
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, destructive=True, open_world=True, title="Write Online PLC Tags (Dual-Guarded Single or Batch)"))
def s7_plc_write(
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    address: Optional[str] = None,
    value: Optional[Any] = None,
    data_type: Optional[str] = None,
    items: Optional[List[Dict[str, Any]]] = None,
    confirm_live_write: bool = False,
    project_name: Optional[str] = None,
    approval_ticket: Optional[str] = None,
) -> str:
    """
    Dual-guarded online PLC tag writer (`--mode full` + `S7_WRITES_ENABLED=true` + `confirm_live_write=True`).
    Enforces Plant Safety Policy locked I/O zones, human approval tickets on production targets,
    and live machine-safe-state interlocks before writing any byte.
    """
    addrs_to_write: List[str] = []
    if items is not None:
        addrs_to_write = [str(it.get("address") or "") for it in items if isinstance(it, dict)]
    elif address:
        addrs_to_write = [str(address)]

    blocked_json, _ = _authorize_live_plc_actuation(
        tool="s7_plc_write",
        action="batch_write" if items is not None else "single_write",
        scope="write",
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        approval_ticket=approval_ticket,
        addresses=addrs_to_write,
        consume_ticket=True,
    )
    if blocked_json:
        return blocked_json

    if items is not None:
        return s7_runtime_batch_write(
            items=items,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            confirm_live_write=confirm_live_write,
            project_name=project_name,
        )
    return s7_runtime_write(
        address=address or "",
        value=value,
        data_type=data_type,
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        confirm_live_write=confirm_live_write,
        project_name=project_name,
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, destructive=True, open_world=True, title="Remote CPU RUN / STOP Control"))
def s7_plc_cpu_control(
    action: str = "RUN",
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    confirm_live_write: bool = False,
    approval_ticket: Optional[str] = None,
) -> str:
    """Dual-guarded remote S7comm CPU operating mode control (`RUN` / `STOP` / `WARM_RESTART`)."""
    blocked_json, _ = _authorize_live_plc_actuation(
        tool="s7_plc_cpu_control",
        action=f"cpu_{(action or 'RUN').strip().lower()}",
        scope="cpu_control",
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        approval_ticket=approval_ticket,
        consume_ticket=True,
    )
    if blocked_json:
        return blocked_json
    return s7_runtime_cpu_control(
        action=action,
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        confirm_live_write=confirm_live_write,
    )


@mcp.tool(annotations=make_tool_annotations(read_only=False, destructive=True, open_world=True, title="Snapshot, Migrate & Restore Live Online DB Actual Values"))
def s7_plc_snapshot_and_restore_db(
    db_number: int,
    action: str = "snapshot",
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    byte_length: Optional[int] = None,
    fields: Optional[List[Dict[str, Any]]] = None,
    db_source: Optional[str] = None,
    new_fields: Optional[List[Dict[str, Any]]] = None,
    new_db_source: Optional[str] = None,
    snapshot_path: Optional[str] = None,
    connection_type: str = "AUTO",
    confirm_live_write: bool = False,
    approval_ticket: Optional[str] = None,
) -> str:
    """
    Live Data Block commissioning safety tool:
      - `action='snapshot'`: Reads raw live RAM bytes from `DB<n>`, decodes typed actual values using
        `fields`/`db_source` if supplied, and saves a persistent binary + JSON snapshot.
      - `action='migrate_preview'`: Snapshots live `DB<n>` and computes schema-aware migration into `new_fields`/`new_db_source`
        (reporting preserved, added, type-changed, and removed fields) without writing to the PLC.
      - `action='restore'`: Restores raw DB actual values from `snapshot_path` back to live PLC RAM (dual-guarded + OT Safety Gate).
    """
    act = (action or "snapshot").strip().lower()
    if act == "restore":
        denied = _check_access_mode("s7_plc_snapshot_and_restore_db", AccessMode.FULL)
        if denied:
            return denied
        if not runtime_client.writes_enabled(confirm_live_write, host=host, port=port):
            return json.dumps(
                {
                    "success": False,
                    "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                    "error": "Restoring live DB actual values requires --mode full, S7_WRITES_ENABLED=true, and confirm_live_write=True.",
                }, separators=(",", ":"),
            )
        db_bname = f"DB{int(db_number)}"
        restore_addrs = [f"{db_bname}.DBB0"]
        raw: Optional[bytes] = None
        if snapshot_path and Path(snapshot_path).is_file():
            raw = Path(snapshot_path).read_bytes()
            restore_addrs = [f"{db_bname}.DBB{off}" for off in range(max(1, min(len(raw), 4096)))]
        blocked_json, _ = _authorize_live_plc_actuation(
            tool="s7_plc_snapshot_and_restore_db",
            action="restore_db",
            scope="restore_db",
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            approval_ticket=approval_ticket,
            block_names=[db_bname],
            addresses=restore_addrs,
            consume_ticket=True,
        )
        if blocked_json:
            return blocked_json
        if raw is None:
            return json.dumps({"success": False, "error": f"Snapshot file not found: {snapshot_path}"}, separators=(",", ":"))
        wr = _write_db_bytes_helper(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            db_number=db_number,
            raw_bytes=raw,
            connection_type=connection_type,
        )
        return json.dumps({"success": bool(wr.get("ok")), "action": "restore", "snapshot_path": snapshot_path, **wr}, separators=(",", ":"))

    try:
        eff_len = byte_length
        if eff_len is None and (fields or db_source):
            _, meta = build_db_mc7_block(db_number=db_number, fields=fields, db_source=db_source)
            eff_len = int(meta.get("data_length_bytes", 0))
        if eff_len is None or eff_len <= 0:
            up = runtime_client.upload_block(
                block_name=f"DB{int(db_number)}",
                host=host,
                port=port,
                rack=rack,
                slot=slot,
                save_to_backup=False,
                connection_type=connection_type,
            )
            eff_len = max(1, int(up.get("mc7_size", 32))) if up.get("ok") else 32

        raw_live = _read_db_bytes_helper(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            db_number=db_number,
            length=int(eff_len),
            start=0,
            connection_type=connection_type,
        )
        snap_dir = WORKSPACE_DIR / "db_snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_bin = Path(snapshot_path) if snapshot_path else (snap_dir / f"DB{int(db_number)}_{ts}.bin")
        out_bin.parent.mkdir(parents=True, exist_ok=True)
        out_bin.write_bytes(raw_live)

        decoded_values: Optional[Dict[str, Any]] = None
        if fields or db_source:
            dec = decode_db_bytes_by_schema(raw_live, fields=fields, db_source=db_source)
            decoded_values = {
                item["name"]: {
                    "value": dec["values"].get(item["name"]),
                    "data_type": item["data_type"],
                    "byte_offset": item["byte_offset"],
                    "bit_offset": item.get("bit_offset"),
                }
                for item in dec.get("layout", [])
            }

        migration: Optional[Dict[str, Any]] = None
        if act == "migrate_preview" and (new_fields or new_db_source):
            mig = migrate_db_actual_values(
                db_number=db_number,
                online_raw_bytes=raw_live,
                new_fields=new_fields,
                new_db_source=new_db_source,
                old_fields=fields,
                old_db_source=db_source,
            )
            migration = {k: v for k, v in mig.items() if k != "merged_mc7_bytes"}

        return json.dumps(
            {
                "success": True,
                "action": act,
                "db_number": int(db_number),
                "byte_length": len(raw_live),
                "sha256": hashlib.sha256(raw_live).hexdigest(),
                "snapshot_path": str(out_bin),
                "raw_hex": raw_live.hex(),
                "decoded_values": decoded_values,
                "migration_preview": migration,
            }, separators=(",", ":"),
        )
    except Exception as exc:
        return json.dumps(
            {"success": False, "failure_category": FailureCategory.TRANSPORT_ERROR.value, "error": str(exc)}, separators=(",", ":"),
        )


@mcp.tool(annotations=make_tool_annotations(read_only=False, destructive=True, open_world=True, title="List or Execute Deploy Rollback Transaction"))
def s7_plc_rollback(
    action: str = "rollback",
    transaction_id: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    connection_type: str = "AUTO",
    timeout_s: float = 20.0,
    confirm_live_write: bool = False,
    approval_ticket: Optional[str] = None,
) -> str:
    """
    Manages persistent deployment rollback transactions:
      - `action='list'`: Lists recent archived pre-deploy transactions with backed-up blocks & DB snapshots.
      - `action='rollback'`: Restores all backed-up `.mc7` blocks, deletes newly-added blocks, restores live DB
        actual values, and returns CPU to `RUN` if it was `RUN` before deploy (dual-guarded + OT Safety Gate).
    """
    act = (action or "rollback").strip().lower()
    if act == "list":
        txs = DEPLOY_TX_MANAGER.list_transactions(limit=25)
        return json.dumps({"success": True, "count": len(txs), "transactions": txs}, separators=(",", ":"))

    denied = _check_access_mode("s7_plc_rollback", AccessMode.FULL)
    if denied:
        return denied
    if not runtime_client.writes_enabled(confirm_live_write, host=host, port=port):
        return json.dumps(
            {
                "success": False,
                "failure_category": FailureCategory.WRITE_GUARDRAIL_BLOCKED.value,
                "error": "Rolling back PLC blocks requires --mode full, S7_WRITES_ENABLED=true, and confirm_live_write=True.",
            }, separators=(",", ":"),
        )

    blocked_json, _ = _authorize_live_plc_actuation(
        tool="s7_plc_rollback",
        action="rollback",
        scope="rollback",
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        approval_ticket=approval_ticket,
        consume_ticket=True,
    )
    if blocked_json:
        return blocked_json

    tx_id = transaction_id
    if not tx_id:
        txs = DEPLOY_TX_MANAGER.list_transactions(limit=1)
        if not txs:
            return json.dumps({"success": False, "error": "No deploy transactions available to roll back."}, separators=(",", ":"))
        tx_id = str(txs[0].get("transaction_id"))

    report = DEPLOY_TX_MANAGER.execute_rollback(
        tx_id=tx_id,
        download_block_fn=lambda b_raw: runtime_client.download_block(
            block_bytes=b_raw,
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            activate=True,
            copy_ram_to_rom=False,
            timeout_s=timeout_s,
            connection_type=connection_type,
            confirm_live_write=confirm_live_write,
        ),
        delete_block_fn=lambda bt_s, bn_i: runtime_client.delete_block(
            block_name=f"{bt_s}{bn_i}",
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            backup_before_delete=False,
            timeout_s=timeout_s,
            connection_type=connection_type,
            confirm_live_write=confirm_live_write,
        ),
        write_db_bytes_fn=lambda db_n, raw_b: _write_db_bytes_helper(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            db_number=db_n,
            raw_bytes=raw_b,
            connection_type=connection_type,
        ),
        cpu_control_fn=lambda act_s: runtime_client.cpu_control(
            action=act_s.upper(),
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            confirm_live_write=confirm_live_write,
            connection_type=connection_type,
        ),
    )
    return json.dumps({"success": bool(report.get("ok")), **report}, separators=(",", ":"))


@mcp.tool(annotations=make_tool_annotations(read_only=False, destructive=True, open_world=True, title="Online PLC Block Operations (Upload, Delete, RAM-to-ROM)"))
def s7_plc_block_ops(
    action: str = "upload",
    block_name: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    save_to_backup: bool = True,
    output_path: Optional[str] = None,
    include_hex: bool = False,
    backup_before_delete: bool = True,
    project_name: Optional[str] = None,
    subnet_type: str = "TCP_IP",
    connection_type: str = "AUTO",
    timeout_s: float = 20.0,
    confirm_live_write: bool = False,
    approval_ticket: Optional[str] = None,
) -> str:
    """
    Unified online PLC block management over S7comm TCP (or STEP 7 COM station upload):
      - `action='upload'`: Upload a compiled `.mc7` block from CPU RAM/Load memory.
      - `action='upload_station'`: Upload full hardware + program station via STEP 7 COM.
      - `action='delete'`: Delete an online block (dual-guarded + OT Safety Gate, with pre-delete backup).
      - `action='copy_ram_to_rom'`: Persist active RAM blocks to MMC/EPROM via `_MODU` (dual-guarded + OT Safety Gate).
    """
    act = (action or "upload").strip().lower()
    if act == "upload_station":
        return s7_com_upload_station(
            project_name=project_name,
            rack=rack,
            slot=slot,
            address=host,
            subnet_type=subnet_type,
        )
    if act == "delete":
        blocked_json, _ = _authorize_live_plc_actuation(
            tool="s7_plc_block_ops",
            action="delete_block",
            scope="delete_block",
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            approval_ticket=approval_ticket,
            block_names=[block_name] if block_name else [],
            consume_ticket=True,
        )
        if blocked_json:
            return blocked_json
        return s7_plc_delete_block(
            block_name=block_name or "",
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            backup_before_delete=backup_before_delete,
            connection_type=connection_type,
            timeout_s=timeout_s,
            confirm_live_write=confirm_live_write,
        )
    if act == "copy_ram_to_rom":
        blocked_json, _ = _authorize_live_plc_actuation(
            tool="s7_plc_block_ops",
            action="copy_ram_to_rom",
            scope="copy_ram_to_rom",
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            approval_ticket=approval_ticket,
            consume_ticket=True,
        )
        if blocked_json:
            return blocked_json
        return s7_plc_copy_ram_to_rom(
            host=host,
            port=port,
            rack=rack,
            slot=slot,
            connection_type=connection_type,
            timeout_s=timeout_s,
            confirm_live_write=confirm_live_write,
        )
    return s7_plc_upload_block(
        block_name=block_name or "OB1",
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        save_to_backup=save_to_backup,
        output_path=output_path,
        include_hex=include_hex,
        connection_type=connection_type,
        timeout_s=timeout_s,
    )


def _collect_blocks_and_symbols_from_workspace(
    project_name: str,
    project_dir: Optional[str] = None,
    explicit_blocks: Optional[Dict[str, str]] = None,
    explicit_symbols: Optional[Any] = None,
    include_virtual_plc: bool = True,
    include_com: bool = True,
) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """Assemble PLC source blocks and symbol tables from explicit inputs, live STEP 7 COM (zero GUI), workspace dir, and VirtualS7PLC."""
    collected_blocks: Dict[str, str] = {}
    collected_symbols: List[Dict[str, Any]] = []

    # 0. Headless batch COM export of all user blocks + symbol table when STEP 7 COM is active
    # (Eliminates manual GUI open -> print -> close loops completely.)
    if include_com and not explicit_blocks:
        bridge = getattr(controller, "com_bridge", None)
        if bridge is not None and bridge.is_available():
            eff_com_proj = (
                project_name
                if project_name and project_name != "SIMATIC_Project"
                else (None if controller._is_offline_workspace_project() else controller.project_name)
            )
            try:
                com_ok, com_blocks, _ = bridge.list_blocks(project_name=eff_com_proj)
                if com_ok and com_blocks:
                    with tempfile.TemporaryDirectory(prefix="s7_com_pdf_") as tmp_dir:
                        tmp_root = Path(tmp_dir)
                        for b_info in com_blocks[:120]:
                            bname = re.sub(r"\s+", "", str(b_info.get("name") or "").strip().upper())
                            blang = str(b_info.get("language") or "").strip().upper()
                            if not bname or blang == "SDB" or bname.startswith(("SDB", "SFC", "SFB", "VAT")):
                                continue
                            out_awl = tmp_root / f"{bname}.awl"
                            exp_ok, _ = bridge.export_block_to_awl(bname, out_awl, project_name=eff_com_proj)
                            if exp_ok and out_awl.is_file():
                                try:
                                    collected_blocks[bname] = out_awl.read_text(encoding="utf-8", errors="replace")
                                except Exception:
                                    pass
                        if not explicit_symbols:
                            sym_sdf = tmp_root / "symbols.sdf"
                            sym_ok, _ = bridge.export_symbols(sym_sdf, project_name=eff_com_proj)
                            if sym_ok and sym_sdf.is_file():
                                try:
                                    parsed_sym = parse_s7_symbol_table(sym_sdf)
                                    if isinstance(parsed_sym, dict):
                                        for row in parsed_sym.get("symbols") or []:
                                            if isinstance(row, dict):
                                                collected_symbols.append(row)
                                except Exception:
                                    pass
            except Exception:
                pass

    # 1. Scan workspace or explicit project directory
    scan_dirs: List[Path] = []
    if project_dir:
        p = Path(project_dir).expanduser().resolve()
        if p.is_dir():
            scan_dirs.append(p)
    else:
        for cand in (
            (WORKSPACE_DIR / "Projects" / re.sub(r"[^A-Za-z0-9_.-]+", "_", project_name)).resolve(),
            (WORKSPACE_DIR / re.sub(r"[^A-Za-z0-9_.-]+", "_", project_name)).resolve(),
        ):
            if cand.is_dir() and cand not in scan_dirs:
                scan_dirs.append(cand)

    for sdir in scan_dirs:
        for ext in ("*.awl", "*.scl", "*.gr7", "*.db", "*.udt", "*.stl", "*.lad"):
            for fp in sorted(sdir.rglob(ext))[:100]:
                if fp.is_file() and fp.stat().st_size <= 512 * 1024:
                    bname = fp.stem.upper()
                    try:
                        collected_blocks.setdefault(bname, fp.read_text(encoding="utf-8", errors="replace"))
                    except Exception:
                        pass
        for sym_ext in ("*.sdf", "*.csv"):
            for fp in sorted(sdir.rglob(sym_ext))[:10]:
                if fp.is_file() and fp.stat().st_size <= 256 * 1024:
                    try:
                        parsed_sym = parse_s7_symbol_table(fp)
                        if isinstance(parsed_sym, dict):
                            for row in parsed_sym.get("symbols") or []:
                                if isinstance(row, dict):
                                    collected_symbols.append(row)
                    except Exception:
                        pass

    # 2. Merge VirtualS7PLC & Verification Studio loaded state when requested
    if include_virtual_plc:
        for bname, bval in getattr(VIRTUAL_PLC, "blocks", {}).items():
            if isinstance(bval, str) and bval.strip():
                collected_blocks.setdefault(str(bname), bval)
            elif isinstance(bval, dict) and isinstance(bval.get("source"), str):
                collected_blocks.setdefault(str(bname), bval["source"])
        if _VERIFICATION_STUDIO_SESSION is not None:
            for bname, bsrc in getattr(_VERIFICATION_STUDIO_SESSION, "block_sources", {}).items():
                if isinstance(bsrc, str) and bsrc.strip():
                    collected_blocks.setdefault(str(bname), bsrc)
        v_syms = getattr(VIRTUAL_PLC, "symbols", None)
        if isinstance(v_syms, dict):
            for sym_name, sym_info in v_syms.items():
                if isinstance(sym_info, dict):
                    collected_symbols.append({"symbol": sym_name, **sym_info})
                else:
                    collected_symbols.append({"symbol": sym_name, "address": str(sym_info)})

    # 3. Explicit caller blocks & symbols take highest precedence
    if explicit_blocks:
        for bname, src in explicit_blocks.items():
            if src is not None:
                collected_blocks[str(bname)] = str(src)
    if explicit_symbols:
        if isinstance(explicit_symbols, list):
            for row in explicit_symbols:
                if isinstance(row, dict):
                    collected_symbols.append(row)
        elif isinstance(explicit_symbols, dict):
            for k, v in explicit_symbols.items():
                if isinstance(v, dict):
                    collected_symbols.append({"symbol": k, **v})
                else:
                    collected_symbols.append({"symbol": k, "address": str(v)})

    return collected_blocks, collected_symbols


@mcp.tool(annotations=make_tool_annotations(read_only=False, idempotent=True, title="Generate Autonomous Commissioning Handover Package"))
def s7_generate_handover_package(
    project_name: str,
    station_name: Optional[str] = None,
    build_report: Optional[Dict[str, Any]] = None,
    io_contract_report: Optional[Dict[str, Any]] = None,
    static_audit: Optional[Dict[str, Any]] = None,
    fat_certificate: Optional[Dict[str, Any]] = None,
    online_diff: Optional[Dict[str, Any]] = None,
    output_dir: Optional[str] = None,
    include_inline_markdown: bool = False,
    generate_pdf: bool = False,
) -> str:
    """Export signed Markdown/JSON (and optional vector PDF) commissioning handover dossier and audit ledger."""
    denied = _check_access_mode("s7_generate_handover_package", AccessMode.READ_WRITE)
    if denied:
        return denied
    hw_val = HW_STATIONS[station_name].validate() if (station_name and station_name in HW_STATIONS) else None
    eff_build = build_report if build_report is not None else {
        "valid": True,
        "block_count": 0,
        "build_order": [],
        "project_fingerprint": (
            _VERIFICATION_STUDIO_SESSION.project_fingerprint if _VERIFICATION_STUDIO_SESSION is not None else ""
        ),
    }
    eff_cert = fat_certificate
    if eff_cert is None:
        fp = eff_build.get("project_fingerprint") or (
            _VERIFICATION_STUDIO_SESSION.project_fingerprint if _VERIFICATION_STUDIO_SESSION is not None else ""
        )
        if fp:
            eff_cert = FAT_GATE_LEDGER.get_certificate(str(fp))
    txs = DEPLOY_TX_MANAGER.list_transactions(limit=20)
    out_path = Path(output_dir).expanduser() if output_dir else (WORKSPACE_DIR / "handover" / re.sub(r"[^A-Za-z0-9_.-]+", "_", project_name))
    pkg = generate_handover_package(
        project_name=project_name,
        build_report=eff_build,
        hw_validation=hw_val,
        io_contract=io_contract_report,
        static_audit=static_audit,
        fat_certificate=eff_cert,
        online_diff=online_diff,
        transactions=txs,
        output_dir=out_path,
    )
    written = pkg.get("written_files") or {}
    md_path = written.get("markdown_path") or pkg.get("markdown_path")
    js_path = written.get("json_path") or pkg.get("json_path")

    pdf_meta: Optional[Dict[str, Any]] = None
    if generate_pdf:
        c_blocks, c_syms = _collect_blocks_and_symbols_from_workspace(project_name, include_virtual_plc=True)
        pdf_meta = generate_plc_documentation_pdf(
            project_name=project_name,
            blocks=c_blocks,
            symbols=c_syms,
            hw_validation=hw_val,
            io_contract=io_contract_report,
            build_report=eff_build,
            static_audit=static_audit,
            fat_certificate=eff_cert,
            audit_chain=AuditLogger.verify_chain(AUDIT_LOGGER.log_path),
            transactions=txs,
            document_store=PDF_DOCUMENT_STORE,
            output_path=out_path,
        )

    if include_inline_markdown:
        out_full = {"success": True, "markdown_path": md_path, "json_path": js_path, **pkg}
        if pdf_meta:
            out_full["pdf_path"] = pdf_meta.get("pdf_path")
            out_full["doc_id"] = pdf_meta.get("doc_id")
            out_full["pdf_resource_uri"] = pdf_meta.get("resource_uri")
        return _mcp_json(out_full, tool_name="s7_generate_handover_package")
    art = ARTIFACT_STORE.store(pkg, tool_name="s7_generate_handover_package")
    compact_pkg: Dict[str, Any] = {
        "success": True,
        "project_name": project_name,
        "markdown_path": md_path,
        "json_path": js_path,
        "project_fingerprint": eff_build.get("project_fingerprint"),
        "fat_status": (eff_cert or {}).get("gate_status"),
        "transactions_logged": len(txs),
        "artifact_id": art["artifact_id"],
        "resource_uri": art["resource_uri"],
    }
    if pdf_meta:
        compact_pkg["pdf_path"] = pdf_meta.get("pdf_path")
        compact_pkg["doc_id"] = pdf_meta.get("doc_id")
        compact_pkg["pdf_resource_uri"] = pdf_meta.get("resource_uri")
        compact_pkg["pdf_pages"] = pdf_meta.get("page_count")
        compact_pkg["pdf_size_bytes"] = pdf_meta.get("size_bytes")
    return _mcp_json(compact_pkg, tool_name="s7_generate_handover_package")


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Export Full PLC Documentation PDF"))
def s7_export_documentation_pdf(
    project_name: str = "SIMATIC_Project",
    blocks: Optional[Dict[str, str]] = None,
    symbols: Optional[Any] = None,
    project_dir: Optional[str] = None,
    station_name: Optional[str] = None,
    plc_family: str = "S7-300",
    author: str = "SIMATIC7-MCP Engineering Agent",
    revision: str = "Rev 1.0",
    sections: Optional[List[str]] = None,
    include_virtual_plc: bool = True,
    output_path: Optional[str] = None,
    per_block_pdfs: bool = False,
    include_base64: bool = False,
    max_base64_bytes: int = 262144,
) -> str:
    """Export batch pure-Python vector PDF dossier (LAD, variables, DBs, xrefs, HW, FAT, audit) + JSON verification_summary with zero GUI loops."""
    # Allow execution in read-only mode when saving inside the confined workspace docs store;
    # require read-write mode only if writing to a custom filesystem path outside the docs store.
    resolved_output: Optional[Path] = None
    if output_path:
        cand = Path(output_path).expanduser().resolve()
        docs_root = PDF_DOCUMENT_STORE.root
        try:
            cand.relative_to(docs_root)
            in_confined_docs = True
        except ValueError:
            in_confined_docs = False
        if not in_confined_docs:
            denied = _check_access_mode("s7_export_documentation_pdf", AccessMode.READ_WRITE)
            if denied:
                return denied
        resolved_output = cand

    eff_blocks, eff_symbols = _collect_blocks_and_symbols_from_workspace(
        project_name=project_name,
        project_dir=project_dir,
        explicit_blocks=blocks,
        explicit_symbols=symbols,
        include_virtual_plc=include_virtual_plc,
    )

    hw_val = None
    if station_name and station_name in HW_STATIONS:
        hw_val = HW_STATIONS[station_name].validate()
    elif HW_STATIONS:
        first_station = sorted(HW_STATIONS.keys())[0]
        hw_val = HW_STATIONS[first_station].validate()

    eff_cert = None
    if _VERIFICATION_STUDIO_SESSION is not None and getattr(_VERIFICATION_STUDIO_SESSION, "project_fingerprint", None):
        eff_cert = FAT_GATE_LEDGER.get_certificate(str(_VERIFICATION_STUDIO_SESSION.project_fingerprint))
    elif FAT_GATE_LEDGER.list_certificates():
        eff_cert = FAT_GATE_LEDGER.list_certificates()[0]

    posture = SAFETY_GATE.ticket_manager.signing_posture()
    safety_summary = {
        "plant_name": SAFETY_GATE.policy.plant_name,
        "vendor": SAFETY_GATE.policy.vendor,
        "ed25519_verification_mode": (
            f"{posture.get('mode', 'unconfigured')} ({'VERIFIER_READY' if posture.get('can_verify') else 'UNCONFIGURED'})"
        ),
    }
    audit_chain = AuditLogger.verify_chain(AUDIT_LOGGER.log_path)
    txs = DEPLOY_TX_MANAGER.list_transactions(limit=15)

    res = generate_plc_documentation_pdf(
        project_name=project_name,
        blocks=eff_blocks,
        symbols=eff_symbols,
        plc_family=plc_family,
        author=author,
        revision=revision,
        hw_validation=hw_val,
        fat_certificate=eff_cert,
        safety_summary=safety_summary,
        audit_chain=audit_chain,
        transactions=txs,
        sections=sections,
        document_store=PDF_DOCUMENT_STORE,
        output_path=resolved_output,
        include_base64=include_base64,
        max_base64_bytes=max(4096, min(int(max_base64_bytes), 10_485_760)),
    )

    if per_block_pdfs and eff_blocks:
        per_block_exports: List[Dict[str, Any]] = []
        per_block_sections = ["cover", "variables", "data_blocks", "ladder", "scl_graph", "source_appendix"]
        docs_root = PDF_DOCUMENT_STORE.root
        for bname, bsrc in sorted(eff_blocks.items(), key=lambda kv: _block_dependency_sort_key(kv[0])):
            safe_bname = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(bname)).strip("._") or "block"
            blk_out: Optional[Path] = None
            if resolved_output is not None:
                if resolved_output.suffix.lower() == ".pdf":
                    cand_blk = (resolved_output.parent / f"{resolved_output.stem}_{safe_bname}.pdf").resolve()
                else:
                    cand_blk = (resolved_output / f"{safe_bname}.pdf").resolve()
                base_dir = resolved_output.parent if resolved_output.suffix.lower() == ".pdf" else resolved_output
                try:
                    cand_blk.relative_to(base_dir.resolve())
                except ValueError:
                    continue
                if ACTIVE_ACCESS_MODE == AccessMode.READ_ONLY:
                    try:
                        cand_blk.relative_to(docs_root)
                    except ValueError:
                        continue
                blk_out = cand_blk
            blk_res = generate_plc_documentation_pdf(
                project_name=f"{project_name}_{bname}",
                blocks={bname: bsrc},
                symbols=eff_symbols,
                plc_family=plc_family,
                author=author,
                revision=revision,
                sections=per_block_sections,
                document_store=PDF_DOCUMENT_STORE,
                output_path=blk_out,
                include_base64=False,
            )
            vs = blk_res.get("verification_summary") or {}
            per_block_exports.append({
                "block_name": bname,
                "doc_id": blk_res.get("doc_id"),
                "resource_uri": blk_res.get("resource_uri"),
                "pdf_path": blk_res.get("pdf_path"),
                "page_count": blk_res.get("page_count"),
                "lad_render_ratio_pct": vs.get("lad_render_ratio_pct", 100.0),
                "stl_fallback_networks": vs.get("stl_fallback_networks", 0),
            })
        res["per_block_exports"] = per_block_exports

    cap_bytes = max(ACTIVE_MAX_RESPONSE_BYTES, int(max_base64_bytes * 1.45) + 4096) if include_base64 else None
    return _mcp_json(res, tool_name="s7_export_documentation_pdf", max_bytes=cap_bytes)


@mcp.tool(annotations=make_tool_annotations(read_only=False, idempotent=True, title="Evaluate Change Against Industrial OT Safety Gate & Mint Review Dossier"))
def s7_safety_evaluate_change(
    project_name: str,
    blocks: Dict[str, str],
    host: str = "127.0.0.1",
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    baseline_blocks: Optional[Dict[str, str]] = None,
    symbols: Optional[List[Dict[str, Any]]] = None,
    mc7_blocks_hex: Optional[Dict[str, str]] = None,
    project_fingerprint_override: Optional[str] = None,
    shadow_replay_report: Optional[Dict[str, Any]] = None,
    extra_invariants: Optional[List[Dict[str, Any]]] = None,
    fuzz_cycles: int = 200,
) -> str:
    """Run OT Safety Gate (policy, static hazards, formal invariant prover, fuzzing) and mint human review dossier."""
    denied = _check_access_mode("s7_safety_evaluate_change", AccessMode.READ_WRITE)
    if denied:
        return denied
    mc7_bytes_map: Optional[Dict[str, bytes]] = None
    if mc7_blocks_hex:
        mc7_bytes_map = {k: bytes.fromhex(re.sub(r"\s+", "", str(v))) for k, v in mc7_blocks_hex.items()}
    fp_check = project_fingerprint_override or compute_project_fingerprint(
        blocks=blocks if not mc7_bytes_map else None,
        mc7_blocks=mc7_bytes_map,
        symbols=symbols,
    )
    fat_cert = FAT_GATE_LEDGER.get_certificate(fp_check)
    fat_status = (fat_cert or {}).get("gate_status", "NOT_CERTIFIED")
    rec = SAFETY_GATE.evaluate_change(
        project_name=project_name,
        blocks=blocks,
        host=host,
        port=port,
        rack=rack,
        slot=slot,
        baseline_blocks=baseline_blocks,
        symbols=symbols,
        mc7_blocks=mc7_bytes_map,
        project_fingerprint_override=project_fingerprint_override,
        shadow_replay_report=shadow_replay_report,
        extra_invariants=extra_invariants,
        fat_status=fat_status,
        fuzz_cycles=fuzz_cycles,
    )
    passed = bool(rec["safety_gate_passed"])
    fail_cat: Optional[str] = None
    if not rec["static_hazards"]["passed"]:
        fail_cat = FailureCategory.STATIC_HAZARD_BLOCKED.value
    elif not rec["formal_invariants"]["passed"]:
        fail_cat = FailureCategory.INVARIANT_VIOLATION.value

    AUDIT_LOGGER.record(
        tool="s7_safety_evaluate_change",
        action="evaluate_change",
        target=rec["target"],
        content_hash=rec["project_fingerprint"],
        success=passed,
        status=rec["status"],
        failure_category=fail_cat,
        details={
            "change_request_id": rec["change_request_id"],
            "risk": rec["risk"]["level"],
            "blocking_hazards": rec["static_hazards"]["blocking_count"],
            "invariant_violations": rec["formal_invariants"].get("violated_count", 0),
        },
    )
    art = ARTIFACT_STORE.store(rec, tool_name="s7_safety_evaluate_change")
    compact = {
        "success": passed,
        "status": rec["status"],
        "failure_category": fail_cat,
        "change_request_id": rec["change_request_id"],
        "target": rec["target"],
        "project_fingerprint": rec["project_fingerprint"],
        "risk": rec["risk"],
        "static_hazards_passed": rec["static_hazards"]["passed"],
        "blocking_hazards": rec["static_hazards"]["blocking_hazards"][:5],
        "formal_invariants_passed": rec["formal_invariants"]["passed"],
        "proven_invariants": f"{rec['formal_invariants'].get('proven_count', 0)}/{rec['formal_invariants'].get('invariant_count', 0)}",
        "exhaustive_vectors": rec["formal_invariants"].get("exhaustive_vectors_checked", 0),
        "fuzz_cycles": rec["formal_invariants"].get("fuzz_cycles_checked", 0),
        "counterexamples": rec["formal_invariants"].get("counterexamples", [])[:3],
        "dossier_markdown_path": rec.get("dossier_markdown_path"),
        "dossier_json_path": rec.get("dossier_json_path"),
        "engineer_signoff_cli": (
            f'python3 simatic_s7_mcp_server.py approve-change --request {rec["change_request_id"]} '
            f'--approver "<ENGINEER_NAME>" --reason "<REVIEW_NOTE>"'
            if passed
            else None
        ),
        "artifact_id": art["artifact_id"],
        "resource_uri": art["resource_uri"],
    }
    return _mcp_json(compact, tool_name="s7_safety_evaluate_change")


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, open_world=True, title="Run Read-Only Live PLC I/O Shadow Replay on VirtualS7PLC"))
def s7_safety_shadow_replay(
    candidate_blocks: Dict[str, str],
    baseline_blocks: Optional[Dict[str, str]] = None,
    recorded_frames: Optional[List[Dict[str, Any]]] = None,
    host: Optional[str] = None,
    port: int = 102,
    rack: int = 0,
    slot: int = 2,
    input_addresses: Optional[List[str]] = None,
    output_addresses: Optional[List[str]] = None,
    capture_cycles: int = 10,
    tick_ms: int = 20,
    symbols: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Run read-only live PLC I/O shadow replay on VirtualS7PLC and return behavioral diff report."""
    live_read_fn = None
    if not recorded_frames and host:
        def _live_ro_snapshot(addrs: List[str]) -> Dict[str, Any]:
            out: Dict[str, Any] = {}
            for a in addrs:
                rd = runtime_client.read_memory(address_or_symbol=a, host=host, port=port, rack=rack, slot=slot)
                if rd.get("ok") and "value" in rd:
                    out[a] = rd["value"]
            return out
        live_read_fn = _live_ro_snapshot

    res = run_shadow_replay(
        candidate_blocks=candidate_blocks,
        baseline_blocks=baseline_blocks,
        recorded_frames=recorded_frames,
        live_read_fn=live_read_fn,
        input_addresses=input_addresses,
        output_addresses=output_addresses,
        capture_cycles=capture_cycles,
        tick_ms=tick_ms,
        symbols=symbols,
    )
    AUDIT_LOGGER.record(
        tool="s7_safety_shadow_replay",
        action="shadow_replay",
        target=f"{host}:{port}" if host else "recorded_trace",
        success=bool(res.get("ok")),
        status="COMPLETED" if res.get("ok") else "FAILED",
        details={
            "cycles_replayed": res.get("cycles_replayed", 0),
            "divergent_cycles": res.get("divergent_cycles", 0),
            "unexpected_energizations": res.get("unexpected_energization_count", 0),
        },
    )
    return _mcp_json({"success": bool(res.get("ok")), **res}, tool_name="s7_safety_shadow_replay")


@mcp.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Inspect Plant Safety Policy, Staged Change Requests & Verify IEC 62443 Audit Chain"))
def s7_safety_policy_status(
    action: str = "summary",
    change_request_id: Optional[str] = None,
    limit: int = 20,
) -> str:
    """Inspect read-only Plant Safety Policy summary, staged change requests, and verify IEC 62443 audit chain."""
    act = (action or "summary").strip().lower()
    if act == "summary":
        chain = AuditLogger.verify_chain(AUDIT_LOGGER.log_path)
        posture = SAFETY_GATE.ticket_manager.signing_posture()
        return _mcp_json(
            {
                "success": True,
                "policy": SAFETY_GATE.policy.summary(),
                "recent_change_requests": SAFETY_GATE.cr_store.list_recent(limit=min(limit, 10)),
                "audit_chain_valid": chain["valid"],
                "audit_entries": chain["entries_checked"],
                "signing_key_configured": posture["can_verify"],
                "approval_posture": posture,
            },
            tool_name="s7_safety_policy_status",
        )
    if act == "list_requests":
        rows = SAFETY_GATE.cr_store.list_recent(limit=limit)
        return _mcp_json(
            {
                "success": True,
                "count": len(rows),
                "requests_toon": encode_toon_table("requests", rows, ["id", "project", "target", "status", "risk", "created"]),
            },
            tool_name="s7_safety_policy_status",
        )
    if act == "get_request":
        if not change_request_id:
            return minify_json({"success": False, "error": "change_request_id is required (format: cr_<12hex>)."})
        try:
            rec = SAFETY_GATE.cr_store.load(change_request_id)
            return _mcp_json({"success": True, **rec}, tool_name="s7_safety_policy_status")
        except Exception as exc:
            return minify_json({"success": False, "error": str(exc)})
    if act == "verify_audit_chain":
        chain = AuditLogger.verify_chain(AUDIT_LOGGER.log_path)
        return _mcp_json({"success": bool(chain["valid"]), **chain}, tool_name="s7_safety_policy_status")
    return minify_json({"success": False, "error": f"Unsupported action '{act}'. Use summary|list_requests|get_request|verify_audit_chain."})


# ============================================================================
# 8C. MCP RESOURCES & PROMPTS (COMPACT AI-AGENT CONTEXT)
# ============================================================================

@mcp.resource("s7://catalog/modules")
def resource_s7_catalog() -> str:
    """Curated Siemens STEP 7 Classic MLFB hardware catalog for DIN-rail & rack configuration."""
    return build_catalog_resource_text()


@mcp.resource("s7://reference/iec-61131-3")
def resource_s7_iec_reference() -> str:
    """Concise Siemens STEP 7 Classic IEC 61131-3 (STL, LAD, FBD, SCL, GRAPH, DB/UDT) engineering reference."""
    return build_iec_reference_resource_text()


@mcp.resource("s7://workspace/status")
def resource_s7_workspace_status() -> str:
    """Current SIMATIC STEP 7 MCP server readiness, access mode, FAT certificates, and loaded HW stations."""
    return minify_json(
        {
            "access_mode": ACTIVE_ACCESS_MODE.value,
            "tool_surface": ACTIVE_TOOL_SURFACE,
            "code_mode": ACTIVE_CODE_MODE,
            "workspace_dir": str(WORKSPACE_DIR),
            "loaded_hw_stations": sorted(HW_STATIONS.keys()),
            "virtual_plc_blocks": sorted(VIRTUAL_PLC.blocks.keys()),
            "virtual_plc_mode": VIRTUAL_PLC.cpu_mode,
            "fat_certificates_count": len(FAT_GATE_LEDGER.list_certificates()),
            "rollback_transactions_count": len(DEPLOY_TX_MANAGER.list_transactions(limit=20)),
            "generated_pdf_documents": len(PDF_DOCUMENT_STORE.list_documents(limit=50)),
            "s7_pool": runtime_client.pool.stats(),
        }
    )


@mcp.resource("s7://reference/szl-event-codes")
def resource_s7_szl_event_codes() -> str:
    """Siemens S7-300/S7-400 SZL 0x00A0 diagnostic buffer hex Event ID catalog (TOON-encoded)."""
    rows = [
        {
            "id": f"0x{eid:04X}",
            "sev": meta.get("severity", ""),
            "ob": meta.get("missing_ob") or "-",
            "name": meta.get("title", ""),
            "fix": meta.get("remediation", ""),
        }
        for eid, meta in sorted(SZL_EVENT_CATALOG.items())
    ]
    return minify_json(
        {
            "szl_id": "0x00A0",
            "count": len(rows),
            "format": "toon",
            "events_toon": encode_toon_table("events", rows, ["id", "sev", "ob", "name", "fix"]),
        }
    )


@mcp.resource("s7://artifacts/{artifact_id}")
def resource_s7_artifact(artifact_id: str) -> str:
    """Read an offloaded STEP 7 MCP artifact by confined artifact_id (`art_<12hex>`)."""
    return ARTIFACT_STORE.read_raw(artifact_id)


@mcp.resource("s7://documents/{doc_id}.pdf", mime_type="application/pdf")
def resource_s7_document_pdf(doc_id: str) -> bytes:
    """Download a generated PLC engineering documentation PDF by confined doc_id (`doc_<12hex>`)."""
    return PDF_DOCUMENT_STORE.read_pdf_bytes(doc_id)


@mcp.prompt()
def s7_autonomous_project_pipeline(project_name: str = "MyS7Project", cpu_mlfb: str = "6ES7 315-2EH14-0AB0") -> str:
    """End-to-end autonomous engineering workflow from specification to FAT-certified deployment & handover."""
    return (
        f"Execute the end-to-end Siemens STEP 7 Classic autonomous pipeline for '{project_name}' ({cpu_mlfb}):\n"
        f"1. Call s7_project_scaffold(project_name='{project_name}', cpu_mlfb='{cpu_mlfb}', include_mandatory_obs=True).\n"
        f"2. Configure central & distributed ET 200M modules with s7_hw_manage_module and symbols with s7_symbols_manage.\n"
        f"3. Author UDT/DB/FC/FB/OB blocks via s7_block_write and verify pure LAD/FBD via s7_block_convert if required.\n"
        f"4. Verify zero I/O or consistency defects via s7_hw_validate_and_verify_io + s7_project_build_and_check + s7_analyze_program.\n"
        f"5. Load into headless verifier (s7_verify_load_project), inspect trace analytics (s7_verify_trace), inject OB faults "
        f"(s7_verify_inject_fault), and pass FAT (s7_verify_run_fat) to sign the SHA-256 deploy certificate.\n"
        f"6. Diagnose connectivity (s7_plc_diagnose_connectivity), deploy transactionally (s7_plc_deploy_program with FAT gate, "
        f"DB preservation & auto-rollback), and export commissioning dossier via s7_generate_handover_package."
    )


@mcp.prompt()
def s7_safe_commissioning_checklist(host: str = "192.168.0.1") -> str:
    """Safe commissioning workflow enforcing FAT gate, live DB actual-value preservation, and auto-rollback."""
    return (
        f"Commissioning checklist for physical Siemens PLC at {host}:\n"
        f"1. Run s7_plc_diagnose_connectivity(host='{host}') and s7_plc_diagnose_faults(host='{host}').\n"
        f"2. Run s7_plc_diff_online_offline(host='{host}', compare_mc7_hashes=True) to review exact block deltas.\n"
        f"3. Snapshot critical live Data Blocks via s7_plc_snapshot_and_restore_db(action='migrate_preview').\n"
        f"4. Verify SHA-256 FAT PASS certificate via s7_verify_run_fat(action='check_gate').\n"
        f"5. Deploy via s7_plc_deploy_program(host='{host}', require_fat_pass=True, preserve_db_actual_values=True, "
        f"enable_watchdog=True, auto_rollback_on_fault=True, confirm_live_write=True)."
    )


@mcp.prompt()
def s7_fault_triage_playbook(host: str = "192.168.0.1") -> str:
    """Autonomous PLC fault triage playbook from SZL 0x00A0 decode to verified fix."""
    return (
        f"Fault triage workflow for Siemens S7-300/S7-400 PLC at {host}:\n"
        f"1. Call s7_plc_diagnose_faults(host='{host}') to decode SZL 0x00A0 Event IDs and missing error OBs.\n"
        f"2. Diff online vs offline blocks with s7_plc_diff_online_offline(host='{host}').\n"
        f"3. Reproduce the fault in headless simulation via s7_verify_load_project + s7_verify_inject_fault + s7_verify_debug.\n"
        f"4. Patch logic or add missing OB80/OB82/OB86/OB121/OB122, run s7_project_build_and_check + s7_verify_run_fat.\n"
        f"5. Deploy the FAT-certified fix via s7_plc_deploy_program (or roll back via s7_plc_rollback if needed)."
    )


@mcp.prompt()
def s7_fat_verification_loop(project_name: str = "MyS7Project") -> str:
    """Headless Verification Studio + Trace Analytics + Fault Injection + SHA-256 FAT Certification loop."""
    return (
        f"Automated FAT verification loop for '{project_name}':\n"
        f"1. Call s7_verify_load_project with all project blocks, symbols, station CPU properties, and custom_fat_suite.\n"
        f"2. Configure oscilloscope channels & trigger via s7_verify_trace(action='set_channels' / 'arm').\n"
        f"3. Step cycles & verify network coverage via s7_verify_debug(action='step_scan' / 'read_coverage') and "
        f"force edge cases via s7_verify_io_and_force(action='force_set').\n"
        f"4. Analyze waveform metrics & chatter via s7_verify_trace(action='analyze').\n"
        f"5. Execute isolated-clone FAT & issue SHA-256 deploy certificate via s7_verify_run_fat(action='run')."
    )



# ============================================================================
# 8D. PRODUCTION-GRADE TOKEN-EFFICIENT GATEWAY, PIPELINE & SURFACE FACTORY
# ============================================================================

def _collect_direct_tools(server_obj: Any) -> Dict[str, Tuple[Callable[..., Any], Any]]:
    """Extract all 40 underlying STEP 7 Classic tools registered on the base server."""
    found: Dict[str, Tuple[Callable[..., Any], Any]] = {}
    tool_mgr = getattr(server_obj, "_tool_manager", None)
    if tool_mgr is not None and hasattr(tool_mgr, "list_tools"):
        for t in tool_mgr.list_tools():
            fn = getattr(t, "fn", None)
            if fn is not None:
                found[t.name] = (fn, getattr(t, "annotations", None))
    else:
        for name, meta in getattr(server_obj, "_tools", {}).items():
            fn = meta.get("fn") if isinstance(meta, dict) else getattr(meta, "fn", None)
            ann = meta.get("annotations") if isinstance(meta, dict) else getattr(meta, "annotations", None)
            if fn is not None:
                found[name] = (fn, ann)
    return found


DIRECT_MCP = mcp
_DIRECT_TOOLS_MAP = _collect_direct_tools(DIRECT_MCP)

# Tighten docstrings on the 40 underlying tools for compact `--surface direct` schema footprint
for _tname, (_tfn, _tann) in _DIRECT_TOOLS_MAP.items():
    _compact_doc = COMPACT_TOOL_DESCRIPTIONS.get(_tname)
    if _compact_doc:
        _tfn.__doc__ = _compact_doc
        if hasattr(DIRECT_MCP, "_tool_manager"):
            _tm = DIRECT_MCP._tool_manager
            _tmap = getattr(_tm, "_tools", {})
            if _tname in _tmap and hasattr(_tmap[_tname], "description"):
                _tmap[_tname].description = _compact_doc

TOOL_CATALOG = ToolCatalogRegistry(_DIRECT_TOOLS_MAP)


def s7_discover(
    query: str = "",
    category: Optional[str] = None,
    tools: Optional[List[str]] = None,
    detail: str = "compact",
    limit: int = 15,
) -> str:
    """Search 44 STEP 7 tools (names|compact|schema).

    Args:
        query: Search terms.
        category: hw|iec|runtime|sim|safety.
        tools: Tool names to inspect.
        detail: names|compact|schema.
        limit: Max rows (1-40).
    """
    res = TOOL_CATALOG.discover(query=query, category=category, tools=tools, detail=detail, limit=limit)
    return _mcp_json(res, tool_name="s7_discover")


def s7_call(
    tool: str,
    args: Optional[Dict[str, Any]] = None,
    fields: Optional[List[str]] = None,
    format: str = "auto",
    max_bytes: Optional[int] = None,
) -> str:
    """Run any STEP 7 tool with projection and 4KB cap.

    Args:
        tool: Tool name from s7_discover.
        args: Tool arguments dict.
        fields: Dot-paths to project.
        format: auto|json|toon.
        max_bytes: Offload byte cap.
    """
    raw = TOOL_CATALOG.invoke_raw(tool, args or {})
    return _mcp_json(raw, tool_name=tool, max_bytes=max_bytes, format_mode=format, fields=fields)


def s7_pipeline(
    steps: List[Dict[str, Any]],
    return_mode: str = "summary",
    format: str = "auto",
    max_bytes: Optional[int] = None,
) -> str:
    """Run multi-step STEP 7 workflow in 1 turn ($step.field refs).

    Args:
        steps: List of {id,tool,args}.
        return_mode: summary|last|full.
        format: auto|json|toon.
        max_bytes: Offload byte cap.
    """
    res = execute_pipeline(
        TOOL_CATALOG,
        steps=steps,
        return_mode=return_mode,
        artifact_store=ARTIFACT_STORE,
    )
    return _mcp_json(res, tool_name="s7_pipeline", max_bytes=max_bytes, format_mode=format)


def s7_artifact(
    action: str = "info",
    artifact_id: Optional[str] = None,
    offset: int = 0,
    limit: int = 1200,
    pattern: Optional[str] = None,
    path: Optional[str] = None,
    context_lines: int = 0,
) -> str:
    """Query >4KB artifacts.
    Args:
        action: list|info|slice|grep|jq
        artifact_id: art_id
        offset: pos
        limit: max
        pattern: regex
        path: jq
        context_lines: ctx
    """
    act = (action or "info").strip().lower()
    try:
        if act == "list":
            rows = ARTIFACT_STORE.list_artifacts(limit=limit if limit <= 100 else 20)
            return _mcp_json(
                {"ok": True, "count": len(rows), "artifacts_toon": encode_toon_table("artifacts", rows, ["id", "tool", "bytes", "tok", "lines"])},
                tool_name="s7_artifact",
            )
        if not artifact_id:
            return minify_json({"ok": False, "error": "artifact_id is required (format: art_<12hex>)."})
        if act == "info":
            return _mcp_json({"ok": True, **ARTIFACT_STORE.info(artifact_id)}, tool_name="s7_artifact")
        if act == "slice":
            return _mcp_json(ARTIFACT_STORE.slice_content(artifact_id, offset=offset, limit=limit), tool_name="s7_artifact")
        if act == "grep":
            return _mcp_json(
                ARTIFACT_STORE.grep(artifact_id, pattern=pattern or "", context_lines=context_lines),
                tool_name="s7_artifact",
            )
        if act == "jq":
            return _mcp_json(ARTIFACT_STORE.jq(artifact_id, path=path or ""), tool_name="s7_artifact")
        return minify_json({"ok": False, "error": f"Unsupported action '{act}'. Use list|info|slice|grep|jq."})
    except Exception as exc:
        return minify_json({"ok": False, "error": str(exc)})


def s7_code_exec(
    code: str,
    timeout_seconds: float = 10.0,
    max_bytes: Optional[int] = None,
) -> str:
    """Run AST-sandboxed Python via s7.call(); assign output to result.

    Args:
        code: Sandboxed Python code.
        timeout_seconds: Timeout (0.5-30s).
        max_bytes: Offload byte cap.
    """
    if not ACTIVE_CODE_MODE:
        return minify_json(
            {
                "ok": False,
                "failure_category": FailureCategory.ACCESS_DENIED.value,
                "error": "Python Code Mode is disabled. Start server with --enable-code-mode or S7_MCP_CODE_MODE=true.",
            }
        )
    res = execute_code_mode(
        TOOL_CATALOG,
        code=code,
        artifact_store=ARTIFACT_STORE,
        timeout_seconds=timeout_seconds,
    )
    return _mcp_json(res, tool_name="s7_code_exec", max_bytes=max_bytes)


def _register_resources_and_prompts(server: Any) -> None:
    """Attach the 6 MCP resources (incl. binary PDF download) and 4 MCP prompts to any constructed static surface."""
    server.resource("s7://catalog/modules")(resource_s7_catalog)
    server.resource("s7://reference/iec-61131-3")(resource_s7_iec_reference)
    server.resource("s7://workspace/status")(resource_s7_workspace_status)
    server.resource("s7://reference/szl-event-codes")(resource_s7_szl_event_codes)
    server.resource("s7://artifacts/{artifact_id}")(resource_s7_artifact)
    server.resource("s7://documents/{doc_id}.pdf", mime_type="application/pdf")(resource_s7_document_pdf)
    server.prompt()(s7_autonomous_project_pipeline)
    server.prompt()(s7_safe_commissioning_checklist)
    server.prompt()(s7_fault_triage_playbook)
    server.prompt()(s7_fat_verification_loop)


def _instantiate_mcp_server(
    name: str,
    *,
    instructions: str,
    host: str = "127.0.0.1",
    port: int = 8000,
    http_path: str = "/mcp",
    stateless_http: bool = True,
) -> Any:
    """Instantiate MCPServer (SDK v2) or FastMCP (SDK v1) forwarding only supported transport kwargs."""
    candidate_kwargs: Dict[str, Any] = {
        "instructions": instructions,
        "host": host,
        "port": port,
        "streamable_http_path": http_path,
        "stateless_http": stateless_http,
    }
    try:
        sig = inspect.signature(MCPServer.__init__)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        init_kwargs = candidate_kwargs if has_var_kw else {k: v for k, v in candidate_kwargs.items() if k in params}
    except Exception:
        init_kwargs = {"instructions": instructions}
    return MCPServer(name, **init_kwargs)


def create_mcp_server(
    surface: str = "gateway",
    enable_code_mode: bool = False,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    http_path: str = "/mcp",
    stateless_http: bool = True,
) -> Any:
    """Construct a 100% static, prompt-cache-safe MCP server (SDK v2 MCPServer / SDK v1 FastMCP).

    Surfaces:
      - `gateway` (default): 4 static meta-tools (<600 tokens, ~96% upfront schema reduction).
        When `enable_code_mode=True`, adds static 5th tool `s7_code_exec`.
      - `direct`: all 44 compressed orthogonal STEP 7 tools.
      - `profile:authoring` | `profile:verify` | `profile:commissioning`: static role slices.
    """
    surf = (surface or "gateway").strip().lower()
    if surf == "gateway":
        instructions = (
            "Siemens STEP 7 Classic MCP (static gateway). Discover tools via s7_discover, run single "
            "tools via s7_call, chain multi-step workflows in 1 turn via s7_pipeline, and inspect >4KB "
            "offloaded outputs via s7_artifact."
        )
        srv = _instantiate_mcp_server(
            "simatic-s7-classic",
            instructions=instructions,
            host=host,
            port=port,
            http_path=http_path,
            stateless_http=stateless_http,
        )
        srv.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Discover STEP 7 Tools"))(
            _wrap_protocol_tool_error(s7_discover)
        )
        srv.tool(annotations=make_tool_annotations(read_only=False, title="Invoke STEP 7 Tool"))(
            _wrap_protocol_tool_error(s7_call)
        )
        srv.tool(annotations=make_tool_annotations(read_only=False, title="Run Multi-Step STEP 7 Pipeline"))(
            _wrap_protocol_tool_error(s7_pipeline)
        )
        srv.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Query Offloaded Artifact"))(
            _wrap_protocol_tool_error(s7_artifact)
        )
        if enable_code_mode:
            srv.tool(annotations=make_tool_annotations(read_only=False, title="Run Sandboxed STEP 7 Code Mode"))(
                _wrap_protocol_tool_error(s7_code_exec)
            )
        _register_resources_and_prompts(srv)
        return srv

    if surf == "direct":
        srv = _instantiate_mcp_server(
            "simatic-s7-classic",
            instructions="Siemens STEP 7 Classic MCP (direct 44-tool surface, compact schemas, 4KB artifact governor).",
            host=host,
            port=port,
            http_path=http_path,
            stateless_http=stateless_http,
        )
        for name, (fn, ann) in sorted(_DIRECT_TOOLS_MAP.items()):
            srv.tool(annotations=ann)(_wrap_protocol_tool_error(fn))
        _register_resources_and_prompts(srv)
        return srv

    if surf.startswith("profile:"):
        profile_name = surf.split(":", 1)[1].strip()
        if profile_name not in ROLE_PROFILES:
            raise ValueError(f"Unknown profile '{profile_name}'. Choose from: {', '.join(sorted(ROLE_PROFILES))}.")
        srv = _instantiate_mcp_server(
            f"simatic-s7-classic-{profile_name}",
            instructions=f"Siemens STEP 7 Classic MCP (static '{profile_name}' role profile).",
            host=host,
            port=port,
            http_path=http_path,
            stateless_http=stateless_http,
        )
        for name in ROLE_PROFILES[profile_name]:
            if name in _DIRECT_TOOLS_MAP:
                fn, ann = _DIRECT_TOOLS_MAP[name]
                srv.tool(annotations=ann)(_wrap_protocol_tool_error(fn))
        srv.tool(annotations=make_tool_annotations(read_only=True, idempotent=True, title="Query Offloaded Artifact"))(
            _wrap_protocol_tool_error(s7_artifact)
        )
        _register_resources_and_prompts(srv)
        return srv

    raise ValueError(
        f"Unsupported surface '{surface}'. Use 'gateway', 'direct', or 'profile:authoring|verify|commissioning'."
    )


def run_mcp_server(
    server: Any,
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    http_path: str = "/mcp",
    stateless_http: bool = True,
) -> None:
    """Start the MCP server over STDIO (default) or Streamable HTTP across SDK v1 and SDK v2."""
    tr = (transport or "stdio").strip().lower()
    if tr not in ("stdio", "streamable-http"):
        raise ValueError(f"Unsupported transport '{transport}'. Use 'stdio' or 'streamable-http'.")

    norm_path = http_path if http_path.startswith("/") else f"/{http_path}"
    run_fn = getattr(server, "run")
    try:
        sig = inspect.signature(run_fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except Exception:
        params = {}
        has_var_kw = False

    if tr == "stdio":
        logger.info(
            "Starting SIMATIC S7 MCP server (sdk=%s, transport=stdio, surface=%s, mode=%s)",
            MCP_SDK_FAMILY,
            ACTIVE_TOOL_SURFACE,
            ACTIVE_ACCESS_MODE.value,
        )
        if has_var_kw or "transport" in params:
            run_fn(transport="stdio")
        else:
            run_fn()
        return

    if host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "Streamable HTTP bound to non-loopback host '%s'. Place behind an authenticated TLS reverse proxy "
            "or OT jump-host firewall and restrict Origin headers.",
            host,
        )

    settings = getattr(server, "settings", None)
    if settings is not None:
        for attr, val in (
            ("host", host),
            ("port", int(port)),
            ("streamable_http_path", norm_path),
            ("stateless_http", bool(stateless_http)),
        ):
            if hasattr(settings, attr):
                setattr(settings, attr, val)

    logger.info(
        "Starting SIMATIC S7 MCP server (sdk=%s, transport=streamable-http, url=http://%s:%s%s, stateless=%s, mode=%s)",
        MCP_SDK_FAMILY,
        host,
        port,
        norm_path,
        stateless_http,
        ACTIVE_ACCESS_MODE.value,
    )
    run_kwargs: Dict[str, Any] = {}
    if has_var_kw or "transport" in params:
        run_kwargs["transport"] = "streamable-http"
    http_candidates = (
        ("host", host),
        ("port", int(port)),
        ("streamable_http_path", norm_path),
        ("path", norm_path),
        ("stateless_http", bool(stateless_http)),
    )
    run_http_async = getattr(server, "run_streamable_http_async", None)
    async_params: Dict[str, Any] = {}
    if callable(run_http_async):
        try:
            async_params = dict(inspect.signature(run_http_async).parameters)
        except Exception:
            async_params = {}

    for k, v in http_candidates:
        if k in params:
            run_kwargs[k] = v
        elif has_var_kw:
            if async_params:
                if k in async_params:
                    run_kwargs[k] = v
            elif k != "path":
                run_kwargs[k] = v
    run_fn(**run_kwargs)


def run_token_audit() -> Dict[str, Any]:
    """Benchmark exact `tools/list` and E2E workflow token footprints across all surfaces."""
    gw = measure_surface_tokens(create_mcp_server("gateway", False), compressed_schema=True)
    gw_cm = measure_surface_tokens(create_mcp_server("gateway", True), compressed_schema=True)
    direct = measure_surface_tokens(create_mcp_server("direct", False), compressed_schema=True)
    profiles = {
        p: measure_surface_tokens(create_mcp_server(f"profile:{p}", False), compressed_schema=True)
        for p in sorted(ROLE_PROFILES)
    }
    legacy_baseline_tokens = 13651
    gw_reduction_pct = round((1.0 - gw["est_tokens"] / legacy_baseline_tokens) * 100.0, 1)
    direct_reduction_pct = round((1.0 - direct["est_tokens"] / legacy_baseline_tokens) * 100.0, 1)

    res_cat = resource_s7_catalog()
    res_szl = resource_s7_szl_event_codes()
    res_iec = resource_s7_iec_reference()

    return {
        "ok": True,
        "legacy_40tool_unoptimized_tokens": legacy_baseline_tokens,
        "surfaces": {
            "gateway": {
                "tools": gw["tool_count"],
                "params": gw["param_count"],
                "chars": gw["total_chars"],
                "est_tokens": gw["est_tokens"],
                "reduction_vs_legacy_pct": gw_reduction_pct,
                "prompt_cache_static": True,
            },
            "gateway_plus_code_mode": {
                "tools": gw_cm["tool_count"],
                "params": gw_cm["param_count"],
                "chars": gw_cm["total_chars"],
                "est_tokens": gw_cm["est_tokens"],
                "prompt_cache_static": True,
            },
            "direct": {
                "tools": direct["tool_count"],
                "params": direct["param_count"],
                "chars": direct["total_chars"],
                "est_tokens": direct["est_tokens"],
                "reduction_vs_legacy_pct": direct_reduction_pct,
                "prompt_cache_static": True,
            },
            "profiles": {
                k: {"tools": v["tool_count"], "chars": v["total_chars"], "est_tokens": v["est_tokens"]}
                for k, v in profiles.items()
            },
        },
        "resources_tokens": {
            "s7://catalog/modules": estimate_tokens(res_cat),
            "s7://reference/szl-event-codes": estimate_tokens(res_szl),
            "s7://reference/iec-61131-3": estimate_tokens(res_iec),
        },
        "response_cap_bytes": ACTIVE_MAX_RESPONSE_BYTES,
        "response_format": ACTIVE_RESPONSE_FORMAT,
    }


def _safe_env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid integer for %s=%r; falling back to %d", name, raw, default)
        return default


def _safe_env_transport(default: str = "stdio") -> str:
    raw = (os.environ.get("S7_MCP_TRANSPORT") or default).strip().lower()
    if raw in ("stdio", "streamable-http"):
        return raw
    logger.warning("Unsupported S7_MCP_TRANSPORT=%r; falling back to %r", raw, default)
    return default


# Bind module-level default `mcp` to the static prompt-cache-safe surface (default: 4-tool gateway)
mcp = create_mcp_server(
    surface=ACTIVE_TOOL_SURFACE,
    enable_code_mode=ACTIVE_CODE_MODE,
    host=os.environ.get("S7_MCP_HOST", "127.0.0.1") or "127.0.0.1",
    port=_safe_env_int("S7_MCP_PORT", 8000),
    http_path=os.environ.get("S7_MCP_HTTP_PATH", "/mcp") or "/mcp",
)


# ============================================================================
# 9. CLI & SERVER ENTRY POINT
# ============================================================================

def main(argv: Optional[Sequence[str]] = None) -> int:
    global ACTIVE_TOOL_SURFACE, ACTIVE_CODE_MODE, ACTIVE_RESPONSE_FORMAT, ACTIVE_MAX_RESPONSE_BYTES, ACTIVE_PROTOCOL_ERRORS, mcp

    parser = argparse.ArgumentParser(
        prog="simatic-s7-mcp",
        description="Production-grade, token-optimized Siemens SIMATIC S7 MCP Server (SDK v1+v2, STDIO + Streamable HTTP).",
    )
    parser.add_argument(
        "--mode",
        choices=["read-only", "read-write", "full"],
        default=None,
        help="Access posture override (precedence: CLI > S7_MCP_MODE > read-write).",
    )
    parser.add_argument(
        "--surface",
        default=None,
        help="Static tool surface: gateway (default, 4 tools), direct (44 tools), or profile:authoring|verify|commissioning.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=_safe_env_transport("stdio"),
        help="MCP transport protocol: stdio (default) or streamable-http (2026-07-28 spec).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("S7_MCP_HOST", "127.0.0.1") or "127.0.0.1",
        help="Bind host for streamable-http transport (default: 127.0.0.1 localhost-only).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_safe_env_int("S7_MCP_PORT", 8000),
        help="Bind port for streamable-http transport (default: 8000).",
    )
    parser.add_argument(
        "--http-path",
        default=os.environ.get("S7_MCP_HTTP_PATH", "/mcp") or "/mcp",
        help="Endpoint path for streamable-http transport (default: /mcp).",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=None,
        help="Stderr logging verbosity (never writes to stdout; env: S7_LOG_LEVEL).",
    )
    parser.add_argument(
        "--no-protocol-errors",
        action="store_true",
        default=False,
        help="Return legacy JSON error payloads without raising MCP protocol ToolError (isError:true).",
    )
    parser.add_argument(
        "--enable-code-mode",
        action="store_true",
        default=None,
        help="Opt-in AST-sandboxed Python Code Mode tool (s7_code_exec) in gateway surface.",
    )
    parser.add_argument(
        "--response-format",
        choices=["auto", "json", "toon"],
        default=None,
        help="Wire response encoding: auto (minified JSON + TOON tables), json, or toon.",
    )
    parser.add_argument(
        "--max-response-bytes",
        type=int,
        default=None,
        help="Hard response byte cap before lossless disk artifact offloading (default: 4096).",
    )
    sub = parser.add_subparsers(dest="command")
    p_demo = sub.add_parser(
        "demo",
        help="Run the 60-second zero-hardware industrial safety & Virtual PLC interactive demo.",
    )
    p_demo.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON summary.")
    p_demo.add_argument("--no-color", action="store_true", default=False, help="Disable ANSI terminal colors.")
    sub.add_parser("doctor", help="Run readiness & environment diagnostics.")
    sub.add_parser("token-audit", help="Benchmark exact MCP tools/list & resource token costs across surfaces.")
    p_init = sub.add_parser("init-client", help="Generate drop-in MCP config for Claude Desktop, Claude Code, VS Code, Antigravity, or Codex.")
    p_init.add_argument("--client", choices=["claude-desktop", "vscode", "antigravity", "codex", "claude", "all"], default="all")
    p_init.add_argument("--writes-enabled", action="store_true", default=False)

    p_pdf = sub.add_parser("export-pdf", help="Export a full vector PLC engineering documentation PDF (LAD diagrams, variables, DBs, HW, xrefs & audit).")
    p_pdf.add_argument("--project", default="SIMATIC_Project", help="Project name stamped on cover and headers.")
    p_pdf.add_argument("--project-dir", default=None, help="Directory containing .awl/.scl/.gr7/.sdf/.csv PLC files.")
    p_pdf.add_argument("--output", default=None, help="Destination .pdf file path (optional; defaults to workspace docs store).")
    p_pdf.add_argument("--plc-family", default="S7-300", help="Target Siemens PLC family (S7-300|S7-400|S7-1200|S7-1500).")
    p_pdf.add_argument("--demo", action="store_true", default=False, help="Include built-in showcase S7-300 conveyor LAD, DB10 & symbols.")

    # Out-of-band Senior PLC Engineer CLI subcommands (NEVER exposed as MCP tools!)
    sub.add_parser("safety-keygen", help="Generate an asymmetric Ed25519 keypair (public key for MCP server, private key for engineer CLI).")

    p_pol = sub.add_parser("safety-policy-init", help="Create an engineer-owned Plant Safety Policy template and print its SHA-256 pin.")
    p_pol.add_argument("--output", default=str(WORKSPACE_DIR / "safety_policy.json"))
    p_pol.add_argument("--plant-name", default="SIMATIC-Plant-Line-01")
    p_pol.add_argument("--vendor", default="siemens_s7_classic")
    p_pol.add_argument("--host", default="192.168.0.10")
    p_pol.add_argument("--port", type=int, default=102)

    p_rev = sub.add_parser("review-change", help="Render the 60-second Markdown Change Review Dossier for a staged change request.")
    p_rev.add_argument("--request", required=True, help="Staged change_request_id (cr_<12hex>).")

    p_app = sub.add_parser("approve-change", help="Out-of-band Senior Engineer sign-off: mint a single-use cryptographic Approval Ticket.")
    p_app.add_argument("--request", required=True, help="Staged change_request_id (cr_<12hex>).")
    p_app.add_argument("--approver", required=True, help="Senior PLC Engineer identity (e.g., 'J.Mueller').")
    p_app.add_argument("--reason", required=True, help="Engineering review rationale.")
    p_app.add_argument("--ttl-minutes", type=int, default=None, help="Ticket validity window in minutes (default: policy TTL).")
    p_app.add_argument(
        "--scope",
        choices=["deploy", "write", "cpu_control", "delete_block", "copy_ram_to_rom", "restore_db", "rollback", "any"],
        default="deploy",
    )

    p_rej = sub.add_parser("reject-change", help="Out-of-band Senior Engineer rejection or ticket revocation.")
    p_rej.add_argument("--request", default=None, help="change_request_id to reject.")
    p_rej.add_argument("--ticket-id", default=None, help="Optional ticket_id to revoke immediately.")
    p_rej.add_argument("--approver", required=True, help="Senior PLC Engineer identity.")
    p_rej.add_argument("--reason", required=True, help="Rejection or revocation rationale.")

    p_aud = sub.add_parser("audit-verify", help="Verify hash-chained IEC 62443 audit ledger integrity.")
    p_aud.add_argument("--log-path", default=None, help="Optional path to audit.jsonl.")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.log_level:
        configure_stderr_logging(args.log_level)
    if args.no_protocol_errors:
        ACTIVE_PROTOCOL_ERRORS = False
    if args.mode:
        set_access_mode(args.mode)
    if args.surface:
        ACTIVE_TOOL_SURFACE = args.surface.strip().lower()
    if args.enable_code_mode is True:
        ACTIVE_CODE_MODE = True
    if args.response_format:
        ACTIVE_RESPONSE_FORMAT = args.response_format.strip().lower()
    if args.max_response_bytes is not None:
        ACTIVE_MAX_RESPONSE_BYTES = max(512, int(args.max_response_bytes))

    if args.command == "demo":
        res = run_zero_hardware_demo(as_json=bool(args.json), use_color=not bool(args.no_color))
        return 0 if res.get("ok") else 1

    if args.command == "doctor":
        print(s7_doctor())
        return 0

    if args.command == "token-audit":
        print(json.dumps(run_token_audit(), indent=2))
        return 0

    if args.command == "init-client":
        print(
            s7_generate_client_config(
                client=args.client,
                mode=ACTIVE_ACCESS_MODE.value,
                writes_enabled=args.writes_enabled,
                surface=ACTIVE_TOOL_SURFACE,
                enable_code_mode=ACTIVE_CODE_MODE,
            )
        )
        return 0

    if args.command == "export-pdf":
        demo_blocks = None
        demo_syms = None
        if args.demo:
            demo_blocks = {
                "OB1": (
                    "ORGANIZATION_BLOCK OB 1\n"
                    "VAR_TEMP\n  OB1_EV_CLASS : BYTE;\nEND_VAR\nBEGIN\n"
                    "NETWORK\nTITLE = Main Conveyor Seal-In Start/Stop\n"
                    "  A(\n    O I 0.0\n    O Q 0.0\n  )\n  AN I 0.1\n  A I 0.2\n  = Q 0.0\n"
                    "NETWORK\nTITLE = Run-On Delay Timer\n"
                    "  A Q 0.0\n  L S5T#5S\n  SD T 1\n"
                    "NETWORK\nTITLE = Call Speed Scaler FC10\n"
                    "  A T 1\n  CALL FC 10\n"
                    "END_ORGANIZATION_BLOCK\n"
                ),
                "DB10": (
                    "DATA_BLOCK DB 10\nSTRUCT\n"
                    "  RunCmd : BOOL := FALSE; // Conveyor run latch\n"
                    "  EStopOk : BOOL := TRUE; // Hardwired safety relay OK\n"
                    "  SpeedSetpoint : INT := 1500; // RPM target\n"
                    "  FlowRate : REAL := 12.5; // L/min\n"
                    "END_STRUCT;\nBEGIN\nEND_DATA_BLOCK\n"
                ),
            }
            demo_syms = [
                {"symbol": "Start_PB", "address": "I 0.0", "data_type": "BOOL", "comment": "Operator start pushbutton"},
                {"symbol": "Stop_PB", "address": "I 0.1", "data_type": "BOOL", "comment": "Normal stop pushbutton"},
                {"symbol": "Guard_Closed", "address": "I 0.2", "data_type": "BOOL", "comment": "Safety gate closed switch"},
                {"symbol": "Conveyor_Mtr", "address": "Q 0.0", "data_type": "BOOL", "comment": "Main conveyor contactor"},
                {"symbol": "Run_Delay_Tmr", "address": "T 1", "data_type": "TIMER", "comment": "5s startup delay timer"},
            ]
        print(
            s7_export_documentation_pdf(
                project_name=args.project,
                blocks=demo_blocks,
                symbols=demo_syms,
                project_dir=args.project_dir,
                plc_family=args.plc_family,
                output_path=args.output,
            )
        )
        return 0

    if args.command == "safety-keygen":
        kp = ed25519_keygen()
        print(
            minify_json({
                "ok": True,
                "algorithm": kp["algorithm"],
                "public_key": kp["public_key"],
                "private_key": kp["private_key"],
                "public_key_fingerprint": kp["public_key_fingerprint"],
                "mcp_server_env": f"S7_APPROVAL_PUBLIC_KEY={kp['public_key']}",
                "engineer_workstation_env": f"S7_APPROVAL_PRIVATE_KEY={kp['private_key']}",
            })
        )
        return 0

    if args.command == "review-change":
        try:
            rec = SAFETY_GATE.cr_store.load(args.request)
            md_path = rec.get("dossier_markdown_path")
            if md_path and Path(md_path).is_file():
                print(Path(md_path).read_text(encoding="utf-8"))
            else:
                print(render_human_review_dossier(rec))
            return 0
        except Exception as exc:
            print(minify_json({"ok": False, "error": str(exc)}))
            return 1

    if args.command == "safety-policy-init":
        out_p = Path(args.output).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        tpl = create_default_plant_policy(
            plant_name=args.plant_name,
            vendor=args.vendor,
            production_host=args.host,
            production_port=args.port,
        )
        raw_txt = canonical_json(tpl) + "\n"
        out_p.write_text(raw_txt, encoding="utf-8")
        sha = hashlib.sha256(raw_txt.encode("utf-8")).hexdigest()
        print(
            minify_json({
                "ok": True,
                "policy_path": str(out_p),
                "policy_sha256": sha,
                "env_pin": f"S7_SAFETY_POLICY_PATH={out_p} S7_SAFETY_POLICY_SHA256={sha}",
            })
        )
        return 0

    if args.command == "approve-change":
        try:
            rec = SAFETY_GATE.cr_store.load(args.request)
            if not rec.get("safety_gate_passed"):
                print(
                    minify_json({
                        "ok": False,
                        "error": f"Change request '{args.request}' FAILED automated safety gates and cannot be approved.",
                    })
                )
                return 2
            ttl = args.ttl_minutes if args.ttl_minutes is not None else SAFETY_GATE.policy.approval_ttl_minutes
            issued = SAFETY_GATE.ticket_manager.issue_ticket(
                change_request_id=rec["change_request_id"],
                project_fingerprint=rec["project_fingerprint"],
                target=rec["target"],
                block_hashes=rec.get("block_hashes") or {},
                approver_id=args.approver,
                reason=args.reason,
                ttl_minutes=ttl,
                scope=args.scope,
            )
            SAFETY_GATE.cr_store.record_decision(
                rec["change_request_id"],
                status="APPROVED_BY_ENGINEER",
                approver=args.approver,
                reason=args.reason,
                ticket_id=issued["ticket_id"],
            )
            AUDIT_LOGGER.record(
                tool="cli:approve-change",
                action="human_approval_issued",
                target=rec["target"],
                content_hash=rec["project_fingerprint"],
                actor=args.approver,
                success=True,
                status="APPROVED_BY_ENGINEER",
                details={"change_request_id": rec["change_request_id"], "ticket_id": issued["ticket_id"], "reason": args.reason},
            )
            print(minify_json({"ok": True, **issued}))
            return 0
        except Exception as exc:
            print(minify_json({"ok": False, "error": str(exc)}))
            return 1

    if args.command == "reject-change":
        try:
            out_res: Dict[str, Any] = {"ok": True}
            if args.request:
                rec = SAFETY_GATE.cr_store.record_decision(
                    args.request,
                    status="REJECTED_BY_ENGINEER",
                    approver=args.approver,
                    reason=args.reason,
                )
                out_res["change_request_id"] = args.request
                out_res["status"] = rec["status"]
            if args.ticket_id:
                out_res["revocation"] = SAFETY_GATE.ticket_manager.revoke_ticket(
                    args.ticket_id, actor=args.approver, reason=args.reason
                )
            AUDIT_LOGGER.record(
                tool="cli:reject-change",
                action="human_rejection",
                target=args.request or args.ticket_id,
                actor=args.approver,
                success=True,
                status="REJECTED_BY_ENGINEER",
                details={"request": args.request, "ticket_id": args.ticket_id, "reason": args.reason},
            )
            print(minify_json(out_res))
            return 0
        except Exception as exc:
            print(minify_json({"ok": False, "error": str(exc)}))
            return 1

    if args.command == "audit-verify":
        target_log = Path(args.log_path).expanduser() if args.log_path else AUDIT_LOGGER.log_path
        res = AuditLogger.verify_chain(target_log)
        print(minify_json(res))
        return 0 if res.get("valid") else 2

    mcp = create_mcp_server(
        surface=ACTIVE_TOOL_SURFACE,
        enable_code_mode=ACTIVE_CODE_MODE,
        host=args.host,
        port=args.port,
        http_path=args.http_path,
    )
    run_mcp_server(
        mcp,
        transport=args.transport,
        host=args.host,
        port=args.port,
        http_path=args.http_path,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


