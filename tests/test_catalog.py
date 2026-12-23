"""Offline directory inventory tests; all filesystem writes stay inside tmp_path."""

import json
import os
import socket
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import palantir_mcp.catalog as catalog_module
from palantir_mcp.catalog import Catalog
from palantir_mcp.files import FilePolicy

PHOTO_MTIME_NS = 1_700_000_000_000_000_000
PHOTO_BYTES = b"offline photo stub; deliberately not an encoded image"
SUFFIX_CASES = [
    (".nef", True), (".NEF", True), (".NeF", True),
    (".cr3", True), (".CR3", True), (".Cr3", True),
    (".jpg", False), (".JPG", False), (".JpG", False),
    (".jpeg", False), (".JPEG", False), (".JpEg", False),
    (".dng", False), (".DNG", False), (".DnG", False),
    (".tif", False), (".TIF", False), (".TiF", False),
    (".tiff", False), (".TIFF", False), (".TiFf", False),
]
SIDECAR_CASES = [
    (".NEF", True), (".CR3", True), (".JPG", False), (".JPEG", False),
    (".DNG", False), (".TIF", False), (".TIFF", False),
]


@pytest.fixture
def catalog(tmp_path, settings):
    return Catalog(replace(
        settings, allow_roots=(tmp_path,), exiftool=str(tmp_path / "no-exiftool")
    ))


def _photo(directory, name):
    path = directory / name
    path.write_bytes(PHOTO_BYTES)
    os.utime(path, ns=(PHOTO_MTIME_NS, PHOTO_MTIME_NS))
    return path


def _names(result):
    return [photo["name"] for photo in result["photos"]]


def _directory_call(catalog, method, value):
    if method == "scan":
        return catalog.scan(value)
    return getattr(catalog.policy, method)(value)


def _forbidden_io(*args, **kwargs):
    pytest.fail("Directory inventory must not open content or invoke external services")


@pytest.mark.parametrize(("suffix", "raw"), SUFFIX_CASES)
def test_supported_photo_suffixes_and_missing_sidecar(catalog, tmp_path, suffix, raw):
    image = _photo(tmp_path, "session.edit.01" + suffix)
    record = catalog.photo(str(image))
    expected_sidecar = (image.stem if raw else image.name) + ".xmp"

    assert record == {
        "path": str(image.resolve()),
        "name": image.name,
        "size_bytes": len(PHOTO_BYTES),
        "mtime_ns": PHOTO_MTIME_NS,
        "mtime": "2023-11-14T22:13:20+00:00",
        "sidecar": {
            "path": str(tmp_path.resolve() / expected_sidecar),
            "exists": False,
            "mtime": None,
            "mtime_ns": None,
            "relative_to_photo": "missing",
            "lightroom_reads_sidecar": raw,
        },
    }
    result = catalog.scan(str(tmp_path))
    assert result["photos"] == [record]
    assert result["photo_count"] == result["total"] == result["returned"] == 1
    assert result["next_offset"] is None
    assert not (tmp_path / expected_sidecar).exists()


@pytest.mark.parametrize(("suffix", "raw"), SIDECAR_CASES)
@pytest.mark.parametrize("xmp_suffix", [".xmp", ".XMP", ".xMp"])
def test_raw_stem_vs_non_raw_full_filename_sidecars(
    catalog, tmp_path, suffix, raw, xmp_suffix
):
    image = _photo(tmp_path, "session.edit.01" + suffix)
    base = image.stem if raw else image.name
    wrong_base = image.name if raw else image.stem
    sidecar = tmp_path / (base + xmp_suffix)
    sidecar.write_bytes(b"not XML: inventory does not parse sidecar content")
    (tmp_path / (wrong_base + ".xmp")).write_bytes(b"wrong naming convention")

    record = catalog.photo(str(image))
    assert record["sidecar"]["path"] == str(sidecar.resolve())
    assert record["sidecar"]["exists"] is True
    assert record["sidecar"]["lightroom_reads_sidecar"] is raw
    assert record["sidecar"]["mtime_ns"] == sidecar.stat().st_mtime_ns
    assert catalog.scan(str(tmp_path))["photos"] == [record]


@pytest.mark.parametrize(("suffix", "raw"), SIDECAR_CASES)
def test_wrong_sidecar_convention_is_not_a_fallback(catalog, tmp_path, suffix, raw):
    image = _photo(tmp_path, "paired" + suffix)
    wrong_base = image.name if raw else image.stem
    (tmp_path / (wrong_base + ".XMP")).touch()

    record = catalog.photo(str(image))
    base = image.stem if raw else image.name
    assert record["sidecar"] == {
        "path": str(tmp_path.resolve() / (base + ".xmp")),
        "exists": False,
        "mtime": None,
        "mtime_ns": None,
        "relative_to_photo": "missing",
        "lightroom_reads_sidecar": raw,
    }


def test_raw_and_rgb_with_same_stem_do_not_share_rgb_sidecars(catalog, tmp_path):
    for name in ("pair.NEF", "pair.CR3", "pair.JPEG", "pair.DNG", "pair.TIFF"):
        _photo(tmp_path, name)
    for name in ("pair.xmp", "pair.JPEG.xmp", "pair.DNG.xmp", "pair.TIFF.xmp"):
        (tmp_path / name).touch()

    result = catalog.scan(str(tmp_path))
    sidecars = {p["name"]: Path(p["sidecar"]["path"]).name for p in result["photos"]}
    assert sidecars == {
        "pair.NEF": "pair.xmp", "pair.CR3": "pair.xmp", "pair.JPEG": "pair.JPEG.xmp",
        "pair.DNG": "pair.DNG.xmp", "pair.TIFF": "pair.TIFF.xmp",
    }
    assert result["photo_count"] == result["total"] == 5


@pytest.mark.parametrize(
    ("suffix", "alias_suffix", "raw"),
    [(".NEF", ".nEf", True), (".CR3", ".cR3", True),
     (".JPG", ".jPg", False), (".JPEG", ".jPeG", False)],
)
@pytest.mark.parametrize("reuse_entries", [False, True], ids=["enumerate", "supplied-entries"])
def test_case_variant_photo_input_recovers_actual_entry_and_sidecar(
    catalog, tmp_path, suffix, alias_suffix, raw, reuse_entries
):
    image = _photo(tmp_path, "Photo" + suffix)
    alias = tmp_path / ("pHoTo" + alias_suffix)
    base = image.stem if raw else image.name
    sidecar = tmp_path / (base + ".xmp")
    sidecar.write_bytes(b"sidecar belonging to the actual photo entry")
    entries = catalog.entries(tmp_path) if reuse_entries else None

    canonical = catalog.photo(str(image), entries=entries)
    assert canonical["name"] == image.name
    assert canonical["path"] == str(image.resolve())
    assert canonical["sidecar"]["path"] == str(sidecar.resolve())
    assert canonical["sidecar"]["exists"] is True
    assert canonical["sidecar"]["lightroom_reads_sidecar"] is raw
    assert catalog.scan(str(tmp_path))["photos"] == [canonical]

    if alias.exists():
        assert alias.samefile(image)
        assert alias.name not in [entry.name for entry in tmp_path.iterdir()]
        recovered = catalog.photo(str(alias), entries=entries)
        # Verify the real spelling, not just that both spellings identify one inode.
        assert recovered == canonical
        assert recovered["name"] == "Photo" + suffix
        assert Path(recovered["sidecar"]["path"]).name == base + ".xmp"
    else:
        # A sensitive filesystem must not invent a case-insensitive photo lookup.
        with pytest.raises(FileNotFoundError):
            catalog.photo(str(alias), entries=entries)


@pytest.mark.parametrize(("suffix", "raw"), SIDECAR_CASES)
def test_sidecar_stem_case_follows_filesystem_identity_not_casefold_guessing(
    catalog, tmp_path, suffix, raw
):
    image = _photo(tmp_path, "Photo" + suffix)
    base = image.stem if raw else image.name
    sidecar = tmp_path / (base.lower() + ".XMP")
    sidecar.write_bytes(b"sidecar with a differently cased stem")
    expected = tmp_path / (base + ".XMP")
    record = catalog.photo(str(image))

    assert record["name"] == image.name
    assert record["path"] == str(image.resolve())
    assert record["sidecar"]["lightroom_reads_sidecar"] is raw
    if expected.exists():
        assert expected.samefile(sidecar)
        assert record["sidecar"]["exists"] is True
        assert record["sidecar"]["path"] == str(sidecar.resolve())
        assert record["sidecar"]["mtime_ns"] == sidecar.stat().st_mtime_ns
        assert record["sidecar"]["relative_to_photo"] != "missing"
    else:
        # Merely casefold-equal names do not establish identity on a sensitive volume.
        assert sidecar.is_file()
        assert record["sidecar"] == {
            "path": str(tmp_path.resolve() / (base + ".xmp")),
            "exists": False,
            "mtime": None,
            "mtime_ns": None,
            "relative_to_photo": "missing",
            "lightroom_reads_sidecar": raw,
        }
    assert catalog.scan(str(tmp_path))["photos"] == [record]

    alias = tmp_path / ("pHoTo" + suffix.lower())
    if alias.exists():
        assert alias.samefile(image)
        assert catalog.photo(str(alias)) == record
    else:
        with pytest.raises(FileNotFoundError):
            catalog.photo(str(alias))


@pytest.mark.parametrize("jpeg_suffix", [".JPG", ".JPEG"])
@pytest.mark.parametrize("sidecar_case", ["exact", "lower-stem"])
@pytest.mark.parametrize("present", ["raw-only", "jpeg-only", "both"])
def test_case_variant_paths_preserve_raw_jpeg_sidecar_isolation(
    catalog, tmp_path, jpeg_suffix, sidecar_case, present
):
    raw = _photo(tmp_path, "Photo.NEF")
    jpeg = _photo(tmp_path, "Photo" + jpeg_suffix)
    raw_base = raw.stem if sidecar_case == "exact" else raw.stem.lower()
    jpeg_base = jpeg.name if sidecar_case == "exact" else jpeg.name.lower()
    raw_sidecar = tmp_path / (raw_base + ".XMP")
    jpeg_sidecar = tmp_path / (jpeg_base + ".XMP")
    if present in ("raw-only", "both"):
        raw_sidecar.write_bytes(b"RAW-only edits")
    if present in ("jpeg-only", "both"):
        jpeg_sidecar.write_bytes(b"JPEG-only edits, never RAW edits")
    if present == "both":
        assert not raw_sidecar.samefile(jpeg_sidecar)

    result = catalog.scan(str(tmp_path))
    records = {photo["name"]: photo for photo in result["photos"]}
    assert result["photo_count"] == result["total"] == result["returned"] == 2
    assert set(records) == {raw.name, jpeg.name}
    for image, sidecar, is_raw in ((raw, raw_sidecar, True), (jpeg, jpeg_sidecar, False)):
        record = records[image.name]
        base = image.stem if is_raw else image.name
        expected = tmp_path / (base + ".XMP")
        assert record["path"] == str(image.resolve())
        assert record["sidecar"]["lightroom_reads_sidecar"] is is_raw
        if expected.exists():
            assert sidecar.is_file()
            assert expected.samefile(sidecar)
            assert record["sidecar"]["exists"] is True
            assert record["sidecar"]["path"] == str(sidecar.resolve())
            assert record["sidecar"]["mtime_ns"] == sidecar.stat().st_mtime_ns
        else:
            assert record["sidecar"] == {
                "path": str(tmp_path.resolve() / (base + ".xmp")),
                "exists": False,
                "mtime": None,
                "mtime_ns": None,
                "relative_to_photo": "missing",
                "lightroom_reads_sidecar": is_raw,
            }
        assert catalog.photo(str(image)) == record
        alias = tmp_path / ("pHoTo" + image.suffix.lower())
        if alias.exists():
            assert alias.samefile(image)
            assert catalog.photo(str(alias)) == record
        else:
            with pytest.raises(FileNotFoundError):
                catalog.photo(str(alias))


@pytest.mark.parametrize("suffix", [".NEF", ".JPEG"])
def test_casefold_equal_sidecar_with_different_inode_is_not_selected(
    catalog, tmp_path, monkeypatch, suffix
):
    image = _photo(tmp_path, "Photo" + suffix)
    base = image.stem if suffix == ".NEF" else image.name
    expected = tmp_path / (base + ".XMP")
    expected.write_bytes(b"the real sidecar")
    other = tmp_path / "different-inode"
    other.mkdir()
    candidate = other / (base.lower() + ".XMP")
    candidate.write_bytes(b"casefold-equal name, but unrelated content")
    assert expected.exists()
    assert candidate.stem != base
    assert candidate.stem.casefold() == base.casefold()
    assert not candidate.samefile(expected)
    canonical = catalog.photo(str(image))
    monkeypatch.setattr(catalog, "entries", lambda directory: [image, candidate, expected])

    assert catalog.photo(str(image)) == canonical
    assert catalog.scan(str(tmp_path))["photos"] == [canonical]
    assert canonical["sidecar"]["exists"] is True
    assert canonical["sidecar"]["path"] == str(expected.resolve())


@pytest.mark.parametrize(("suffix", "raw"), SIDECAR_CASES)
@pytest.mark.parametrize(
    ("delta_ns", "relation"), [(None, "missing"), (-1, "older"), (0, "same"), (1, "newer")]
)
def test_sidecar_relation_uses_nanoseconds_not_float_seconds(
    catalog, tmp_path, suffix, raw, delta_ns, relation
):
    image = _photo(tmp_path, "timed" + suffix)
    base = image.stem if raw else image.name
    sidecar = tmp_path / (base + ".xmp")
    if delta_ns is not None:
        sidecar.touch()
        side_ns = PHOTO_MTIME_NS + delta_ns
        os.utime(sidecar, ns=(side_ns, side_ns))
        if sidecar.stat().st_mtime_ns != side_ns:
            pytest.skip("The temporary filesystem does not preserve nanosecond mtimes")
        # These floats are identical even when the underlying nanoseconds differ.
        assert image.stat().st_mtime == sidecar.stat().st_mtime

    record = catalog.scan(str(tmp_path))["photos"][0]
    assert record["mtime_ns"] == PHOTO_MTIME_NS
    assert record["sidecar"]["relative_to_photo"] == relation
    assert record["sidecar"]["exists"] is (delta_ns is not None)
    if delta_ns is None:
        assert record["sidecar"]["mtime_ns"] is None
        assert record["sidecar"]["mtime"] is None
    else:
        assert record["sidecar"]["mtime_ns"] == PHOTO_MTIME_NS + delta_ns
        moment = datetime.fromisoformat(record["sidecar"]["mtime"])
        assert moment.tzinfo == UTC
        assert moment.timestamp() == sidecar.stat().st_mtime


def test_empty_directory_response_contract(catalog, tmp_path):
    assert catalog.scan(str(tmp_path)) == {
        "directory": str(tmp_path.resolve()),
        "source": "directory scan (not Lightroom catalog state; no embedded metadata read)",
        "recursive": False,
        "query": None,
        "photo_count": 0,
        "total": 0,
        "offset": 0,
        "limit": 100,
        "returned": 0,
        "next_offset": None,
        "skipped_symlinks": 0,
        "photos": [],
    }


def test_sidecar_only_directory_is_not_a_photo_catalog(catalog, tmp_path):
    for name in ("orphan.xmp", "other.XMP", "missing.JPEG.xMp"):
        (tmp_path / name).write_bytes(b"not XML")
    result = catalog.scan(str(tmp_path))
    assert result["photo_count"] == result["total"] == result["returned"] == 0
    assert result["photos"] == []
    assert result["next_offset"] is None


@pytest.mark.parametrize("suffix", [".png", ".gif", ".arw", ".heic", ".NEF.bak", ".xmp", ""])
def test_unrecognized_suffixes_are_ignored_and_rejected_by_photo(catalog, tmp_path, suffix):
    image = _photo(tmp_path, "unsupported" + suffix)
    assert catalog.scan(str(tmp_path))["photos"] == []
    with pytest.raises(ValueError, match="文件类型"):
        catalog.photo(str(image))


def test_scan_does_not_recurse_or_treat_photo_named_directories_as_photos(catalog, tmp_path):
    _photo(tmp_path, "top.JPEG")
    child = tmp_path / "nested.NEF"
    child.mkdir()
    _photo(child, "hidden.CR3")
    (child / "hidden.xmp").symlink_to(child / "absent.xmp")

    result = catalog.scan(str(tmp_path))
    assert _names(result) == ["top.JPEG"]
    assert result["recursive"] is False
    assert result["photo_count"] == result["total"] == result["returned"] == 1
    assert result["skipped_symlinks"] == 0


def test_scan_skips_fifo_with_photo_extension(catalog, tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO creation is unavailable")
    os.mkfifo(tmp_path / "pipe.NEF")
    _photo(tmp_path, "regular.JPG")
    result = catalog.scan(str(tmp_path))
    assert _names(result) == ["regular.JPG"]
    assert result["photo_count"] == result["total"] == 1
    assert result["skipped_symlinks"] == 0


def test_scan_skips_unix_socket_with_photo_extension(catalog, tmp_path, monkeypatch):
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("Unix sockets are unavailable")
    # A relative bind avoids the platform's short Unix socket path limit.
    monkeypatch.chdir(tmp_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as endpoint:
        endpoint.bind("endpoint.TIFF")
        _photo(tmp_path, "regular.NEF")
        result = catalog.scan(str(tmp_path))
    assert _names(result) == ["regular.NEF"]
    assert result["photo_count"] == result["total"] == 1
    assert result["skipped_symlinks"] == 0


def test_photo_symlinks_are_counted_and_skipped_without_following_targets(tmp_path, settings):
    root = tmp_path / "allowed"
    root.mkdir()
    image = _photo(root, "real.JPEG")
    outside = _photo(tmp_path, "outside.NEF")
    directory = root / "child"
    directory.mkdir()
    opaque = root / "opaque.bin"
    opaque.touch()
    for name, target in (
        ("alias.jpg", image), ("escape.CR3", outside),
        ("broken.DNG", tmp_path / "missing.DNG"), ("directory.TIFF", directory),
        ("not-an-image.NEF", opaque),
    ):
        (root / name).symlink_to(target)
    (root / "unrelated.xmp").symlink_to(tmp_path / "missing.xmp")
    (root / "unrelated.txt").symlink_to(outside)

    result = Catalog(replace(settings, allow_roots=(root,))).scan(str(root))
    assert _names(result) == ["real.JPEG"]
    assert result["photo_count"] == result["total"] == result["returned"] == 1
    assert result["skipped_symlinks"] == 5


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("strasse", ["Straße.NEF", "STRASSEN.cr3"]),
        ("jPeG", ["Mixed.JpEg"]),
        ("[01]", ["literal[01].jpg"]),
        ("*", ["literal*star.NEF"]),
        ("?", ["literal?question.CR3"]),
        ("[!a]", ["literal[!a].TIF"]),
        ("\\", ["slash\\name.DNG"]),
        ("京都", ["旅途·京都.TIFF"]),
        (" spaced ", ["has spaced photo.jpg"]),
        ("not-present", []),
        ("/", []),
    ],
)
def test_query_is_casefolded_literal_filename_substring(catalog, tmp_path, query, expected):
    names = [
        "Straße.NEF", "STRASSEN.cr3", "Mixed.JpEg", "literal[01].jpg", "literal0.jpg",
        "literal1.jpg", "literal*star.NEF", "literal?question.CR3", "literal[!a].TIF",
        "slash\\name.DNG", "旅途·京都.TIFF", "has spaced photo.jpg",
    ]
    for name in reversed(names):
        _photo(tmp_path, name)
    (tmp_path / "not-present.xmp").touch()

    result = catalog.scan(str(tmp_path), query=query)
    assert _names(result) == expected
    assert result["query"] == query
    assert result["photo_count"] == len(names)
    assert result["total"] == result["returned"] == len(expected)
    assert result["next_offset"] is None


@pytest.mark.parametrize("query", ["x" * 255, "字" * 255])
def test_query_maximum_length_counts_characters(catalog, tmp_path, query):
    result = catalog.scan(str(tmp_path), query=query)
    assert result["query"] == query
    assert result["total"] == 0


@pytest.mark.parametrize(
    "query", ["", " \t\n ", "\x00", "a\x00b", "x" * 256, "字" * 256,
              True, False, 0, 1.5, [], {}, b"photo"]
)
def test_invalid_query_is_rejected_before_directory_enumeration(
    catalog, tmp_path, monkeypatch, query
):
    monkeypatch.setattr(catalog, "entries", _forbidden_io)
    with pytest.raises(ValueError, match="query"):
        catalog.scan(str(tmp_path), query=query)


@pytest.mark.parametrize("limit", [0, -1, 501, 10**30, True, False, 1.0, "1", None, [], {}])
def test_limit_requires_bounded_plain_integer(catalog, tmp_path, monkeypatch, limit):
    monkeypatch.setattr(catalog, "entries", _forbidden_io)
    with pytest.raises(ValueError, match="limit"):
        catalog.scan(str(tmp_path), limit=limit)


@pytest.mark.parametrize("offset", [-1, 10_001, 10**30, True, False, 0.0, "0", None, [], {}])
def test_offset_requires_bounded_plain_integer(catalog, tmp_path, monkeypatch, offset):
    monkeypatch.setattr(catalog, "entries", _forbidden_io)
    with pytest.raises(ValueError, match="offset"):
        catalog.scan(str(tmp_path), offset=offset)


@pytest.mark.parametrize(
    ("limit", "offset", "expected", "next_offset"),
    [
        (1, 0, ["A.NEF"], 1),
        (2, 0, ["A.NEF", "B.CR3"], 2),
        (2, 1, ["B.CR3", "c.DNG"], 3),
        (2, 3, ["d.JpG", "E.TIFF"], None),
        (2, 4, ["E.TIFF"], None),
        (2, 5, [], None),
        (2, 6, [], None),
        (500, 0, ["A.NEF", "B.CR3", "c.DNG", "d.JpG", "E.TIFF"], None),
        (1, 10_000, [], None),
    ],
)
def test_pagination_boundaries_and_repeatable_order(
    catalog, tmp_path, limit, offset, expected, next_offset
):
    for name in ("E.TIFF", "d.JpG", "c.DNG", "B.CR3", "A.NEF"):
        _photo(tmp_path, name)
    (tmp_path / "00-ignore.xmp").touch()
    (tmp_path / "01-ignore.txt").touch()

    result = catalog.scan(str(tmp_path), limit=limit, offset=offset)
    assert _names(result) == expected
    assert result["photo_count"] == result["total"] == 5
    assert result["returned"] == len(expected)
    assert result["limit"] == limit
    assert result["offset"] == offset
    assert result["next_offset"] == next_offset
    assert catalog.scan(str(tmp_path), limit=limit, offset=offset) == result


def test_filtering_precedes_pagination_and_only_page_photos_are_inspected(
    catalog, tmp_path, monkeypatch
):
    for name in ("e-keep.TIFF", "d-drop.jpg", "c-KEEP.CR3", "b-drop.DNG", "a-keep.NEF"):
        _photo(tmp_path, name)
    inspect = Mock(wraps=catalog.photo)
    monkeypatch.setattr(catalog, "photo", inspect)

    result = catalog.scan(str(tmp_path), query="keep", limit=1, offset=1)
    assert _names(result) == ["c-KEEP.CR3"]
    assert result["photo_count"] == 5
    assert result["total"] == 3
    assert result["returned"] == 1
    assert result["next_offset"] == 2
    assert inspect.call_count == 1
    assert inspect.call_args.args[0] == str((tmp_path / "c-KEEP.CR3").resolve())


def test_entries_sort_casefold_ties_by_original_name(catalog, tmp_path, monkeypatch):
    names = ["b.jpg", "a.nef", "a.NEF", "Z.CR3", "A.nef", "B.JPG"]
    expected = ["A.nef", "a.NEF", "a.nef", "B.JPG", "b.jpg", "Z.CR3"]
    # No physical case-colliding files are needed, including on default APFS.
    for order in (names, list(reversed(names))):
        entries = [SimpleNamespace(path=str(tmp_path / name)) for name in order]

        @contextmanager
        def scandir(directory, entries=entries):
            assert directory == tmp_path
            yield iter(entries)

        monkeypatch.setattr(catalog_module.os, "scandir", scandir)
        assert [path.name for path in catalog.entries(tmp_path)] == expected


@pytest.mark.parametrize("method", ["resolve", "directory", "scan"])
@pytest.mark.parametrize("value", ["", ".", "relative/folder", "\x00", "/tmp/a\x00b",
                                  "https://example.com/photos"])
def test_directory_path_must_be_absolute_and_nul_free(catalog, method, value):
    with pytest.raises(ValueError, match="绝对|有效"):
        _directory_call(catalog, method, value)


@pytest.mark.parametrize("method", ["directory", "scan"])
@pytest.mark.parametrize("kind", ["regular", "fifo", "symlink-to-file"])
def test_directory_rejects_existing_non_directories(catalog, tmp_path, method, kind):
    path = tmp_path / "not-a-directory"
    if kind == "regular":
        path.touch()
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO creation is unavailable")
        os.mkfifo(path)
    else:
        target = _photo(tmp_path, "target.NEF")
        path.symlink_to(target)
    with pytest.raises(ValueError, match="不是目录"):
        _directory_call(catalog, method, str(path))


@pytest.mark.parametrize("method", ["resolve", "directory", "scan"])
@pytest.mark.parametrize("kind", ["missing", "dangling-symlink"])
def test_directory_requires_existing_target(catalog, tmp_path, method, kind):
    path = tmp_path / "absent"
    if kind == "dangling-symlink":
        path.symlink_to(tmp_path / "missing-target", target_is_directory=True)
    with pytest.raises(FileNotFoundError):
        _directory_call(catalog, method, str(path))


@pytest.mark.parametrize("method", ["resolve", "directory", "scan"])
@pytest.mark.parametrize("escape", ["outside", "prefix-sibling", "dot-dot", "directory-symlink"])
def test_allow_root_rejects_directory_escapes(tmp_path, settings, method, escape):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sibling = tmp_path / "allowed-looking-prefix"
    sibling.mkdir()
    link = allowed / "escape"
    link.symlink_to(outside, target_is_directory=True)
    value = {
        "outside": outside,
        "prefix-sibling": sibling,
        "dot-dot": allowed / ".." / "outside",
        "directory-symlink": link,
    }[escape]
    bounded = Catalog(replace(settings, allow_roots=(allowed,)))
    with pytest.raises(ValueError, match="allow-root.*范围"):
        _directory_call(bounded, method, str(value))


@pytest.mark.parametrize("method", ["resolve", "directory", "scan"])
@pytest.mark.parametrize("target_kind", ["root", "descendant", "second-root", "internal-symlink"])
def test_allow_roots_accept_exact_roots_descendants_and_resolved_internal_links(
    tmp_path, settings, method, target_kind
):
    first = tmp_path / "first"
    nested = first / "nested"
    nested.mkdir(parents=True)
    second = tmp_path / "second"
    second.mkdir()
    alias = first / "alias"
    alias.symlink_to(nested, target_is_directory=True)
    value = {"root": first, "descendant": nested, "second-root": second,
             "internal-symlink": alias}[target_kind]
    bounded = Catalog(replace(settings, allow_roots=(first, second)))

    result = _directory_call(bounded, method, str(value))
    assert (result["directory"] if method == "scan" else str(result)) == str(value.resolve())


def test_allow_root_symlink_is_resolved_at_configuration_time(tmp_path, settings):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    bounded = Catalog(replace(settings, allow_roots=(alias,)))
    assert bounded.policy.directory(str(real)) == real.resolve()
    assert bounded.scan(str(alias))["directory"] == str(real.resolve())


def test_missing_allow_root_does_not_disable_root_enforcement(tmp_path, settings):
    policy = FilePolicy(replace(settings, allow_roots=(tmp_path / "missing-root",)))
    with pytest.raises(ValueError, match="范围"):
        policy.directory(str(tmp_path))


def test_empty_allow_roots_allow_read_only_directory_inventory(tmp_path, settings):
    unbounded = Catalog(replace(settings, allow_roots=()))
    _photo(tmp_path, "unrestricted.CR3")
    assert unbounded.policy.directory(str(tmp_path)) == tmp_path.resolve()
    assert _names(unbounded.scan(str(tmp_path))) == ["unrestricted.CR3"]


def test_directory_expands_home_and_normalizes_existing_dot_segments(
    catalog, tmp_path, monkeypatch
):
    child = tmp_path / "photos"
    nested = child / "nested"
    nested.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert catalog.policy.directory("~/photos") == child.resolve()
    result = catalog.scan(str(child) + "/./nested/..")
    assert result["directory"] == str(child.resolve())


def test_photo_enforces_allow_roots(tmp_path, settings):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = _photo(tmp_path, "outside.CR3")
    bounded = Catalog(replace(settings, allow_roots=(allowed,)))
    with pytest.raises(ValueError, match="范围"):
        bounded.photo(str(outside))


@pytest.mark.parametrize("suffix", [".NEF", ".JPEG"])
@pytest.mark.parametrize("target_kind", ["inside", "outside", "missing"])
def test_matching_sidecar_symlinks_are_rejected_even_when_target_is_allowed(
    tmp_path, settings, suffix, target_kind
):
    root = tmp_path / "allowed"
    root.mkdir()
    image = _photo(root, "linked" + suffix)
    target = (root if target_kind == "inside" else tmp_path) / "target.xmp"
    if target_kind != "missing":
        target.write_bytes(b"sidecar target must never be read")
    base = image.stem if suffix == ".NEF" else image.name
    (root / (base + ".xMp")).symlink_to(target)
    bounded = Catalog(replace(settings, allow_roots=(root,)))

    with pytest.raises(ValueError, match="符号链接边车"):
        bounded.photo(str(image))
    with pytest.raises(ValueError, match="符号链接边车"):
        bounded.scan(str(root))


def test_sidecar_symlink_is_not_hidden_by_regular_candidate(catalog, tmp_path, monkeypatch):
    image = _photo(tmp_path, "pair.NEF")
    regular = tmp_path / "pair.xmp"
    regular.touch()
    other = tmp_path / "other"
    other.mkdir()
    link = other / "pair.XMP"
    link.symlink_to(regular)
    monkeypatch.setattr(catalog, "entries", lambda directory: [regular, link])
    with pytest.raises(ValueError, match="符号链接边车"):
        catalog.photo(str(image))


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_matching_non_regular_sidecar_is_rejected(catalog, tmp_path, kind):
    image = _photo(tmp_path, "nonregular.CR3")
    sidecar = tmp_path / "nonregular.xmp"
    if kind == "directory":
        sidecar.mkdir()
    else:
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO creation is unavailable")
        os.mkfifo(sidecar)
    with pytest.raises(ValueError, match="普通文件"):
        catalog.photo(str(image))
    with pytest.raises(ValueError, match="普通文件"):
        catalog.scan(str(tmp_path))


@pytest.mark.parametrize("has_sidecar", [False, True], ids=["missing-sidecar", "existing-sidecar"])
def test_unrelated_sidecar_symlink_does_not_poison_inventory(catalog, tmp_path, has_sidecar):
    image = _photo(tmp_path, "safe.NEF")
    if has_sidecar:
        (tmp_path / "safe.XMP").write_bytes(b"the matching sidecar")
    canonical = catalog.photo(str(image))
    (tmp_path / "unrelated.XMP").symlink_to(tmp_path / "missing.xmp")
    record = catalog.photo(str(image))
    assert record == canonical
    assert record["sidecar"]["exists"] is has_sidecar
    assert catalog.scan(str(tmp_path))["photos"] == [record]


@pytest.mark.parametrize("suffix", [".NEF", ".JPEG"])
def test_distinct_case_variant_sidecars_are_ambiguous_on_case_sensitive_volumes(
    catalog, tmp_path, suffix
):
    image = _photo(tmp_path, "ambiguous" + suffix)
    base = image.stem if suffix == ".NEF" else image.name
    lower = tmp_path / (base + ".xmp")
    upper = tmp_path / (base + ".XMP")
    lower.write_bytes(b"lowercase sidecar")
    if upper.exists():
        # On an insensitive volume these names are aliases, not two conflicting files.
        assert lower.samefile(upper)
        assert (lower.stat().st_dev, lower.stat().st_ino) == (
            upper.stat().st_dev, upper.stat().st_ino
        )
        assert [p.name for p in tmp_path.iterdir() if p.suffix.lower() == ".xmp"] == [
            lower.name
        ]
        record = catalog.photo(str(image))
        assert record["sidecar"]["exists"] is True
        assert record["sidecar"]["path"] == str(lower.resolve())
        assert record["sidecar"]["mtime_ns"] == lower.stat().st_mtime_ns
        assert record["sidecar"]["lightroom_reads_sidecar"] is (suffix == ".NEF")
        # Even supplied entries containing both aliases must deduplicate the same inode.
        assert catalog.photo(str(image), entries=[image, lower, upper]) == record
        result = catalog.scan(str(tmp_path))
        assert result["photos"] == [record]
        assert result["photo_count"] == result["total"] == result["returned"] == 1
    else:
        upper.write_bytes(b"different uppercase sidecar")
        assert not lower.samefile(upper)
        with pytest.raises(ValueError, match="多个.*XMP.*拒绝猜测"):
            catalog.photo(str(image))
        with pytest.raises(ValueError, match="多个.*XMP.*拒绝猜测"):
            catalog.scan(str(tmp_path))


@pytest.mark.parametrize("suffix", [".NEF", ".JPEG"])
@pytest.mark.parametrize("upper_extension", [".XMP", ".xMp"])
def test_ambiguous_sidecars_via_entries_work_on_case_insensitive_volumes(
    catalog, tmp_path, monkeypatch, suffix, upper_extension
):
    image = _photo(tmp_path, "ambiguous" + suffix)
    base = image.stem if suffix == ".NEF" else image.name
    lower = tmp_path / (base + ".xmp")
    # Separate temporary directories provide distinct inodes on every filesystem.
    other = tmp_path / "case-variant-entry"
    other.mkdir()
    upper = other / (base + upper_extension)
    lower.write_bytes(b"different content: lower")
    upper.write_bytes(b"different content: upper")
    assert not lower.samefile(upper)
    monkeypatch.setattr(catalog, "entries", lambda directory: [image, lower, upper])

    with pytest.raises(ValueError, match="多个.*XMP.*拒绝猜测"):
        catalog.photo(str(image))
    with pytest.raises(ValueError, match="多个.*XMP.*拒绝猜测"):
        catalog.scan(str(tmp_path))


def test_samefile_sidecar_aliases_are_deduplicated(catalog, tmp_path, monkeypatch):
    image = _photo(tmp_path, "deduplicate.NEF")
    lower = tmp_path / "deduplicate.xmp"
    lower.write_bytes(b"one inode")
    other = tmp_path / "alias-entry"
    other.mkdir()
    upper = other / "deduplicate.XMP"
    upper.hardlink_to(lower)
    assert lower.samefile(upper)
    monkeypatch.setattr(catalog, "entries", lambda directory: [image, lower, upper, lower])

    sidecar = catalog.photo(str(image))["sidecar"]
    assert sidecar["exists"] is True
    assert sidecar["path"] == str(lower.resolve())
    assert catalog.scan(str(tmp_path))["photos"][0]["sidecar"] == sidecar


def test_sidecar_candidates_still_enforce_allow_root(tmp_path, settings, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    image = _photo(allowed, "bounded.NEF")
    outside = tmp_path / "bounded.xmp"
    outside.touch()
    bounded = Catalog(replace(settings, allow_roots=(allowed,)))
    monkeypatch.setattr(bounded, "entries", lambda directory: [image, outside])
    with pytest.raises(ValueError, match="范围"):
        bounded.photo(str(image))


@pytest.mark.parametrize("count", [9_999, 10_000, 10_001, 20_000])
def test_directory_entry_limit_is_exact_and_stops_reading_early(
    catalog, tmp_path, monkeypatch, count
):
    assert catalog_module.MAX_DIRECTORY_ENTRIES == 10_000
    state = {"yielded": 0, "closed": False}

    def entries():
        for index in range(count):
            state["yielded"] += 1
            yield SimpleNamespace(path=str(tmp_path / f"entry-{index:05}.xmp"))

    @contextmanager
    def scandir(directory):
        assert directory == tmp_path
        try:
            yield entries()
        finally:
            state["closed"] = True

    monkeypatch.setattr(catalog_module.os, "scandir", scandir)
    if count <= 10_000:
        result = catalog.entries(tmp_path)
        assert len(result) == count
        assert result[0].name == "entry-00000.xmp"
        assert result[-1].name == f"entry-{count - 1:05}.xmp"
    else:
        with pytest.raises(ValueError, match="10000"):
            catalog.entries(tmp_path)
    assert state == {"yielded": min(count, 10_001), "closed": True}


@pytest.mark.parametrize("request_options", [{}, {"limit": 1}, {"query": "no-match"},
                                             {"offset": 4}])
def test_entry_budget_counts_non_photos_and_cannot_be_bypassed_by_paging_or_filtering(
    catalog, tmp_path, monkeypatch, request_options
):
    monkeypatch.setattr(catalog_module, "MAX_DIRECTORY_ENTRIES", 4)
    (tmp_path / "orphan.xmp").touch()
    (tmp_path / "notes.txt").touch()
    (tmp_path / "nested").mkdir()
    (tmp_path / "broken.txt").symlink_to(tmp_path / "absent")
    assert catalog.scan(str(tmp_path))["photo_count"] == 0  # Exactly at the budget.
    (tmp_path / "fifth.xmp").touch()
    with pytest.raises(ValueError, match="目录超过"):
        catalog.scan(str(tmp_path), **request_options)


def test_maximum_page_has_500_items_and_returns_the_remaining_item(catalog, tmp_path):
    assert catalog_module.MAX_PAGE_SIZE == 500
    for index in range(501):
        _photo(tmp_path, f"image-{index:04}.NEF")
    first = catalog.scan(str(tmp_path), limit=500)
    last = catalog.scan(str(tmp_path), limit=500, offset=first["next_offset"])

    assert first["photo_count"] == first["total"] == last["total"] == 501
    assert first["returned"] == 500
    assert first["next_offset"] == 500
    assert last["returned"] == 1
    assert last["next_offset"] is None
    assert _names(first) + _names(last) == [f"image-{i:04}.NEF" for i in range(501)]


def test_response_budget_uses_utf8_bytes_and_accepts_exact_boundary(catalog, tmp_path, monkeypatch):
    assert catalog_module.MAX_RESPONSE_BYTES == 2 * 1024 * 1024
    _photo(tmp_path, "旅途·京都.NEF")
    baseline = catalog.scan(str(tmp_path))
    payload = json.dumps(baseline, ensure_ascii=False)
    payload_bytes = len(payload.encode("utf-8"))
    assert payload_bytes > len(payload)

    monkeypatch.setattr(catalog_module, "MAX_RESPONSE_BYTES", payload_bytes)
    assert catalog.scan(str(tmp_path)) == baseline
    monkeypatch.setattr(catalog_module, "MAX_RESPONSE_BYTES", payload_bytes - 1)
    with pytest.raises(ValueError, match="响应超过.*MiB"):
        catalog.scan(str(tmp_path))
    monkeypatch.setattr(catalog_module, "MAX_RESPONSE_BYTES", len(payload))
    with pytest.raises(ValueError, match="响应超过.*MiB"):
        catalog.scan(str(tmp_path))


def test_smaller_page_can_recover_from_response_size_limit(catalog, tmp_path, monkeypatch):
    _photo(tmp_path, "one.NEF")
    _photo(tmp_path, "two.CR3")
    single = catalog.scan(str(tmp_path), limit=1)
    one_page_bytes = len(json.dumps(single, ensure_ascii=False).encode("utf-8"))
    monkeypatch.setattr(catalog_module, "MAX_RESPONSE_BYTES", one_page_bytes)
    with pytest.raises(ValueError, match="减小 limit"):
        catalog.scan(str(tmp_path), limit=2)
    assert catalog.scan(str(tmp_path), limit=1) == single
    assert single["returned"] == 1
    assert single["next_offset"] == 1


def test_scan_enumerates_directory_once_and_reuses_entries(catalog, tmp_path, monkeypatch):
    for name in ("one.NEF", "two.CR3", "three.JPEG"):
        _photo(tmp_path, name)
    enumerate_directory = Mock(wraps=catalog.entries)
    monkeypatch.setattr(catalog, "entries", enumerate_directory)
    assert catalog.scan(str(tmp_path))["returned"] == 3
    enumerate_directory.assert_called_once_with(tmp_path.resolve())


def test_inventory_never_reads_content_launches_processes_or_mutates_files(
    tmp_path, settings, monkeypatch
):
    image = _photo(tmp_path, "opaque.DNG")
    sidecar = tmp_path / "opaque.DNG.xmp"
    sidecar.write_bytes(b"malformed XML is harmless to a stat-only inventory")
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_size)
              for path in (image, sidecar)}
    original_entries = set(tmp_path.iterdir())
    stat_only = Catalog(replace(
        settings, allow_roots=(tmp_path,), max_image_bytes=1, max_xmp_bytes=1,
        exiftool=str(tmp_path / "must-not-run-exiftool"),
    ))
    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", _forbidden_io)
        guard.setattr("builtins.open", _forbidden_io)
        guard.setattr(subprocess, "Popen", _forbidden_io)
        guard.setattr(os, "system", _forbidden_io)
        guard.setattr(socket, "create_connection", _forbidden_io)
        result = stat_only.scan(str(tmp_path))
        assert stat_only.photo(str(image)) == result["photos"][0]

    assert result["photos"][0]["size_bytes"] == len(PHOTO_BYTES)
    assert result["photos"][0]["sidecar"]["exists"] is True
    assert set(tmp_path.iterdir()) == original_entries
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_size)
            for path in (image, sidecar)} == before
