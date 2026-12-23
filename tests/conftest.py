import os
from pathlib import Path

import pytest

from palantir_mcp.settings import Settings

PROJECT = Path(__file__).resolve().parents[1]
REPOSITORY = PROJECT


def pytest_addoption(parser):
    parser.addoption("--require-local-fixtures", action="store_true", default=False)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        exiftool=os.environ.get("PALANTIR_EXIFTOOL", "/opt/homebrew/bin/exiftool"),
        log_dir=tmp_path / "logs",
    )


@pytest.fixture(scope="session")
def local_fixtures(request):
    root = Path(os.environ.get("PALANTIR_FIXTURE_ROOT", REPOSITORY.parent / "viewCloud"))
    nef = root / "standard/AYF_6663.NEF"
    preset = root / "color_cloud_xmp/54_Negative T 01a.xmp"
    executable = Path(os.environ.get("PALANTIR_EXIFTOOL", "/opt/homebrew/bin/exiftool"))
    if not all(p.is_file() for p in (nef, preset, executable)):
        message = (
            "需要本地 viewCloud 样张和 ExifTool；可通过 "
            "PALANTIR_FIXTURE_ROOT/PALANTIR_EXIFTOOL 配置"
        )
        if request.config.getoption("--require-local-fixtures"):
            pytest.fail(message)
        pytest.skip(message)
    return {"root": root, "nef": nef, "preset": preset, "exiftool": str(executable)}
