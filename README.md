# palantir-mcp

**Open-source, local-first, non-destructive photo editing MCP server and host bridges** for **Adobe Lightroom Classic**, **Adobe Photoshop**, and **Nikon NX Studio**.

Licensed under **Apache-2.0**. Contains **zero LLM API keys**, zero outbound model requests, and zero proprietary prompt packs. Plug it directly into any MCP-compatible client such as **Claude Desktop**, **Cursor**, or **Codex**.

## Core Capabilities

- **10 pure local MCP tools**:
  - `image`: EXIF inspection, develop-parameter extraction, thumbnails, histograms, quantitative diagnostics (`analyze`), local point/ROI pixel sampling (`sample_region`), and sensor-dust spot detection (`detect_dust`).
  - `xmp`: Safe `.xmp` sidecar reading, 111-parameter & 4-curve schema validation (`plan_check`), Recipe IR compilation/export, preset inspection, diff, backed-up patch, and restore.
  - `catalog`: Read-only Lightroom catalog lookup (`list_photos`, `find_photo`, `list_presets`) and guarded metadata reread coordination.
  - `develop`: Local Lightroom Classic bridge (`127.0.0.1:8766`) for live status, selection, snapshot, preview export, and non-destructive parameter/curve application.
  - `mask`: Native Lightroom Classic mask inspection, creation, updates, and geometry helpers.
  - `workbench`: Multi-candidate virtual-copy experimentation, replay, diffing, and archival workflows.
  - `lr_ops`: 19 Lightroom Classic operations (crop, profile, preset, WB preset, auto tone, HDR, upright, geometry masks, export, etc.).
  - `photoshop`: Local Adobe Photoshop UXP bridge (`127.0.0.1:8770`) for layer trees, 11 non-destructive adjustment layers (including `gradient_map`), `set_blend_if`, `select_color_range`, `spot_heal_spots` non-destructive dust healing, Smart Objects, Camera Raw filters, masks, selections, and history snapshots.
  - `nx_studio`: Local Nikon NX Studio bridge (`127.0.0.1:8769`) and `.nksc` sidecar driver covering Nikon's 11 native sliders.
  - `config`: Runtime transport, permission level, and enabled action inspection.
- **Auditable Client-Side Privacy Gate (`palantir_mcp.privacy`)**:
  - Deterministic `Tier 0 / Tier 1 / Tier 2` outbound sanitization (sRGB 8-bit JPEG <= 1536px, <= 800 KiB, full APP1–APP15/COM binary stripping, EXIF whitelist, UUIDv4 `photo_token`).
- **Host Plugins (`plugins/`)**:
  - `plugins/LRDevelopAgent.lrplugin` — Pure local Lightroom Classic bridge plugin (zero model keys).
  - `plugins/PalantirPS.uxp` — Non-destructive Adobe Photoshop UXP plugin.

## Quick Start

```bash
uv sync
uv run palantir-mcp --level read --allow-root /path/to/photos
```

### Example MCP Client Configuration (`Claude Desktop`, `Cursor`, `Codex`)

```json
{
  "mcpServers": {
    "palantir": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/path/to/palantir-mcp",
        "palantir-mcp",
        "--level",
        "patch",
        "--allow-root",
        "/path/to/photos"
      ]
    }
  }
}
```

## Running Tests & Lint

```bash
uv run ruff check src tests
uv run pytest -q
node --test tests/test_ps_uxp.mjs
```

## Architecture & Docs

- [Architecture](docs/architecture.md)
- [MCP Server Reference](docs/mcp-server.md)
- [Develop Parameter Reference](docs/parameters.md)
- [Lightroom SDK Bridge](docs/sdk-bridge.md)
- [Native Masks](docs/native-masks.md)
- [Security Policy](SECURITY.md)

## Roadmap (TODO)

- **Photoshop Live-Host Acceptance (Pending Authorized Live Window)**: Verify `gradient_map`, `set_blend_if`, `select_color_range`, and non-destructive `spot_heal_spots` UXP `batchPlay` descriptors and readback against live Adobe Photoshop.
- **Upper-Layer Photoshop Action Encapsulation**: Add allow-listed, non-destructive `.atn` action listing and execution (e.g., sensor-dust inspection layer, 8/16-bit frequency separation scaffolding, 3-scale USM pyramid, self-guided D&B setup).
