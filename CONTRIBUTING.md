# Contributing to Simatic7-MCP

Contributions from PLC engineers, industrial cybersecurity specialists, and MCP builders are welcome!

## Local Development Setup

```bash
git clone https://github.com/seniorhwan/simatic7-mcp.git
cd simatic7-mcp
pip install -e ".[dev]"
```

## Running Verification Checks

Every pull request must pass both the `flake8` lint check and the full test suite (all tests run cleanly with zero Siemens hardware via the built-in `VirtualS7PLC` and RFC 1006 loopback server):

```bash
# 1. Lint (exact CI command)
flake8 simatic_s7_mcp_server.py lad_converter.py simatic_s7_mcp tests --select=E9,F401,F63,F7,F82 --show-source --statistics

# 2. Full unit test suite
pytest -v

# 3. Verify zero-hardware demo and token budgets
simatic-s7-mcp demo --no-color
simatic-s7-mcp token-audit
```

## Engineering Guidelines

1. **Zero Hardware Required for Tests**: Any protocol, simulator, LAD, or safety-gate change must include deterministic unit tests using `VirtualS7PLC` or `EnhancedS7LoopbackServer`.
2. **No Stringified Annotations in Server Entrypoint**: Keep concrete Python type annotations in `simatic_s7_mcp_server.py` (never add `from __future__ import annotations` there) so FastMCP + Pydantic v2 schema generation works reliably across Python 3.10–3.13.
3. **Fail-Closed Safety**: Never weaken or bypass the OT Safety Gate, live safe-state interlocks, or Ed25519 approval checks.
4. **Hardware Testing Reports**: If you test `simatic7-mcp` against a real S7-300, S7-400, S7-1200, or S7-1500 CPU, please share your CPU MLFB, firmware version, and `s7_plc_diagnose_connectivity` output via our PLC Compatibility issue template!
