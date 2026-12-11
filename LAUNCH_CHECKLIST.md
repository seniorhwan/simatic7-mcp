# Distribution & Launch Checklist (`simatic7-mcp` v3.2.0)

Use this checklist right after pushing to `main` so engineers and MCP developers can discover, install, and star the repository.

## 1. Fix GitHub Repository Metadata (2 Minutes — Biggest Instant Impact)

Click the gear icon next to **About** on `https://github.com/seniorhwan/simatic7-mcp` and paste:

- **Description:**
  `Safety-gated pure-Python MCP server for Siemens S7-300/400/1200/1500 & Virtual PLC — pure LAD, shadow replay, Ed25519 human sign-off, IEC 62443 audit ledger`
- **Website:**
  `https://pypi.org/project/simatic-s7-classic-mcp/`
- **Topics:**
  `siemens` `plc` `mcp` `model-context-protocol` `step7` `s7-300` `s7-1200` `s7-1500` `s7comm` `industrial-automation` `iec-61131-3` `ot-security`

## 2. Publish `v3.2.0` to PyPI (`uvx simatic-s7-classic-mcp`)

1. On PyPI (`https://pypi.org/manage/account/publishing/`), add a **Pending Trusted Publisher**:
   - PyPI Project Name: `simatic-s7-classic-mcp`
   - Owner: `seniorhwan`
   - Repository: `simatic7-mcp`
   - Workflow name: `release.yml`
   - Environment name: `pypi`
2. In GitHub repo Settings → Environments, create an environment named `pypi`.
3. Tag and push:
   ```bash
   git tag v3.2.0
   git push origin v3.2.0
   ```
   GitHub Actions will automatically lint, test, run the zero-hardware demo, build sdist/wheel, publish to PyPI, and create the `v3.2.0` GitHub Release.

## 3. Submit to MCP Registries (Free Organic Traffic)

- **Official MCP Registry** (`server.json` is already in repo root):
  Follow `https://github.com/modelcontextprotocol/registry` (`mcp-publisher publish`).
- **Glama MCP Directory**: Submit `https://github.com/seniorhwan/simatic7-mcp` at `https://glama.ai/mcp/servers`.
- **Smithery** (`smithery.yaml` is already in repo root): Connect repo at `https://smithery.ai`.
- **Awesome MCP Servers PR**: Add a 1-line entry under *Hardware / IoT / Industrial* in `punkpeye/awesome-mcp-servers` and `modelcontextprotocol/servers` (Community Servers).

## 4. Record One 30-Second Terminal Demo & Post to Communities

Record `uvx simatic-s7-classic-mcp demo` (via `asciinema` or a crisp 30-second screen recording) and share honestly with:
- **`r/PLC`**: Lead with the *safety problem* ("I built an open-source Siemens S7 MCP server that refuses to let an AI write to a live PLC without static hazard checks, shadow I/O replay, safe-state tag interlocks, and Ed25519 engineer sign-off — includes a zero-hardware demo you can try in 30 seconds"). Ask for feedback from senior S7-300/1500 engineers!
- **`r/mcp` & `r/ClaudeAI`**: Lead with the *zero-hardware Virtual PLC + 4-tool 396-token gateway + Ed25519 human-in-the-loop gate*.
- **LinkedIn (PLC / Industrial Automation groups)**: Post the 30-second terminal video showing Stage 2 blocking a hallucinated E-Stop/SafetyRelay overwrite and Stage 5 blocking deploy while the conveyor is running at 12.5 m/s.
