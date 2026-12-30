"""Batch 4 regression tests for palantir-mcp (Task 4F).

Covers:
1. masks.validate_spec rejects non-AI interactive mask types upfront for mask_create
   before reaching LR (preventing stray virtual copy creation).
2. bridge.PHOTO_TYPES accepts .png (aligned with LR Lua BridgeCommands.lua PNG=true)
   while still rejecting unsupported extensions.
3. privacy.assert_no_local_path_leak scans dict keys as well as values and normalizes
   '/' vs '\\' separators bidirectionally.
"""

from __future__ import annotations

import pytest

from palantir_mcp import bridge, masks
from palantir_mcp.privacy import PrivacyGateError, assert_no_local_path_leak


@pytest.mark.parametrize("kind", masks.AI_TYPES)
def test_4f_masks_validate_spec_accepts_ai_types(kind: str) -> None:
    assert masks.validate_spec("mask_create", {"LocalExposure2012": 0.25}, {"type": kind}) is None


@pytest.mark.parametrize("kind", ("radial", "linear", "color", "luminance", "depth", "brush"))
def test_4f_masks_validate_spec_rejects_non_ai_types_upfront(kind: str) -> None:
    with pytest.raises(bridge.Failure, match="invalid_job"):
        masks.validate_spec("mask_create", {"LocalExposure2012": 0.25}, {"type": kind})
    with pytest.raises(bridge.Failure, match="invalid_job"):
        masks.validate_spec("create", {"LocalExposure2012": 0.25}, {"type": kind})


def test_4f_bridge_photo_types_includes_png_and_rejects_gif() -> None:
    assert ".png" in bridge.PHOTO_TYPES
    assert ".gif" not in bridge.PHOTO_TYPES
    assert ".xmp" not in bridge.PHOTO_TYPES


def test_4f_privacy_assert_no_local_path_leak_scans_dict_keys() -> None:
    secret_posix = "/Users/alice/Photos/client/DSC_0001.NEF"
    with pytest.raises(PrivacyGateError) as exc_top:
        assert_no_local_path_leak({secret_posix: "safe_value"}, [secret_posix])
    assert exc_top.value.code == "path_leak_detected"

    with pytest.raises(PrivacyGateError) as exc_nested:
        assert_no_local_path_leak(
            {"meta": {"items": [{f"key:{secret_posix}": 123}]}},
            [secret_posix],
        )
    assert exc_nested.value.code == "path_leak_detected"


def test_4f_privacy_assert_no_local_path_leak_normalizes_separators_bidirectionally() -> None:
    win_path = r"C:\Users\alice\Photos\wedding\IMG_001.CR3"
    posix_variant = "C:/Users/alice/Photos/wedding/IMG_001.CR3"
    # Registered Windows path leaked as forward-slash in value or key
    with pytest.raises(PrivacyGateError) as exc_v1:
        assert_no_local_path_leak({"note": f"ref={posix_variant}"}, [win_path])
    assert exc_v1.value.code == "path_leak_detected"

    with pytest.raises(PrivacyGateError) as exc_k1:
        assert_no_local_path_leak({posix_variant: 1}, [win_path])
    assert exc_k1.value.code == "path_leak_detected"

    # Registered POSIX path leaked with backslashes
    posix_path = "/Users/alice/Photos/wedding/IMG_001.CR3"
    bslash_variant = r"\Users\alice\Photos\wedding\IMG_001.CR3"
    with pytest.raises(PrivacyGateError) as exc_v2:
        assert_no_local_path_leak({"note": bslash_variant}, [posix_path])
    assert exc_v2.value.code == "path_leak_detected"

    # Clean payload passes
    assert_no_local_path_leak(
        {"photo_token": "ptk_1234567890abcdef", "nested": {"Exposure2012": 0.5}},
        [win_path, posix_path],
    )
