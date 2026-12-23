"""Real MCP stdio against existing local fixtures; no reread dispatch or menu probe.

All originals and sidecars stay read-only. Optional M3 acceptance output contains
validated, redacted raw audit rows, following the M2 append-only artifact style.
"""

import json
import os
import stat
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import anyio
import pytest
from conftest import PROJECT
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_catalog_server import (
    assert_m3_audit,
    assert_m3_config,
    assert_m3_tool_surface,
    catalog_records,
    invalid_catalog_arguments,
)

from palantir_mcp.settings import Level

pytestmark = [pytest.mark.anyio, pytest.mark.integration, pytest.mark.stdio]
# Independent disk oracle: do not import the implementation's suffix set or Catalog.
PHOTO_SUFFIXES = {".nef", ".cr3", ".jpg", ".jpeg", ".dng", ".tif", ".tiff"}


@asynccontextmanager
async def catalog_client(local_fixtures, logs, level=Level.READ, roots=None):
    roots = (local_fixtures["root"],) if roots is None else roots
    arguments = ["-B", "-m", "palantir_mcp.server", "--level", level.value,
                 "--exiftool", local_fixtures["exiftool"], "--log-dir", str(logs)]
    for root in roots:
        arguments.extend(["--allow-root", str(root)])
    parameters = StdioServerParameters(command=sys.executable, args=arguments, cwd=str(PROJECT))
    with anyio.fail_after(90):
        async with stdio_client(parameters) as streams:
            async with ClientSession(*streams) as client:
                initialized = await client.initialize()
                assert initialized.serverInfo.name == "palantir-mcp"
                tools = await client.list_tools()
                assert_m3_tool_surface({tool.name: tool for tool in tools.tools}, level)
                yield client


async def catalog_call(client, arguments, tool="catalog"):
    result = await client.call_tool(tool, arguments)
    assert not result.isError, result.content
    assert result.structuredContent is not None
    return result.structuredContent


def disk_photos(directory):
    return sorted((path for path in directory.iterdir()
                   if path.suffix.casefold() in PHOTO_SUFFIXES
                   and stat.S_ISREG(path.lstat().st_mode)),
                  key=lambda path: (path.name.casefold(), path.name))


def directory_state(*directories):
    """Stat-only fingerprints also detect newly created sidecars/backup directories."""
    state = {}
    for directory in directories:
        for path in [directory, *directory.iterdir()]:
            info = path.lstat()
            state[str(path)] = (info.st_ino, info.st_size, info.st_mtime_ns,
                                info.st_ctime_ns, info.st_mode, info.st_nlink)
    return state


def assert_disk_photo(record, path):
    info = path.stat()
    assert record["path"] == str(path.resolve())
    assert record["name"] == path.name
    assert record["size_bytes"] == info.st_size
    assert type(record["mtime_ns"]) is int
    assert record["mtime_ns"] == info.st_mtime_ns
    assert record["mtime"] == datetime.fromtimestamp(info.st_mtime, UTC).isoformat()
    raw = path.suffix.casefold() in {".nef", ".cr3"}
    base = path.stem if raw else path.name
    sidecars = [candidate for candidate in path.parent.iterdir()
                if candidate.stem == base and candidate.suffix.casefold() == ".xmp"]
    # Real fixtures must not hide ambiguity or symlinks from this independent oracle.
    assert len(sidecars) <= 1
    assert all(not candidate.is_symlink() and candidate.is_file() for candidate in sidecars)
    expected_path = sidecars[0] if sidecars else path.parent / (base + ".xmp")
    sidecar = record["sidecar"]
    assert sidecar["path"] == str(expected_path.resolve())
    assert sidecar["exists"] is expected_path.is_file()
    assert sidecar["lightroom_reads_sidecar"] is raw
    if sidecars:
        side_info = expected_path.stat()
        assert sidecar["mtime_ns"] == side_info.st_mtime_ns
        assert sidecar["mtime"] == datetime.fromtimestamp(side_info.st_mtime, UTC).isoformat()
        delta = side_info.st_mtime_ns - info.st_mtime_ns
        assert sidecar["relative_to_photo"] == (
            "newer" if delta > 0 else "older" if delta < 0 else "same"
        )
    else:
        assert sidecar["mtime_ns"] is None
        assert sidecar["mtime"] is None
        assert sidecar["relative_to_photo"] == "missing"


def assert_disk_page(result, directory, *, query=None, limit=100, offset=0):
    photos = disk_photos(directory)
    matches = [path for path in photos if query is None or query.casefold() in path.name.casefold()]
    page = matches[offset:offset + limit]
    assert result["directory"] == str(directory.resolve())
    assert result["source"] == (
        "directory scan (not Lightroom catalog state; no embedded metadata read)"
    )
    assert result["recursive"] is False
    assert result["query"] == query
    assert result["photo_count"] == len(photos)
    assert result["total"] == len(matches)
    assert result["returned"] == len(page)
    assert result["limit"] == limit
    assert result["offset"] == offset
    assert result["next_offset"] == (
        offset + len(page) if offset + len(page) < len(matches) else None
    )
    assert result["skipped_symlinks"] == sum(
        path.is_symlink() for path in directory.iterdir()
        if path.suffix.casefold() in PHOTO_SUFFIXES
    )
    assert [record["path"] for record in result["photos"]] == [str(path.resolve()) for path in page]
    for record, path in zip(result["photos"], page, strict=True):
        assert_disk_photo(record, path)


def record_m3_acceptance(logs, local_fixtures, tmp_path, level):
    """Never synthesize acceptance rows or mix mock-channel output into this artifact."""
    data = catalog_records(logs)
    assert_m3_audit(data, level)
    assert not any(row["event"] == "catalog/reread" for row in data)
    if os.environ.get("PALANTIR_RECORD_M3_ACCEPTANCE") != "1":
        return
    replacements = [(str(root), marker) for root, marker in (
        (tmp_path, "${M3_TEMP_ROOT}"), (tmp_path.resolve(), "${M3_TEMP_ROOT}"),
        (local_fixtures["root"], "${FIXTURE_ROOT}"),
        (local_fixtures["root"].resolve(), "${FIXTURE_ROOT}"),
        (PROJECT, "${MCP_PROJECT}"), (PROJECT.resolve(), "${MCP_PROJECT}"),
        (Path.home(), "${HOME}"),
    )]

    def redact(value):
        if isinstance(value, str):
            for root, marker in sorted(replacements, key=lambda item: len(item[0]), reverse=True):
                value = value.replace(root, marker)
            return value
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, dict):
            return {key: redact(item) for key, item in value.items()}
        return value

    destination = PROJECT / "logs/m3-acceptance.jsonl"
    destination.parent.mkdir(exist_ok=True)
    prefix = destination.read_bytes() if destination.exists() else b""
    assert not prefix or prefix.endswith(b"\n"), "Refuse to append to a truncated acceptance log"
    with destination.open("a", encoding="utf-8") as stream:
        for row in data:
            stream.write(json.dumps(redact(row), ensure_ascii=False, allow_nan=False) + "\n")
    assert destination.read_bytes().startswith(prefix)


@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
async def test_stdio_m3_schema_and_config(local_fixtures, tmp_path, level, allowed):
    logs = tmp_path / "audit"
    roots = (local_fixtures["root"],) if allowed else ()
    async with catalog_client(local_fixtures, logs, level, roots) as client:
        config = await catalog_call(client, {"action": "get"}, "config")
        assert_m3_config(config, level, roots)
        assert config["exiftool_version"]
        for arguments in (
            {"action": "set", "level": "full"}, {"action": "get", "level": "full"},
            {"action": "get", "allow_roots": [str(local_fixtures["root"])]},
            {"action": "get", "reread": {"permission_granted": True}},
        ):
            assert (await client.call_tool("config", arguments)).isError
        assert await catalog_call(client, {"action": "get"}, "config") == config
    record_m3_acceptance(logs, local_fixtures, tmp_path, level)


@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("subdirectory", ["", "standard"], ids=["fixture-root", "standard"])
async def test_stdio_inventory_matches_all_direct_disk_photos(
    local_fixtures, tmp_path, level, subdirectory,
):
    directory = local_fixtures["root"] / subdirectory
    before = directory_state(directory)
    logs = tmp_path / "audit"
    async with catalog_client(local_fixtures, logs, level) as client:
        arguments = {"action": "list_photos", "directory": str(directory)}
        result = await catalog_call(client, arguments)
        assert_disk_page(result, directory)
        # A full page walk compares the complete disk set, not only the first 100.
        all_records = list(result["photos"])
        next_offset = result["next_offset"]
        while next_offset is not None:
            page = await catalog_call(client, {**arguments, "offset": next_offset})
            assert_disk_page(page, directory, offset=next_offset)
            all_records.extend(page["photos"])
            next_offset = page["next_offset"]
        assert [record["path"] for record in all_records] == [
            str(path.resolve()) for path in disk_photos(directory)
        ]
        assert len({record["path"] for record in all_records}) == len(all_records)
        assert await catalog_call(client, arguments) == result
    assert directory_state(directory) == before
    sidecars = sum(record["sidecar"]["exists"] for record in all_records)
    print(f"M3 {level.value} ${{FIXTURE_ROOT}}/{subdirectory or '.'}: "
          f"photos={len(all_records)}, existing_sidecars={sidecars}")
    record_m3_acceptance(logs, local_fixtures, tmp_path, level)


@pytest.mark.parametrize("filename", ["AYF_6663.NEF", "AYF_6659.JPG", "AYF_6668.JPG"])
async def test_stdio_three_real_sidecar_existence_cases(local_fixtures, tmp_path, filename):
    directory = local_fixtures["root"] / "standard"
    photo = directory / filename
    assert photo.is_file(), f"Required read-only fixture is missing: {filename}"
    before = directory_state(directory)
    logs = tmp_path / "audit"
    async with catalog_client(local_fixtures, logs) as client:
        result = await catalog_call(client, {
            "action": "find_photo", "directory": str(directory), "query": filename,
        })
        assert_disk_page(result, directory, query=filename)
        assert result["returned"] == 1
        assert_disk_photo(result["photos"][0], photo)
    assert directory_state(directory) == before
    print(f"M3 sidecar {filename}: exists={result['photos'][0]['sidecar']['exists']}")
    record_m3_acceptance(logs, local_fixtures, tmp_path, Level.READ)


async def test_stdio_casefold_query_and_pagination(local_fixtures, tmp_path):
    directory = local_fixtures["root"] / "standard"
    before = directory_state(directory)
    logs = tmp_path / "audit"
    async with catalog_client(local_fixtures, logs) as client:
        matches = []
        for query in ("ayf_6663", "AYF_6663", "aYf_6663"):
            result = await catalog_call(client, {
                "action": "find_photo", "directory": str(directory), "query": query,
            })
            assert_disk_page(result, directory, query=query)
            assert result["total"] == result["returned"] == 1
            assert result["photos"][0]["path"] == str(local_fixtures["nef"].resolve())
            matches.append(result["photos"])
        assert matches[0] == matches[1] == matches[2]
        all_paths = []
        offset = 0
        while True:
            page = await catalog_call(client, {"action": "list_photos", "directory": str(directory),
                                               "limit": 3, "offset": offset})
            assert_disk_page(page, directory, limit=3, offset=offset)
            all_paths.extend(record["path"] for record in page["photos"])
            if page["next_offset"] is None:
                break
            offset = page["next_offset"]
        assert all_paths == [str(path.resolve()) for path in disk_photos(directory)]
        empty = await catalog_call(client, {"action": "list_photos", "directory": str(directory),
                                            "limit": 1, "offset": 10_000})
        assert_disk_page(empty, directory, limit=1, offset=10_000)
    assert directory_state(directory) == before
    record_m3_acceptance(logs, local_fixtures, tmp_path, Level.READ)


async def test_stdio_xmp_only_directory_has_zero_photos(local_fixtures, tmp_path):
    directory = local_fixtures["root"] / "color_cloud_xmp"
    xmp_files = [path for path in directory.iterdir()
                 if path.is_file() and path.suffix.casefold() == ".xmp"]
    assert xmp_files and local_fixtures["preset"] in xmp_files
    assert disk_photos(directory) == []
    before = directory_state(directory)
    logs = tmp_path / "audit"
    async with catalog_client(local_fixtures, logs) as client:
        for query in (None, "Negative"):
            arguments = {"action": "list_photos" if query is None else "find_photo",
                         "directory": str(directory)}
            if query is not None:
                arguments["query"] = query
            result = await catalog_call(client, arguments)
            assert_disk_page(result, directory, query=query)
            assert result["photo_count"] == result["total"] == result["returned"] == 0
            assert result["photos"] == []
            assert result["next_offset"] is None
    assert directory_state(directory) == before
    print(f"M3 ${{FIXTURE_ROOT}}/color_cloud_xmp: xmp_files={len(xmp_files)}, photos=0")
    record_m3_acceptance(logs, local_fixtures, tmp_path, Level.READ)


@pytest.mark.parametrize("level", list(Level))
async def test_stdio_invalid_inventory_arguments_are_audited(local_fixtures, tmp_path, level):
    directory = local_fixtures["root"] / "standard"
    before = directory_state(directory)
    logs = tmp_path / "audit"
    # Deliberately never submit reread via this unmocked subprocess. Every invalid
    # actual reread (including permissions/confirmation) has a channel spy in the
    # server tests, so an implementation regression cannot reach Lightroom here.
    invalid = [arguments for _, arguments in invalid_catalog_arguments(
        str(directory), str(local_fixtures["nef"])
    ) if arguments.get("action") != "reread"]
    invalid.extend({"action": "find_photo", "directory": str(directory), "query": query}
                   for query in ("", " \t ", "a\x00b", "x" * 256, True))
    async with catalog_client(local_fixtures, logs, level) as client:
        for arguments in invalid:
            denied = await client.call_tool("catalog", arguments)
            assert denied.isError, arguments
    assert directory_state(directory) == before
    data = catalog_records(logs)
    completions = [row for row in data if row["event"] == "tools/call"
                   and row["status"] != "started"]
    assert len(completions) == len(invalid)
    assert all(row["status"] == "error" for row in completions)
    assert "PRIVATE-INJECTED-COMMAND" not in json.dumps(data)
    record_m3_acceptance(logs, local_fixtures, tmp_path, level)
