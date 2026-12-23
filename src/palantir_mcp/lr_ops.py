"""Validation and wire contracts for Lightroom Classic SDK foundation ops.

Covers 19 SDK-supported Lightroom operations outside the frozen 111 scalar / 4
curve Develop parameter matrix:
  Read-only:
    - preset_list     : list installed Develop presets (folder, name, uuid)
    - vc_list         : list master + virtual copies for active photo
  Core working-VC writes:
    - crop_apply      : apply or reset crop rectangle & straighten angle
    - profile_apply   : apply CameraProfile and/or Creative Look
    - preset_apply    : apply an installed Develop preset by uuid or name
    - metadata_set    : set rating (0..5), pickStatus (-1/0/1), colorNameForLabel
    - export_image    : export final JPEG/TIFF into an allow_roots directory
  Existing & geometric mask ops (works on user-painted Brush Mask/Paint too):
    - mask_edit       : edit ANY existing mask (Brush, AI, Gradient, Range): 16 Local*
                        params, name, active toggle, and invert (preserves strokes)
    - mask_delete     : delete a mask by correction_id on working VC
    - mask_geom_create: create linear/radial/luminance/color mask or boolean sub-mask
  Quick develop & transform ops:
    - wb_preset       : set WhiteBalance preset (As Shot, Auto, Daylight, ...)
    - auto_tone       : trigger LrDevelopController.setAutoTone() in Develop module
    - reset_develop   : reset working VC develop adjustments (master untouched)
    - rotate_flip     : rotate_left / rotate_right / flip_horizontal / flip_vertical
    - upright_apply   : PerspectiveUpright (0..4) + optional CropConstrainToWarp
    - panel_toggle    : toggle panel A/B enable switches (Enable*)
    - hdr_apply       : HDREditMode (0/1), HDRMaxValue (1..4), and 7 SDR* sliders
  Batch & VC management:
    - vc_rename       : rename working virtual copy (refuses protected names)
    - sync_settings   : batch-sync selected modules to new working VCs of target_paths
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any

from . import masks as masks_mod

CONTRACT_VERSION: str = "palantir-lr-ops-contract-v1"
HOST_ID: str = "lightroom"

# Pure static literal contract metadata (AST-extractable via ast.literal_eval
# with zero runtime imports for downstream contract sync tools).
CONTRACT_SPEC: dict[str, Any] = {
    "contract_version": "palantir-lr-ops-contract-v1",
    "host_id": "lightroom",
    "read_actions": ("preset_list", "vc_list"),
    "token_actions": (
        "crop_apply",
        "profile_apply",
        "preset_apply",
        "metadata_set",
        "mask_edit",
        "mask_delete",
        "mask_geom_create",
        "wb_preset",
        "auto_tone",
        "reset_develop",
        "rotate_flip",
        "upright_apply",
        "panel_toggle",
        "hdr_apply",
        "vc_rename",
        "sync_settings",
    ),
    "write_actions": (
        "crop_apply",
        "profile_apply",
        "preset_apply",
        "metadata_set",
        "export_image",
        "mask_edit",
        "mask_delete",
        "mask_geom_create",
        "wb_preset",
        "auto_tone",
        "reset_develop",
        "rotate_flip",
        "upright_apply",
        "panel_toggle",
        "hdr_apply",
        "vc_rename",
        "sync_settings",
    ),
    "actions": (
        "preset_list",
        "vc_list",
        "crop_apply",
        "profile_apply",
        "preset_apply",
        "metadata_set",
        "export_image",
        "mask_edit",
        "mask_delete",
        "mask_geom_create",
        "wb_preset",
        "auto_tone",
        "reset_develop",
        "rotate_flip",
        "upright_apply",
        "panel_toggle",
        "hdr_apply",
        "vc_rename",
        "sync_settings",
    ),
    "no_ops_actions": ("auto_tone", "reset_develop", "vc_list"),
    "errors": (
        "preset_not_found",
        "output_exists",
        "master_modified",
        "target_not_found",
        "sync_write_failed",
    ),
    "valid_labels": ("none", "red", "yellow", "green", "blue", "purple"),
    "valid_formats": ("JPEG", "TIFF"),
    "valid_color_spaces": ("sRGB", "AdobeRGB", "ProPhotoRGB", "DisplayP3"),
    "crop_coords": ("CropTop", "CropLeft", "CropBottom", "CropRight"),
    "valid_wb": (
        "As Shot",
        "Auto",
        "Daylight",
        "Cloudy",
        "Shade",
        "Tungsten",
        "Fluorescent",
        "Flash",
        "Custom",
    ),
    "valid_rotate_flip": (
        "rotate_left",
        "rotate_right",
        "flip_horizontal",
        "flip_vertical",
    ),
    "valid_panels": (
        "EnableToneCurve",
        "EnableColorAdjustments",
        "EnableDetail",
        "EnableLensCorrections",
        "EnableTransform",
        "EnableEffects",
        "EnableCalibration",
        "EnableGrayscaleMix",
        "EnableSplitToning",
        "EnableMaskGroupBasedCorrections",
    ),
    "sdr_keys": (
        "SDRBlend",
        "SDRBrightness",
        "SDRContrast",
        "SDRHighlights",
        "SDRShadows",
        "SDRWhites",
        "SDRClarity",
    ),
    "hdr_param_bounds": {
        "HDREditMode": (0, 1),
        "HDRMaxValue": (1.0, 4.0),
        "SDRBlend": (-100.0, 100.0),
        "SDRBrightness": (-100.0, 100.0),
        "SDRContrast": (-100.0, 100.0),
        "SDRHighlights": (-100.0, 100.0),
        "SDRShadows": (-100.0, 100.0),
        "SDRWhites": (-100.0, 100.0),
        "SDRClarity": (-100.0, 100.0),
    },
    "upright_modes": (0, 1, 2, 3, 4),
    "geom_mask_types": (
        "linear_gradient",
        "radial_gradient",
        "luminance_range",
        "color_range",
    ),
    "sub_ops": ("add", "subtract", "intersect"),
    "sync_modules": (
        "basic",
        "tone_curve",
        "hsl",
        "color_grade",
        "detail",
        "effects",
        "lens",
        "calibration",
        "transform",
        "crop",
        "profile",
        "hdr",
        "masks",
        "all",
    ),
    "local_param_bounds": {
        "LocalExposure2012": (-4.0, 4.0),
        "LocalContrast2012": (-1.0, 1.0),
        "LocalHighlights2012": (-1.0, 1.0),
        "LocalShadows2012": (-1.0, 1.0),
        "LocalWhites2012": (-1.0, 1.0),
        "LocalBlacks2012": (-1.0, 1.0),
        "LocalClarity2012": (-1.0, 1.0),
        "LocalDehaze": (-1.0, 1.0),
        "LocalTexture": (-1.0, 1.0),
        "LocalSaturation": (-1.0, 1.0),
        "LocalTemperature": (-1.0, 1.0),
        "LocalTint": (-1.0, 1.0),
        "LocalSharpness": (-1.0, 1.0),
        "LocalLuminanceNoise": (-1.0, 1.0),
        "LocalMoire": (-1.0, 1.0),
        "LocalDefringe": (-1.0, 1.0),
    },
    "export_limits": {
        "quality_range": (0.1, 1.0),
        "max_edge_range": (256, 8192),
    },
    "sync_limits": {
        "max_target_paths": 50,
        "max_modules": 14,
    },
}

READ_ACTIONS = frozenset({"preset_list", "vc_list"})
TOKEN_ACTIONS = frozenset({
    "crop_apply",
    "profile_apply",
    "preset_apply",
    "metadata_set",
    "mask_edit",
    "mask_delete",
    "mask_geom_create",
    "wb_preset",
    "auto_tone",
    "reset_develop",
    "rotate_flip",
    "upright_apply",
    "panel_toggle",
    "hdr_apply",
    "vc_rename",
    "sync_settings",
})
WRITE_ACTIONS = TOKEN_ACTIONS | frozenset({"export_image"})
ACTIONS = READ_ACTIONS | WRITE_ACTIONS
NO_OPS_ACTIONS = frozenset({"auto_tone", "reset_develop", "vc_list"})

ERRORS = frozenset({
    "preset_not_found",
    "output_exists",
    "master_modified",
    "target_not_found",
    "sync_write_failed",
})

VALID_LABELS = frozenset({"none", "red", "yellow", "green", "blue", "purple"})
VALID_FORMATS = frozenset({"JPEG", "TIFF"})
VALID_COLOR_SPACES = frozenset({"sRGB", "AdobeRGB", "ProPhotoRGB", "DisplayP3"})
CROP_COORDS = ("CropTop", "CropLeft", "CropBottom", "CropRight")

VALID_WB = frozenset({
    "As Shot", "Auto", "Daylight", "Cloudy", "Shade",
    "Tungsten", "Fluorescent", "Flash", "Custom",
})
VALID_ROTATE_FLIP = frozenset({
    "rotate_left", "rotate_right", "flip_horizontal", "flip_vertical",
})
VALID_PANELS = frozenset({
    "EnableToneCurve",
    "EnableColorAdjustments",
    "EnableDetail",
    "EnableLensCorrections",
    "EnableTransform",
    "EnableEffects",
    "EnableCalibration",
    "EnableGrayscaleMix",
    "EnableSplitToning",
    "EnableMaskGroupBasedCorrections",
})
SDR_KEYS = frozenset({
    "SDRBlend", "SDRBrightness", "SDRContrast",
    "SDRHighlights", "SDRShadows", "SDRWhites", "SDRClarity",
})
GEOM_MASK_TYPES = frozenset({
    "linear_gradient", "radial_gradient", "luminance_range", "color_range",
})
SUB_OPS = frozenset({"add", "subtract", "intersect"})
SYNC_MODULES = frozenset({
    "basic", "tone_curve", "hsl", "color_grade", "detail", "effects",
    "lens", "calibration", "transform", "crop", "profile", "hdr", "masks", "all",
})
LOCAL_PARAM_SET = frozenset(masks_mod.LOCAL_PARAMS)


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _text(value: Any, limit: int = 256, *, allow_empty: bool = False) -> bool:
    if type(value) is not str or len(value) > limit:
        return False
    if not allow_empty and not value.strip():
        return False
    return not any(
        ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF
        for c in value
    )


def _only_keys(obj: dict[str, Any], allowed: set[str] | frozenset[str]) -> bool:
    return all(k in allowed for k in obj)


def _validate_local_params(params: Any) -> dict[str, float]:
    if type(params) is not dict or not params or len(params) > len(LOCAL_PARAM_SET):
        raise ValueError("invalid_params")
    out: dict[str, float] = {}
    for k, v in params.items():
        if k not in LOCAL_PARAM_SET or not _finite(v):
            raise ValueError("invalid_params")
        fv = float(v)
        if k == "LocalExposure2012":
            if not -4.0 <= fv <= 4.0:
                raise ValueError("invalid_params")
        elif not -1.0 <= fv <= 1.0:
            raise ValueError("invalid_params")
        out[k] = round(fv, 6)
    return out


def _check_path_under_roots(value: Any, allow_roots: tuple[Path, ...], *, expect_dir: bool) -> str:
    if not allow_roots:
        raise ValueError("root_required")
    if not _text(value, 4096) or not os.path.isabs(value):
        raise ValueError("invalid_path")
    path = Path(value)
    if path.is_symlink():
        raise ValueError("invalid_path")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("invalid_path") from exc
    if expect_dir and not resolved.is_dir():
        raise ValueError("invalid_path")
    if not expect_dir and not resolved.is_file():
        raise ValueError("invalid_path")
    matched = False
    for root in allow_roots:
        try:
            root_resolved = root.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_relative_to(root_resolved):
            cur = Path(value)
            if cur.is_relative_to(root):
                probe = root
                has_sym = False
                for part in cur.relative_to(root).parts:
                    probe = probe / part
                    if probe.is_symlink():
                        has_sym = True
                        break
                if not has_sym:
                    matched = True
                    break
            elif cur == resolved:
                matched = True
                break
    if not matched:
        raise ValueError("invalid_path")
    return str(resolved)


def validate_output_dir(value: Any, allow_roots: tuple[Path, ...]) -> str:
    """Ensure export output_dir is an existing non-symlink directory under allow_roots."""
    return _check_path_under_roots(value, allow_roots, expect_dir=True)


def validate_ops(action: str, ops: Any, *, allow_roots: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Validate and return a normalized copy of `ops` for the given lr_ops action."""
    if action not in ACTIONS:
        raise ValueError("invalid_job")

    if action in NO_OPS_ACTIONS:
        if ops is None:
            return {}
        if type(ops) is not dict or ops:
            raise ValueError("invalid_params")
        return {}

    if action == "preset_list":
        if ops is None:
            return {}
        if type(ops) is not dict or not _only_keys(ops, {"query", "limit"}):
            raise ValueError("invalid_params")
        out: dict[str, Any] = {}
        if "query" in ops:
            if not _text(ops["query"], 256, allow_empty=True):
                raise ValueError("invalid_params")
            out["query"] = ops["query"]
        if "limit" in ops:
            if type(ops["limit"]) is not int or not 1 <= ops["limit"] <= 500:
                raise ValueError("invalid_params")
            out["limit"] = ops["limit"]
        return out

    if type(ops) is not dict or not ops:
        raise ValueError("invalid_params")

    if action == "crop_apply":
        allowed = {"reset", "CropTop", "CropLeft", "CropBottom", "CropRight",
                   "CropAngle", "CropConstrainToWarp"}
        if not _only_keys(ops, allowed):
            raise ValueError("invalid_params")
        if "reset" in ops:
            if type(ops["reset"]) is not bool:
                raise ValueError("invalid_params")
            if ops["reset"]:
                if len(ops) != 1:
                    raise ValueError("invalid_params")
                return {"reset": True}
        out = {}
        for k in CROP_COORDS:
            if k in ops:
                v = ops[k]
                if not _finite(v) or not 0.0 <= float(v) <= 1.0:
                    raise ValueError("invalid_params")
                out[k] = round(float(v), 6)
        top = out.get("CropTop", 0.0)
        bottom = out.get("CropBottom", 1.0)
        left = out.get("CropLeft", 0.0)
        right = out.get("CropRight", 1.0)
        if top >= bottom or left >= right:
            raise ValueError("invalid_params")
        if "CropAngle" in ops:
            v = ops["CropAngle"]
            if not _finite(v) or not -45.0 <= float(v) <= 45.0:
                raise ValueError("invalid_params")
            out["CropAngle"] = round(float(v), 4)
        if "CropConstrainToWarp" in ops:
            v = ops["CropConstrainToWarp"]
            if type(v) is bool:
                out["CropConstrainToWarp"] = 1 if v else 0
            elif type(v) is int and v in (0, 1):
                out["CropConstrainToWarp"] = v
            else:
                raise ValueError("invalid_params")
        if not out:
            raise ValueError("invalid_params")
        return out

    if action == "profile_apply":
        if not _only_keys(ops, {"CameraProfile", "Look"}):
            raise ValueError("invalid_params")
        out = {}
        if "CameraProfile" in ops:
            if not _text(ops["CameraProfile"], 256):
                raise ValueError("invalid_params")
            out["CameraProfile"] = ops["CameraProfile"]
        if "Look" in ops:
            look = ops["Look"]
            if type(look) is not dict or not _only_keys(look, {"Name", "Amount"}):
                raise ValueError("invalid_params")
            if not _text(look.get("Name"), 256):
                raise ValueError("invalid_params")
            norm_look: dict[str, Any] = {"Name": look["Name"]}
            if "Amount" in look:
                amt = look["Amount"]
                if not _finite(amt) or not 0.0 <= float(amt) <= 200.0:
                    raise ValueError("invalid_params")
                norm_look["Amount"] = round(float(amt), 2)
            out["Look"] = norm_look
        if not out:
            raise ValueError("invalid_params")
        return out

    if action == "preset_apply":
        if not _only_keys(ops, {"uuid", "name"}):
            raise ValueError("invalid_params")
        out = {}
        if "uuid" in ops:
            if not _text(ops["uuid"], 128):
                raise ValueError("invalid_params")
            out["uuid"] = ops["uuid"]
        if "name" in ops:
            if not _text(ops["name"], 256):
                raise ValueError("invalid_params")
            out["name"] = ops["name"]
        if not out:
            raise ValueError("invalid_params")
        return out

    if action == "metadata_set":
        if not _only_keys(ops, {"rating", "pickStatus", "colorNameForLabel"}):
            raise ValueError("invalid_params")
        out = {}
        if "rating" in ops:
            if type(ops["rating"]) is not int or not 0 <= ops["rating"] <= 5:
                raise ValueError("invalid_params")
            out["rating"] = ops["rating"]
        if "pickStatus" in ops:
            if type(ops["pickStatus"]) is not int or ops["pickStatus"] not in (-1, 0, 1):
                raise ValueError("invalid_params")
            out["pickStatus"] = ops["pickStatus"]
        if "colorNameForLabel" in ops:
            label = ops["colorNameForLabel"]
            if type(label) is not str or label not in VALID_LABELS:
                raise ValueError("invalid_params")
            out["colorNameForLabel"] = label
        if not out:
            raise ValueError("invalid_params")
        return out

    if action == "export_image":
        allowed = {"output_dir", "filename_stem", "format", "quality",
                   "color_space", "max_edge", "overwrite"}
        if not _only_keys(ops, allowed):
            raise ValueError("invalid_params")
        if "output_dir" not in ops or "filename_stem" not in ops or "format" not in ops:
            raise ValueError("invalid_params")
        out_dir = (validate_output_dir(ops["output_dir"], allow_roots)
                   if allow_roots else ops["output_dir"])
        if not allow_roots and (not _text(out_dir, 4096) or not os.path.isabs(out_dir)):
            raise ValueError("invalid_path")
        stem = ops["filename_stem"]
        if (not _text(stem, 128) or any(c in stem for c in "/\\:")
                or stem in {".", ".."} or ".." in stem):
            raise ValueError("invalid_params")
        fmt = ops["format"]
        if type(fmt) is not str or fmt not in VALID_FORMATS:
            raise ValueError("invalid_params")
        out = {"output_dir": out_dir, "filename_stem": stem, "format": fmt}
        if "quality" in ops:
            q = ops["quality"]
            if not _finite(q) or not 0.1 <= float(q) <= 1.0:
                raise ValueError("invalid_params")
            out["quality"] = round(float(q), 3)
        if "color_space" in ops:
            cs = ops["color_space"]
            if type(cs) is not str or cs not in VALID_COLOR_SPACES:
                raise ValueError("invalid_params")
            out["color_space"] = cs
        if "max_edge" in ops:
            me = ops["max_edge"]
            if type(me) is not int or not 256 <= me <= 8192:
                raise ValueError("invalid_params")
            out["max_edge"] = me
        if "overwrite" in ops:
            if type(ops["overwrite"]) is not bool:
                raise ValueError("invalid_params")
            out["overwrite"] = ops["overwrite"]
        return out

    if action == "mask_edit":
        allowed = {"correction_id", "name", "active", "invert", "params"}
        if not _only_keys(ops, allowed) or not _text(ops.get("correction_id"), 4096):
            raise ValueError("invalid_params")
        out = {"correction_id": ops["correction_id"]}
        if "name" in ops:
            if not _text(ops["name"], 128):
                raise ValueError("invalid_params")
            out["name"] = ops["name"]
        if "active" in ops:
            if type(ops["active"]) is not bool:
                raise ValueError("invalid_params")
            out["active"] = ops["active"]
        if "invert" in ops:
            if type(ops["invert"]) is not bool:
                raise ValueError("invalid_params")
            out["invert"] = ops["invert"]
        if "params" in ops:
            out["params"] = _validate_local_params(ops["params"])
        if len(out) == 1:
            raise ValueError("invalid_params")
        return out

    if action == "mask_delete":
        if not _only_keys(ops, {"correction_id"}) or not _text(ops.get("correction_id"), 4096):
            raise ValueError("invalid_params")
        return {"correction_id": ops["correction_id"]}

    if action == "mask_geom_create":
        allowed = {
            "mask_type", "name", "invert", "sub_op",
            "target_correction_id", "geometry", "params",
        }
        if not _only_keys(ops, allowed):
            raise ValueError("invalid_params")
        mtype = ops.get("mask_type")
        if type(mtype) is not str or mtype not in GEOM_MASK_TYPES:
            raise ValueError("invalid_params")
        out = {"mask_type": mtype}
        if "name" in ops:
            if not _text(ops["name"], 128):
                raise ValueError("invalid_params")
            out["name"] = ops["name"]
        if "invert" in ops:
            if type(ops["invert"]) is not bool:
                raise ValueError("invalid_params")
            out["invert"] = ops["invert"]
        if "sub_op" in ops:
            if type(ops["sub_op"]) is not str or ops["sub_op"] not in SUB_OPS:
                raise ValueError("invalid_params")
            out["sub_op"] = ops["sub_op"]
        if "target_correction_id" in ops:
            if not _text(ops["target_correction_id"], 4096):
                raise ValueError("invalid_params")
            out["target_correction_id"] = ops["target_correction_id"]
        elif "params" not in ops:
            raise ValueError("invalid_params")
        if "params" in ops:
            out["params"] = _validate_local_params(ops["params"])
        geom = ops.get("geometry")
        if type(geom) is not dict:
            raise ValueError("invalid_params")
        out["geometry"] = _validate_geometry(mtype, geom)
        return out

    if action == "wb_preset":
        if not _only_keys(ops, {"WhiteBalance"}) or ops.get("WhiteBalance") not in VALID_WB:
            raise ValueError("invalid_params")
        return {"WhiteBalance": ops["WhiteBalance"]}

    if action == "rotate_flip":
        if not _only_keys(ops, {"op"}) or ops.get("op") not in VALID_ROTATE_FLIP:
            raise ValueError("invalid_params")
        return {"op": ops["op"]}

    if action == "upright_apply":
        if not _only_keys(ops, {"PerspectiveUpright", "CropConstrainToWarp"}):
            raise ValueError("invalid_params")
        pu = ops.get("PerspectiveUpright")
        if type(pu) is not int or not 0 <= pu <= 4:
            raise ValueError("invalid_params")
        out = {"PerspectiveUpright": pu}
        if "CropConstrainToWarp" in ops:
            v = ops["CropConstrainToWarp"]
            if type(v) is bool:
                out["CropConstrainToWarp"] = 1 if v else 0
            elif type(v) is int and v in (0, 1):
                out["CropConstrainToWarp"] = v
            else:
                raise ValueError("invalid_params")
        return out

    if action == "panel_toggle":
        out = {}
        for k, v in ops.items():
            if k not in VALID_PANELS or type(v) is not bool:
                raise ValueError("invalid_params")
            out[k] = v
        if not out:
            raise ValueError("invalid_params")
        return out

    if action == "hdr_apply":
        allowed = {"HDREditMode", "HDRMaxValue"} | SDR_KEYS
        if not _only_keys(ops, allowed):
            raise ValueError("invalid_params")
        out = {}
        if "HDREditMode" in ops:
            v = ops["HDREditMode"]
            if type(v) is bool:
                out["HDREditMode"] = 1 if v else 0
            elif type(v) is int and v in (0, 1):
                out["HDREditMode"] = v
            else:
                raise ValueError("invalid_params")
        if "HDRMaxValue" in ops:
            v = ops["HDRMaxValue"]
            if not _finite(v) or not 1.0 <= float(v) <= 4.0:
                raise ValueError("invalid_params")
            out["HDRMaxValue"] = round(float(v), 2)
        for k in SDR_KEYS:
            if k in ops:
                v = ops[k]
                if not _finite(v) or not -100.0 <= float(v) <= 100.0:
                    raise ValueError("invalid_params")
                out[k] = round(float(v), 2)
        if not out:
            raise ValueError("invalid_params")
        return out

    if action == "vc_rename":
        if not _only_keys(ops, {"copy_name"}) or not _text(ops.get("copy_name"), 128):
            raise ValueError("invalid_params")
        return {"copy_name": ops["copy_name"]}

    if action == "sync_settings":
        if not _only_keys(ops, {"target_paths", "modules", "copy_prefix"}):
            raise ValueError("invalid_params")
        raw_paths = ops.get("target_paths")
        raw_mods = ops.get("modules")
        if (type(raw_paths) is not list or not 1 <= len(raw_paths) <= 50
                or type(raw_mods) is not list or not 1 <= len(raw_mods) <= 14):
            raise ValueError("invalid_params")
        norm_paths: list[str] = []
        for p in raw_paths:
            if allow_roots:
                norm_paths.append(_check_path_under_roots(p, allow_roots, expect_dir=False))
            else:
                if not _text(p, 4096) or not os.path.isabs(p):
                    raise ValueError("invalid_path")
                norm_paths.append(p)
        norm_mods: list[str] = []
        for mod in raw_mods:
            if type(mod) is not str or mod not in SYNC_MODULES:
                raise ValueError("invalid_params")
            if mod not in norm_mods:
                norm_mods.append(mod)
        out = {"target_paths": norm_paths, "modules": norm_mods}
        if "copy_prefix" in ops:
            if not _text(ops["copy_prefix"], 64):
                raise ValueError("invalid_params")
            out["copy_prefix"] = ops["copy_prefix"]
        return out

    raise ValueError("invalid_job")


def _validate_geometry(mtype: str, g: dict[str, Any]) -> dict[str, Any]:
    if mtype == "linear_gradient":
        keys = ("ZeroX", "ZeroY", "FullX", "FullY")
        if not _only_keys(g, set(keys)):
            raise ValueError("invalid_params")
        out: dict[str, Any] = {}
        for k in keys:
            v = g.get(k)
            if not _finite(v) or not -0.5 <= float(v) <= 1.5:
                raise ValueError("invalid_params")
            out[k] = round(float(v), 6)
        return out
    if mtype == "radial_gradient":
        req = ("Top", "Left", "Bottom", "Right")
        opt = {"Angle": (-180, 180), "Feather": (0, 100), "Midpoint": (0, 100),
               "Roundness": (-100, 100)}
        if not _only_keys(g, set(req) | set(opt)):
            raise ValueError("invalid_params")
        out = {}
        for k in req:
            v = g.get(k)
            if not _finite(v) or not -0.5 <= float(v) <= 1.5:
                raise ValueError("invalid_params")
            out[k] = round(float(v), 6)
        if out["Top"] >= out["Bottom"] or out["Left"] >= out["Right"]:
            raise ValueError("invalid_params")
        for k, (lo, hi) in opt.items():
            if k in g:
                v = g[k]
                if not _finite(v) or not lo <= float(v) <= hi:
                    raise ValueError("invalid_params")
                out[k] = round(float(v), 4)
        return out
    if mtype == "luminance_range":
        if not _only_keys(g, {"low", "high", "low_feather", "high_feather"}):
            raise ValueError("invalid_params")
        lo, hi = g.get("low"), g.get("high")
        if not _finite(lo) or not _finite(hi) or not 0.0 <= float(lo) < float(hi) <= 1.0:
            raise ValueError("invalid_params")
        lf = float(g.get("low_feather", lo))
        hf = float(g.get("high_feather", hi))
        if (not _finite(lf) or not _finite(hf)
                or not 0.0 <= lf <= float(lo) or not float(hi) <= hf <= 1.0):
            raise ValueError("invalid_params")
        return {
            "low": round(float(lo), 4), "high": round(float(hi), 4),
            "low_feather": round(lf, 4), "high_feather": round(hf, 4),
        }
    if mtype == "color_range":
        if not _only_keys(g, {"L", "a", "b", "refine"}):
            raise ValueError("invalid_params")
        L, a, b = g.get("L"), g.get("a"), g.get("b")
        if (not _finite(L) or not 0.0 <= float(L) <= 1.0
                or not _finite(a) or not -1.0 <= float(a) <= 1.0
                or not _finite(b) or not -1.0 <= float(b) <= 1.0):
            raise ValueError("invalid_params")
        out = {"L": round(float(L), 4), "a": round(float(a), 4), "b": round(float(b), 4)}
        if "refine" in g:
            r = g["refine"]
            if not _finite(r) or not 0.0 <= float(r) <= 100.0:
                raise ValueError("invalid_params")
            out["refine"] = round(float(r), 2)
        return out
    raise ValueError("invalid_params")


EXTRA_RESULT_KEYS = {
    "crop_apply": "crop",
    "profile_apply": "profile",
    "preset_apply": "preset",
    "metadata_set": "metadata",
    "mask_edit": "mask",
    "mask_delete": "mask",
    "mask_geom_create": "mask",
    "wb_preset": "wb",
    "auto_tone": "tone",
    "reset_develop": "reset",
    "rotate_flip": "transform",
    "upright_apply": "upright",
    "panel_toggle": "panels",
    "hdr_apply": "hdr",
    "vc_rename": "copy",
    "sync_settings": "sync",
}


def validate_result(action: str, result: Any) -> None:
    """Validate a worker success result for an lr_ops action."""
    if type(result) is not dict or result.get("ok") is not True or result.get("code") != "ok":
        raise ValueError("invalid_result")

    if action == "preset_list":
        if not _only_keys(result, {"ok", "code", "presets", "count"}):
            raise ValueError("invalid_result")
        presets = result.get("presets")
        if type(presets) is not list or type(result.get("count")) is not int:
            raise ValueError("invalid_result")
        if result["count"] != len(presets):
            raise ValueError("invalid_result")
        for item in presets:
            if (type(item) is not dict
                    or not _only_keys(item, {"folder", "name", "uuid"})
                    or not _text(item.get("folder"), 256, allow_empty=True)
                    or not _text(item.get("name"), 256, allow_empty=True)
                    or not _text(item.get("uuid"), 128, allow_empty=True)):
                raise ValueError("invalid_result")
        return

    if action == "vc_list":
        if not _only_keys(result, {"ok", "code", "copies", "count"}):
            raise ValueError("invalid_result")
        copies = result.get("copies")
        if type(copies) is not list or type(result.get("count")) is not int:
            raise ValueError("invalid_result")
        if result["count"] != len(copies):
            raise ValueError("invalid_result")
        for item in copies:
            if (type(item) is not dict
                    or not _only_keys(
                        item, {"photo_id", "copy_name", "is_virtual_copy", "is_active"}
                    )
                    or not _text(item.get("photo_id"), 256, allow_empty=True)
                    or not _text(item.get("copy_name"), 256, allow_empty=True)
                    or type(item.get("is_virtual_copy")) is not bool
                    or type(item.get("is_active")) is not bool):
                raise ValueError("invalid_result")
        return

    if action == "export_image":
        if not _only_keys(result, {"ok", "code", "output_path", "format", "bytes"}):
            raise ValueError("invalid_result")
        if (not _text(result.get("output_path"), 4096)
                or result.get("format") not in VALID_FORMATS
                or type(result.get("bytes")) is not int
                or result["bytes"] < 0):
            raise ValueError("invalid_result")
        return

    extra_key = EXTRA_RESULT_KEYS[action]
    allowed = {"ok", "code", "changed", "sdk_verified", extra_key, "snapshot"}
    if not _only_keys(result, allowed):
        raise ValueError("invalid_result")
    if (type(result.get("changed")) is not bool
            or result.get("sdk_verified") is not True
            or type(result.get(extra_key)) is not dict
            or type(result.get("snapshot")) is not dict):
        raise ValueError("invalid_result")
