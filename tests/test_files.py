import os
from dataclasses import replace
from pathlib import Path

import pytest

from palantir_mcp.files import FilePolicy, open_pinned_file


def test_sidecar_naming_and_case(tmp_path, settings):
    policy = FilePolicy(settings)
    nef = tmp_path / "SHOT.NEF"
    nef.touch()
    jpeg = tmp_path / "SHOT.jpg"
    jpeg.touch()
    raw_sidecar = tmp_path / "SHOT.XMP"
    raw_sidecar.touch()
    jpeg_sidecar = tmp_path / "SHOT.jpg.xmp"
    jpeg_sidecar.touch()
    assert policy.sidecar(str(nef)).samefile(raw_sidecar)
    assert policy.sidecar(str(jpeg)).samefile(jpeg_sidecar)
    assert policy.sidecar(str(raw_sidecar)).samefile(raw_sidecar)
    lowercase_nef = tmp_path / "shot.nef"
    if lowercase_nef.exists():
        assert policy.sidecar(str(lowercase_nef)).samefile(raw_sidecar)
    other = tmp_path / "SHOT.xmp"
    if not other.exists():
        other.touch()
        with pytest.raises(ValueError, match="同时存在"):
            policy.sidecar(str(nef))


def test_missing_sidecar_never_uses_raw_for_jpeg(tmp_path, settings):
    jpeg = tmp_path / "pair.jpg"
    jpeg.touch()
    (tmp_path / "pair.xmp").touch()
    with pytest.raises(FileNotFoundError):
        FilePolicy(settings).sidecar(str(jpeg))


def test_path_policy_and_symlink_escape(tmp_path, settings):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.xmp"
    outside.touch()
    link = allowed / "escape.xmp"
    link.symlink_to(outside)
    policy = FilePolicy(replace(settings, allow_roots=(allowed,)))
    with pytest.raises(ValueError, match="范围"):
        policy.sidecar(str(link))
    for bad in ("relative.xmp", "https://example.com/photo.xmp", "\x00"):
        with pytest.raises(ValueError):
            policy.sidecar(bad)
    with pytest.raises(ValueError, match="普通文件"):
        policy.sidecar(str(allowed))
    unknown = allowed / "unknown.txt"
    unknown.touch()
    with pytest.raises(ValueError, match="文件类型"):
        policy.sidecar(str(unknown))


def test_image_size_limit(tmp_path, settings):
    image = tmp_path / "large.nef"
    image.write_bytes(b"1234")
    with pytest.raises(ValueError, match="文件大小"):
        FilePolicy(replace(settings, max_image_bytes=2)).image(str(image))


@pytest.mark.parametrize("suffix", [".nef", ".jpg", ".jpeg", ".png", ".tif", ".tiff",
                                   ".webp", ".bmp"])
def test_analysis_policy_has_own_formats_and_size_gate(tmp_path, settings, suffix):
    path = tmp_path / ("analysis" + suffix.upper())
    path.write_bytes(b"1234")
    policy = FilePolicy(replace(settings, allow_roots=(tmp_path,), max_image_bytes=4))
    assert policy.analysis_image(str(path)) == path
    assert policy.analysis_reference(str(path)) == path
    limited = FilePolicy(replace(policy.settings, max_image_bytes=3))
    for check in (limited.analysis_image, limited.analysis_reference):
        with pytest.raises(ValueError, match="文件大小"):
            check(str(path))
    if suffix not in {".nef", ".jpg", ".jpeg"}:
        for check in (policy.image, policy.sidecar):
            with pytest.raises(ValueError, match="文件类型"):
                check(str(path))


def test_analysis_policy_roots_and_reference_requires_authorization(tmp_path, settings):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"synthetic")
    link = root / "escape.png"
    link.symlink_to(outside)
    policy = FilePolicy(replace(settings, allow_roots=(root,)))
    for value in (str(outside), str(link)):
        for check in (policy.analysis_image, policy.analysis_reference):
            with pytest.raises(ValueError, match="范围"):
                check(value)
    unrestricted = FilePolicy(settings)
    assert unrestricted.analysis_image(str(outside)) == outside
    with pytest.raises(ValueError, match="显式 --allow-root"):
        unrestricted.analysis_reference(str(outside))


@pytest.fixture
def track_fds(monkeypatch):
    opened = set()
    real_open, real_close = os.open, os.close

    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.add(fd)
        return fd

    def tracked_close(fd):
        real_close(fd)
        opened.discard(fd)

    monkeypatch.setattr(os, "open", tracked_open)
    monkeypatch.setattr(os, "close", tracked_close)
    yield opened
    assert not opened


@pytest.mark.parametrize("kind", ["file", "parent", "root"])
def test_pin_rejects_symlink_swap_after_authorization(
    tmp_path, settings, monkeypatch, track_fds, kind,
):
    root = tmp_path / "allowed"
    parent = root / "nested"
    parent.mkdir(parents=True)
    path = parent / "photo.png"
    path.write_bytes(b"authorized")
    outside = tmp_path / "outside"
    (outside / "nested").mkdir(parents=True)
    (outside / "photo.png").write_bytes(b"forbidden")
    (outside / "nested/photo.png").write_bytes(b"forbidden")
    policy = FilePolicy(replace(settings, allow_roots=(root,)))
    resolve = Path.resolve

    def swap(value, *args, **kwargs):
        resolved = resolve(value, *args, **kwargs)
        if value == path:
            if kind == "file":
                path.unlink()
                path.symlink_to(outside / "photo.png")
            else:
                directory = root if kind == "root" else parent
                directory.rename(directory.with_name(directory.name + "-old"))
                directory.symlink_to(outside, target_is_directory=True)
        return resolved

    monkeypatch.setattr(Path, "resolve", swap)
    with pytest.raises(OSError), policy.pin_analysis(str(path)):
        pytest.fail("symlink replacement must fail before read")
    assert not track_fds


@pytest.mark.parametrize("after_open", [False, True])
def test_directory_fd_stays_bound_during_component_walk(
    tmp_path, settings, monkeypatch, track_fds, after_open,
):
    root = tmp_path / "allowed"
    root.mkdir()
    path = root / "photo.png"
    path.write_bytes(b"authorized")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "photo.png").write_bytes(b"forbidden")
    policy = FilePolicy(replace(settings, allow_roots=(root,)))
    real_open = os.open

    def swap():
        root.rename(tmp_path / "held")
        root.symlink_to(outside, target_is_directory=True)

    def racing_open(name, flags, **kwargs):
        if name == "allowed" and not after_open:
            swap()
        fd = real_open(name, flags, **kwargs)
        if name == "allowed" and after_open:
            swap()
        return fd

    monkeypatch.setattr(os, "open", racing_open)
    if after_open:
        with policy.pin_analysis(str(path)) as pinned:
            assert pinned.path == path
            assert pinned.read(100) == b"authorized"
    else:
        with pytest.raises(OSError), policy.pin_analysis(str(path)):
            pytest.fail("unopened replaced directory must be rejected")
    assert not track_fds


@pytest.mark.parametrize("kind", ["empty", "large", "directory", "fifo", "socket"])
def test_pin_fstat_rejects_nonregular_and_size(tmp_path, settings, track_fds, kind):
    import socket

    path = tmp_path / "input.png"
    sock = None
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "socket":
        sock = socket.socket(socket.AF_UNIX)
        # macOS unix sockets have a short address limit; use a relative address.
        previous = Path.cwd()
        try:
            os.chdir(tmp_path)
            sock.bind(path.name)
        finally:
            os.chdir(previous)
    else:
        path.write_bytes(b"" if kind == "empty" else b"12345")
    try:
        policy = FilePolicy(replace(settings, allow_roots=(tmp_path,), max_image_bytes=4))
        with pytest.raises((ValueError, OSError)), policy.pin_analysis(str(path)):
            pytest.fail("unsafe input must never yield a descriptor")
    finally:
        if sock is not None:
            sock.close()
    assert not track_fds


@pytest.mark.parametrize("change", ["growth", "truncate", "rewrite", "read_error", "cancel"])
def test_pinned_budgets_and_cleanup(tmp_path, monkeypatch, track_fds, change):
    path = tmp_path / "input.png"
    path.write_bytes(b"1234")
    pread = os.pread
    calls = []

    def racing_read(fd, count, offset):
        calls.append((count, offset))
        result = pread(fd, count, offset)
        if len(calls) == 1:
            if change == "growth":
                with path.open("ab") as stream:
                    stream.write(b"567890")
            elif change == "truncate":
                path.write_bytes(b"1")
            elif change == "rewrite":
                path.write_bytes(b"abcd")
                info = path.stat()
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
            elif change == "read_error":
                raise OSError("synthetic read failure")
            else:
                raise KeyboardInterrupt("synthetic cancellation")
        return result

    monkeypatch.setattr(os, "pread", racing_read)
    with pytest.raises((ValueError, OSError, KeyboardInterrupt)):
        with open_pinned_file(path, 4) as pinned:
            pinned.read(4)
    assert sum(count for count, _ in calls) <= 5
    assert not track_fds


@pytest.mark.parametrize("replacement", ["large", "fifo", "directory"])
def test_pin_checks_opened_file_not_previously_statted_path(
    tmp_path, settings, monkeypatch, track_fds, replacement,
):
    path = tmp_path / "input.png"
    path.write_bytes(b"1234")
    policy = FilePolicy(replace(settings, allow_roots=(tmp_path,), max_image_bytes=4))
    real_open = os.open

    def swap(name, flags, **kwargs):
        if name == path.name:
            path.unlink()
            if replacement == "large":
                path.write_bytes(b"12345")
            elif replacement == "fifo":
                os.mkfifo(path)
            else:
                path.mkdir()
        return real_open(name, flags, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(ValueError), policy.pin_analysis(str(path)):
        pytest.fail("fstat must reject replaced unsafe file")
    assert not track_fds


def test_pin_reference_authorization_and_limits_before_read(tmp_path, settings, track_fds):
    path = tmp_path / "input.png"
    path.write_bytes(b"1234")
    policy = FilePolicy(settings)
    with pytest.raises(ValueError, match="allow-root"), policy.pin_analysis(
        str(path), reference=True,
    ):
        pytest.fail("reference must have explicit roots")
    with policy.pin_analysis(str(path)) as pinned:
        assert pinned.read(4) == b"1234"
        with pytest.raises(ValueError, match="载荷"):
            pinned.read(3)
    assert not track_fds
