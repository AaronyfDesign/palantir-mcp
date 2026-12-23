# Security Policy

## Security Invariants

`palantir-mcp` is designed as a **strictly local, zero-model-key, non-destructive** execution foundation for photo editing hosts (Adobe Lightroom Classic, Adobe Photoshop, Nikon NX Studio):

1. **Loopback-only networking**: All local bridges and HTTP endpoints bind strictly to `127.0.0.1` and reject non-loopback or cross-origin requests.
2. **Zero external LLM / API keys**: `palantir-mcp` never stores, loads, or transmits LLM API keys and never initiates outbound calls to external model providers.
3. **Explicit write permission gates**: Defaults to `--level read`. Write operations require explicit `--level patch` or `--level full` plus explicit `--allow-root` directories.
4. **Non-destructive isolation & backups**:
   - Lightroom Classic writes target virtual copies or protected backups (`.palantir.bak`), never silently mutating master originals without backup/snapshot checks.
   - Adobe Photoshop writes use non-destructive adjustment layers, Smart Objects, masks, and history snapshots.
   - Nikon NX Studio sidecar writes create `.palantir.bak` backups before updating `.nksc` files.
5. **Optimistic concurrency, idempotency, and fail-closed verification**: Write requests require single-use `expected_token`, idempotent `request_id`, strict schema validation, and readback verification.
6. **Auditable client-side privacy sanitization (`privacy.py`)**: Provides a deterministic `Tier 0 / Tier 1 / Tier 2` sanitization gate (sRGB 8-bit JPEG <= 1536px, <= 800 KiB, binary APP1–APP15/COM marker stripping, EXIF whitelist, UUIDv4 `photo_token`) for downstream clients that choose to transmit visual previews.

## Reporting a Vulnerability

Please report security issues privately through GitHub Security Advisories or by contacting the maintainers before public disclosure. Include minimal reproduction steps, affected module/tool, and expected vs. actual behavior.
