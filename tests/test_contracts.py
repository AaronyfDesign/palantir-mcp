"""Contract extraction & pure host-driver verification tests.

Verifies that upstream contract literals (CONTRACT_SPEC) across lr_ops, ps_ops,
nx_ops, and nx_host can be statically extracted with ast.literal_eval without
importing runtime modules, and match runtime values verbatim.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from palantir_mcp import lr_ops, nx_host, nx_ops, ps_host, ps_ops

SRC = Path(__file__).resolve().parents[1] / "src" / "palantir_mcp"


def _extract_contract_literal(filename: str) -> dict:
    tree = ast.parse((SRC / filename).read_text(encoding="utf-8"), filename=filename)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "CONTRACT_SPEC":
                    return ast.literal_eval(node.value)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "CONTRACT_SPEC":
                assert node.value is not None
                return ast.literal_eval(node.value)
    raise AssertionError(f"CONTRACT_SPEC literal not found in {filename}")


@pytest.mark.parametrize(
    "filename,module",
    [
        ("lr_ops.py", lr_ops),
        ("ps_ops.py", ps_ops),
        ("nx_ops.py", nx_ops),
        ("nx_host.py", nx_host),
    ],
)
def test_contract_spec_is_ast_literal_extractable_and_matches_runtime(filename, module):
    extracted = _extract_contract_literal(filename)
    assert isinstance(extracted, dict)
    assert extracted == module.CONTRACT_SPEC
    assert extracted.get("contract_version")
    assert extracted.get("host_id")


def test_pure_host_drivers_expose_expected_public_symbols():
    assert callable(nx_host.read_nx_sidecar)
    assert callable(nx_host.write_nx_sidecar)
    assert callable(nx_host.validate_nx_targets)
    assert callable(ps_host.validate_ps_targets)
    assert callable(ps_host.project_ps_params)
    assert ps_host.PSBridgeClient is not None
    assert ps_host.DEFAULT_PS_BRIDGE_PORT == 8770
    assert nx_host.DEFAULT_NX_BRIDGE_PORT == 8769
