"""Ten pure-local, action-based FastMCP tools with startup-locked permissions."""

import argparse
import base64
import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from time import monotonic
from traceback import clear_frames
from typing import Annotated, Any, Literal
from uuid import uuid4

import anyio
import jsonschema
from mcp.server.fastmcp import FastMCP
from mcp.types import (
    CallToolResult,
    ImageContent,
    ListToolsRequest,
    ListToolsResult,
    TextContent,
    ToolAnnotations,
)
from pydantic import Field

from . import (
    __version__,
    interop_export,
    interop_ir,
    lr_ops,
    masks,
    nx_host,
    nx_ops,
    ps_ops,
    snapshot_archive,
)
from .audit import AuditLog, request_id, safe_arguments
from .bridge import (
    KNOWN_ERRORS,
    MAX_STORED,
    PHOTO_TYPES,
    REQUEST_ID,
    REVISION_KEYS,
    SDK_NAMES,
    SNAPSHOT_KEYS,
    SNAPSHOT_OPTIONAL_KEYS,
    STORAGE_DEPTH,
    UNCERTAIN_ERRORS,
    WB_FAMILIES,
    WORKER_ERRORS,
    WORKFLOW_ID,
    BridgeClient,
    Failure,
    bridge_exception,
    mutation_targets,
    readback_diagnostics,
    sdk_value_equal,
    snapshot_params,
    validate_preview,
    validate_selection,
)
from .catalog import MAX_DIRECTORY_ENTRIES, MAX_PAGE_SIZE, Catalog
from .curves import CURVE_ENABLE, CURVE_NAME, CURVES
from .exiftool import ExifTool
from .files import FilePolicy
from .images import (
    MAX_ANALYSIS_EDGE,
    MAX_DUST_SPOTS,
    MAX_POINT_SAMPLE_SIZE,
    analyze,
    analyze_rendered_preview,
    detect_dust,
    detect_dust_rendered_preview,
    histogram,
    prepare_analysis,
    sample_region,
    sample_rendered_preview_region,
    thumbnail,
    validate_sample_region,
)
from .nx_bridge_server import DEFAULT_NX_BRIDGE_PORT, NXBridgeClient
from .params import (
    ALL_PARAMETERS,
    GROUPS,
    MAX_PLAN_ITEMS,
    current_value_valid,
    finite,
    list_params,
    plan_check,
    profile_observations,
    profile_observations_valid,
)
from .presets import Presets
from .prompt import compile_instructions
from .ps_bridge_server import DEFAULT_PS_BRIDGE_PORT, PSBridgeClient
from .reread import LightroomRereader
from .settings import Level, Settings
from .sidecar_sync import SidecarSynchronizer
from .transport import (
    checked_sync_result,
    install_session_log_filter,
    manual_sync_result,
    register_http_routes,
)
from .workbench import FIELDS as WORKBENCH_FIELDS
from .workbench import MUTATIONS as WORKBENCH_MUTATIONS
from .workbench import OPTIONAL as WORKBENCH_OPTIONAL
from .workbench import RESOLUTION_ACTIONS, confirmation_text, validate_request
from .writes import XmpWriter
from .xmp import develop_params, read_xmp

RECIPE_IR_SCHEMA = json.loads(interop_ir.SCHEMA_PATH.read_text(encoding="utf-8"))

DEVELOP_FIELDS = {
    "status": {"action"},
    "snapshot": {"action", "path"},
    "selection": {"action"},
    "export_preview": {"action", "path"},
    "result": {"action", "path", "request_id"},
    "apply": {"action", "path", "request_id", "expected_token", "params"},
}


WORKBENCH_READS = ("get", "diff", "result", "archives")
WORKBENCH_WRITES = WORKBENCH_MUTATIONS | {"inspect", "archive_plan"} | RESOLUTION_ACTIONS


def workbench_schema(actions) -> dict:
    """Project the bridge contract onto MCP's action discriminator; null is never omission."""
    string = {"type": "string", "minLength": 1, "maxLength": 4096,
              "pattern": "^[^\\u0000]+$"}
    identifier = {"type": "string", "minLength": 1, "maxLength": 40,
                  "pattern": "^[a-z0-9_-]+$"}
    properties = {
        "action": {"type": "string", "enum": list(actions)}, "path": string,
        "request_id": {"type": "string", "minLength": 1, "maxLength": 80,
                       "pattern": "^[a-zA-Z0-9_-]+$"},
        **dict.fromkeys(("failed_request_id", "master_probe_request_id", "source_probe_request_id",
                         "apply_request_id"),
                       {"type": "string", "minLength": 1, "maxLength": 80,
                        "pattern": "^[a-zA-Z0-9_-]+$"}),
        "name": {**string, "pattern": r"^[^\x00-\x1f\x7f]+$"},
        "target": {"type": "object", "required": ["catalog_id", "photo_id", "path"],
                   "properties": dict.fromkeys(("catalog_id", "photo_id", "path"), string),
                   "additionalProperties": False},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        "offset": {"type": "integer", "minimum": 0, "maximum": 4096},
        "scope": {"type": "string", "enum": ["master", "source"]},
        "disposition": {"const": "baseline_verified"},
        "confirmed": {"type": "boolean", "const": True},
        "confirmed_by": {"type": "string", "minLength": 1, "maxLength": 128,
                         "pattern": r"^(?=.*\S)[^\x00-\x1f\x7f]+$"},
        "note": {"type": "string", "minLength": 1, "maxLength": 2000,
                 "pattern": r"^(?=[\s\S]*\S)[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+$"},
        "expected_token": string, "mode": {"type": "string", "enum": ["working", "episode"]},
        **dict.fromkeys(("session_id", "candidate_id", "source_candidate_id",
                         "left_candidate_id", "right_candidate_id"), identifier),
        **dict.fromkeys(("version", "source_version", "left_version", "right_version"),
                       {"type": "integer", "minimum": 0}),
        "params": {
            "type": "object", "minProperties": 1,
            "maxProperties": len(ALL_PARAMETERS),
            "additionalProperties": False,
            "description": f"{len(ALL_PARAMETERS)} typed targets; at most {MAX_PLAN_ITEMS} "
                           "per edit. 111 numeric scalars (no bool), 4 flat curves, "
                           "2 relative WB strict integers -100..100 (not deltas), and 4 modes. "
                           "Absolute/relative WB cannot mix. Curves require human confirmation "
                           "and derive ToneCurveName2012=Custom.",
            "properties": {p.name: p.target_schema() for p in ALL_PARAMETERS},
        },
    }
    branches, exposed = [], set()
    for action in actions:
        required = (WORKBENCH_FIELDS[action] - {"operation"}) | {"action"}
        allowed = required | WORKBENCH_OPTIONAL[action]
        exposed |= allowed
        scopes = ("master", "source") if action == "resolve_inspect" else (None,)
        for scope in scopes:
            branch_allowed, branch_required = set(allowed), set(required)
            if scope == "master":
                branch_allowed.remove("master_probe_request_id")
            elif scope == "source":
                branch_required.add("master_probe_request_id")
            properties_branch = {**dict.fromkeys(sorted(branch_allowed), {}),
                                 "action": {"const": action}}
            if scope is not None:
                properties_branch["scope"] = {"const": scope}
            branch = {"properties": properties_branch, "required": sorted(branch_required),
                      "additionalProperties": False}
            if action == "archives":
                # Unfiltered, exact parent ID, or exact name+target; never partial/mixed filters.
                branch["oneOf"] = [
                    {"not": {"anyOf": [{"required": [key]} for key in (
                        "apply_request_id", "name", "target")]}},
                    {"required": ["apply_request_id"],
                     "not": {"anyOf": [{"required": ["name"]}, {"required": ["target"]}]}},
                    {"required": ["name", "target"],
                     "not": {"required": ["apply_request_id"]}},
                ]
            branches.append(branch)
    return {"type": "object", "properties": {k: v for k, v in properties.items() if k in exposed},
            "required": ["action", "path"], "additionalProperties": False, "oneOf": branches}


MASK_READS = ("inspect", "result", "guide")
MASK_WRITES = ("create", "update", "xmp")
MASK_FIELDS = {
    "inspect": {"action", "path"},
    "result": {"action", "path", "request_id"},
    "guide": {"action"},
    "create": {"action", "path", "request_id", "expected_token", "params", "mask_type"},
    "update": {"action", "path", "request_id", "expected_token", "params", "correction_id"},
    "xmp": {"action", "path", "confirm_xmp_mode", "source_is_master"},
}
MASK_OPTIONAL = {"create": {"name"}, "update": {"name"}}


def mask_schema(actions) -> dict:
    """MCP-owned schema: do not couple discovery to the bridge's private job schema."""
    text = {"type": "string", "minLength": 1, "maxLength": 4096,
            "pattern": r"^[^\u0000-\u001f\u007f-\u009f]+$"}
    properties = {
        "action": {"type": "string", "enum": list(actions)},
        "path": text,
        "request_id": {"type": "string", "minLength": 1, "maxLength": 80,
                       "pattern": r"^[a-zA-Z0-9_-]+$"},
        "expected_token": {"type": "string", "minLength": 1, "maxLength": 1024,
                           "pattern": r"[^ ]",
                           "not": {"pattern": r"[\u0000-\u001f\u007f-\u009f]"},
                           "description": "Opaque D3 snapshot token; 1..1024 UTF-8 bytes, "
                                          "nonblank, no controls. Byte limit checked at runtime; "
                                          "never synthesize a token."},
        "params": {"type": "object", "minProperties": 1,
                   "maxProperties": len(masks.LOCAL_PARAMS), "additionalProperties": False,
                   "properties": {key: {"type": "number"} for key in masks.LOCAL_PARAMS},
                   "description": "16 Local finite absolute targets in native SDK storage units; "
                                  "no UI scaling, guessed ranges, booleans or global parameters."},
        "mask_type": {"type": "string", "enum": list(masks.MASK_TYPES)},
        "correction_id": text,
        "name": {**text, "maxLength": 128,
                 "description": "Nonblank name, no control characters, 1..128 UTF-8 bytes."},
        "confirm_xmp_mode": {"type": "boolean", "const": True},
        "source_is_master": {"type": "boolean", "const": True},
    }
    branches, exposed = [], set()
    for action in actions:
        required = MASK_FIELDS[action]
        allowed = required | MASK_OPTIONAL.get(action, set())
        exposed |= allowed
        branches.append({"properties": {**dict.fromkeys(sorted(allowed), {}),
                                         "action": {"const": action}},
                         "required": sorted(required), "additionalProperties": False})
    return {"type": "object", "properties": {k: v for k, v in properties.items() if k in exposed},
            "required": ["action"], "additionalProperties": False, "oneOf": branches}


def preset_read_schema(action: str) -> dict:
    """Strict envelopes for disk-free preset reads; explicit null is not omission."""
    text = {"type": "string", "minLength": 1, "maxLength": 4096,
            "pattern": r"^(?=[\s\S]*\S)[^\u0000]+$"}
    properties = {"action": {"const": action}}
    required = ["action"]
    if action == "list_presets":
        properties.update({
            "directory": text,
            "query": {"anyOf": [{**text, "maxLength": 255}, {"type": "null"}]},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
            "offset": {"type": "integer", "minimum": 0, "maximum": MAX_DIRECTORY_ENTRIES},
        })
        required.append("directory")
    else:
        properties["path"] = text
        required.append("path")
        if action == "compare_preset":
            properties["target_path"] = text
            required.append("target_path")
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


def compile_recipe_ir_schema() -> dict:
    """Strict disk-free NT recipe compilation; source format stays inside the recipe."""
    recipe_schema = RECIPE_IR_SCHEMA
    current_relative_wb = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            name: {"type": "number", "minimum": -100, "maximum": 100}
            for name in ("IncrementalTemperature", "IncrementalTint")
        },
    }
    return {
        "type": "object",
        "properties": {
            "action": {"const": "compile_recipe_ir"},
            "recipe": {
                **recipe_schema,
                "description": "nt-recipe-ir-v1 JSON object; source_context.source_format is "
                               "mandatory. Raw JSON text is rejected before SDK coercion.",
            },
            "current_relative_wb": {
                "anyOf": [current_relative_wb, {"type": "null"}],
                "description": "Current absolute IncrementalTemperature/IncrementalTint pair; "
                               "required only for JPG/TIFF relative_rgb recipes.",
            },
            "allow_approximate_curve_domain": {
                "type": "boolean",
                "default": False,
                "description": "Explicit display_srgb_gamma preview opt-in; false preserves "
                               "unsupported_passthrough. Never authorizes writes.",
            },
        },
        "required": ["action", "recipe"],
        "additionalProperties": False,
    }


def export_recipe_ir_schema() -> dict:
    """Strict disk-free reverse export; paths and write authorization are impossible."""
    matrix = {"type": "array", "minItems": 9, "maxItems": 9,
              "items": {"type": "number"}}
    source_context = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "camera_make": {"type": "string"},
            "camera_model": {"type": "string"},
            "color_space": {"type": "string"},
            "diagnosis_schema": {"type": "string"},
            "as_shot_neutral": {"type": "array", "minItems": 3, "maxItems": 3,
                                "items": {"type": "number", "exclusiveMinimum": 0}},
            "dng_matrices": {
                "type": "object", "additionalProperties": False,
                "required": ["color_matrix_1"],
                "properties": {
                    "color_matrix_1": matrix, "color_matrix_2": matrix,
                    "illuminant_temp_1": {"type": "number", "exclusiveMinimum": 0},
                    "illuminant_temp_2": {"type": "number", "exclusiveMinimum": 0},
                    "tint_per_duv": {"type": "number", "exclusiveMinimum": 0},
                },
            },
            "exposure_compensation_from_wb_ev": {
                "type": "number", "minimum": -3, "maximum": 3,
            },
            "exposure_includes_wb_compensation": {"type": "boolean"},
            "current_relative_wb": {
                "type": "object", "additionalProperties": False,
                "required": ["IncrementalTemperature", "IncrementalTint"],
                "properties": {
                    name: {"type": "number", "minimum": -100, "maximum": 100}
                    for name in ("IncrementalTemperature", "IncrementalTint")
                },
            },
        },
    }
    return {
        "type": "object",
        "properties": {
            "action": {"const": "export_recipe_ir"},
            "develop_settings": {"anyOf": [{"type": "object"}, {"type": "null"}]},
            "source_type": {"type": "string",
                            "enum": ["raw", "dng", "rgb", "jpg", "jpeg", "tiff", "tif"]},
            "source_context": {"anyOf": [source_context, {"type": "null"}]},
            "xmp_text": {"anyOf": [
                {"type": "string", "minLength": 1, "maxLength": 16 * 1024 * 1024},
                {"type": "null"},
            ]},
        },
        "required": ["action", "source_type"],
        "anyOf": [{"required": ["develop_settings"]}, {"required": ["xmp_text"]}],
        "additionalProperties": False,
    }


def photoshop_schema(actions) -> dict:
    """Strict action-specific JSON Schema for the Adobe Photoshop UXP bridge tool."""
    text = {"type": "string", "minLength": 1, "maxLength": 4096,
            "pattern": "^[^\\u0000]+$"}
    req_id = {"type": "string", "minLength": 1, "maxLength": 80,
              "pattern": "^[a-zA-Z0-9_-]+$"}
    token = {"type": "string", "minLength": 1, "maxLength": 1024,
             "pattern": r"^(?=[\s\S]*\S)[^\x00-\x1f\x7f]+$"}
    properties = {
        "action": {"type": "string", "enum": list(actions)},
        "path": text,
        "request_id": req_id,
        "expected_token": token,
        "ops": {"type": "object"},
        "display": {"type": "boolean", "default": False},
    }
    branches = []
    exposed = {"action"}
    for action in actions:
        if action == "status":
            required = {"action"}
            allowed = {"action"}
        elif action in {"doc_info", "history_list", "selection_info"}:
            required = {"action"}
            allowed = {"action", "path"}
        elif action == "layer_tree":
            required = {"action"}
            allowed = {"action", "path", "ops"}
        elif action == "export_preview":
            required = {"action"}
            allowed = {"action", "path", "ops", "display"}
        elif action == "result":
            required = {"action", "request_id"}
            allowed = {"action", "request_id", "path"}
        else:
            required = {"action", "request_id", "expected_token", "ops"}
            allowed = {"action", "request_id", "expected_token", "ops", "path"}
        exposed |= allowed
        branches.append({
            "properties": {**dict.fromkeys(sorted(allowed), {}), "action": {"const": action}},
            "required": sorted(required),
            "additionalProperties": False,
        })
    return {
        "type": "object",
        "properties": {k: v for k, v in properties.items() if k in exposed},
        "required": ["action"],
        "additionalProperties": False,
        "oneOf": branches,
    }


def nx_studio_schema(actions) -> dict:
    """Strict action-specific JSON Schema for the Nikon NX Studio bridge & .nksc tool."""
    text = {"type": "string", "minLength": 1, "maxLength": 4096,
            "pattern": "^[^\\u0000]+$"}
    req_id = {"type": "string", "minLength": 1, "maxLength": 80,
              "pattern": "^[a-zA-Z0-9_.-]+$"}
    token = {"type": "string", "minLength": 1, "maxLength": 1024,
             "pattern": r"^(?=[\s\S]*\S)[^\x00-\x1f\x7f]+$"}
    properties = {
        "action": {"type": "string", "enum": list(actions)},
        "path": text,
        "request_id": req_id,
        "expected_token": token,
        "ops": {"type": "object"},
        "display": {"type": "boolean", "default": False},
    }
    branches = []
    exposed = {"action"}
    for action in actions:
        if action in {"status", "list_params", "selection"}:
            required = {"action"}
            allowed = {"action"}
        elif action == "snapshot":
            required = {"action"}
            allowed = {"action", "path", "ops"}
        elif action == "export_preview":
            required = {"action"}
            allowed = {"action", "ops", "display"}
        elif action == "result":
            required = {"action", "request_id"}
            allowed = {"action", "request_id", "path"}
        else:
            required = {"action", "request_id", "expected_token", "ops"}
            allowed = {"action", "request_id", "expected_token", "ops", "path"}
        exposed |= allowed
        branches.append({
            "properties": {**dict.fromkeys(sorted(allowed), {}), "action": {"const": action}},
            "required": sorted(required),
            "additionalProperties": False,
        })
    return {
        "type": "object",
        "properties": {k: v for k, v in properties.items() if k in exposed},
        "required": ["action"],
        "additionalProperties": False,
        "oneOf": branches,
    }


def strict_tool_schema(tool) -> None:
    """Use the same action-specific contract for discovery and pre-coercion validation."""
    schema = tool.inputSchema
    schema["additionalProperties"] = False
    if tool.name == "image":
        properties = schema["properties"]
        properties["source"] = {"type": "string", "enum": ["file", "lr_preview"],
                                "default": "file"}
        properties["reference_path"] = {"type": "string", "minLength": 1, "maxLength": 4096,
                                        "description": "Local reference; explicit allow-root and "
                                                       "max_image_bytes checks required; no URL."}
        properties["region"] = {
            "description": "Normalized point or box sampling region for sample_region.",
            "oneOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["mode", "x", "y"],
                    "properties": {
                        "mode": {"const": "point"},
                        "x": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                        "y": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                        "sample_size": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_POINT_SAMPLE_SIZE,
                            "default": 5,
                        },
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["mode", "x1", "y1", "x2", "y2"],
                    "properties": {
                        "mode": {"const": "box"},
                        "x1": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                        "y1": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                        "x2": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                        "y2": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                    },
                },
            ],
        }
        properties["min_contrast_drop"] = {
            "type": "number",
            "minimum": 3.0,
            "maximum": 60.0,
            "default": 8.0,
            "description": "Minimum luma drop below local background for detect_dust.",
        }
        properties["max_spots"] = {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_DUST_SPOTS,
            "default": 25,
            "description": "Maximum number of detected dust spots returned by detect_dust.",
        }
        size = next(branch for branch in properties["size"]["anyOf"]
                    if branch["type"] == "integer")
        analysis_size = {**size, "maximum": min(size["maximum"], MAX_ANALYSIS_EDGE)}
        branches = []
        for action in properties["action"]["enum"]:
            allowed = {"action", "path", "size", "display"}
            required = ["action", "path"]
            if action == "analyze":
                allowed |= {"source", "reference_path", "include_skin", "include_full_hist"}
            elif action == "sample_region":
                allowed |= {"source", "region"}
                required = ["action", "path", "region"]
            elif action == "detect_dust":
                allowed |= {"source", "region", "min_contrast_drop", "max_spots"}
            branch = {"properties": {**dict.fromkeys(sorted(allowed), {}),
                                      "action": {"const": action}},
                      "required": required, "additionalProperties": False}
            if action != "thumbnail":
                branch["properties"]["display"] = {"const": False}
            if action in {"exif", "develop_params"}:
                branch["properties"]["size"] = {"type": "null"}
            if action in {"analyze", "sample_region", "detect_dust"}:
                branch["properties"]["size"] = analysis_size
                branch["allOf"] = [{
                    "if": {"properties": {"source": {"const": "lr_preview"}},
                           "required": ["source"]},
                    "then": {"properties": {"size": {"minimum": 256, "maximum": 1280}}},
                }]
            branches.append(branch)
        schema["oneOf"] = branches
        return
    if tool.name == "mask":
        tool.inputSchema = mask_schema(schema["properties"]["action"]["enum"])
        return
    if tool.name == "workbench":
        tool.inputSchema = workbench_schema(schema["properties"]["action"]["enum"])
        return
    if tool.name == "photoshop":
        tool.inputSchema = photoshop_schema(schema["properties"]["action"]["enum"])
        return
    if tool.name == "nx_studio":
        tool.inputSchema = nx_studio_schema(schema["properties"]["action"]["enum"])
        return
    if tool.name == "catalog":
        schema["allOf"] = [{
            "if": {"properties": {"action": {"const": "list_presets"}}, "required": ["action"]},
            "then": preset_read_schema("list_presets"),
        }]
        return
    if tool.name == "xmp":
        field = "params"
        if "confirmed" in schema["properties"]:
            schema["properties"]["confirmed"] = {"type": "boolean", "const": True}
        if field in schema["properties"]:
            scalar_schema = {
                "type": "object", "maxProperties": len(ALL_PARAMETERS),
                "additionalProperties": False,
                "properties": {
                    p.name: p.target_schema()
                    for p in ALL_PARAMETERS
                },
            }
            schema["properties"][field] = {"anyOf": [scalar_schema, {"type": "null"}]}
            if tool.name == "xmp":
                # Diagnostics must receive malformed members, unlike atomic write actions.
                write_params = schema["properties"][field]
                schema["properties"][field] = {"anyOf": [{"type": "object"}, {"type": "null"}]}
                schema["allOf"] = [{
                    "if": {"properties": {"action": {"const": "plan_check"}}},
                    "then": {"properties": {
                        "action": {"const": "plan_check"}, "params": {"type": "object"},
                        "path": schema["properties"]["path"],
                    }, "required": ["action", "params"], "additionalProperties": False},
                    "else": {"properties": {"params": write_params}},
                }]
        if tool.name == "xmp":
            schema.setdefault("allOf", []).extend([
                {
                    "if": {"properties": {"action": {"enum": ["get_preset", "compare_preset"]}},
                           "required": ["action"]},
                    "then": {"oneOf": [preset_read_schema(action)
                                       for action in ("get_preset", "compare_preset")]},
                    # Adding target_path to the wrappers must not widen ANY legacy action.
                    "else": {"not": {"required": ["target_path"]}},
                },
                {
                    "if": {"properties": {"action": {"const": "compile_recipe_ir"}},
                           "required": ["action"]},
                    "then": compile_recipe_ir_schema(),
                    "else": {"not": {"anyOf": [
            {"required": ["recipe"]}, {"required": ["current_relative_wb"]},
            {"required": ["allow_approximate_curve_domain"]},
        ]}},
                },
                {
                    "if": {"properties": {"action": {"const": "export_recipe_ir"}},
                           "required": ["action"]},
                    "then": export_recipe_ir_schema(),
                    "else": {"not": {"anyOf": [
                        {"required": ["develop_settings"]}, {"required": ["source_type"]},
                        {"required": ["source_context"]}, {"required": ["xmp_text"]},
                    ]}},
                },
            ])
        return
    if tool.name != "develop":
        return
    properties = schema["properties"]
    properties["path"] = {"type": "string", "minLength": 1, "maxLength": 4096}
    properties["max_edge"] = {"type": "integer", "minimum": 256, "maximum": 1280,
                              "default": 1024}
    properties["display"] = {"type": "boolean", "default": False}
    properties["request_id"] = {
        "type": "string", "minLength": 1, "maxLength": 80,
        "pattern": "^[a-zA-Z0-9_-]+$",
    }
    if "params" in properties:
        properties["confirmed"] = {"type": "boolean", "const": True}
        properties["expected_token"] = {"type": "string", "minLength": 1, "maxLength": 4096}
        properties["params"] = {
            "type": "object", "minProperties": 1,
            "maxProperties": len(ALL_PARAMETERS),
            "additionalProperties": False,
            "description": f"{len(ALL_PARAMETERS)} typed targets; at most {MAX_PLAN_ITEMS} "
                           "per apply. 111 numeric scalars (no bool), 4 flat curves, "
                           "2 relative WB strict integers -100..100 (not deltas), and 4 modes. "
                           "Absolute/relative WB cannot mix. Curves require human confirmation "
                           "and derive ToneCurveName2012=Custom.",
            "properties": {p.name: p.target_schema() for p in ALL_PARAMETERS},
        }
    schema["oneOf"] = [
        {"properties": {**dict.fromkeys(sorted(DEVELOP_FIELDS[action] |
                         ({"confirmed"} if action == "apply" else
                          {"max_edge", "display"} if action == "export_preview" else set())), {}),
                        "action": {"const": action}},
         "required": sorted(DEVELOP_FIELDS[action]), "additionalProperties": False}
        for action in properties["action"]["enum"]
    ]


class AuditedMCP(FastMCP):
    def __init__(self, settings: Settings) -> None:
        self.audit = AuditLog(settings.log_dir)
        self.permission_level = settings.level.value
        super().__init__(
            "palantir-mcp",
            host="127.0.0.1", port=settings.port, streamable_http_path="/mcp",
            json_response=True, stateless_http=True,
            instructions=compile_instructions(settings.level.value),
        )
        self._mcp_server.list_tools()(self._list_tools_request)

    async def _list_tools_request(self, request: ListToolsRequest) -> ListToolsResult:
        # MCP passes None for its internal cold tools/call cache refresh. That is
        # not a tools/list RPC and must not write before a disk-free action runs.
        # Register via the SDK request-aware handler; do not mutate its private cache.
        if request is not None:
            return ListToolsResult(tools=await self.list_tools())
        tools = await super().list_tools()
        for tool in tools:
            strict_tool_schema(tool)
        return ListToolsResult(tools=tools)

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            strict_tool_schema(tool)
        self.audit.append({
            "event": "tools/list", "status": "ok", "level": self.permission_level,
            "tools": [tool.name for tool in tools],
        })
        return tools

    async def call_tool(self, name: str, arguments: dict):
        if (name == "xmp" and arguments.get("action") in (
                "plan_check", "get_preset", "compare_preset", "compile_recipe_ir",
                "export_recipe_ir")
                or name == "catalog" and arguments.get("action") == "list_presets"):
            # These explicit read contracts prohibit ALL disk writes, including audit.
            # Keep schema/permission validation; never reuse a writer or LR bridge path.
            return await self._validated_call(name, arguments)
        token = request_id.set(str(uuid4()))
        try:
            return await self._audited_call(name, arguments)
        finally:
            request_id.reset(token)

    async def _validated_call(self, name: str, arguments: dict):
        # Validate before FastMCP coercion, including every disk-free read route.
        tools = await super().list_tools()
        tool = next((item for item in tools if item.name == name), None)
        if tool is None:
            raise ValueError("未知或当前权限不可用的工具")
        strict_tool_schema(tool)
        jsonschema.validate(arguments, tool.inputSchema)
        targets = arguments.get("params")
        if name == "develop" and "max_edge" in arguments:
            # JSON Schema integers include 1024.0; reject before Pydantic coercion.
            if type(arguments["max_edge"]) is not int:
                raise ValueError("max_edge 必须为整数，不接受 bool/float")
        if (name == "image" and arguments["action"] in {"analyze", "sample_region", "detect_dust"}
                and "size" in arguments):
            if type(arguments["size"]) is not int:
                raise ValueError("size 必须为整数，不接受 bool/float")
        if name == "image" and arguments["action"] == "sample_region":
            validate_sample_region(arguments.get("region"))
        if name == "image" and arguments["action"] == "detect_dust":
            if "max_spots" in arguments and type(arguments["max_spots"]) is not int:
                raise ValueError("max_spots 必须为整数，不接受 bool/float")
            if "min_contrast_drop" in arguments and type(
                arguments["min_contrast_drop"]
            ) not in (int, float):
                raise ValueError("min_contrast_drop 必须为有限数字，不接受 bool/字符串")
            if arguments.get("region") is not None:
                reg = validate_sample_region(arguments["region"])
                if reg["mode"] != "box":
                    raise ValueError("detect_dust 的 region 仅支持 box 模式")
        if name == "catalog" and arguments["action"] == "list_presets":
            # JSON Schema accepts 1.0 as integer; do not let Pydantic silently coerce it.
            for field in ("limit", "offset"):
                if field in arguments and type(arguments[field]) is not int:
                    raise ValueError(f"{field} 必须为整数，不接受 bool/float")
            return await super().call_tool(name, arguments)
        if name == "xmp" and arguments["action"] in (
            "plan_check", "get_preset", "compare_preset", "compile_recipe_ir", "export_recipe_ir"
        ):
            return await super().call_tool(name, arguments)
        if name == "xmp" and "confirmed" in arguments and not isinstance(targets, dict):
            raise ValueError("confirmed 仅适用于曲线写入")
        if name in {"xmp", "develop", "workbench"} and isinstance(targets, dict):
            # Shared typed validation before coercion: JSON Schema accepts 1.0 as integer.
            # plan_check itself remains diagnostic-only and bypasses this write gate above.
            checked = plan_check(targets)
            if checked["rejected"]:
                raise jsonschema.ValidationError(checked["rejected"][0]["reason"])
            confirmed = arguments.get("confirmed")
            curve_write = (name == "xmp" and arguments["action"] == "patch"
                           or name == "develop" and arguments["action"] == "apply"
                           or name == "workbench" and arguments["action"] == "edit")
            if curve_write and len(targets) > MAX_PLAN_ITEMS:
                raise jsonschema.ValidationError(
                    f"单次写入最多 {MAX_PLAN_ITEMS} 项；请先用 xmp.plan_check 分批")
            if curve_write and CURVES.intersection(targets) and confirmed is not True:
                raise ValueError("confirmation_required")
            if confirmed is not None and (not curve_write or not CURVES.intersection(targets)):
                raise ValueError("confirmed 仅适用于曲线写入")
        if name == "workbench":
            # JSON Schema treats 1.0 as integer; validate D5 before Pydantic coercion.
            try:
                validate_request({**arguments, "action": "workbench",
                                  "operation": arguments["action"]})
            except Failure as exc:
                raise ValueError(exc.code) from None
        return await super().call_tool(name, arguments)

    async def _audited_call(self, name: str, arguments: dict):
        started = monotonic()
        record = {
            "request_id": request_id.get(), "tool": name[:128],
            "arguments": safe_arguments(arguments, tool=name), "level": self.permission_level,
        }
        # Fail closed: if the intent cannot be persisted, don't access the input file.
        self.audit.append({**record, "event": "tools/call", "status": "started"})
        try:
            result = await self._validated_call(name, arguments)
        except BaseException as exc:
            try:
                self.audit.append({
                    **record, "event": "tools/call", "status": "error",
                    "error_type": type(exc).__name__,
                    "duration_ms": round((monotonic() - started) * 1000, 3),
                })
            except OSError:
                logging.error("Completion audit unavailable for request %s", request_id.get())
            raise  # Preserve the original error, especially an already-committed write.
        failed = isinstance(result, CallToolResult) and result.isError
        try:
            self.audit.append({
                **record, "event": "tools/call", "status": "error" if failed else "ok",
                **({"error_type": "ToolResultError"} if failed else {}),
                "duration_ms": round((monotonic() - started) * 1000, 3),
            })
        except OSError:
            # The tool already ran. Preserve per-file outcomes and backup paths
            # rather than disguising partial success as a clean failure/rollback.
            if isinstance(result, CallToolResult):
                outcome = result.structuredContent
                if outcome is None:
                    outcome = {"content": [block.model_dump() for block in result.content],
                               "isError": result.isError}
            else:
                outcome = result[1] if isinstance(result, tuple) else None
            if (name == "develop" and arguments.get("action") == "export_preview"
                    and isinstance(outcome, dict) and isinstance(outcome.get("preview"), dict)):
                # Audit failure must not serialize image bytes back into a text-only envelope.
                outcome = {**outcome, "preview": {k: v for k, v in outcome["preview"].items()
                                                 if k != "base64"}}
            payload = {"audit_status": "completion_failed", "result": outcome,
                       "request_id": request_id.get(),
                       "message": "完成审计失败；操作可能已提交，请核对逐项结果与备份，勿盲目重试"}
            return CallToolResult(isError=True, structuredContent=payload, content=[
                TextContent(type="text", text=json.dumps(payload, ensure_ascii=False)),
            ])
        return result


def create_server(settings: Settings | None = None) -> AuditedMCP:
    install_session_log_filter()
    settings = settings or Settings()
    server = AuditedMCP(settings)
    policy = FilePolicy(settings)
    engine = ExifTool(settings.exiftool, settings.timeout_seconds)
    writer = XmpWriter(settings, server.audit)
    synchronizer = SidecarSynchronizer(settings, writer)
    catalog_service = Catalog(settings)
    preset_service = Presets(settings)
    rereader = LightroomRereader(catalog_service, writer)
    catalog_actions = ["list_photos", "find_photo", "list_presets"]
    if settings.level != Level.READ:
        catalog_actions.append("reread")
    catalog_limiter = anyio.CapacityLimiter(1)
    xmp_actions = [
        "read", "list_params", "plan_check", "compile_recipe_ir", "export_recipe_ir",
        "get_preset", "compare_preset",
    ]
    if settings.level != Level.READ:
        xmp_actions += ["diff", "patch", "restore"]
    image_limiter = anyio.CapacityLimiter(2)
    # Bound retained snapshots across workers AND bridge waits, not just running threads.
    # Separate limiters avoid reentrant acquisition inside to_thread.run_sync.
    analysis_request_limiter = anyio.CapacityLimiter(2)
    annotations = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
    )

    def image_action(action: str, path: str, size: int | None) -> dict:
        if action not in {"thumbnail", "histogram"} and size is not None:
            raise ValueError("size 仅适用于 thumbnail/histogram")
        if action == "develop_params":
            return develop_params(read_xmp(policy.sidecar(path), settings.max_xmp_bytes))
        target = policy.image(path)
        if action == "exif":
            return engine.metadata(target)
        if action == "histogram":
            return histogram(target, size or min(1024, settings.max_thumbnail_size), engine)
        return thumbnail(target, size or 1024, engine)

    @server.tool(annotations=annotations)
    async def image(
        action: Literal[
            "exif", "develop_params", "thumbnail", "histogram", "analyze", "sample_region",
            "detect_dust",
        ],
        path: str,
        size: Annotated[int | None, Field(ge=1, le=settings.max_thumbnail_size)] = None,
        display: bool = False,
        source: Literal["file", "lr_preview"] = "file",
        reference_path: str | None = None,
        include_skin: bool = False,
        include_full_hist: bool = True,
        region: dict[str, Any] | None = None,
        min_contrast_drop: float = 8.0,
        max_spots: int = 25,
    ) -> CallToolResult:
        """Routing: Default: read local EXIF, sidecar develop_params, thumbnail or histogram.
        Non-default: use develop.snapshot for live SDK settings, not this file reader;
        request thumbnail display=true only when the user needs an image shown.

        Preconditions: path is an absolute NEF/JPEG within configured read roots;
        develop_params also accepts explicit .xmp. No token/request_id/session is required.
        size is thumbnail/histogram's maximum long edge (default 1024), without upscaling;
        display=true is valid only for thumbnail, display defaults to false.

        Failures: path, sidecar, parser and decoder errors are not successful reads.
        Intent audit failure is fail-closed before access; completion audit failure is
        reported as an error. No write-result recovery is provided; never infer LR state.

        Limits: read-only; NEF thumbnails use embedded JPEGs, NOT Lightroom/XMP-rendered
        pixels. JPEGs also do not include current LR edits; xmp_applied=false.
        display=false returns metadata/text only, no base64, ImageContent or image file.
        display=true adds ImageContent and base64; neither mode is RAW development.
        histogram returns 256-bin RGB/Rec.709 luma counts and tone statistics, never an image.

        analyze returns deterministic miril-diag-v1.2 diagnostics with oklab_continuity,
        including all three conditional Oklab alerts; never base64/ImageContent.
        Only analyze accepts source (default file), reference_path, include_skin (default false),
        include_full_hist (default true). File analysis accepts NEF/JPEG/PNG/TIFF/WebP/BMP;
        it does not apply XMP or render RAW. Reference is a local authorized file, not a URL;
        explicit allow-root and max_image_bytes apply before decoding or bridge access.
        Analysis size is a strict integer 1..min(max_thumbnail_size, 2048 decoder hard limit),
        default min(1024, max_thumbnail_size). For source=lr_preview the SAME size is passed
        to export_preview and analysis, and must ALSO be 256..1280; no silent clamping.
        lr_preview reuses read-only P7b: explicit allow-root, no symlink/hardlink photos,
        current single selection only, bridge permissions and JPEG <=512 KiB validation.
        It requires complete rendered_by_lr/color_space/snapshot_token metadata from the
        bridge, never client bytes/tokens; token is opaque, not proof of freshness or an apply
        token. No selection changes, fallback to file, retries, GUI or Lightroom startup.

        sample_region is a read-only local eyedropper / ROI sampler supporting normalized
        point ({mode:"point", x, y, sample_size}) or box ({mode:"box", x1, y1, x2, y2})
        regions on file or lr_preview sources, returning deterministic RGB
        (mean/median/p02/p98/hex), Rec.709 luma, HSB (with dominant hue sector), CIE Lab (D65)
        and WB neutrality stats; never base64/ImageContent or writes.
        """
        if display and action != "thumbnail":
            raise ValueError("display=true 仅适用于 thumbnail")
        if action == "analyze":
            return await image_analyze(path, source, reference_path, include_skin,
                                       include_full_hist, size)
        if action == "sample_region":
            return await image_sample_region(path, source, region, size)
        if action == "detect_dust":
            return await image_detect_dust(path, source, region, min_contrast_drop, max_spots, size)
        result = await anyio.to_thread.run_sync(
            partial(image_action, action, path, size), limiter=image_limiter,
        )
        summary = {k: v for k, v in result.items() if k != "base64"}
        content = [TextContent(type="text", text=json.dumps(summary, ensure_ascii=False))]
        if action == "thumbnail" and display:
            content.append(ImageContent(
                type="image", data=result["base64"], mimeType="image/jpeg",
            ))
        return CallToolResult(content=content, structuredContent=result if display else summary)

    def xmp_action(
        action, path=None, params=None, backup_path=None, paths=None, group=None, target_path=None,
        recipe=None, current_relative_wb=None, develop_settings=None, source_type=None,
        source_context=None, xmp_text=None, allow_approximate_curve_domain=False,
    ) -> dict:
        if action not in xmp_actions:
            raise ValueError("当前级别不允许此 action")
        if action == "compile_recipe_ir":
            if recipe is None:
                raise ValueError("compile_recipe_ir 需要 nt-recipe-ir-v1 recipe")
            unrelated = (path, params, backup_path, paths, group, target_path)
            if any(value is not None for value in unrelated):
                raise ValueError("compile_recipe_ir 不接受文件路径、写入参数或预设参数字段")
            return interop_ir.compile_ir(
                recipe,
                current_relative_wb=current_relative_wb,
                allow_approximate_curve_domain=allow_approximate_curve_domain,
            )
        if action == "export_recipe_ir":
            unrelated = (path, params, backup_path, paths, group, target_path, recipe,
                         current_relative_wb)
            if any(value is not None for value in unrelated):
                raise ValueError("export_recipe_ir 不接受路径、写入参数、授权或编译字段")
            return interop_export.export_ir(
                develop_settings, source_type, source_context=source_context, xmp_text=xmp_text,
            )
        if allow_approximate_curve_domain is not False:
            raise ValueError("allow_approximate_curve_domain 仅适用于 compile_recipe_ir")
        if recipe is not None or current_relative_wb is not None:
            raise ValueError("recipe/current_relative_wb 仅适用于 compile_recipe_ir")
        if any(value is not None for value in
               (develop_settings, source_type, source_context, xmp_text)):
            raise ValueError(
                "develop_settings/source_type/source_context/xmp_text 仅适用于反向导出"
            )
        if action == "get_preset":
            return preset_service.get(path)
        if action == "compare_preset":
            return preset_service.compare(path, target_path)
        if group is not None and action != "list_params":
            raise ValueError("group 仅适用于 list_params")
        if action == "plan_check":
            if not isinstance(params, dict) or backup_path is not None or paths is not None:
                raise ValueError("plan_check 需要 params 字典，不接受 backup_path/paths")
            raw = (develop_params(read_xmp(policy.sidecar(path), settings.max_xmp_bytes))["params"]
                   if path is not None else None)
            return plan_check(params, raw)
        if paths is not None:
            if (settings.level != Level.FULL or action != "patch" or path is not None
                    or params is None or backup_path is not None):
                raise ValueError("paths 仅适用于 full 级批量 patch，不可与 path/backup_path 混用")
            results = []
            for index, item in enumerate(paths):
                try:
                    results.append({"status": "ok", **writer.patch(item, params)})
                except Exception as exc:
                    results.append({"path": item, "status": "error", "error": str(exc)})
                    try:
                        writer.record("patch", "failed", {
                            "path": item, "error_type": type(exc).__name__,
                        })
                    except OSError:
                        results.extend({"path": remaining, "status": "not_attempted",
                                        "error": "审计不可用，批量已停止"}
                                       for remaining in paths[index + 1:])
                        break
            succeeded = sum(item["status"] == "ok" for item in results)
            return {"results": results, "succeeded": succeeded, "failed": len(paths) - succeeded,
                    "atomicity": "per file; not a cross-file transaction"}
        if action == "list_params":
            if any(value is not None for value in (path, params, backup_path)):
                raise ValueError("list_params 不接受 path/params/backup_path")
            return list_params(settings.public()["writes_enabled"], group=group)
        if path is None:
            raise ValueError(f"xmp.{action} 需要 path")
        if action == "read":
            if params is not None or backup_path is not None:
                raise ValueError("read 不接受 params/backup_path")
            return read_xmp(policy.sidecar(path), settings.max_xmp_bytes)
        if action == "restore":
            if params is not None or backup_path is None:
                raise ValueError("restore 需要显式 backup_path，不接受 params")
            return writer.restore(path, backup_path)
        if params is None or backup_path is not None:
            raise ValueError(f"{action} 需要 params，不接受 backup_path")
        return writer.diff(path, params) if action == "diff" else writer.patch(path, params)

    async def synced_xmp(action, path=None, params=None, backup_path=None, paths=None, group=None,
                         target_path=None, recipe=None, current_relative_wb=None,
                         develop_settings=None, source_type=None, source_context=None,
                         xmp_text=None, allow_approximate_curve_domain=False):
        # Start before the worker: all writes (and queueing) consume the same 60s budget.
        started = monotonic()
        result = await anyio.to_thread.run_sync(
            partial(
                xmp_action, action, path, params, backup_path, paths, group, target_path,
                recipe, current_relative_wb, develop_settings, source_type, source_context,
                xmp_text, allow_approximate_curve_domain,
            )
        )
        if action not in {"patch", "restore"}:
            return result
        items = result["results"] if paths is not None else [result]
        changed = [item for item in items
                   if item.get("status", "ok") == "ok" and item.get("changed") is True]
        unchanged = {
            **manual_sync_result("no_file_change", dispatched=False),
            "status": "unchanged", "message": "侧载无变化；未触发自动同步。",
        }
        not_attempted = {
            **manual_sync_result("write_not_successful", dispatched=False),
            "status": "not_attempted",
            "message": "写入未获成功确认；未触发自动同步，请核对逐项结果与备份，勿盲目重试。",
        }
        if changed:
            try:
                # One full-selection operation, never one menu per file. Copy the inputs
                # so attaching reports cannot mutate the synchronizer's committed evidence.
                sync = await synchronizer.sync([dict(item) for item in changed], started=started)
                sync = checked_sync_result(sync)
            except Exception:
                # File commits already happened: never retry, restore or turn them into errors.
                # Cancellation (BaseException) must still propagate to the caller.
                sync = manual_sync_result("sync_failed")
        else:
            sync = unchanged if all(item.get("status", "ok") == "ok" for item in items) else (
                not_attempted
            )
        for item in items:
            item["sync"] = (sync if item.get("changed") is True
                            and item.get("status", "ok") == "ok" else unchanged
                            if item.get("status", "ok") == "ok" else not_attempted)
        if paths is not None:
            result["sync"] = sync
            # succeeded/failed remain FILE outcomes, not a measure of LR/GUI completion.
            result["catalog_verified"] = sum(
                item["sync"].get("catalog_verified") is True for item in changed
            )
        return result

    async def xmp_read(
        action: str, path: str | None = None, params: dict[str, Any] | None = None,
        group: str | None = None, target_path: str | None = None,
        recipe: dict[str, Any] | None = None,
        current_relative_wb: dict[str, Any] | None = None,
        develop_settings: dict[str, Any] | None = None, source_type: str | None = None,
        source_context: dict[str, Any] | None = None, xmp_text: str | None = None,
        allow_approximate_curve_domain: bool = False,
    ) -> dict[str, Any]:
        return await anyio.to_thread.run_sync(
            partial(
                xmp_action, action, path, params, group=group, target_path=target_path,
                recipe=recipe, current_relative_wb=current_relative_wb,
                develop_settings=develop_settings, source_type=source_type,
                source_context=source_context, xmp_text=xmp_text,
                allow_approximate_curve_domain=allow_approximate_curve_domain,
            ))

    async def xmp_patch(
        action: str, path: str | None = None, params: dict[str, Any] | None = None,
        backup_path: str | None = None, confirmed: bool | None = None, group: str | None = None,
        target_path: str | None = None, recipe: dict[str, Any] | None = None,
        current_relative_wb: dict[str, Any] | None = None,
        develop_settings: dict[str, Any] | None = None, source_type: str | None = None,
        source_context: dict[str, Any] | None = None, xmp_text: str | None = None,
        allow_approximate_curve_domain: bool = False,
    ) -> dict[str, Any]:
        return await synced_xmp(
            action, path, params, backup_path, group=group, target_path=target_path,
            recipe=recipe, current_relative_wb=current_relative_wb,
            develop_settings=develop_settings, source_type=source_type,
            source_context=source_context, xmp_text=xmp_text,
            allow_approximate_curve_domain=allow_approximate_curve_domain,
        )

    async def xmp_full(
        action: str, path: str | None = None, params: dict[str, Any] | None = None,
        backup_path: str | None = None,
        paths: Annotated[list[str] | None, Field(min_length=1, max_length=100)] = None,
        confirmed: bool | None = None, group: str | None = None, target_path: str | None = None,
        recipe: dict[str, Any] | None = None,
        current_relative_wb: dict[str, Any] | None = None,
        develop_settings: dict[str, Any] | None = None, source_type: str | None = None,
        source_context: dict[str, Any] | None = None, xmp_text: str | None = None,
        allow_approximate_curve_domain: bool = False,
    ) -> dict[str, Any]:
        return await synced_xmp(
            action, path, params, backup_path, paths, group, target_path,
            recipe, current_relative_wb, develop_settings, source_type, source_context, xmp_text,
            allow_approximate_curve_domain,
        )

    handler = {Level.READ: xmp_read, Level.PATCH: xmp_patch, Level.FULL: xmp_full}[settings.level]
    handler.__annotations__["action"] = Literal[tuple(xmp_actions)]
    server.add_tool(handler, name="xmp", description=(
        "Routing: Default: use develop for live global edits and workbench for same-photo "
        "iterations, not direct XMP patching. Non-default: explicitly choose this file/sidecar "
        "route for offline edits, read/list_params, diff or restoring a known file backup. "
        "Do not automatically fall back here after an uncertain SDK write.\n\n"
        "Preconditions: only actions exposed at the startup level are available. "
        "read(path) accepts an existing absolute XMP/NEF/JPEG sidecar; list_params takes no path "
        f"and accepts an optional group ({len(GROUPS)} groups, {len(ALL_PARAMETERS)} targets: "
        "111 scalars + 4 curves + 2 relative WB + 4 modes). "
        "get_preset takes only path; compare_preset takes only path and target_path. "
        "Both are available at every level, extract/compare rather than apply a preset, "
        "and reject unrelated fields even when null/false. "
        "compile_recipe_ir requires a nt-recipe-ir-v1 recipe JSON object and accepts "
        "optional current_relative_wb and allow_approximate_curve_domain (default false); "
        "source_context.source_format is mandatory. It returns an "
        "unexecuted fail-closed plan, fidelity ledger, curve confirmation reasons, conflicts and "
        "degradations. It accepts no path/params/confirmed/token and never invokes apply_develop, "
        "XmpWriter, bridge/LR or audit/file writes at any startup level. "
        "export_recipe_ir takes source_type plus develop_settings and/or xmp_text, with optional "
        "source_context. It performs the reverse in-memory conversion to a schema-valid recipe_ir, "
        "with fidelity_ledger, diagnostics and verbatim preserved_nt_metadata. RGB WB remains "
        "relative; unknown/complex LR and nt:* values are preserved, never silently discarded. "
        "It accepts no path, params, confirmation, token or bridge access and writes no audit. "
        "plan_check requires params and accepts optional path, in read/patch/full without writes "
        "enabled; it rejects backup_path/paths/confirmed. It returns per-item diagnostics, "
        "curve confirmation reasons and batches of at most 64, never applies a plan. "
        "Without path it checks static targets only; with path it also checks readable current "
        "sidecar values and absolute/incremental white-balance conflicts. "
        "diff/patch require params; patch/restore need patch/full + allow-root. "
        f"patch accepts at most {MAX_PLAN_ITEMS} targets per write from {len(ALL_PARAMETERS)} "
        "parameters: 111 numeric scalars (no bool), 4 independent flat curves, "
        "IncrementalTemperature/IncrementalTint strict integers -100..100 (not deltas), "
        "ConvertToGrayscale strict bool, LensProfileEnable/AutoLateralCA strict integers 0/1, "
        "CameraProfile verbatim 1..200 characters without edge whitespace/control characters; "
        "absolute and relative WB must not mix; changed relative WB pins its companion "
        "and WhiteBalance=Custom, without Kelvin conversion; "
        "curves require human confirmation (confirmed=true) and derive ToneCurveName2012=Custom; "
        "missing values are not inferred. "
        "Temp maps to Temperature; changed Temp/Tint pins its companion and WhiteBalance=Custom. "
        "restore requires explicit backup_path from this sidecar's verified backup directory. "
        "Full alone accepts paths (1..100) instead of path for batch patch, same params per file. "
        "No expected_token, client request_id or session; diff revision is not a reservation.\n\n"
        "Failures: plan_check errors are diagnostics, not write authorization or LR evidence. "
        "plan_check/compile_recipe_ir/export_recipe_ir/get_preset/compare_preset perform no disk "
        "writes "
        "(including error audit) "
        "and no bridge/LR communication; plan_check without path performs no file access. "
        "Preset reads reject symlinks throughout the path chain and obey FilePolicy. "
        "Unsupported preset settings mean extraction is not an equivalent LR application; "
        "compare applicability is not write authorization and checks raw WB dependencies. "
        "Other actions: audit failure is fail-closed "
        "before execution; after replacement, persistence "
        "or completion audit failure may mean the file was committed, not rolled back. "
        "No write-result recovery endpoint is provided: inspect read, revisions and backups "
        "before deciding, never blindly reapply. Batch results are per-file, not transactional. "
        "D4 sync.status=manual_sync_required retains file success/backups; "
        "sync.reason=unverifiable_reload_scope refuses unsafe whole-file reload. "
        "Do not bypass preflight, reapply or restore automatically on sync failure.\n\n"
        "Limits: only existing sidecars, no embedded photo write or new sidecar creation. "
        "restore replaces the complete backup bytes, not just whitelisted parameters. "
        "Changed writes "
        "back up first; no-op writes do not create backups. D4 automatically syncs successful "
        "changed writes once per batch; --no-auto-reread disables this follow-up. Requires a "
        "read-only SDK observation of the full current selection exactly matching those targets. "
        "Unknown/structured settings block reread; never select photos to pass this check. "
        "parameters_verified requires catalog_verified/sidecar_verified/dispatched all true; "
        "GUI remains unverified, never completed, and conflicts are not proved cleared. "
        "File write is not Catalog application."
    ), annotations=ToolAnnotations(
        readOnlyHint=settings.level == Level.READ,
        destructiveHint=settings.level != Level.READ, idempotentHint=True, openWorldHint=False,
    ))

    def catalog_action(action, directory=None, query=None, limit=None, offset=None,
                       path=None, dry_run=None, confirmed_selected_path=None):
        if action not in catalog_actions:
            raise ValueError("当前级别不允许此 catalog action")
        if action == "list_presets":
            return preset_service.scan(directory, query, 100 if limit is None else limit,
                                       0 if offset is None else offset)
        if action == "reread":
            if path is None or any(v is not None for v in (directory, query, limit, offset)):
                raise ValueError("reread 需要 path，不接受 directory/query/limit/offset")
            return rereader.reread(path, True if dry_run is None else dry_run,
                                  confirmed_selected_path)
        if directory is None or any(
            v is not None for v in (path, dry_run, confirmed_selected_path)
        ):
            raise ValueError("list/find 需要 directory；禁止 path/dry_run/confirmed_selected_path")
        if ((action == "find_photo" and query is None)
                or (action == "list_photos" and query is not None)):
            raise ValueError("query 必须且仅适用于 find_photo")
        return catalog_service.scan(directory, query, 100 if limit is None else limit,
                                    0 if offset is None else offset)

    async def catalog_read(
        action: str, directory: str | None = None, query: str | None = None,
        limit: Annotated[int | None, Field(ge=1, le=MAX_PAGE_SIZE)] = None,
        offset: Annotated[int | None, Field(ge=0, le=MAX_DIRECTORY_ENTRIES)] = None,
    ) -> dict[str, Any]:
        return await anyio.to_thread.run_sync(
            partial(catalog_action, action, directory, query, limit, offset),
            limiter=catalog_limiter,
        )

    async def catalog_patch(
        action: str, directory: str | None = None, query: str | None = None,
        limit: Annotated[int | None, Field(ge=1, le=MAX_PAGE_SIZE)] = None,
        offset: Annotated[int | None, Field(ge=0, le=MAX_DIRECTORY_ENTRIES)] = None,
        path: str | None = None, dry_run: bool | None = None,
        confirmed_selected_path: str | None = None,
    ) -> dict[str, Any]:
        return await anyio.to_thread.run_sync(
            partial(catalog_action, action, directory, query, limit, offset,
                    path, dry_run, confirmed_selected_path), limiter=catalog_limiter,
        )

    catalog_handler = catalog_read if settings.level == Level.READ else catalog_patch
    catalog_handler.__annotations__["action"] = Literal[tuple(catalog_actions)]
    server.add_tool(catalog_handler, name="catalog", description=(
        "Routing: Default: list_photos/find_photo for read-only directory enumeration; "
        "list_presets for explicit-root XMP preset discovery at every permission level. "
        "Use develop.snapshot for live SDK state. Non-default: reread is a legacy explicit "
        "menu route, not the default editing route or automatic fallback after SDK failure.\n\n"
        "Preconditions: list_presets requires directory, accepts only optional query/limit/offset "
        "and rejects path/dry_run/confirmed_selected_path even when null/false. "
        "list/find require absolute directory within read roots; find requires "
        "nonblank query, a case-insensitive filename substring. limit defaults to 100 (max 500), "
        "offset to 0. No token/request_id/session. Only patch/full exposes reread: it requires "
        "allow-root and NEF/CR3 path, even for default dry_run=true. Actual dispatch requires "
        "dry_run=false, existing XMP, LR frontmost and HUMAN confirmation that ONLY that "
        "original is selected, via confirmed_selected_path equal to path; never infer consent.\n\n"
        "Failures: list_presets never writes files or audit, including on errors; it isolates "
        "bad XMP files with at most 50 error details. Other actions: "
        "audit failure is fail-closed before access/dispatch; completion audit failure "
        "does not undo a sent menu. Path, scan and menu errors are not successful reads/reloads. "
        "No write-result recovery endpoint is provided. unknown_outcome or timeout: stop, "
        "inspect audit and ask the human to verify LR before deciding; never repeat dispatch "
        "automatically or dismiss dialogs.\n\n"
        "Limits: list_presets uses an explicit root, depth at most 4, at most 10000 entries "
        "and a 2 MiB response; no symlink following or global discovery, no preset application. "
        "list_photos/find_photo scan direct children, not .lrcat, selection "
        "or unsaved LR settings. "
        "NEF/CR3 use stem.xmp; JPEG/DNG/TIFF use filename.ext.xmp, not embedded XMP. "
        "reread can overwrite catalog edits and is NOT read-only; dry-run only probes/compiles. "
        "No LR launch/activation or photo selection. The menu acts on CURRENT SELECTION, "
        "not path; selection_verified=false, dispatched is NOT completed. "
        "JPEG/DNG/TIFF extra sidecars are not imported by this action."
    ), annotations=ToolAnnotations(
        readOnlyHint=settings.level == Level.READ,
        destructiveHint=settings.level != Level.READ,
        idempotentHint=settings.level == Level.READ, openWorldHint=False,
    ))

    develop_actions = ["status", "snapshot", "result", "selection", "export_preview"]
    if settings.level != Level.READ:
        develop_actions.append("apply")

    def bridge_photo(value: str) -> str:
        # Do not use Catalog.photo: path binds the current SDK selection, never finds/selects it.
        if not value or "\x00" in value or not Path(value).is_absolute():
            raise ValueError("develop 需要有效的本地绝对照片路径")
        if any(part.is_symlink() for part in (*reversed(Path(value).parents), Path(value))):
            raise ValueError("develop 不接受符号链接照片或目录")
        target = policy.check(value, PHOTO_TYPES)
        if target.stat().st_nlink != 1:
            raise ValueError("develop 照片必须是无硬链接的普通文件")
        return str(target)

    def bridge_arguments(action: str, path, operation_id, expected_token, params,
                         confirmed=None, max_edge=None, display=None) -> dict:
        if action not in develop_actions:
            raise ValueError("当前级别不允许此 develop action")
        values = {"path": path, "request_id": operation_id,
                  "expected_token": expected_token, "params": params}
        values = {k: v for k, v in values.items() if v is not None}
        if values.keys() != DEVELOP_FIELDS[action] - {"action"}:
            raise ValueError(f"develop.{action} 参数缺失或含其他 action 的参数")
        if action == "export_preview":
            if not settings.allow_roots:
                raise ValueError("develop.export_preview 需显式 --allow-root")
            edge = 1024 if max_edge is None else max_edge
            if type(edge) is not int or not 256 <= edge <= 1280:
                raise ValueError("max_edge 必须为 256..1280 的整数")
            if display is not None and type(display) is not bool:
                raise ValueError("display 必须为 bool")
            values["max_edge"] = edge
        elif max_edge is not None or display is not None:
            raise ValueError("max_edge/display 仅适用于 export_preview")
        if action == "apply":
            if settings.level == Level.READ or not settings.allow_roots:
                raise ValueError("develop.apply 需启动时指定 patch/full 和显式 --allow-root")
            if not isinstance(expected_token, str) or not 1 <= len(expected_token) <= 4096:
                raise ValueError("apply 需要 snapshot 的 expected_token")
            if not isinstance(params, dict) or not params:
                raise ValueError(f"params 需要非空的 {len(ALL_PARAMETERS)} 项白名单目标字典")
            checked = plan_check(params)
            if checked["rejected"]:
                raise ValueError(checked["rejected"][0]["reason"])
            if checked["needs_batching"]:
                raise ValueError(f"单次 apply 最多 {MAX_PLAN_ITEMS} 项")
        if confirmed is not None:
            if action != "apply" or confirmed is not True or not CURVES.intersection(params):
                raise ValueError("confirmed 仅适用于曲线 apply 的显式人工确认")
            values["confirmed"] = True
        if action == "apply" and CURVES.intersection(params) and confirmed is not True:
            raise ValueError("confirmation_required")
        if operation_id is not None and (
            not isinstance(operation_id, str) or not REQUEST_ID.fullmatch(operation_id)
        ):
            raise ValueError("request_id 需要 1..80 位字母、数字、下划线或连字符")
        if path is not None:
            values["path"] = bridge_photo(path)
        return values

    def selection_path(record: dict) -> dict:
        """Redact outside roots before any filesystem query; selection need not exist on disk."""
        value = record["path"]
        within = value is not None
        if within and settings.allow_roots:
            path = Path(value)
            within = any(path.is_relative_to(root) for root in settings.allow_roots)
            if within:
                try:
                    # Check ancestors first: lstat(child) would otherwise follow an
                    # intermediate symlink into a forbidden root before we could redact it.
                    within = not any(part.is_symlink() for part in (*reversed(path.parents), path))
                except OSError:
                    within = False
        return {**record, "path": value if within else None, "within_allowed_roots": within}

    def checked_bridge_result(
        action: str, values: dict, outcome: dict, *, success_fields=frozenset(),
        snapshot_fields=frozenset(), bind_nested_identity: bool = True,
    ) -> dict:
        """A transport-level ok is not proof of a valid, bound SDK job response.

        D3 retains its legacy recursive identity checks by default. D5 binds its explicit
        protocol fields separately: complete SDK payloads are opaque, even when their
        keys happen to be named path/request_id. Disabling recursion never disables the
        envelope, snapshot or source binding below, nor the JSON resource limits.
        """
        context = {k: values[k] for k in ("path", "request_id") if k in values}
        uncertain_write = action in {"apply", "result"}
        if isinstance(outcome, dict) and action not in {"selection", "export_preview"}:
            uncertain_write |= outcome.get("may_have_written") is True

        def require(valid, code="bridge_invalid_response"):
            if not valid:
                raise ValueError(code)

        def text(value, limit=4096, empty=False):
            return (isinstance(value, str) and (empty or bool(value))
                    and len(value) <= limit and "\x00" not in value)

        def backup(value):
            require(text(value) and Path(value).is_absolute())
            return value  # Bridge-owned JSON backup: not a photo and not opened by this MCP.

        def bound_path(value):
            try:
                require(text(value) and bridge_photo(value) == values["path"])
            except (OSError, ValueError, TypeError, KeyError):
                raise ValueError("bridge_target_mismatch") from None

        def safe_structure(value, *, bind=False):
            # SDK settings may contain arbitrary JSON curves/booleans/strings, not only sliders.
            stack, count = [(value, 0)], 0
            while stack:
                item, depth = stack.pop()
                count += 1
                require(depth <= STORAGE_DEPTH and count <= MAX_STORED)
                if isinstance(item, dict):
                    require(all(isinstance(k, str) for k in item))
                    if bind:
                        if "path" in item:
                            bound_path(item["path"])
                        if "request_id" in item:
                            require(item["request_id"] == context.get("request_id"),
                                    "bridge_target_mismatch")
                    stack.extend((v, depth + 1) for v in item.values())
                elif isinstance(item, list):
                    stack.extend((v, depth + 1) for v in item)
                else:
                    require(item is None or type(item) is bool or isinstance(item, str)
                            or finite(item))
            require(len(json.dumps(value, ensure_ascii=False, allow_nan=False,
                                   separators=(",", ":")).encode("utf-8")) <= MAX_STORED)

        def snapshot(value):
            require(isinstance(value, dict) and SNAPSHOT_KEYS <= value.keys()
                    and value.keys() <= SNAPSHOT_KEYS | SNAPSHOT_OPTIONAL_KEYS)
            require(all(text(value[k]) for k in ("catalog_id", "photo_id", "expected_token")))
            require(text(value["instance_id"], 160))
            require(type(value["is_virtual_copy"]) is bool and text(value["copy_name"], empty=True))
            require(isinstance(value["settings"], dict) and isinstance(value["params"], dict))
            require(all(finite(value[k]) for k in REVISION_KEYS & value.keys()))
            require(snapshot_params(value["params"], value["settings"]))
            require("profile_observations" not in value or profile_observations_valid(
                value["profile_observations"], value["settings"]))
            return value

        try:
            require(isinstance(outcome, dict) and type(outcome.get("ok")) is bool)
            require(text(outcome.get("code"), 80))
            require(outcome["code"] == "ok" if outcome["ok"]
                    else outcome["code"] in KNOWN_ERRORS)
            if action in {"selection", "export_preview"}:
                # These observations never acquire/consume tokens or accept write evidence.
                require(outcome.get("may_have_written") is False)
                key = "selection" if action == "selection" else "preview"
                envelope = {"ok", "code", "may_have_written", "request_id"}
                if action == "export_preview":
                    envelope.add("path")
                require(outcome.keys() <= envelope | {key})
                rid = outcome.get("request_id")
                if rid is not None:
                    require(isinstance(rid, str) and REQUEST_ID.fullmatch(rid))
                    context["request_id"] = rid
                if "path" in outcome:
                    require(outcome["path"] == values["path"], "bridge_target_mismatch")
                    bound_path(outcome["path"])
                if not outcome["ok"]:
                    require(key not in outcome)
                    return {"ok": False, "code": outcome["code"], **context,
                            "may_have_written": False}
                require(envelope | {key} == outcome.keys())
                safe_structure(outcome)
                if action == "selection":
                    selection = validate_selection(outcome[key])
                    public = {**selection,
                              "primary": selection_path(selection["primary"])
                              if selection["primary"] is not None else None,
                              "selected_photos": [selection_path(p)
                                                  for p in selection["selected_photos"]],
                              "active_sources": [selection_path(s)
                                                 for s in selection["active_sources"]]}
                    return {**outcome, "selection": public}
                preview = validate_preview(outcome[key], path=values["path"],
                                           max_edge=values["max_edge"])
                raw = base64.b64decode(preview["base64"], validate=True)
                return {**outcome, "read_only": True,
                        "preview": {**preview, "sha256": hashlib.sha256(raw).hexdigest()}}
            if action == "status":
                # No photo root is required for status; never return photo/job diagnostics here.
                status_fields = {"ok", "code", "protocol", "server_epoch", "level",
                                 "instance_id", "connected", "busy", "storage_healthy"}
                public = {k: v for k, v in outcome.items() if k in status_fields}
                if outcome["ok"]:
                    require(status_fields - {"storage_healthy"} <= public.keys())
                if "protocol" in public:
                    require(type(public["protocol"]) is int and public["protocol"] == 1)
                if "server_epoch" in public:
                    require(text(public["server_epoch"]))
                if "level" in public:
                    require(isinstance(public["level"], str) and public["level"] in Level)
                if "instance_id" in public:
                    require(public["instance_id"] is None or text(public["instance_id"], 160))
                for key in ("connected", "busy", "storage_healthy"):
                    if key in public:
                        require(type(public[key]) is bool)
                if public.get("connected") is True:
                    require(text(public.get("instance_id"), 160))
                if not outcome["ok"] and "may_have_written" in outcome:
                    require(type(outcome["may_have_written"]) is bool)
                    public["may_have_written"] = outcome["may_have_written"]
                return public

            # Bind envelope identity BEFORE retaining any backup or other returned evidence.
            rid = outcome.get("request_id")
            if rid is not None:
                require(isinstance(rid, str) and REQUEST_ID.fullmatch(rid),
                        "bridge_target_mismatch")
                require("request_id" not in values or rid == values["request_id"],
                        "bridge_target_mismatch")
            if "path" in outcome:
                bound_path(outcome["path"])
            if outcome["ok"]:
                require(rid is not None and "path" in outcome)
            if rid is not None:
                context["request_id"] = rid
            # Missing path/ID is tolerated only for errors before a job was identified.
            bound = rid is not None and "path" in outcome
            for key in ("snapshot", "source"):
                if key in outcome:
                    require(isinstance(outcome[key], dict) and "path" in outcome[key],
                            "bridge_target_mismatch")
                    bound_path(outcome[key]["path"])
            if "may_have_written" in outcome:
                require(type(outcome["may_have_written"]) is bool)
            if "durable" in outcome:
                require(type(outcome["durable"]) is bool)
            if outcome.get("backup_path") is not None:
                retained_backup = backup(outcome["backup_path"])
                if bound:
                    context["backup_path"] = retained_backup

            if not outcome["ok"] or "observed_result" in outcome or outcome.get("durable") is False:
                # Unpersisted SDK observations are not committed results. Deliberately omit the
                # entire nested observation (even if it claims success) rather than risk leakage.
                public = {"ok": False, "code": outcome["code"] if not outcome["ok"]
                          else "unknown_outcome", **context,
                          "may_have_written": outcome.get("may_have_written", uncertain_write)}
                # Preserve apply preflight evidence (including queue_capacity), but a result
                # lookup needs a bound reply: caller-supplied context is not old-job evidence.
                if (outcome["code"] in UNCERTAIN_ERRORS
                        or (not bound and (action == "result"
                                           or outcome["code"] == "invalid_request"))):
                    public["may_have_written"] |= uncertain_write
                if "durable" in outcome:
                    public["durable"] = outcome["durable"]
                if "observed_result" in outcome or outcome.get("durable") is False:
                    public.update(durable=False, outcome_state="unknown",
                                  may_have_written=uncertain_write,
                                  message="SDK 观察结果未持久化；结果未知，勿自动重放")
                if ("readback_mismatches" in outcome and bound
                        and action in {"apply", "result"}
                        and "observed_result" not in outcome
                        and outcome.get("durable") is not False):
                    try:
                        public["readback_mismatches"] = readback_diagnostics(
                            outcome, params=values.get("params", {}) if action == "apply" else None)
                    except Failure:
                        # Invalid optional diagnostics are not the business failure itself.
                        # Drop the whole field; preserve its checked code/write evidence.
                        pass
                return public

            safe_structure(outcome, bind=bind_nested_identity)
            snap = snapshot(outcome.get("snapshot"))
            envelope = {"ok", "code", "path", "request_id", "snapshot"}
            optional = {"durable", "may_have_written"}
            applied = action == "apply" or (action == "result" and "changed" in outcome)
            if not applied:
                require(outcome.keys() <= envelope | optional | snapshot_fields)
                require(snapshot_fields <= outcome.keys())
            else:
                require(type(outcome.get("changed")) is bool)
                if outcome["changed"]:
                    evidence = {"source", "backup_path", "sdk_verified",
                                "history_verified", "preview_verified"} | success_fields
                    require(envelope | {"changed"} | evidence <= outcome.keys())
                    require(outcome.keys() <= envelope | {"changed"} | evidence | optional)
                    require(outcome["sdk_verified"] is True
                            and outcome["history_verified"] is False
                            and outcome["preview_verified"] is False
                            and snap["is_virtual_copy"] is True)
                    backup(outcome["backup_path"])
                    source = outcome["source"]
                    require(source.keys() == {"catalog_id", "photo_id", "path"}
                            and text(source["catalog_id"]) and text(source["photo_id"])
                            and source["catalog_id"] == snap["catalog_id"])
                    # photo_id may be unchanged when an existing working virtual copy is reused.
                else:
                    require(outcome.keys() <= envelope | {"changed", "backup_path"} | optional)
                    require(outcome.get("backup_path") is None)
                if action == "apply":
                    require(all(sdk_value_equal(SDK_NAMES[k], v, snap["params"].get(k))
                                and sdk_value_equal(SDK_NAMES[k], v,
                                                    snap["settings"].get(SDK_NAMES[k]))
                                for k, v in values["params"].items()))
                    if CURVES.intersection(values["params"]):
                        require(snap["settings"].get(CURVE_NAME) == "Custom")
                        require(snap["settings"].get(CURVE_ENABLE) is not False)
            if not applied:
                # Old P8 receipts already carry full settings. Project without mutating
                # the receipt/journal, issuing a token or implying host verification.
                return {**outcome, "snapshot": {**snap, "profile_observations":
                        profile_observations(snap["settings"])}}
            return outcome
        except (Failure, ValueError, TypeError, KeyError, OSError,
                OverflowError, RecursionError) as exc:
            code = "bridge_target_mismatch" if str(exc) == "bridge_target_mismatch" else (
                "bridge_invalid_response"
            )
            # A malformed receipt cannot authenticate its claimed backup either. Valid
            # business failures and unpersisted observations retain theirs in the branch above.
            context.pop("backup_path", None)
            # Never echo malformed or mismatched SDK evidence, nor imply a safe retry.
            return {"ok": False, "code": code, **context,
                    "may_have_written": uncertain_write}

    async def call_bridge(action, values):
        try:
            return await BridgeClient(settings).call(action, **values)
        except Exception as exc:
            # Known Failure codes survive; only actual transport faults mean unavailable.
            # Unknown internals get a fixed code, never SDK text. Cancellation propagates.
            return bridge_exception(exc)

    def analysis_arguments(path, source, reference_path, size):
        edge = min(1024, settings.max_thumbnail_size) if size is None else size
        maximum = min(settings.max_thumbnail_size, MAX_ANALYSIS_EDGE)
        if type(edge) is not int or not 1 <= edge <= maximum:
            raise ValueError(f"分析 size 必须为 1..{maximum} 的整数")
        if source == "lr_preview" and not 256 <= edge <= 1280:
            raise ValueError("lr_preview 的 size 同时用于导出和分析，必须为 256..1280 的整数")
        # All FDs live and close inside this worker, even on exception/cancellation.
        # Only bounded immutable RGB8 bytes cross the await boundary, never an authorized Path.
        reference = None
        if reference_path is not None:
            with policy.pin_analysis(reference_path, reference=True) as pinned:
                reference = prepare_analysis(pinned, edge, engine)
        if source == "file":
            with policy.pin_analysis(path) as pinned:
                target = prepare_analysis(pinned, edge, engine)
        else:
            target = bridge_arguments("export_preview", path, None, None, None, max_edge=edge)
        return target, reference, edge

    async def image_analyze(path, source, reference_path, include_skin, include_full_hist, size):
        # Queued/cancelled waiters must not pin or decode even a reference image.
        async with analysis_request_limiter:
            target = reference = options = outcome = preview = result = None
            try:
                target, reference, edge = await anyio.to_thread.run_sync(
                    partial(analysis_arguments, path, source, reference_path, size),
                    limiter=image_limiter,
                )
                await anyio.lowlevel.checkpoint_if_cancelled()
                options = {"include_skin": include_skin, "include_full_hist": include_full_hist,
                           "reference": reference}
                if source == "file":
                    result = await anyio.to_thread.run_sync(
                        partial(analyze, target, edge, engine, **options), limiter=image_limiter,
                    )
                else:
                    outcome = await call_bridge("export_preview", target)
                    outcome = await anyio.to_thread.run_sync(
                        partial(checked_bridge_result, "export_preview", target, outcome),
                        limiter=image_limiter,
                    )
                    await anyio.lowlevel.checkpoint_if_cancelled()
                    # Legacy P7b exports cannot establish analysis provenance.
                    if outcome["ok"] and not {
                        "rendered_by_lr", "color_space", "snapshot_token",
                    } <= outcome["preview"].keys():
                        outcome = {"ok": False, "code": "bridge_invalid_response",
                                   "path": target["path"], "may_have_written": False}
                    if not outcome["ok"]:
                        return CallToolResult(isError=True, structuredContent=outcome, content=[
                            TextContent(type="text", text=json.dumps(outcome, ensure_ascii=False)),
                        ])
                    result = await anyio.to_thread.run_sync(
                        partial(analyze_rendered_preview, outcome["preview"], edge, engine,
                                **options),
                        limiter=image_limiter,
                    )
                    # MCP authenticated the P7b binding; the analyzer alone cannot.
                    preview = outcome["preview"]
                    result["image_meta"].update(
                        path=target["path"], render_provenance="checked_bridge_export_preview",
                        width=preview["width"], height=preview["height"],
                        color_space=preview["color_space"], xmp_applied=preview["xmp_applied"],
                    )
                # Deliver cancellation deferred by the final non-abandoning worker.
                await anyio.lowlevel.checkpoint_if_cancelled()
                return CallToolResult(structuredContent=result, content=[
                    TextContent(type="text", text=json.dumps(
                        result, ensure_ascii=False, allow_nan=False)),
                ])
            except BaseException as exc:
                # Retained worker/decoder tracebacks must not keep pixels after permit release.
                # Preserve the exception and traceback locations, only drop finished-frame locals.
                pending, seen = [exc], set()
                while pending:
                    error = pending.pop()
                    if id(error) in seen:
                        continue
                    seen.add(id(error))
                    clear_frames(error.__traceback__)
                    pending.extend(cause for cause in (error.__cause__, error.__context__)
                                   if cause is not None)
                    if isinstance(error, BaseExceptionGroup):
                        pending.extend(error.exceptions)
                error = None
                raise
            finally:
                # run_sync remains non-abandoning: worker/FD cleanup finishes before this release.
                target = reference = options = outcome = preview = result = None

    async def image_sample_region(path, source, region, size):
        validated_region = validate_sample_region(region)
        async with analysis_request_limiter:
            target = outcome = preview = result = None
            try:
                target, _, edge = await anyio.to_thread.run_sync(
                    partial(analysis_arguments, path, source, None, size),
                    limiter=image_limiter,
                )
                await anyio.lowlevel.checkpoint_if_cancelled()
                if source == "file":
                    result = await anyio.to_thread.run_sync(
                        partial(sample_region, target, edge, engine, region=validated_region),
                        limiter=image_limiter,
                    )
                else:
                    outcome = await call_bridge("export_preview", target)
                    outcome = await anyio.to_thread.run_sync(
                        partial(checked_bridge_result, "export_preview", target, outcome),
                        limiter=image_limiter,
                    )
                    await anyio.lowlevel.checkpoint_if_cancelled()
                    if outcome["ok"] and not {
                        "rendered_by_lr", "color_space", "snapshot_token",
                    } <= outcome["preview"].keys():
                        outcome = {"ok": False, "code": "bridge_invalid_response",
                                   "path": target["path"], "may_have_written": False}
                    if not outcome["ok"]:
                        return CallToolResult(isError=True, structuredContent=outcome, content=[
                            TextContent(type="text", text=json.dumps(outcome, ensure_ascii=False)),
                        ])
                    result = await anyio.to_thread.run_sync(
                        partial(sample_rendered_preview_region, outcome["preview"], edge, engine,
                                region=validated_region),
                        limiter=image_limiter,
                    )
                    preview = outcome["preview"]
                    result["image_meta"].update(
                        path=target["path"], render_provenance="checked_bridge_export_preview",
                        width=preview["width"], height=preview["height"],
                        color_space=preview["color_space"], xmp_applied=preview["xmp_applied"],
                    )
                await anyio.lowlevel.checkpoint_if_cancelled()
                return CallToolResult(structuredContent=result, content=[
                    TextContent(type="text", text=json.dumps(
                        result, ensure_ascii=False, allow_nan=False)),
                ])
            except BaseException as exc:
                pending, seen = [exc], set()
                while pending:
                    error = pending.pop()
                    if id(error) in seen:
                        continue
                    seen.add(id(error))
                    clear_frames(error.__traceback__)
                    pending.extend(cause for cause in (error.__cause__, error.__context__)
                                   if cause is not None)
                    if isinstance(error, BaseExceptionGroup):
                        pending.extend(error.exceptions)
                error = None
                raise
            finally:
                target = outcome = preview = result = None

    async def image_detect_dust(path, source, region, min_contrast_drop, max_spots, size):
        validated_region = None
        if region is not None:
            validated_region = validate_sample_region(region)
            if validated_region["mode"] != "box":
                raise ValueError("detect_dust 的 region 仅支持 box 模式")
        async with analysis_request_limiter:
            target = outcome = preview = result = None
            try:
                target, _, edge = await anyio.to_thread.run_sync(
                    partial(analysis_arguments, path, source, None, size),
                    limiter=image_limiter,
                )
                await anyio.lowlevel.checkpoint_if_cancelled()
                opts = {
                    "region": validated_region,
                    "min_contrast_drop": min_contrast_drop,
                    "max_spots": max_spots,
                }
                if source == "file":
                    result = await anyio.to_thread.run_sync(
                        partial(detect_dust, target, edge, engine, **opts),
                        limiter=image_limiter,
                    )
                else:
                    outcome = await call_bridge("export_preview", target)
                    outcome = await anyio.to_thread.run_sync(
                        partial(checked_bridge_result, "export_preview", target, outcome),
                        limiter=image_limiter,
                    )
                    await anyio.lowlevel.checkpoint_if_cancelled()
                    if outcome["ok"] and not {
                        "rendered_by_lr", "color_space", "snapshot_token",
                    } <= outcome["preview"].keys():
                        outcome = {"ok": False, "code": "bridge_invalid_response",
                                   "path": target["path"], "may_have_written": False}
                    if not outcome["ok"]:
                        return CallToolResult(isError=True, structuredContent=outcome, content=[
                            TextContent(type="text", text=json.dumps(outcome, ensure_ascii=False)),
                        ])
                    result = await anyio.to_thread.run_sync(
                        partial(detect_dust_rendered_preview, outcome["preview"], edge, engine,
                                **opts),
                        limiter=image_limiter,
                    )
                    preview = outcome["preview"]
                    result["image_meta"].update(
                        path=target["path"], render_provenance="checked_bridge_export_preview",
                        width=preview["width"], height=preview["height"],
                        color_space=preview["color_space"], xmp_applied=preview["xmp_applied"],
                    )
                await anyio.lowlevel.checkpoint_if_cancelled()
                return CallToolResult(structuredContent=result, content=[
                    TextContent(type="text", text=json.dumps(
                        result, ensure_ascii=False, allow_nan=False)),
                ])
            except BaseException as exc:
                pending, seen = [exc], set()
                while pending:
                    error = pending.pop()
                    if id(error) in seen:
                        continue
                    seen.add(id(error))
                    clear_frames(error.__traceback__)
                    pending.extend(cause for cause in (error.__cause__, error.__context__)
                                   if cause is not None)
                    if isinstance(error, BaseExceptionGroup):
                        pending.extend(error.exceptions)
                error = None
                raise
            finally:
                target = outcome = preview = result = None

    async def develop_action(
        action, path=None, operation_id=None, expected_token=None, params=None, confirmed=None,
        max_edge=None, display=None,
    ):
        values = await anyio.to_thread.run_sync(
            partial(
                bridge_arguments, action, path, operation_id, expected_token, params, confirmed,
                max_edge, display),
        )
        # Lazy construction and one call only. The separate bridge owns durable job idempotency.
        # result MUST include canonical path; never fall back to an unbound request_id lookup.
        outcome = await call_bridge("live_selection" if action == "selection" else action, values)
        outcome = await anyio.to_thread.run_sync(
            partial(checked_bridge_result, action, values, outcome),
        )
        summary = outcome
        if action == "export_preview" and outcome.get("ok") is True:
            summary = {**outcome, "preview": {k: v for k, v in outcome["preview"].items()
                                             if k != "base64"}}
        content = [TextContent(type="text", text=json.dumps(summary, ensure_ascii=False))]
        if action == "export_preview" and outcome.get("ok") is True and display is True:
            content.append(ImageContent(type="image", data=outcome["preview"]["base64"],
                                        mimeType="image/jpeg"))
        return CallToolResult(
            isError=outcome.get("ok") is not True,
            structuredContent=outcome if display is True else summary, content=content,
        )

    async def develop_read(
        action: str, path: str | None = None, request_id: str | None = None,
        max_edge: int | None = None, display: bool | None = None,
    ) -> CallToolResult:
        return await develop_action(action, path, request_id, max_edge=max_edge, display=display)

    async def develop_patch(
        action: str, path: str | None = None, request_id: str | None = None,
        expected_token: str | None = None, params: dict[str, Any] | None = None,
        confirmed: bool | None = None,
        max_edge: int | None = None, display: bool | None = None,
    ) -> CallToolResult:
        return await develop_action(action, path, request_id, expected_token, params, confirmed,
                                    max_edge, display)

    develop_handler = develop_read if settings.level == Level.READ else develop_patch
    develop_handler.__annotations__["action"] = Literal[tuple(develop_actions)]
    server.add_tool(develop_handler, name="develop", description=(
        "Routing: Default: use snapshot then apply for a single global SDK edit, rather than "
        "direct XMP patching. Non-default: same-photo iterations belong in a workbench session; "
        "local adjustments use mask, not global params here.\n\n"
        "Read-only at every level: selection() reports current selected photos (max 100) and "
        "active sources (max 20), no inputs/allow-root required; configured roots redact outside "
        "or symlink paths. export_preview(path, max_edge=1024, display=false) renders current "
        "single selected photo via LrExportSession; explicit allow-root, no symlinks/hardlinks, "
        "max_edge integer 256..1280, JPEG <=512 KiB, xmp_applied=true. Default metadata-only; "
        "display=true adds image/base64 but text remains concise. Temporary exports are always "
        "cleaned; export_cleanup_failed discards output. Neither read changes the selection, "
        "catalog, original photo, or apply token. No Lightroom startup or GUI automation.\n\n"
        "Preconditions: status takes no photo inputs; snapshot(path) reads ONLY current "
        "selection, never searches/selects by path. result requires path and request_id. "
        "apply requires a single selected photo, path, request_id, expected_token and nonempty "
        f"params (at most {MAX_PLAN_ITEMS} of {len(ALL_PARAMETERS)} typed targets): "
        "111 finite numeric scalars (no bool), 4 flat curves, "
        "IncrementalTemperature/IncrementalTint strict integers -100..100 (not deltas), "
        "ConvertToGrayscale strict bool, LensProfileEnable/AutoLateralCA strict integers 0/1, "
        "CameraProfile verbatim 1..200 characters without edge whitespace/control characters. "
        "Absolute and relative WB cannot mix; changes pin the same-family companion and "
        "WhiteBalance=Custom without Kelvin conversion. "
        "Curves require human confirmation (confirmed=true) "
        "and derive ToneCurveName2012=Custom. "
        "First snapshot "
        "for the single-use 30s token; never synthesize it. Both MCP and independent bridge "
        "startup patch/full + allow-root gates must permit apply. No session is required. "
        "Same request_id with identical arguments is durably idempotent; different arguments "
        "cause request_id_conflict, not a new write.\n\n"
        "Failures: audit/persistence checks are fail-closed. stale_token, target_mismatch, "
        "protected_photo and readback_mismatch are real failures, not bridge_unavailable; "
        "bridge_unavailable means transport failure only. "
        "raw_vc_controller_write_blocked (may_have_written=false) rejects apply/work_apply only "
        "when creating a new RAW/DNG VC with nonempty actual controller writes, before any SDK "
        "side effects; it is not a readback timeout. Never automatically split a request to bypass "
        "this refusal. For unknown or may_have_written=true "
        "stop writes and query result with the same path and request_id before deciding; "
        "never replay, switch IDs or fall back to XMP automatically. Completion audit failure "
        "does not mean an already executed write was rolled back.\n\n"
        "Limits: writes target a virtual copy, may create/select a working copy and switch "
        "Develop; no-op need not create one. Does not launch Lightroom or click menus. "
        "This guard allows empty/same-value clones where the schema permits; existing owned "
        "is not proof of controller readiness. apply/work_apply readback may converge early "
        "within a 4s, at most 81-poll budget, not a fixed sleep or <=2s guarantee. "
        "SDK backup is not XMP; no restore action here. Token is not atomic CAS/ABA protection. "
        "SDK readback is NOT proof the original photo/file was written or GUI, history and "
        "preview were verified."
    ), annotations=ToolAnnotations(
        readOnlyHint=settings.level == Level.READ, destructiveHint=settings.level != Level.READ,
        idempotentHint=True, openWorldHint=False,
    ))

    mask_actions = MASK_READS + (() if settings.level == Level.READ else MASK_WRITES)

    def mask_arguments(action, options):
        if action not in mask_actions:
            raise ValueError("当前级别不允许此 mask action")
        # Gate before resolving/stat-ing a path, including the disabled XMP mode.
        if action in MASK_WRITES and (settings.level == Level.READ or not settings.allow_roots):
            raise ValueError("mask 写入需启动时指定 patch/full 和显式 --allow-root")
        values = {k: v for k, v in options.items() if v is not None}
        if "request_id" in values and not REQUEST_ID.fullmatch(values["request_id"]):
            raise ValueError("request_id 需要 1..80 位字母、数字、下划线或连字符")
        if action in {"create", "update"}:
            token = values.get("expected_token")
            try:
                # Lua tests whitespace as ASCII bytes; never normalize an opaque token.
                valid_token = (isinstance(token, str) and bool(token.strip(" \t\n\v\f\r"))
                               and not any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in token)
                               and 1 <= len(token.encode("utf-8")) <= 1024)
            except UnicodeError:
                valid_token = False
            if not valid_token:
                raise ValueError("mask expected_token 必须非空白、无控制符且为 1..1024 UTF-8 bytes")
            spec = ({"type": values.pop("mask_type")} if action == "create" else
                    {"correction_id": values.pop("correction_id")})
            if "name" in values:
                spec["name"] = values.pop("name")
            try:
                masks.validate_spec("mask_" + action, values["params"], spec)
            except Failure as exc:
                raise ValueError(exc.code) from None
            values["mask"] = spec
        if action == "xmp" and (
                values.get("confirm_xmp_mode") is not True
                or values.get("source_is_master") is not True
                or Path(values["path"]).suffix.lower() not in {".nef", ".cr3"}):
            raise ValueError("mask.xmp 仅允许明确确认 XMP 模式的 NEF/CR3 RAW 主片")
        if "path" in values:
            values["path"] = bridge_photo(values["path"])
            if action == "xmp" and Path(values["path"]).suffix.lower() not in {".nef", ".cr3"}:
                raise ValueError("mask.xmp 仅允许 NEF/CR3 RAW 主片")
        return values

    def checked_mask_result(action, values, outcome):
        """Check D3 identity plus D6 readback; an ordinary job is never a mask success."""
        context = {k: values[k] for k in ("path", "request_id") if k in values}
        uncertain = action in {"create", "update", "result"}
        if isinstance(outcome, dict):
            uncertain |= outcome.get("may_have_written") is True

        def require(valid, code="bridge_invalid_response"):
            if not valid:
                raise ValueError(code)

        def equal(left, right):
            # Lua has one number kind, but booleans must never compare equal to 0/1.
            if finite(left) and finite(right):
                return left == right
            if type(left) is not type(right):
                return False
            if isinstance(left, dict):
                return left.keys() == right.keys() and all(equal(left[k], right[k]) for k in left)
            if isinstance(left, list):
                return len(left) == len(right) and all(
                    equal(a, b) for a, b in zip(left, right, strict=True))
            return left == right

        try:
            require(isinstance(outcome, dict) and type(outcome.get("ok")) is bool)
            # Only the versioned capabilities extension is a worker wire field;
            # the top-level boundary/host flag are a local MCP projection.
            require(not {"boundary_v2", "host_verified"} & outcome.keys())
            if "capabilities" in outcome:
                masks.validate_capabilities(outcome["capabilities"])
            require(isinstance(outcome.get("code"), str) and len(outcome["code"]) <= 80
                    and re.fullmatch(r"[a-z][a-z0-9_]*", outcome["code"]))
            require((outcome["code"] == "ok") is outcome["ok"])
            primitive = "snapshot" if action == "inspect" else (
                "apply" if action in {"create", "update"} else "result")
            if (not outcome["ok"] or "observed_result" in outcome
                    or outcome.get("durable") is False):
                # SDK exception/message/opaque observations are not public error diagnostics.
                cleaned = {k: v for k, v in outcome.items() if k in {
                    "ok", "code", "path", "request_id", "may_have_written", "durable",
                    "backup_path", "observed_result", "snapshot", "source"}}
                checked = checked_bridge_result(
                    primitive, values, cleaned, bind_nested_identity=False,
                )
                require(
                    checked["code"] not in {"bridge_invalid_response", "bridge_target_mismatch"},
                    checked["code"],
                )
                if (outcome["code"] in UNCERTAIN_ERRORS
                        or "observed_result" in outcome or outcome.get("durable") is False):
                    checked["may_have_written"] = uncertain
                bound = "path" in outcome and isinstance(outcome.get("request_id"), str)
                if (bound and "observed_result" not in outcome
                        and outcome.get("durable") is not False):
                    diagnostics = {k: outcome[k] for k in ("mask", "capabilities") if k in outcome}
                    if diagnostics:
                        worker_error = {k: checked[k] for k in (
                            "ok", "code", "may_have_written", "backup_path") if k in checked}
                        masks.validate_error({**worker_error, **diagnostics})
                        progress = diagnostics.get("mask", {})
                        if action == "create" and progress:
                            require(progress["type"] == values["mask"]["type"])
                        if action == "update" and progress:
                            require(progress["type"] == "existing")
                            require("correction_id" not in progress or progress["correction_id"]
                                    == values["mask"]["correction_id"], "bridge_target_mismatch")
                    checked.update(diagnostics)
                return checked

            written = action in {"create", "update"} or (
                action == "result" and "mask" in outcome)
            if written:
                require(outcome.get("changed") is True and isinstance(outcome.get("mask"), dict))
            else:
                require("changed" not in outcome and "mask" not in outcome)
                require({"capabilities", "masks"} <= outcome.keys())
            # Use result rather than apply for Local writes: D3 apply checks GLOBAL params.
            checked = checked_bridge_result(
                "result" if written or action == "result" else "snapshot", values, outcome,
                success_fields={"mask", "evidence"} if written else frozenset(),
                snapshot_fields=frozenset() if written else {"capabilities", "masks"},
                bind_nested_identity=False,
            )
            require(checked.get("ok") is True, checked.get("code", "bridge_invalid_response"))
            snap = outcome["snapshot"]
            if not written:
                masks.validate_success(
                    {"action": "mask_snapshot", "path": values["path"],
                     "instance_id": snap["instance_id"]},
                    {k: outcome[k] for k in ("ok", "code", "snapshot", "capabilities", "masks")},
                )
            else:
                # validate_success(write_job, ...) needs the bridge-owned durable baseline.
                # Never manufacture one from a final snapshot. Check the public evidence here;
                # the bridge alone compares full before/after settings and existing groups.
                projection = outcome["mask"]
                require(projection.keys() == {"correction_id", "type", "creation", "adjustment",
                                              "geometry_ready", "panel_verified",
                                              "coverage_verified"})
                require(projection["adjustment"] == "verified"
                        and projection["geometry_ready"] is True
                        and projection["panel_verified"] is False
                        and projection["coverage_verified"] is False)
                creation = projection["creation"] == "verified"
                require(projection["creation"] in ("verified", "not_requested"))
                # These are the Lua contract's Mask/Image producers, not a host support table.
                require(projection["type"] in (
                    "subject", "sky", "background", "objects", "people", "landscape",
                ) if creation else projection["type"] == "existing")
                require(action == "result" or creation is (action == "create"))
                groups = snap["settings"].get("MaskGroupBasedCorrections")
                require(isinstance(groups, list) and bool(groups))
                rows = masks.summary(snap["settings"])
                require(len(rows) == len(groups))  # Reject ambiguous/missing correction IDs.
                matches = [row for row in rows if row["correction_id"]
                           == projection["correction_id"]]
                require(len(matches) == 1 and matches[0]["geometry_ready"] is True)
                actual = matches[0]
                masks.validate_spec("mask_update", actual["params"],
                                    {"correction_id": projection["correction_id"]})
                if action != "result":
                    spec = values["mask"]
                    require(projection["type"] == spec["type"] if creation else
                            projection["correction_id"] == spec["correction_id"])
                    require(all(finite(actual["params"].get(k))
                                and abs(actual["params"][k] - v) <= 1e-6
                                for k, v in values["params"].items()))
                    require("name" not in spec or actual["name"] == spec["name"])
                # Bind explicit evidence identities, not similarly named keys in SDK settings.
                source, evidence = outcome["source"], outcome["evidence"]
                require(isinstance(evidence, dict)
                        and evidence.keys() == {"master", "write_targets"})
                master = evidence["master"]
                require(isinstance(master, dict) and master.keys() == {
                    "catalog_id", "photo_id", "path", "before", "after"})
                require(isinstance(master["photo_id"], str) and bool(master["photo_id"])
                        and master["catalog_id"] == snap["catalog_id"] == source["catalog_id"]
                        and master["photo_id"] != snap["photo_id"], "bridge_target_mismatch")
                try:
                    require(bridge_photo(master["path"]) == values["path"])
                except (ValueError, TypeError, OSError):
                    raise ValueError("bridge_target_mismatch") from None
                require(isinstance(master["before"], dict) and isinstance(master["after"], dict)
                        and equal(master["before"], master["after"]))
                if source["photo_id"] == master["photo_id"]:
                    # For a master-origin create the public evidence is also a real baseline.
                    # Never use it as a baseline for a reused/source virtual copy.
                    ignored = {"MaskGroupBasedCorrections", "HasSettings", "UUID"}
                    require(equal(
                        {k: v for k, v in master["before"].items() if k not in ignored},
                        {k: v for k, v in snap["settings"].items() if k not in ignored},
                    ))
                if not creation:
                    require(source["photo_id"] == snap["photo_id"], "bridge_target_mismatch")
                require(isinstance(evidence["write_targets"], list))
                actual_targets = []
                for target in evidence["write_targets"]:
                    require(isinstance(target, dict) and target.keys() == {
                        "photo_id", "is_virtual_copy", "operation", "key"})
                    require(target["photo_id"] == snap["photo_id"]
                            and target["is_virtual_copy"] is True, "bridge_target_mismatch")
                    actual_targets.append((target["operation"], target["key"]))
                created = [("createNewMask", projection["type"])] if creation else []
                attached = [("applyDevelopSettings", "MaskGroupBasedCorrections")]
                require(actual_targets in (created, created + attached))
            return {**outcome, "snapshot": checked["snapshot"]}
        except (Failure, ValueError, TypeError, KeyError, OSError,
                OverflowError, RecursionError) as exc:
            code = ("bridge_target_mismatch" if str(exc) == "bridge_target_mismatch"
                    else "bridge_invalid_response")
            return {"ok": False, "code": code, **context, "may_have_written": uncertain}

    async def mask_action(action, **options):
        values = await anyio.to_thread.run_sync(partial(mask_arguments, action, options))
        if action == "guide":
            outcome = {
                "ok": True, "code": "ok", "mode": "manual_guide",
                "catalog_applied": False, "file_written": False,
                "panel_verified": False, "coverage_verified": False,
                "steps": [
                    "由用户在 Lightroom 中确认目标照片，优先创建并选中工作虚拟副本。",
                    "由用户进入修改照片模块，打开蒙版面板，选择需要的蒙版类型。"
                    "可用类型以当前宿主实际显示为准，不从版本号推断 AI 支持。",
                    "等待几何生成；由用户检查叠加覆盖范围，必要时手动增减选区并命名。",
                    "在该蒙版内手动调整局部参数。MCP Local 数值是 SDK 原生存储单位，"
                    "不能直接当作 UI 滑块刻度。",
                    "由用户核对蒙版面板、覆盖区域与预览；需要 SDK 检查时调用 mask.inspect，"
                    "对结果未知的已有请求只用原 request_id 查询 mask.result，勿重复创建。",
                ],
                "message": "仅提供文字步骤；未调用 Computer Use、AppleScript、网络或 LR/UI。",
            }
        elif action == "xmp":
            outcome = {
                "ok": False, "code": "xmp_mask_generation_unavailable", "path": values["path"],
                "catalog_applied": False, "file_written": False, "may_have_written": False,
                "reason": "此模式目前不能合成蒙版：缺少完整且已验证的几何模板，"
                          "不能合成 AI 几何或自动改写文件。",
                "message": "File write is not Catalog application. 未写文件、未应用 Catalog、"
                           "未调用旧 xmp.patch、D4 或 reread；无法接受此限制时请阶段性阻塞任务，"
                           "或由用户主动选择 mask.guide 手动操作。",
            }
        else:
            # Exactly one call; bridge owns durable IDs/tokens. Never retry, select or fall back.
            bridge_action = "result" if action == "result" else (
                "mask_snapshot" if action == "inspect" else "mask_" + action)
            outcome = await call_bridge(bridge_action, values)
            outcome = await anyio.to_thread.run_sync(
                partial(checked_mask_result, action, values, outcome),
            )
        # Enrich only after strict worker/result validation. Do not persist this MCP
        # projection or reinterpret legacy missing capabilities as API absence.
        outcome = masks.public_result(outcome)
        return CallToolResult(
            isError=outcome["ok"] is not True, structuredContent=outcome,
            content=[TextContent(type="text", text=json.dumps(outcome, ensure_ascii=False))],
        )

    async def mask_read(
        action: str, path: str | None = None, request_id: str | None = None,
    ) -> CallToolResult:
        return await mask_action(action, path=path, request_id=request_id)

    async def mask_patch(
        action: str, path: str | None = None, request_id: str | None = None,
        expected_token: str | None = None, params: dict[str, Any] | None = None,
        mask_type: str | None = None, correction_id: str | None = None, name: str | None = None,
        confirm_xmp_mode: bool | None = None, source_is_master: bool | None = None,
    ) -> CallToolResult:
        return await mask_action(
            action, path=path, request_id=request_id, expected_token=expected_token, params=params,
            mask_type=mask_type, correction_id=correction_id, name=name,
            confirm_xmp_mode=confirm_xmp_mode, source_is_master=source_is_master,
        )

    mask_handler = mask_read if settings.level == Level.READ else mask_patch
    mask_handler.__annotations__["action"] = Literal[tuple(mask_actions)]
    server.add_tool(mask_handler, name="mask", description=(
        "Routing: Default: native SDK masks via inspect then create/update. "
        "Non-default: xmp is an explicit restricted mode, guide is human-selected text guidance; "
        "never automatically fall back to XMP or GUI. Global edits use develop/workbench.\n\n"
        "Preconditions: inspect(path) reads the current selection without changing photo/module; "
        "result(path, request_id) accepts mask jobs only; guide() returns manual text, "
        "no UI/network. No session or dry_run; create/update require both MCP and bridge "
        "startup patch/full + allow-root, a single-use 30s expected_token from inspect and "
        "durably idempotent request_id (identical arguments only): "
        "create(path, request_id, expected_token, params, mask_type, name?) "
        "creates ONE native mask and attaches Local adjustments in one MCP call; "
        "update replaces mask_type with correction_id. 16 Local finite absolute targets use native "
        "SDK storage units, NOT UI scaling or global sliders. "
        "Name is 1..128 UTF-8 bytes, no controls. "
        "D3 expected_token is opaque, nonblank, control-free and 1..1024 UTF-8 bytes; "
        "native-mask-md5-v1 is design-only, not a compatible token. "
        "create/update writes require Lightroom already in Develop; "
        "never switch modules automatically. "
        "Writes affect only virtual copies and may create/select a working copy. "
        "Both create on an existing virtual copy and all update operations require ownership "
        "durably confirmed as owned in the current bridge/executor generation "
        "(server epoch + plugin instance). "
        "xmp requires MCP startup patch/full + allow-root, an allowed NEF/CR3 master path, "
        "confirm_xmp_mode=true and source_is_master=true; this local refusal branch needs "
        "no bridge connection/permission, token or Develop module.\n\n"
        "Failures: audit and ownership checks are fail-closed. protected_photo, stale_token, "
        "target_mismatch, mask_geometry_pending and mask_readback_mismatch are real failures. "
        "bridge_unavailable means transport failure only. After readback failure or restart, "
        "fresh inspect cannot grant or regrant ownership. "
        "Ownership loss requires manual review; no automatic retry or fallback. "
        "For unknown or may_have_written=true, stop writes and only query result with the same "
        "request_id and path before deciding, never replay/change IDs. Failed writes may have "
        "created a copy/mask; completion audit failure is not rollback.\n\n"
        "Limits: writes only MaskGroupBasedCorrections; API presence is not host verification "
        "or AI support; no version-based guessing. Readback verifies correction/Local values "
        "and geometry, NOT panel/coverage/history/preview. Successful create currently requires "
        "AI Mask/Image geometry; enumerated non-AI types are not proof of supported geometry. "
        "boundary_v2 is informational, with 12 types, geometry/range, Add/Subtract/Intersect "
        "and LocalGrain: host_verified=false and fallback_handoff={target: "
        "lightroom_manual_refinement, guide: mask.guide, auto_execute: false, reason: ...}. "
        "support_state distinguishes api_missing, host_unverified and not_expressed; "
        "legacy unsupported means missing API only, not host type incompatibility. "
        "Geometry/range arguments, boolean composition and LocalGrain remain outside the "
        "write contract. No new write permission; 16 Local parameters remain unchanged. "
        "Missing legacy boundaries are filled conservatively, never inferred from LR version. "
        "D6 real-host T7 remains locked. "
        "xmp(path, confirm_xmp_mode=true, source_is_master=true) requires NEF/CR3 RAW and returns "
        "xmp_mask_generation_unavailable: no complete geometry template, "
        "no synthesized AI geometry, "
        "no file write or D4/reread. File write is not Catalog application."
    ), annotations=ToolAnnotations(
        readOnlyHint=settings.level == Level.READ, destructiveHint=settings.level != Level.READ,
        idempotentHint=True, openWorldHint=False,
    ))

    workbench_actions = (WORKBENCH_READS if settings.level == Level.READ else
                         ("start", "inspect", "edit", "version", "candidate", "replay",
                          "resolve_inspect", "resolve", "archive_plan", *WORKBENCH_READS))

    def workbench_arguments(action, path, options):
        # Selection is a side effect too. Gate BEFORE even stat/is_symlink/resolve.
        if action not in workbench_actions:
            raise ValueError("当前级别不允许此 workbench action")
        if action in WORKBENCH_WRITES and (
                settings.level == Level.READ or not settings.allow_roots):
            raise ValueError("workbench 写入/选择需启动时指定 patch/full 和显式 --allow-root")
        body = {"action": "workbench", "operation": action, "path": path,
                **{k: v for k, v in options.items() if v is not None}}
        try:
            validate_request(body)
        except Failure as exc:
            raise ValueError(exc.code) from None
        body["path"] = bridge_photo(path)
        return {k: v for k, v in body.items() if k != "action"}

    def checked_workbench_result(values, outcome):
        """Independently check public D5 projections, not bridge storage or ownership by name."""
        operation = values["operation"]
        context = {k: values[k] for k in ("path", "request_id") if k in values}
        # inspect can select a copy; an unknown response cannot prove even that side effect
        # absent. Offline reads may describe historical writes. Never advertise a safe retry.
        uncertain = operation in WORKBENCH_WRITES or operation in WORKBENCH_READS
        if isinstance(outcome, dict):
            uncertain |= outcome.get("may_have_written") is True

        def require(valid, code="bridge_invalid_response"):
            if not valid:
                raise ValueError(code)

        def fields(value, required, optional=frozenset()):
            require(isinstance(value, dict) and required <= value.keys()
                    and value.keys() <= required | optional)

        def text(value, limit=4096, empty=False):
            return (isinstance(value, str) and (empty or bool(value))
                    and len(value) <= limit and "\x00" not in value)

        def identifier(value, pattern=WORKFLOW_ID):
            require(isinstance(value, str) and pattern.fullmatch(value), "bridge_target_mismatch")

        def equal(left, right):
            return json.dumps(left, sort_keys=True, ensure_ascii=False, allow_nan=False) == (
                json.dumps(right, sort_keys=True, ensure_ascii=False, allow_nan=False))

        def bound_path(path):
            require(text(path), "bridge_target_mismatch")
            try:
                require(bridge_photo(path) == values["path"], "bridge_target_mismatch")
            except (OSError, ValueError, TypeError):
                raise ValueError("bridge_target_mismatch") from None

        def json_value(value):
            # SDK settings, master before/after and diff values are opaque JSON.
            # Field names inside them do not identify bridge photos, paths or jobs.
            stack, count = [(value, 0)], 0
            while stack:
                item, depth = stack.pop()
                count += 1
                require(depth <= STORAGE_DEPTH and count <= MAX_STORED)
                if isinstance(item, dict):
                    require(all(isinstance(k, str) for k in item))
                    stack.extend((v, depth + 1) for v in item.values())
                elif isinstance(item, list):
                    stack.extend((v, depth + 1) for v in item)
                else:
                    require(item is None or type(item) in (str, bool) or finite(item))
            require(len(json.dumps(value, ensure_ascii=False, allow_nan=False,
                                   separators=(",", ":")).encode("utf-8")) <= MAX_STORED)

        catalogs = set()

        def target(value):
            fields(value, {"catalog_id", "photo_id", "path"})
            require(text(value["catalog_id"]) and text(value["photo_id"]))
            bound_path(value["path"])
            catalogs.add(value["catalog_id"])
            require(len(catalogs) == 1, "bridge_target_mismatch")

        metadata_keys = {"session_id", "candidate_id", "version", "kind", "immutable", "operation"}

        def metadata(value, *, sid=None, cid=None, version=None, inspection=False):
            fields(value, metadata_keys)
            for key, expected in (("session_id", sid), ("candidate_id", cid)):
                identifier(value[key])
                require(expected is None or value[key] == expected, "bridge_target_mismatch")
            require(type(value["version"]) is int and 0 <= value["version"] <= 999999)
            require(version is None or value["version"] == version, "bridge_target_mismatch")
            require(value["kind"] in ("working", "episode") and type(value["immutable"]) is bool)
            op = value["operation"]
            require(isinstance(op, str) and op in WORKBENCH_MUTATIONS | (
                {"inspect"} if inspection else set()))
            require(value["kind"] != "episode" or value["immutable"])
            if op in {"start", "candidate", "replay"}:
                require(value["version"] == 0)
                require(value["immutable"] is (value["kind"] == "episode"))
            if op == "start":
                require(value["candidate_id"] == "main", "bridge_target_mismatch")
            if op == "replay":
                require(value["kind"] == "working" and not value["immutable"])
            if op in {"edit", "version"}:
                require(value["version"] > 0)
                require(value["immutable"] is (op == "version" or value["kind"] == "episode"))
            return value

        def entry(value, *, cid, version=None):
            fields(value, metadata_keys | {"target", "request_id"})
            metadata({k: value[k] for k in metadata_keys}, sid=values["session_id"],
                     cid=cid, version=version)
            identifier(value["request_id"], REQUEST_ID)
            target(value["target"])
            return value

        try:
            require(isinstance(outcome, dict) and type(outcome.get("ok")) is bool)
            require(text(outcome.get("code"), 80)
                    and re.fullmatch(r"[a-z][a-z0-9_]*", outcome["code"]))
            require((outcome["code"] == "ok") is outcome["ok"])
            # An unpersisted observation is never a success, nor safe data to disclose.
            if (not outcome["ok"] or "observed_result" in outcome
                    or outcome.get("durable") is False):
                primitive = ("result" if operation in WORKBENCH_READS else
                             "apply" if operation in WORKBENCH_MUTATIONS | {"resolve"}
                             else "snapshot")
                if (operation in {"archive_plan", "archives"}
                        or {"archive", "archives"} & outcome.keys()):
                    # Error envelopes cannot carry successful archive projections or SDK proof.
                    # Validate BEFORE the legacy error projection can discard contradictory data.
                    require(outcome["ok"] is False)
                    fields(outcome, {"ok", "code", "may_have_written"}, {
                        "path", "request_id", "durable", "observed_result"})
                    json_value(outcome)
                if operation in RESOLUTION_ACTIONS:
                    fields(outcome, {"ok", "code", "may_have_written"}, {
                        "path", "request_id", "durable", "observed_result"} | (
                        {"resolution"} if outcome["ok"] else set()) | (
                        {"readback_mismatches"} if operation == "resolve_inspect" else set()))
                if "workbench" in outcome:
                    projection = metadata(
                        outcome["workbench"], sid=values.get("session_id"),
                        cid="main" if operation == "start" else values.get("candidate_id"),
                        version=values.get("version"), inspection=True,
                    )
                    require(operation == "result" or projection["operation"] == operation,
                            "bridge_target_mismatch")
                # Only the old checked envelope/diagnostics survive. Projection/evidence do not.
                cleaned = {k: v for k, v in outcome.items() if k in {
                    "ok", "code", "path", "request_id", "may_have_written", "durable",
                    "backup_path", "readback_mismatches", "observed_result", "snapshot", "source"}}
                if operation in {"get", "diff", "archives"}:
                    require("request_id" not in outcome, "bridge_target_mismatch")
                if outcome["ok"]:
                    # get/diff have no job ID. Lower their undurable success to an error before
                    # checking the primitive envelope, without inventing a job identity.
                    cleaned.update(ok=False, code="unknown_outcome")
                result = checked_bridge_result(
                    primitive, values, cleaned, bind_nested_identity=False,
                )
                if result["code"] in {"bridge_invalid_response", "bridge_target_mismatch"}:
                    require(False, result["code"])
                if (outcome["code"] in UNCERTAIN_ERRORS
                        or "observed_result" in outcome or outcome.get("durable") is False):
                    result["may_have_written"] = uncertain
                return result

            json_value(outcome)
            bound_path(outcome.get("path"))
            if (operation in {"archive_plan", "archives"}
                    or {"archive", "archives"} & outcome.keys()):
                # Pure public-contract validation, never a parent lookup or second local store.
                snapshot_archive.validate_response(values, outcome)
                records = outcome["archives"] if operation == "archives" else [outcome["archive"]]
                for record in records:
                    target(record["target"])
                return outcome
            if "resolution" in outcome or operation == "resolve":
                fields(outcome, {"ok", "code", "path", "request_id", "resolution"})
                require(operation in {"resolve", "result"})
                require(outcome["request_id"] == values["request_id"], "bridge_target_mismatch")
                value = outcome["resolution"]
                fields(value, {"session_id", "candidate_id", "failed_request_id",
                    "source_entry_request_id", "master_reference_request_id",
                    "source_probe_request_id", "master_probe_request_id", "disposition",
                    "confirmed_by", "note", "resolved_at", "original_code",
                    "original_may_have_written", "catalog_write_performed", "ownership_granted"})
                identifier(value["session_id"])
                identifier(value["candidate_id"])
                for key in ("failed_request_id", "source_entry_request_id",
                            "master_reference_request_id", "source_probe_request_id",
                            "master_probe_request_id"):
                    identifier(value[key], REQUEST_ID)
                require(len({outcome["request_id"], value["failed_request_id"],
                             value["source_probe_request_id"],
                             value["master_probe_request_id"]}) == 4)
                require(value["disposition"] == "baseline_verified"
                        and value["original_may_have_written"] is True
                        and value["catalog_write_performed"] is False
                        and value["ownership_granted"] is False
                        and value["original_code"] in WORKER_ERRORS
                        and confirmation_text(value["confirmed_by"], 128)
                        and confirmation_text(value["note"], 2000, multiline=True)
                        and text(value["resolved_at"])
                        and datetime.fromisoformat(value["resolved_at"]).tzinfo == UTC)
                if operation == "resolve":
                    require(all(equal(value[k], values[k]) for k in (
                        "session_id", "failed_request_id", "source_probe_request_id",
                        "master_probe_request_id", "disposition", "confirmed_by", "note")),
                        "bridge_target_mismatch")
                return outcome
            if "resolve_probe" in outcome or operation == "resolve_inspect":
                fields(outcome, {"ok", "code", "path", "request_id", "snapshot", "resolve_probe"})
                require(operation in {"resolve_inspect", "result"})
                value = outcome["resolve_probe"]
                fields(value, {"session_id", "failed_request_id", "scope",
                               "source_entry_request_id", "master_reference_request_id"},
                       {"master_probe_request_id"})
                require(value["scope"] in ("master", "source")
                        and ("master_probe_request_id" in value) is (value["scope"] == "source"))
                identifier(value["session_id"])
                for key in ("failed_request_id", "source_entry_request_id",
                            "master_reference_request_id",
                            *(("master_probe_request_id",) if value["scope"] == "source" else ())):
                    identifier(value[key], REQUEST_ID)
                if operation == "resolve_inspect":
                    require(all(value[k] == values[k] for k in (
                        "session_id", "failed_request_id", "scope")), "bridge_target_mismatch")
                    if value["scope"] == "source":
                        require(value["master_probe_request_id"]
                                == values["master_probe_request_id"], "bridge_target_mismatch")
                payload = {k: v for k, v in outcome.items() if k != "resolve_probe"}
                checked = checked_bridge_result("result" if operation == "result" else "snapshot",
                                                values, payload, bind_nested_identity=False)
                require(checked.get("ok") is True, checked.get("code", "bridge_invalid_response"))
                require(outcome["snapshot"]["is_virtual_copy"] is (value["scope"] == "source"))
                return outcome
            if operation == "get":
                fields(outcome, {"ok", "code", "path", "session"})
                session = outcome["session"]
                fields(session, {"session_id", "mode", "source", "blocked", "pending",
                                 "status", "candidates", "resolutions"})
                identifier(session["session_id"])
                require(session["session_id"] == values["session_id"], "bridge_target_mismatch")
                require(session["mode"] in (None, "working", "episode"))
                require(type(session["blocked"]) is bool and isinstance(session["pending"], list)
                        and isinstance(session["candidates"], dict))
                if session["mode"] is None:
                    require(session["source"] is None and not session["candidates"]
                            and session["blocked"])
                else:
                    target(session["source"])
                    require("main" in session["candidates"])
                pending_ids = set()
                active = False
                for pending in session["pending"]:
                    fields(pending, {"request_id", "operation", "state", "code",
                                     "may_have_written"})
                    identifier(pending["request_id"], REQUEST_ID)
                    require(pending["request_id"] not in pending_ids)
                    pending_ids.add(pending["request_id"])
                    require(isinstance(pending["operation"], str)
                            and pending["operation"] in WORKBENCH_MUTATIONS)
                    require(pending["state"] in ("queued", "claimed", "unknown", "done", "expired")
                            and text(pending["code"], 80)
                            and re.fullmatch(r"[a-z][a-z0-9_]*", pending["code"])
                            and pending["code"] in KNOWN_ERRORS
                            and type(pending["may_have_written"]) is bool)
                    active |= pending["state"] in {"queued", "claimed"}
                    if pending["state"] in {"claimed", "unknown", "done", "expired"}:
                        require(pending["may_have_written"])
                require(session["blocked"] is bool(pending_ids))
                require(session["status"] == ("pending" if active else "blocked" if pending_ids
                                              else "ready"))
                require(isinstance(session["resolutions"], list))
                resolved_ids, receipt_ids = set(), set()
                for item in session["resolutions"]:
                    fields(item, {"request_id", "failed_request_id", "candidate_id", "confirmed_by",
                                  "resolved_at"})
                    identifier(item["request_id"], REQUEST_ID)
                    identifier(item["failed_request_id"], REQUEST_ID)
                    identifier(item["candidate_id"])
                    require(item["request_id"] != item["failed_request_id"]
                            and item["request_id"] not in receipt_ids
                            and item["failed_request_id"] not in resolved_ids | pending_ids
                            and item["candidate_id"] in session["candidates"]
                            and session["candidates"][item["candidate_id"]]["kind"] == "working"
                            and confirmation_text(item["confirmed_by"], 128)
                            and text(item["resolved_at"])
                            and datetime.fromisoformat(item["resolved_at"]).tzinfo == UTC)
                    receipt_ids.add(item["request_id"])
                    resolved_ids.add(item["failed_request_id"])
                require(not receipt_ids & (resolved_ids | pending_ids))
                jobs, photos = {}, {}
                for cid, candidate in session["candidates"].items():
                    identifier(cid)
                    fields(candidate, {"kind", "head", "versions"})
                    require(candidate["kind"] in ("working", "episode")
                            and isinstance(candidate["versions"], list))
                    require(candidate["kind"] == "working" or session["mode"] == "episode")
                    if cid == "main":
                        require(candidate["kind"] == session["mode"])
                    head = entry(candidate["head"], cid=cid)
                    require(head["immutable"] is (candidate["kind"] == "episode"))
                    versions = set()
                    for item in [head, *candidate["versions"]]:
                        entry(item, cid=cid)
                        require(item["kind"] == candidate["kind"])
                        rid = item["request_id"]
                        require(rid not in pending_ids | receipt_ids | resolved_ids
                                and (rid not in jobs or equal(jobs[rid], item)))
                        jobs[rid] = item
                        pid = item["target"]["photo_id"]
                        require(pid != session["source"]["photo_id"], "bridge_target_mismatch")
                        require(pid not in photos or photos[pid] == (cid, item["version"]),
                                "bridge_target_mismatch")
                        photos[pid] = (cid, item["version"])
                    for item in candidate["versions"]:
                        require(item["immutable"] and item["version"] not in versions)
                        versions.add(item["version"])
                        if candidate["kind"] == "episode":
                            require(item["version"] <= head["version"])
                            if item["version"] == head["version"]:
                                require(equal(item, head), "bridge_target_mismatch")
                        else:
                            require(item["version"] != head["version"])
                    if candidate["kind"] == "episode":
                        require(versions == set(range(head["version"] + 1)))
                return outcome

            if operation == "diff":
                fields(outcome, {"ok", "code", "path", "session_id", "left", "right",
                                 "differences"})
                require(outcome["session_id"] == values["session_id"], "bridge_target_mismatch")
                for side in ("left", "right"):
                    item = entry(outcome[side], cid=values[f"{side}_candidate_id"],
                                 version=values[f"{side}_version"])
                    require(item["immutable"])
                same_entry = (values["left_candidate_id"], values["left_version"]) == (
                    values["right_candidate_id"], values["right_version"])
                if not same_entry:
                    require(outcome["left"]["request_id"] != outcome["right"]["request_id"]
                            and outcome["left"]["target"]["photo_id"] != (
                                outcome["right"]["target"]["photo_id"]), "bridge_target_mismatch")
                require(isinstance(outcome["differences"], list))
                pointers = set()
                for difference in outcome["differences"]:
                    fields(difference, {"path", "left_exists", "right_exists"}, {"left", "right"})
                    pointer = difference["path"]
                    # These paths are RFC 6901 pointers, NOT filesystem paths.
                    require(text(pointer, MAX_STORED, empty=True)
                            and (pointer == "" or pointer.startswith("/"))
                            and re.search(r"~(?![01])", pointer) is None
                            and pointer not in pointers)
                    pointers.add(pointer)
                    for side in ("left", "right"):
                        require(type(difference[f"{side}_exists"]) is bool
                                and difference[f"{side}_exists"] is (side in difference))
                    # json_value(outcome) already checked the opaque values. A pointer
                    # ending in /photo_id or /path gives them no protocol identity semantics.
                    require(difference["left_exists"] or difference["right_exists"])
                    if difference["left_exists"] and difference["right_exists"]:
                        require(not equal(difference["left"], difference["right"]))
                if same_entry:
                    require(equal(outcome["left"], outcome["right"]) and not pointers)
                return outcome

            projection = metadata(
                outcome.get("workbench"), sid=values.get("session_id"),
                cid="main" if operation == "start" else values.get("candidate_id"),
                version=values.get("version"), inspection=True,
            )
            op = projection["operation"]
            require(operation == "result" or op == operation, "bridge_target_mismatch")
            if operation == "start":
                require(projection["kind"] == values["mode"])
            if operation == "inspect" and "version" in values:
                require(projection["immutable"])
            primitive = ("snapshot" if op == "inspect" else
                         "apply" if operation == "edit" else "result")
            payload = {k: v for k, v in outcome.items() if k != "workbench"}
            checked = checked_bridge_result(
                primitive, values, payload, success_fields={"evidence"}, bind_nested_identity=False,
            )
            require(checked.get("ok") is True, checked.get("code", "bridge_invalid_response"))
            snap = outcome["snapshot"]
            require(snap["is_virtual_copy"] is True)
            # Names corroborate the returned projection, never grant write ownership.
            suffix = "protected" if projection["immutable"] else "work"
            named_version = projection["version"] if projection["immutable"] else 0
            require(snap["copy_name"] == (
                f"PLNT|{projection['session_id']}|{projection['candidate_id']}|"
                f"v{named_version:06d}|{suffix}"), "bridge_target_mismatch")
            require(not projection["immutable"] or projection["kind"] == "episode"
                    or projection["version"] > 0)
            target({k: snap[k] for k in ("catalog_id", "photo_id", "path")})
            if op == "inspect":
                require("changed" not in outcome)
            else:
                require(type(outcome.get("changed")) is bool)
                require(outcome["changed"] or op == "edit" and projection["kind"] == "working")
            if outcome.get("changed") is True:
                source = outcome["source"]
                target(source)
                continuing = op == "edit" and projection["kind"] == "working"
                require((source["photo_id"] == snap["photo_id"]) is continuing,
                        "bridge_target_mismatch")
                evidence = outcome["evidence"]
                fields(evidence, {"master", "write_targets"})
                master = evidence["master"]
                fields(master, {"catalog_id", "photo_id", "path", "before", "after"})
                target({k: master[k] for k in ("catalog_id", "photo_id", "path")})
                require(master["photo_id"] != snap["photo_id"], "bridge_target_mismatch")
                if op != "start":
                    require(master["photo_id"] != source["photo_id"], "bridge_target_mismatch")
                require(isinstance(master["before"], dict) and isinstance(master["after"], dict)
                        and equal(master["before"], master["after"]))
                targets = evidence["write_targets"]
                require(isinstance(targets, list))
                # The bridge owns controller order; curves remain an unordered prefix.
                _, ordered = mutation_targets(
                    dict.fromkeys(SDK_NAMES.values()), {"mode": "version"})
                controller_keys = {key for method, key in ordered if method == "setValue"}
                actual = []
                for setter in targets:
                    fields(setter, {"photo_id", "is_virtual_copy", "operation", "key"})
                    require(setter["photo_id"] == snap["photo_id"]
                            and setter["is_virtual_copy"] is True, "bridge_target_mismatch")
                    require(isinstance(setter["key"], str))
                    require((setter["operation"] == "setValue"
                             and setter["key"] in controller_keys)
                            or (setter["operation"] == "applyDevelopSettings"
                                and setter["key"] in CURVES | {CURVE_NAME, CURVE_ENABLE})
                            or (setter["operation"] == "setRawMetadata"
                                and setter["key"] == "copyName"))
                    actual.append((setter["operation"], setter["key"]))
                curve_calls = [item for item in actual if item[0] == "applyDevelopSettings"]
                require(len(set(curve_calls)) == len(curve_calls)
                        and actual[:len(curve_calls)] == curve_calls
                        and actual[len(curve_calls):] == [
                            item for item in ordered if item in actual])
                if curve_calls:
                    curve_keys = {key for _, key in curve_calls}
                    require(CURVE_NAME in curve_keys and bool(curve_keys & CURVES)
                            and snap["settings"].get(CURVE_NAME) == "Custom"
                            and (CURVE_ENABLE not in curve_keys
                                 or snap["settings"].get(CURVE_ENABLE) is True)
                            and all(current_value_valid(k, snap["settings"].get(k))
                                    for k in curve_keys & CURVES))
                written_keys = {key for method, key in actual if method == "setValue"}
                require(sum(bool(family & written_keys) for family in WB_FAMILIES) <= 1)
                for family in WB_FAMILIES:
                    if family & written_keys:
                        # Either WB family pins its companion, preserving a fractional baseline.
                        require(family <= written_keys
                                and family <= {SDK_NAMES[k] for k in snap["params"]}
                                and snap["settings"].get("WhiteBalance") == "Custom")
                require((("setRawMetadata", "copyName") in actual) is projection["immutable"])
                if op != "edit":
                    require(all(item[0] == "setRawMetadata" for item in actual))
                if continuing:
                    require(bool(actual))
                if operation == "edit":
                    permitted = {SDK_NAMES[k] for k in values["params"]}
                    for family in WB_FAMILIES:
                        if permitted & family:
                            permitted |= family
                    if permitted & CURVES:
                        permitted.update({CURVE_NAME, CURVE_ENABLE})
                    require(all(key in permitted for method, key in actual
                                if method in {"setValue", "applyDevelopSettings"}))
            return {**outcome, "snapshot": checked["snapshot"]}
        except (Failure, ValueError, TypeError, KeyError, OSError, OverflowError,
                RecursionError) as exc:
            error = exc.code if isinstance(exc, Failure) else str(exc)
            code = ("bridge_target_mismatch" if error in {
                "bridge_target_mismatch", "target_mismatch"}
                    else "bridge_invalid_response")
            return {"ok": False, "code": code, **context, "may_have_written": uncertain}

    async def workbench_action(action, path, **options):
        values = await anyio.to_thread.run_sync(partial(workbench_arguments, action, path, options))
        # Exactly one dispatch. No snapshot, local journal, token issuance, or automatic retry.
        outcome = await call_bridge("workbench", values)
        outcome = await anyio.to_thread.run_sync(partial(checked_workbench_result, values, outcome))
        return CallToolResult(
            isError=outcome["ok"] is not True, structuredContent=outcome,
            content=[TextContent(type="text", text=json.dumps(outcome, ensure_ascii=False))],
        )

    async def workbench_read(
        action: str, path: str, session_id: str | None = None, request_id: str | None = None,
        left_candidate_id: str | None = None, left_version: int | None = None,
        right_candidate_id: str | None = None, right_version: int | None = None,
        apply_request_id: str | None = None, name: str | None = None,
        target: dict[str, Any] | None = None, limit: int | None = None, offset: int | None = None,
    ) -> CallToolResult:
        return await workbench_action(
            action, path, session_id=session_id, request_id=request_id,
            left_candidate_id=left_candidate_id, left_version=left_version,
            right_candidate_id=right_candidate_id, right_version=right_version,
            apply_request_id=apply_request_id, name=name, target=target, limit=limit, offset=offset,
        )

    async def workbench_patch(
        action: str, path: str, session_id: str | None = None, request_id: str | None = None,
        candidate_id: str | None = None, version: int | None = None, mode: str | None = None,
        expected_token: str | None = None, params: dict[str, Any] | None = None,
        source_candidate_id: str | None = None, source_version: int | None = None,
        left_candidate_id: str | None = None, left_version: int | None = None,
        right_candidate_id: str | None = None, right_version: int | None = None,
        failed_request_id: str | None = None, scope: str | None = None,
        master_probe_request_id: str | None = None, source_probe_request_id: str | None = None,
        disposition: str | None = None, confirmed: bool | None = None,
        confirmed_by: str | None = None, note: str | None = None,
        apply_request_id: str | None = None, name: str | None = None,
        target: dict[str, Any] | None = None, limit: int | None = None, offset: int | None = None,
    ) -> CallToolResult:
        return await workbench_action(
            action, path, session_id=session_id, request_id=request_id,
            failed_request_id=failed_request_id, scope=scope,
            master_probe_request_id=master_probe_request_id,
            source_probe_request_id=source_probe_request_id, disposition=disposition,
            confirmed=confirmed, confirmed_by=confirmed_by, note=note,
            candidate_id=candidate_id, version=version, mode=mode, expected_token=expected_token,
            params=params, source_candidate_id=source_candidate_id, source_version=source_version,
            left_candidate_id=left_candidate_id, left_version=left_version,
            right_candidate_id=right_candidate_id, right_version=right_version,
            apply_request_id=apply_request_id, name=name, target=target, limit=limit, offset=offset,
        )

    workbench_handler = workbench_read if settings.level == Level.READ else workbench_patch
    workbench_handler.__annotations__["action"] = Literal[tuple(workbench_actions)]
    server.add_tool(workbench_handler, name="workbench", description=(
        "Routing: Default: use a session for repeated same-photo edits/candidates, not bare "
        "develop.apply. Non-default: replay creates a new working candidate, never retries "
        "or undoes an uncertain request; explicit offline file edits belong in xmp.\n\n"
        "Preconditions: start(path, session_id, mode, request_id, expected_token) creates the "
        "session using a develop.snapshot single-use 30s token. All other actions except result "
        "require that session_id; result takes only path and request_id. "
        "Mutations start/edit/version/candidate/replay need request_id and expected_token; "
        "identical requests are durably deduplicated, but inspect generates new jobs/tokens. "
        "working edits continue a copy; episode edits create immutable versions. "
        "inspect selects a same-family copy and returns a fresh token (optional version). "
        f"edit takes at most {MAX_PLAN_ITEMS} of {len(ALL_PARAMETERS)} typed params: "
        "111 numeric scalars (no bool), 4 flat curves, "
        "IncrementalTemperature/IncrementalTint strict integers -100..100 (not deltas), "
        "ConvertToGrayscale strict bool, LensProfileEnable/AutoLateralCA strict integers 0/1, "
        "CameraProfile verbatim 1..200 characters without edge whitespace/control characters; "
        "absolute/relative WB cannot mix and changed WB pins its same-family companion "
        "and WhiteBalance=Custom; "
        "curves require human confirmation (confirmed=true) and derive ToneCurveName2012=Custom; "
        "version archives; "
        "candidate forks an immutable "
        "source; replay creates a new working candidate from an immutable source, not retry/undo. "
        "resolve_inspect(path, session_id, failed_request_id, scope) checks master then source; "
        "source requires master_probe_request_id. Both select photos and require "
        "GUI authorization. "
        "resolve requires request_id, both probe IDs, source expected_token, "
        "disposition=baseline_verified, confirmed=true, confirmed_by and note supplied explicitly "
        "by the human. Never infer confirmation. Only done uncertain working-continue failures; "
        "complete source/master baselines must match after manual recovery, entire window <30s. "
        "It appends a local journal receipt, never writes SDK/retries/changes old failure/head or "
        "grants ownership. Unknown/clone/start failures cannot resolve. "
        "Refresh snapshot afterwards. "
        "archive_plan(path, session_id, request_id, apply_request_id) records only one "
        "never-dispatched local plan for an existing successful apply; no token, selection, "
        "SDK call or second model. Name/target are derived, never client-supplied. "
        "archives(path, session_id, limit, offset) queries local records only; limit=1..100, "
        "offset=0..4096; optionally filter by apply_request_id OR exact name+target. "
        "Catalog is not observed; blocked_on_probe remains, no creation authorization, "
        "content verification, Catalog write or ownership grant. result can look up the plan ID. "
        "get/diff/result/archives are read-only; all others require startup patch/full "
        "+ allow-root, intersected with bridge permissions.\n\n"
        "Failures: audit/persistence and session_blocked are fail-closed. version_not_found "
        "and source_drift are real failures; bridge_unavailable means transport failure only. "
        "raw_vc_controller_write_blocked (may_have_written=false) rejects apply/work_apply only "
        "when creating a new RAW/DNG VC with nonempty actual controller writes, before any SDK "
        "side effects; it is not a readback timeout. Never automatically split a request to bypass "
        "this refusal. "
        "Unknown outcomes or may_have_written=true: stop mutations, query result with the "
        "same path and request_id before deciding, never replay or change IDs. Inspect get's "
        "session.blocked even when top-level ok=true. An uncertain terminal failed session "
        "can only resume through eligible HUMAN resolve above; no fresh inspect, restart or "
        "new candidate bypass. queued/claimed/unknown cannot resolve. Completion audit failure "
        "is not rollback; do not delete history to unblock.\n\n"
        "Limits: one bridge call; no GUI/LR launch. "
        "This guard allows empty/same-value clones where the schema permits; existing owned "
        "is not proof of controller readiness. apply/work_apply readback may converge early "
        "within a 4s, at most 81-poll budget, not a fixed sleep or <=2s guarantee. "
        "working version archives without moving head; candidate/replay require immutable "
        "source_version. No master/file edit route "
        "or universal undo. GUI testing needs explicit human authorization; HTTP is not a "
        "bypass. SDK evidence is not GUI/history/preview verification."
    ), annotations=ToolAnnotations(
        readOnlyHint=settings.level == Level.READ, destructiveHint=settings.level != Level.READ,
        idempotentHint=settings.level == Level.READ, openWorldHint=False,
    ))

    lr_ops_actions = (
        ("preset_list", "vc_list") if settings.level == Level.READ else (
            "preset_list", "vc_list", "crop_apply", "profile_apply", "preset_apply",
            "metadata_set", "export_image", "mask_edit", "mask_delete", "mask_geom_create",
            "wb_preset", "auto_tone", "reset_develop", "rotate_flip", "upright_apply",
            "panel_toggle", "hdr_apply", "vc_rename", "sync_settings", "result",
        )
    )

    async def run_lr_ops(
        action: str,
        path: str | None = None,
        request_id_arg: str | None = None,
        expected_token: str | None = None,
        ops: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if action not in lr_ops_actions:
            raise ValueError("当前级别不允许此 lr_ops action")
        if action == "preset_list":
            norm_ops = lr_ops.validate_ops("preset_list", ops)
            kwargs: dict[str, Any] = {}
            if norm_ops:
                kwargs["ops"] = norm_ops
            return await BridgeClient(settings).call("preset_list", **kwargs)
        if action == "vc_list":
            if not isinstance(path, str) or not path:
                raise ValueError("invalid_params")
            checked_path = bridge_photo(path)
            return await BridgeClient(settings).call("vc_list", path=checked_path)
        if action == "result":
            if (not isinstance(path, str) or not path
                    or not isinstance(request_id_arg, str) or not request_id_arg):
                raise ValueError("invalid_params")
            checked_path = bridge_photo(path)
            if not REQUEST_ID.fullmatch(request_id_arg):
                raise ValueError("invalid_params")
            return await BridgeClient(settings).call(
                "result", path=checked_path, request_id=request_id_arg,
            )
        if settings.level == Level.READ or not settings.allow_roots:
            raise ValueError("lr_ops 写入需启动时指定 patch/full 和显式 --allow-root")
        if (not isinstance(path, str) or not path
                or not isinstance(request_id_arg, str) or not request_id_arg):
            raise ValueError("invalid_params")
        checked_path = bridge_photo(path)
        if not REQUEST_ID.fullmatch(request_id_arg):
            raise ValueError("invalid_params")
        norm_ops = lr_ops.validate_ops(action, ops, allow_roots=settings.allow_roots)
        call_kwargs: dict[str, Any] = {
            "path": checked_path,
            "request_id": request_id_arg,
        }
        if norm_ops or action not in lr_ops.NO_OPS_ACTIONS:
            call_kwargs["ops"] = norm_ops
        if action in lr_ops.TOKEN_ACTIONS:
            if not isinstance(expected_token, str) or not expected_token.strip():
                raise ValueError("invalid_params")
            call_kwargs["expected_token"] = expected_token
        return await BridgeClient(settings).call(action, **call_kwargs)

    async def lr_ops_read(
        action: Literal["preset_list", "vc_list"],
        path: Annotated[str | None, Field(min_length=1, max_length=4096)] = None,
        ops: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await run_lr_ops(action, path=path, ops=ops)

    async def lr_ops_patch(
        action: Literal[
            "preset_list", "vc_list", "crop_apply", "profile_apply", "preset_apply",
            "metadata_set", "export_image", "mask_edit", "mask_delete", "mask_geom_create",
            "wb_preset", "auto_tone", "reset_develop", "rotate_flip", "upright_apply",
            "panel_toggle", "hdr_apply", "vc_rename", "sync_settings", "result",
        ],
        path: Annotated[str | None, Field(min_length=1, max_length=4096)] = None,
        request_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        expected_token: Annotated[str | None, Field(min_length=1, max_length=1024)] = None,
        ops: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await run_lr_ops(
            action, path=path, request_id_arg=request_id,
            expected_token=expected_token, ops=ops,
        )

    lr_ops_handler = lr_ops_read if settings.level == Level.READ else lr_ops_patch
    lr_ops_desc = (
        "Routing: Default: use preset_list to inspect installed Lightroom Develop presets "
        "or vc_list to list the active photo's master and virtual copies. "
        "Non-default: use develop/workbench for the 111 Develop scalars and 4 curves, "
        "mask for AI local adjustments, and xmp for offline sidecars.\n\n"
        "Preconditions: preset_list accepts optional ops={query?, limit?(1..500)}; "
        "vc_list requires path. Both require a connected Lightroom bridge with no write token.\n\n"
        "Failures: audit failure is fail-closed before bridge access; bridge_unavailable "
        "means transport failure only. No write-result recovery is provided at read level.\n\n"
        "Limits: read-only preset and virtual-copy enumeration; never mutates catalog, "
        "selects photos, switches modules, or exports files."
    ) if settings.level == Level.READ else (
        "Routing: Default: use lr_ops for Lightroom SDK operations outside the 111 Develop "
        "scalars and 4 curves — preset_list, vc_list, crop_apply, profile_apply "
        "(CameraProfile/Look), preset_apply, metadata_set, export_image (JPEG/TIFF), "
        "mask_edit (edit any existing mask including user-painted Brush Mask/Paint, AI, "
        "gradient, or range masks), mask_delete, mask_geom_create (linear/radial/luminance/"
        "color masks and add/subtract/intersect sub-masks), wb_preset, auto_tone, "
        "reset_develop, rotate_flip, upright_apply, panel_toggle, hdr_apply, vc_rename, "
        "and sync_settings (batch-sync modules onto new working VCs). Non-default: use "
        "develop/workbench for global Develop sliders/curves and mask for AI mask creation.\n\n"
        "Preconditions: preset_list and vc_list are read-only. All writes require startup "
        "patch/full and explicit allow-root. Token-guarded writes require path, idempotent "
        "request_id, a single-use 30s expected_token from develop.snapshot, and validated "
        "ops (ops optional for auto_tone/reset_develop); all develop/mask/transform/HDR/sync "
        "writes isolate onto working virtual copies and verify master settings stay unchanged. "
        "auto_tone and reset_develop require Develop module. export_image requires path, "
        "request_id, and ops={output_dir (in allow-root), filename_stem, format(JPEG|TIFF)}. "
        "sync_settings validates every target_path against allow-root. result takes path "
        "and request_id.\n\n"
        "Failures: audit and path checks are fail-closed. preset_not_found, mask_not_found, "
        "module_not_ready, output_exists, protected_photo, stale_token, target_mismatch, "
        "readback_mismatch, and master_modified are real failures. For unknown or "
        "may_have_written=true, stop writes and query result with the same path and "
        "request_id before deciding, never replay or change IDs. "
        "Completion audit failure is not rollback.\n\n"
        "Limits: one bridge call per request; no GUI launch or module switching. "
        "export_image refuses to overwrite existing files unless overwrite=true. "
        "SDK readback verifies Lightroom settings/metadata/file creation, not visual quality."
    )
    server.add_tool(
        lr_ops_handler,
        name="lr_ops",
        description=lr_ops_desc,
        annotations=ToolAnnotations(
        readOnlyHint=settings.level == Level.READ,
        destructiveHint=settings.level != Level.READ,
        idempotentHint=settings.level == Level.READ,
        openWorldHint=False,
    ))

    ps_actions = (
        ps_ops.READ_ACTIONS if settings.level == Level.READ else ps_ops.ACTIONS
    )

    async def run_photoshop(
        action: str,
        path: str | None = None,
        request_id_arg: str | None = None,
        expected_token: str | None = None,
        ops: dict[str, Any] | None = None,
        display: bool = False,
    ) -> CallToolResult:
        if action not in ps_actions:
            raise ValueError("当前级别不允许此 photoshop action")
        if display and action != "export_preview":
            raise ValueError("display=true 仅适用于 export_preview")
        if action == "status":
            resp = await PSBridgeClient(settings).call("status")
        elif action == "result":
            if not isinstance(request_id_arg, str) or not REQUEST_ID.fullmatch(request_id_arg):
                raise ValueError("invalid_params")
            checked_path = ps_ops.validate_optional_doc_path(path, allow_roots=settings.allow_roots)
            resp = await PSBridgeClient(settings).call(
                "result", path=checked_path, request_id=request_id_arg,
            )
        elif action in ps_ops.READ_ACTIONS:
            checked_path = ps_ops.validate_optional_doc_path(path, allow_roots=settings.allow_roots)
            norm_ops = ps_ops.validate_ops(action, ops, allow_roots=settings.allow_roots)
            resp = await PSBridgeClient(settings).call(
                action,
                path=checked_path,
                ops=norm_ops if norm_ops else None,
            )
        else:
            if settings.level == Level.READ or not settings.allow_roots:
                raise ValueError("photoshop 写入需启动时指定 patch/full 和显式 --allow-root")
            if not isinstance(request_id_arg, str) or not REQUEST_ID.fullmatch(request_id_arg):
                raise ValueError("invalid_params")
            if not isinstance(expected_token, str) or not expected_token.strip():
                raise ValueError("invalid_params")
            checked_path = ps_ops.validate_optional_doc_path(path, allow_roots=settings.allow_roots)
            norm_ops = ps_ops.validate_ops(action, ops, allow_roots=settings.allow_roots)
            resp = await PSBridgeClient(settings).call(
                action,
                path=checked_path,
                request_id=request_id_arg,
                expected_token=expected_token,
                ops=norm_ops,
            )

        if not isinstance(resp, dict) or not resp.get("ok"):
            text = json.dumps(resp, ensure_ascii=False)
            return CallToolResult(
                isError=True,
                structuredContent=resp if isinstance(resp, dict) else {"ok": False},
                content=[TextContent(type="text", text=text)],
            )

        if action == "export_preview":
            inner = resp.get("result") if isinstance(resp.get("result"), dict) else {}
            data = inner.get("data") if isinstance(inner.get("data"), dict) else {}
            b64 = data.get("base64")
            mime = data.get("mime_type", "image/jpeg")
            sanitized_data = {k: v for k, v in data.items() if k != "base64"}
            sanitized = {**resp, "result": {**inner, "data": sanitized_data}}
            if display and isinstance(b64, str) and b64:
                return CallToolResult(
                    content=[
                        TextContent(type="text", text=json.dumps(sanitized, ensure_ascii=False)),
                        ImageContent(type="image", data=b64, mimeType=mime),
                    ],
                    structuredContent=resp,
                )
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(sanitized, ensure_ascii=False))],
                structuredContent=sanitized,
            )

        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(resp, ensure_ascii=False))],
            structuredContent=resp,
        )

    async def ps_read(
        action: Literal[
            "status", "doc_info", "layer_tree", "history_list",
            "selection_info", "export_preview", "result",
        ],
        path: Annotated[str | None, Field(min_length=1, max_length=4096)] = None,
        request_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        ops: dict[str, Any] | None = None,
        display: bool = False,
    ) -> CallToolResult:
        return await run_photoshop(
            action, path=path, request_id_arg=request_id, ops=ops, display=display,
        )

    async def ps_patch(
        action: Literal[
            "status", "doc_info", "layer_tree", "history_list",
            "selection_info", "export_preview", "result",
            "adjustment_create", "adjustment_update", "layer_to_smart_object",
            "acr_filter_apply", "layer_manage", "selection_op", "mask_op",
            "canvas_transform", "history_snapshot", "spot_heal_spots", "export_document",
        ],
        path: Annotated[str | None, Field(min_length=1, max_length=4096)] = None,
        request_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        expected_token: Annotated[str | None, Field(min_length=1, max_length=1024)] = None,
        ops: dict[str, Any] | None = None,
        display: bool = False,
    ) -> CallToolResult:
        return await run_photoshop(
            action, path=path, request_id_arg=request_id,
            expected_token=expected_token, ops=ops, display=display,
        )

    ps_handler = ps_read if settings.level == Level.READ else ps_patch
    ps_desc = (
        "Routing: Default: use photoshop read actions (status, doc_info, layer_tree, "
        "history_list, selection_info, export_preview, result) to inspect the active "
        "Adobe Photoshop document via the loopback UXP bridge. Non-default: use develop, "
        "workbench, mask, or lr_ops for Lightroom Classic, and xmp for offline sidecars.\n\n"
        "Preconditions: status/doc_info/layer_tree/history_list/selection_info/export_preview "
        "are read-only and require no write token; export_preview defaults to display=false "
        "(metadata only, <=1280px/512KiB). result requires request_id (and optional path) to "
        "inspect a previously recorded bridge job.\n\n"
        "Failures: audit failure is fail-closed before bridge access; bridge_unavailable "
        "means transport or UXP worker offline only. For unknown or may_have_written=true "
        "from prior writes, query result with the same path and request_id before deciding, "
        "never replay or change IDs.\n\n"
        "Limits: read-only Photoshop observation at read level; never launches Photoshop, "
        "mutates layers/documents, or writes files."
    ) if settings.level == Level.READ else (
        "Routing: Default: use photoshop for non-destructive Adobe Photoshop editing via the "
        "local UXP bridge — read doc_info/layer_tree/history_list/selection_info/export_preview, "
        "then edit via adjustment_create/adjustment_update (10 adjustment layer types), "
        "layer_to_smart_object, acr_filter_apply (Camera Raw Smart Filter on Smart Objects), "
        "layer_manage, selection_op, mask_op, canvas_transform, history_snapshot, and "
        "export_document. Non-default: use develop/workbench/mask/lr_ops for Lightroom Classic.\n\n"
        "Preconditions: read actions require no write token; export_preview defaults to "
        "display=false. All writes require startup patch/full + explicit allow-root "
        "intersected with the PS bridge startup gate, an idempotent request_id, a single-use "
        "30s expected_token issued by doc_info (bound to doc_id, history_index, and layer "
        "digest), and validated ops. export_document enforces allow-root, rejects symlink "
        "escapes, and refuses overwriting existing files unless overwrite=true. result takes "
        "request_id and optional path.\n\n"
        "Failures: audit, path sandbox, and readback checks are fail-closed. stale_token, "
        "path_mismatch, write_denied, export_target_exists, symlink_rejected, "
        "request_id_conflict, and readback_mismatch are real failures. For unknown or "
        "may_have_written=true, stop writes and query result with the same path and "
        "request_id before deciding, never replay or change IDs. Completion audit failure "
        "is not rollback.\n\n"
        "Limits: one bridge call per request; never launches Photoshop or destructively "
        "flattens/deletes original pixel layers. Bridge readback verifies UXP layer/history "
        "state, not final visual quality."
    )
    server.add_tool(
        ps_handler,
        name="photoshop",
        description=ps_desc,
        annotations=ToolAnnotations(
            readOnlyHint=settings.level == Level.READ,
            destructiveHint=settings.level != Level.READ,
            idempotentHint=settings.level == Level.READ,
            openWorldHint=False,
        ),
    )

    nx_actions = (
        nx_ops.READ_ACTIONS if settings.level == Level.READ else nx_ops.ACTIONS
    )
    nx_sidecar_session = nx_ops.NXSidecarSession(settings.log_dir)

    async def run_nx_studio(
        action: str,
        *,
        path: str | None = None,
        request_id_arg: str | None = None,
        expected_token: str | None = None,
        ops: dict[str, Any] | None = None,
        display: bool = False,
    ) -> CallToolResult:
        if action not in nx_actions:
            raise ValueError("当前级别不允许此 nx_studio action")
        if display and action != "export_preview":
            raise ValueError("display=true 仅适用于 export_preview")

        def _err(code: str, message: str, extra: dict[str, Any] | None = None) -> CallToolResult:
            payload: dict[str, Any] = {"ok": False, "code": code, "message": message}
            if extra:
                payload.update(extra)
            return CallToolResult(
                isError=True,
                structuredContent=payload,
                content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
            )

        try:
            norm_ops = nx_ops.validate_ops(action, ops, allow_roots=settings.allow_roots)
            if action == "status":
                resp = await NXBridgeClient(settings).call("status")
            elif action == "list_params":
                resp = {
                    "ok": True,
                    "host": nx_ops.HOST_ID,
                    "contract_version": nx_ops.CONTRACT_VERSION,
                    "parameter_count": len(nx_host.NX_PARAMETERS),
                    "groups": [
                        {"id": gid, "label": glabel} for gid, glabel in nx_host.NX_GROUPS
                    ],
                    "parameters": [
                        {
                            "name": p.name,
                            "label": p.label,
                            "group": p.group,
                            "group_label": p.group_label,
                            "min": p.min,
                            "max": p.max,
                            "step": p.step,
                            "unit": p.unit,
                            "raw_only": p.raw_only,
                            "note": p.note,
                        }
                        for p in nx_host.NX_PARAMETERS
                    ],
                }
            elif action == "selection":
                resp = await NXBridgeClient(settings).call("live_selection")
                if resp.get("ok") and settings.allow_roots:
                    inner = resp.get("result")
                    if isinstance(inner, dict) and isinstance(inner.get("path"), str):
                        try:
                            nx_ops.validate_nx_path(
                                inner["path"], allow_roots=settings.allow_roots
                            )
                        except nx_ops.NXOpsValidationError:
                            inner = {**inner, "path": None, "path_redacted": True}
                            resp = {**resp, "result": inner}
            elif action == "snapshot":
                channel = norm_ops["channel"]
                if channel == "sidecar":
                    if not path:
                        return _err("invalid_params", "sidecar 通道的 snapshot 必须提供 path。")
                    resp = nx_sidecar_session.snapshot_sidecar(
                        path,
                        allow_roots=settings.allow_roots,
                        issue_token=settings.level != Level.READ,
                    )
                else:
                    checked = nx_ops.validate_nx_path(path, allow_roots=settings.allow_roots)
                    resp = await NXBridgeClient(settings).call("snapshot")
                    if resp.get("ok") and checked is not None:
                        inner = resp.get("result") if isinstance(resp.get("result"), dict) else {}
                        live_path = inner.get("path")
                        if isinstance(live_path, str) and live_path:
                            if Path(live_path).resolve() != checked:
                                return _err(
                                    "path_mismatch",
                                    "NX Studio 当前选中照片与请求 path 不一致。",
                                )
            elif action == "export_preview":
                resp = await NXBridgeClient(settings).call(
                    "export_preview", max_edge=norm_ops["max_edge"]
                )
            elif action == "result":
                if not isinstance(request_id_arg, str) or not nx_ops.REQUEST_ID_RE.fullmatch(
                    request_id_arg
                ):
                    return _err("invalid_params", "request_id 格式无效。")
                local_rec = nx_sidecar_session.lookup_result(
                    request_id_arg, raw_path=path, allow_roots=settings.allow_roots
                )
                if local_rec is not None:
                    resp = local_rec
                else:
                    resp = await NXBridgeClient(settings).call("result", request_id=request_id_arg)
            else:
                # Write actions: apply / revert_last
                if settings.level == Level.READ or not settings.allow_roots:
                    return _err(
                        "write_denied",
                        "nx_studio 写入需启动时指定 patch/full 和显式 --allow-root。",
                    )
                if not isinstance(request_id_arg, str) or not nx_ops.REQUEST_ID_RE.fullmatch(
                    request_id_arg
                ):
                    return _err("invalid_params", "request_id 格式无效。")
                if not isinstance(expected_token, str) or not expected_token.strip():
                    return _err("invalid_params", "缺少非空 expected_token。")
                channel = norm_ops["channel"]
                if channel == "sidecar":
                    if not path:
                        return _err("invalid_params", "sidecar 通道写入必须提供 path。")
                    if action == "apply":
                        resp = nx_sidecar_session.apply_sidecar(
                            path,
                            request_id=request_id_arg,
                            expected_token=expected_token,
                            params=norm_ops["params"],
                            allow_roots=settings.allow_roots,
                        )
                    else:
                        resp = nx_sidecar_session.revert_sidecar(
                            path,
                            request_id=request_id_arg,
                            expected_token=expected_token,
                            backup_path=norm_ops["backup_path"],
                            allow_roots=settings.allow_roots,
                        )
                else:
                    # Bridge write channel
                    if path is not None:
                        nx_ops.validate_nx_path(
                            path,
                            allow_roots=settings.allow_roots,
                            enforce_allow_roots=True,
                        )
                    if action == "apply":
                        resp = await NXBridgeClient(settings).call(
                            "apply",
                            request_id=request_id_arg,
                            expected_token=expected_token,
                            params=norm_ops["params"],
                        )
                    else:
                        resp = await NXBridgeClient(settings).call(
                            "revert_last",
                            request_id=request_id_arg,
                            expected_token=expected_token,
                        )
        except nx_ops.NXOpsValidationError as exc:
            return _err(exc.code, exc.message)

        if not isinstance(resp, dict) or not resp.get("ok"):
            text = json.dumps(resp, ensure_ascii=False)
            return CallToolResult(
                isError=True,
                structuredContent=resp if isinstance(resp, dict) else {"ok": False},
                content=[TextContent(type="text", text=text)],
            )

        if action == "export_preview":
            inner = resp.get("result") if isinstance(resp.get("result"), dict) else {}
            b64 = inner.get("jpeg_base64") or inner.get("base64")
            mime = inner.get("mime_type", "image/jpeg")
            sanitized_inner = {
                k: v for k, v in inner.items() if k not in ("jpeg_base64", "base64")
            }
            sanitized = {**resp, "result": sanitized_inner}
            if display and isinstance(b64, str) and b64:
                return CallToolResult(
                    content=[
                        TextContent(type="text", text=json.dumps(sanitized, ensure_ascii=False)),
                        ImageContent(type="image", data=b64, mimeType=mime),
                    ],
                    structuredContent=resp,
                )
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(sanitized, ensure_ascii=False))],
                structuredContent=sanitized,
            )

        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(resp, ensure_ascii=False))],
            structuredContent=resp,
        )

    async def nx_read(
        action: Literal[
            "status", "list_params", "selection", "snapshot", "export_preview", "result",
        ],
        path: Annotated[str | None, Field(min_length=1, max_length=4096)] = None,
        request_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        ops: dict[str, Any] | None = None,
        display: bool = False,
    ) -> CallToolResult:
        return await run_nx_studio(
            action, path=path, request_id_arg=request_id, ops=ops, display=display,
        )

    async def nx_patch(
        action: Literal[
            "status", "list_params", "selection", "snapshot", "export_preview", "result",
            "apply", "revert_last",
        ],
        path: Annotated[str | None, Field(min_length=1, max_length=4096)] = None,
        request_id: Annotated[str | None, Field(min_length=1, max_length=80)] = None,
        expected_token: Annotated[str | None, Field(min_length=1, max_length=1024)] = None,
        ops: dict[str, Any] | None = None,
        display: bool = False,
    ) -> CallToolResult:
        return await run_nx_studio(
            action, path=path, request_id_arg=request_id,
            expected_token=expected_token, ops=ops, display=display,
        )

    nx_handler = nx_read if settings.level == Level.READ else nx_patch
    nx_desc = (
        "Routing: Default: use nx_studio read actions (status, list_params, selection, "
        "snapshot, export_preview, result) to inspect Nikon NX Studio via the loopback "
        "bridge (127.0.0.1:8769) or local .nksc sidecars. Non-default: use develop/lr_ops "
        "for Lightroom Classic and photoshop for Adobe Photoshop.\n\n"
        "Preconditions: status/list_params/selection/snapshot/export_preview are read-only; "
        "snapshot supports ops.channel='bridge' (default) or 'sidecar' (requires path). "
        "export_preview defaults to display=false (metadata only, <=1280px). result takes "
        "request_id (and optional path) to inspect prior sidecar or bridge jobs.\n\n"
        "Failures: audit failure and path sandbox checks are fail-closed; bridge_unavailable "
        "means transport or PalantirNX worker offline only. For unknown_outcome or "
        "may_have_written=true, query result with the same path and request_id before "
        "deciding; never replay or change IDs.\n\n"
        "Limits: read-only Nikon NX Studio observation at read level; never launches NX "
        "Studio, mutates live sliders, or writes .nksc sidecars."
    ) if settings.level == Level.READ else (
        "Routing: Default: use nx_studio to inspect and adjust Nikon NX Studio's native "
        "11-slider vocabulary via the loopback bridge (127.0.0.1:8769, channel='bridge') "
        "or safe .nksc sidecars (channel='sidecar'). Non-default: use develop/lr_ops for "
        "Lightroom Classic and photoshop for Adobe Photoshop.\n\n"
        "Preconditions: read actions require no write token; export_preview defaults to "
        "display=false. apply and revert_last require startup patch/full + explicit "
        "--allow-root, an idempotent request_id, a single-use 30s expected_token issued by "
        "snapshot, and validated 11-parameter absolute targets. Every .nksc sidecar write "
        "creates a .palantir.bak backup before atomic os.replace and runs post-write "
        "readback verification.\n\n"
        "Failures: audit, path sandbox, symlink checks, token validation, and post-write "
        "readback are fail-closed. stale_token, path_denied, symlink_rejected, "
        "path_mismatch, write_denied, request_id_conflict, and readback_mismatch are real "
        "failures. For unknown_outcome or may_have_written=true, stop writes and query "
        "result with the same path and request_id before deciding; never replay or change "
        "IDs.\n\n"
        "Limits: only Nikon NX native 11 parameters; never launches NX Studio, mutates raw "
        "NEF pixels, or skips .palantir.bak backup."
    )
    server.add_tool(
        nx_handler,
        name="nx_studio",
        description=nx_desc,
        annotations=ToolAnnotations(
            readOnlyHint=settings.level == Level.READ,
            destructiveHint=settings.level != Level.READ,
            idempotentHint=settings.level == Level.READ,
            openWorldHint=False,
        ),
    )

    @server.tool(annotations=annotations)
    async def config(action: Literal["get"]) -> dict[str, Any]:
        """Routing: Default: get startup permissions and available actions before planning.
        Non-default: use develop.status for bridge health, not config as a live SDK probe.

        Preconditions: only action=get, no path/token/request_id/session or write permission.
        Configuration is fixed at startup and cannot be supplied in tool arguments.

        Failures: intent audit failure is fail-closed before access; completion audit
        failure reports an error. No write-result recovery is provided; configuration
        cannot prove a previous edit succeeded or grant permission to retry it.

        Limits: read-only configuration and ExifTool version query, never set credentials,
        change permission level, start LR or verify selection/GUI/bridge availability.
        """
        return {
            "version": __version__, "milestone": "M5", **settings.public(),
            "exiftool_version": await anyio.to_thread.run_sync(engine.version),
            "actions": {
                "image": [
                    "exif", "develop_params", "thumbnail", "histogram", "analyze", "sample_region",
                    "detect_dust",
                ],
                "xmp": xmp_actions, "catalog": catalog_actions, "config": ["get"],
                "develop": develop_actions,
                "workbench": list(workbench_actions), "mask": list(mask_actions),
                "lr_ops": list(lr_ops_actions), "photoshop": list(ps_actions),
                "nx_studio": list(nx_actions),
            },
        }

    register_http_routes(server, settings, sync_service=synchronizer)
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Palantír MCP：纯本地分级文件与多宿主 Bridge MCP Server（stdio / 本地 HTTP）",
        epilog="侧载自动重读 preflight 仅核验可映射标量，未知/结构设置拒绝重读，不宣称消冲突。",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--bridge-port", type=int, default=8766)
    parser.add_argument("--nx-bridge-port", type=int, default=DEFAULT_NX_BRIDGE_PORT)
    parser.add_argument("--ps-bridge-port", type=int, default=DEFAULT_PS_BRIDGE_PORT)
    parser.add_argument("--no-auto-reread", action="store_true",
                        help="仅写侧载，不触发自动重读；需手动从文件读取元数据")
    parser.add_argument("--reread-delay", type=float, default=3.0,
                        help="自动重读前延迟 0..30 秒；默认 3 秒暂定，尚未实测")
    parser.add_argument("--reread-poll", type=float, default=0.5,
                        help="自动重读核验轮询间隔 0.1..5 秒（默认 0.5）")
    parser.add_argument("--level", choices=list(Level), default="read")
    parser.add_argument("--exiftool", default=Settings().exiftool)
    parser.add_argument("--log-dir", type=Path, default=Settings().log_dir)
    parser.add_argument("--allow-root", type=Path, action="append", default=[])
    args = parser.parse_args(argv)
    try:
        settings = Settings(
            level=Level(args.level), exiftool=args.exiftool,
            log_dir=args.log_dir, allow_roots=tuple(args.allow_root),
            transport=args.transport, port=args.port,
            bridge_port=args.bridge_port, nx_bridge_port=args.nx_bridge_port,
            ps_bridge_port=args.ps_bridge_port,
            auto_reread=not args.no_auto_reread,
            reread_delay=args.reread_delay, reread_poll=args.reread_poll,
        )
    except ValueError as exc:
        parser.error(str(exc))
    logging.basicConfig(level=logging.WARNING)  # stderr only; stdout belongs to MCP.
    create_server(settings).run(
        transport="streamable-http" if settings.transport == "http" else "stdio"
    )


if __name__ == "__main__":
    main()
