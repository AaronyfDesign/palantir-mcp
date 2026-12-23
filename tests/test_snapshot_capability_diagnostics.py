"""Offline A receipt diagnostics: synthetic JSON only, no Lightroom or catalog IO."""

import copy
from pathlib import Path
from unittest.mock import Mock

import pytest

from palantir_mcp import bridge, snapshot_write_probe

PUBLIC_METHODS = ("createDevelopSnapshot", "getDevelopSnapshots", "applyDevelopSnapshot",
                  "deleteDevelopSnapshot")
NON_METHODS = ("copySettingsForSnapshot", "snapshotName")


@pytest.fixture
def receipt():
    # Matches a1-probe-1's four-function/two-nil/one-empty-table shape, not its photo data.
    return {
        "request_id": "a1-probe-1", "path": "/offline/photo.jpg",
        "ok": False, "code": "snapshot_api_unavailable", "may_have_written": False,
        "probe": {
            "phase": "capability",
            "target": {"catalog_id": "/offline/test.lrcat", "photo_id": "photo-1",
                       "path": "/offline/photo.jpg"},
            "members": (dict.fromkeys(PUBLIC_METHODS, "function")
                        | dict.fromkeys(NON_METHODS, "nil")),
            "listing": {"status": "returned", "return_count": 1, "types": ["table"],
                        "values": [{}]},
            "settings": {"Exposure2012": 0, "nested": {"curve": [0, 1], "flag": False}},
            "mutation_performed": False, "content_verified": False,
        },
    }


def test_real_receipt_shape_preserves_failed_legacy_gate_without_mutation(receipt):
    before = copy.deepcopy(receipt)
    result = snapshot_write_probe.capability_diagnostic(receipt)
    assert result == {
        "source_request_id": "a1-probe-1", "gate_version": None,
        "public_photo_methods_present": True,
        "legacy_capability_passed": False,
        "non_method_observations": {"copySettingsForSnapshot": "nil", "snapshotName": "nil"},
        "signature_verified": False, "content_verified": False, "write_authorized": False,
        "classification": "legacy_gate_requires_non_methods",
    }
    result["non_method_observations"]["snapshotName"] = "changed"
    assert receipt == before
    assert bridge.PROBE_METHODS == PUBLIC_METHODS + NON_METHODS
    with pytest.raises(bridge.Failure, match="snapshot_write_probe_gate_required"):
        snapshot_write_probe.validate_references(
            {"capability_request_id": receipt["request_id"]},
            {receipt["request_id"]: {"action": "snapshot_probe", "state": "done",
                                     "response": receipt}}, "epoch", "instance")


@pytest.mark.parametrize("include_path", [False, True])
def test_canonical_a_validators_are_both_used_without_io(receipt, monkeypatch, include_path):
    if not include_path:
        del receipt["path"]
    request_check = Mock(wraps=bridge.snapshot_probe_request)
    result_check = Mock(wraps=bridge.snapshot_probe_result)
    forbidden = Mock(side_effect=AssertionError("diagnostic must not perform IO or register"))
    monkeypatch.setattr(bridge, "snapshot_probe_request", request_check)
    monkeypatch.setattr(bridge, "snapshot_probe_result", result_check)
    monkeypatch.setattr(bridge, "snapshot_probe_path", forbidden)
    monkeypatch.setattr(bridge.BridgeClient, "call", forbidden)
    monkeypatch.setattr(bridge.Store, "save", forbidden)
    monkeypatch.setattr(Path, "stat", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr("builtins.open", forbidden)
    result = snapshot_write_probe.capability_diagnostic(receipt)
    assert result["write_authorized"] is False
    request_check.assert_called_once_with({
        "action": "snapshot_probe", "request_id": "a1-probe-1", "path": "/offline/photo.jpg",
        "target": receipt["probe"]["target"],
    })
    result_check.assert_called_once_with(request_check.call_args.args[0], {
        key: receipt[key] for key in ("ok", "code", "may_have_written", "probe")})
    forbidden.assert_not_called()


@pytest.mark.parametrize("listing", [
    {"status": "returned", "return_count": 1, "types": ["table"], "values": [[]]},
    {"status": "returned", "return_count": 0, "types": [], "values": []},
    {"status": "returned", "return_count": 2, "types": ["nil", "boolean"],
     "values": [None, False]},
])
def test_six_functions_keep_legacy_ok_but_never_verify_signature_or_authorize(receipt, listing):
    receipt["probe"]["members"].update(dict.fromkeys(NON_METHODS, "function"))
    receipt["probe"]["listing"] = listing
    receipt.update(ok=True, code="ok")
    before = copy.deepcopy(receipt)
    result = snapshot_write_probe.capability_diagnostic(receipt)
    assert result["classification"] == "legacy_capability_passed"
    assert result["legacy_capability_passed"] is receipt["ok"] is True
    assert result["public_photo_methods_present"] is True
    assert all(result[key] is False for key in (
        "signature_verified", "content_verified", "write_authorized"))
    assert receipt == before  # Diagnostics must not silently tighten or rewrite A's contract.


@pytest.mark.parametrize("member", PUBLIC_METHODS + NON_METHODS)
@pytest.mark.parametrize("kind", sorted(bridge.PROBE_MEMBER_TYPES - {"function"}))
def test_classification_uses_all_observations_and_failure_has_priority(receipt, member, kind):
    receipt["probe"]["members"][member] = kind
    if member == "getDevelopSnapshots":
        receipt["probe"]["listing"] = {
            "status": "not_callable", "return_count": 0, "types": [], "values": []}
    if kind == "lookup_error":
        receipt["code"] = "snapshot_probe_failed"
    result = snapshot_write_probe.capability_diagnostic(receipt)
    expected = ("observation_failed" if kind == "lookup_error" else
                "public_methods_missing" if member in PUBLIC_METHODS else
                "legacy_gate_requires_non_methods")
    assert result["classification"] == expected
    assert result["public_photo_methods_present"] is (member not in PUBLIC_METHODS)
    assert result["legacy_capability_passed"] is receipt["ok"] is False
    assert result["write_authorized"] is False
    assert result["non_method_observations"] == {
        name: receipt["probe"]["members"][name] for name in NON_METHODS}


def test_getter_error_wins_over_missing_method(receipt):
    receipt["probe"]["members"]["createDevelopSnapshot"] = "nil"
    receipt["probe"]["listing"] = {
        "status": "call_error", "return_count": 0, "types": [], "values": []}
    receipt["code"] = "snapshot_probe_failed"
    result = snapshot_write_probe.capability_diagnostic(receipt)
    assert result["classification"] == "observation_failed"
    assert result["public_photo_methods_present"] is False
    assert result["legacy_capability_passed"] is result["write_authorized"] is False


@pytest.mark.parametrize("path", [
    (key,) for key in ("ok", "code", "may_have_written", "probe", "request_id")
] + [
    ("probe", key) for key in ("phase", "target", "members", "listing", "settings",
                               "mutation_performed", "content_verified")
] + [
    ("probe", "members", key) for key in PUBLIC_METHODS + NON_METHODS
] + [
    ("probe", "listing", key) for key in ("status", "return_count", "types", "values")
] + [
    ("probe", "target", key) for key in ("catalog_id", "photo_id", "path")
])
def test_incomplete_receipts_are_rejected_not_given_defaults(receipt, path):
    target = receipt
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    with pytest.raises(bridge.Failure):
        snapshot_write_probe.capability_diagnostic(receipt)


@pytest.mark.parametrize("path,value", [
    (("ok",), True), (("ok",), 0), (("code",), "ok"), (("may_have_written",), 0),
    (("may_have_written",), True), (("request_id",), None), (("request_id",), "bad id"),
    (("request_id",), "a" * 81), (("path",), None), (("path",), "/offline/other.jpg"),
    (("probe",), {}), (("probe", "phase"), "signature"),
    (("probe", "content_verified"), True), (("probe", "mutation_performed"), True),
    (("probe", "settings"), []), (("probe", "settings"), {"bad": float("nan")}),
    (("probe", "settings"), {"bad": object()}), (("probe", "settings"), {"bad": "\ud800"}),
    (("probe", "target", "photo_id"), ""), (("probe", "target", "photo_id"), "bad\n"),
    (("probe", "target", "catalog_id"), "relative.lrcat"),
    (("probe", "target", "path"), "/offline/../photo.jpg"),
    (("probe", "members", "snapshotName"), "parameter"),
    (("probe", "members", "getDevelopSnapshots"), "nil"),
    (("probe", "listing", "return_count"), True),
    (("probe", "listing", "return_count"), 2),
    (("probe", "listing", "status"), "not_callable"),
    (("probe", "listing", "values"), [None]),
    (("probe", "listing", "types"), ["userdata"]),
])
def test_inconsistent_or_non_json_receipts_fail_closed(receipt, path, value):
    target = receipt
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(bridge.Failure):
        snapshot_write_probe.capability_diagnostic(receipt)


def test_forged_success_is_rejected_even_when_code_is_changed_too(receipt):
    receipt.update(ok=True, code="ok")
    with pytest.raises(bridge.Failure):
        snapshot_write_probe.capability_diagnostic(receipt)


def test_a2_v2_receipt_with_nil_observations_passes_and_classifies(receipt):
    receipt["probe"]["gate_version"] = 2
    receipt.update(ok=True, code="ok")
    before = copy.deepcopy(receipt)
    result = snapshot_write_probe.capability_diagnostic(receipt)
    assert result["classification"] == "capability_passed"
    assert result["gate_version"] == 2 and result["legacy_capability_passed"] is True
    assert result["public_photo_methods_present"] is True
    assert result["non_method_observations"] == {
        "copySettingsForSnapshot": "nil", "snapshotName": "nil"}
    assert all(result[key] is False for key in (
        "signature_verified", "content_verified", "write_authorized"))
    assert receipt == before  # v2 diagnostics never tighten or rewrite the receipt.


@pytest.mark.parametrize("member", PUBLIC_METHODS)
def test_a2_v2_receipt_with_missing_gate_member_fails_closed(receipt, member):
    receipt["probe"]["gate_version"] = 2
    receipt["probe"]["members"][member] = "nil"
    if member == "getDevelopSnapshots":
        receipt["probe"]["listing"] = {
            "status": "not_callable", "return_count": 0, "types": [], "values": []}
    before = copy.deepcopy(receipt)
    result = snapshot_write_probe.capability_diagnostic(receipt)
    assert result["classification"] == "public_methods_missing"
    assert result["gate_version"] == 2
    assert result["public_photo_methods_present"] is False
    assert result["legacy_capability_passed"] is False
    assert result["write_authorized"] is False
    assert receipt == before  # v2 diagnostics never tighten or rewrite the receipt.
    with pytest.raises(bridge.Failure, match="snapshot_write_probe_gate_required"):
        snapshot_write_probe.validate_references(
            {"capability_request_id": receipt["request_id"]},
            {receipt["request_id"]: {"action": "snapshot_probe", "state": "done",
                                     "response": receipt}}, "epoch", "instance")


@pytest.mark.parametrize("value", [1, 3, True, "2", 2.0, [], {}])
def test_a2_invalid_gate_versions_are_rejected(receipt, value):
    receipt["probe"]["gate_version"] = value
    receipt.update(ok=True, code="ok")
    with pytest.raises(bridge.Failure):
        snapshot_write_probe.capability_diagnostic(receipt)


def test_a2_forged_v2_success_with_nonfunction_gate_member_is_rejected(receipt):
    receipt["probe"]["gate_version"] = 2
    receipt["probe"]["members"]["applyDevelopSnapshot"] = "nil"
    receipt.update(ok=True, code="ok")
    with pytest.raises(bridge.Failure):
        snapshot_write_probe.capability_diagnostic(receipt)


@pytest.mark.parametrize("extra", [
    {"action": "snapshot_probe"}, {"signature_verified": True}, {"write_authorized": True},
    {"durable": True}, {"observed_result": {}}, {"protocol": 1},
])
def test_only_exact_optional_public_fields_are_accepted(receipt, extra):
    with pytest.raises(bridge.Failure):
        snapshot_write_probe.capability_diagnostic(receipt | extra)


@pytest.mark.parametrize("value", [None, [], "snapshot", False, 1])
def test_bare_sdk_values_are_not_receipts(value):
    with pytest.raises(bridge.Failure):
        snapshot_write_probe.capability_diagnostic(value)


def test_member_only_or_bare_failure_cannot_be_classified(receipt):
    for value in (receipt["probe"]["members"], receipt["probe"],
                  {"ok": False, "code": "sdk_error", "may_have_written": False,
                   "request_id": "a1-probe-1"}):
        with pytest.raises(bridge.Failure):
            snapshot_write_probe.capability_diagnostic(value)
