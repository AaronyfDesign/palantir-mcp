"""Compile package-owned instructions; invalid or missing resources fail startup."""

import json
from importlib import resources

_SECTION_IDS = ("core", "safety", "workflow", "evidence", "failure-recovery")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate manifest key: {key}")
        result[key] = value
    return result


def _validate_manifest(manifest: dict) -> dict:
    if not isinstance(manifest, dict) or manifest.keys() != {"schema_version", "sections"}:
        raise ValueError("Manifest must contain only schema_version and sections")
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1:
        raise ValueError("Manifest schema_version must be 1")
    sections = manifest["sections"]
    if not isinstance(sections, list) or len(sections) != len(_SECTION_IDS):
        raise ValueError("Manifest requires core/safety/workflow/evidence/failure-recovery")
    for section, expected_id in zip(sections, _SECTION_IDS, strict=True):
        if not isinstance(section, dict) or section.keys() != {
            "id", "body", "required_fragments"}:
            raise ValueError(f"Section {expected_id} requires only id/body/required_fragments")
        if section["id"] != expected_id:
            raise ValueError(f"Expected manifest section {expected_id}")
        body = section["body"]
        if not isinstance(body, str) or not body.strip():
            raise ValueError(f"Section {expected_id} body must be nonblank text")
        fragments = section["required_fragments"]
        if not isinstance(fragments, list) or not fragments:
            raise ValueError(f"Section {expected_id} required_fragments must be a nonempty list")
        for fragment in fragments:
            if not isinstance(fragment, str) or not fragment.strip():
                raise ValueError(f"Section {expected_id} required_fragments must be nonblank text")
            if fragment not in body:
                raise ValueError(f"Section {expected_id} is missing required fragment: {fragment}")
        if len(set(fragments)) != len(fragments):
            raise ValueError(f"Section {expected_id} has duplicate required_fragments")
    return manifest


def load_manifest() -> dict:
    """Load UTF-8 JSON via Traversable resources, including from installed wheels.

    IO, JSON and validation errors deliberately propagate to the startup caller.
    There is no cached or embedded fallback.
    """
    resource = resources.files("palantir_mcp").joinpath("prompts", "manifest.json")
    manifest = json.loads(resource.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    return _validate_manifest(manifest)


def compile_instructions(level: str, manifest: dict | None = None) -> str:
    """Emit every section verbatim in contract order, with one runtime permission line."""
    if not isinstance(level, str) or level not in ("read", "patch", "full"):
        raise ValueError("Permission level must be read, patch or full")
    manifest = load_manifest() if manifest is None else _validate_manifest(manifest)
    parts = [f"权限启动锁定为 {level}。"]
    for section in manifest["sections"]:
        # Only runtime permission is interpolated; keep body JSON/braces literal.
        parts.append("## " + section["id"] + "\n" + section["body"])
    return "\n\n".join(parts) + "\n"
