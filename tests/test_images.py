import base64
import hashlib
import json
import os
import subprocess
import threading
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image, ImageCms

from palantir_mcp import exiftool as exiftool_module
from palantir_mcp.exiftool import ExifTool
from palantir_mcp.files import open_pinned_file
from palantir_mcp.images import _jpeg_thumbnail, histogram, thumbnail


def jpeg_bytes(orientation=None, mode="RGB", profile=None):
    buffer = BytesIO()
    image = Image.new(mode, (120, 80), 100)
    exif = Image.Exif()
    if orientation is not None:
        exif[274] = orientation
    exif[315] = "private test photographer"
    image.save(buffer, "JPEG", exif=exif, icc_profile=profile)
    return buffer.getvalue()


@pytest.mark.parametrize("orientation", range(1, 9))
def test_jpeg_orientation_size_and_metadata_removal(orientation):
    payload, size, _ = _jpeg_thumbnail(BytesIO(jpeg_bytes(orientation)), 60)
    expected = (40, 60) if orientation >= 5 else (60, 40)
    assert size == expected
    with Image.open(BytesIO(payload)) as image:
        image.load()
        assert image.size == expected
        assert image.format == "JPEG"
        assert not image.getexif()
        assert "xmp" not in image.info
    assert b"private test photographer" not in payload


def test_jpeg_no_upscaling_fallback_orientation_and_icc():
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    encoded, dimensions, color = _jpeg_thumbnail(BytesIO(jpeg_bytes(profile=profile)), 1000, 6)
    assert dimensions == (80, 120)
    assert "converted" in color
    with Image.open(BytesIO(encoded)) as image:
        assert image.info.get("icc_profile")
    with pytest.raises(ValueError, match="非 RGB"):
        _jpeg_thumbnail(BytesIO(jpeg_bytes(mode="CMYK")), 60)


def test_nef_preview_fallback_and_missing_preview():
    class PreviewEngine:
        def metadata(self, path):
            return {"metadata": {"IFD0:Orientation": 6}}

        def preview(self, path, tag):
            if tag == "JpgFromRaw":
                raise ValueError("oversized preview")
            return jpeg_bytes()

    engine = PreviewEngine()
    result = thumbnail(Path("/sample.NEF"), 60, engine)
    assert result["source"] == "embedded:PreviewImage"
    assert (result["width"], result["height"]) == (40, 60)
    engine.preview = lambda path, tag: b""
    with pytest.raises(ValueError, match="内嵌 JPEG"):
        thumbnail(Path("/sample.NEF"), 60, engine)


@pytest.mark.integration
def test_real_nef_exif_thumbnail_and_no_mutation(local_fixtures):
    path = local_fixtures["nef"]
    with path.open("rb") as stream:
        before = hashlib.file_digest(stream, "sha256").hexdigest()
    engine = ExifTool(local_fixtures["exiftool"], 30)
    fields = engine.metadata(path)["metadata"]
    assert fields["IFD0:Make"] == "NIKON CORPORATION"
    assert fields["IFD0:Model"] == "NIKON Z6_3"
    assert fields["ExifIFD:ISO"] == 200
    assert fields["ExifIFD:ExposureTime"] == pytest.approx(0.004)
    assert fields["ExifIFD:FNumber"] == 4
    assert fields["ExifIFD:FocalLength"] == 73
    assert fields["ExifIFD:LensModel"] == "NIKKOR Z 24-120mm f/4 S"
    result = thumbnail(path, 640, engine)
    payload = base64.b64decode(result["base64"], validate=True)
    with Image.open(BytesIO(payload)) as image:
        image.load()
        assert image.format == "JPEG"
        assert image.size == (640, 427)
        assert not image.getexif()
    assert len(payload) == result["bytes"]
    assert result["source"] == "embedded:JpgFromRaw"
    assert not result["xmp_applied"]
    with path.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == before


@pytest.mark.integration
def test_jpeg_exif_and_exiftool_errors(local_fixtures, tmp_path):
    path = tmp_path / "图像 ; $(false).jpg"
    path.write_bytes(jpeg_bytes())
    engine = ExifTool(local_fixtures["exiftool"], 30)
    metadata = engine.metadata(path)["metadata"]
    assert metadata["File:FileType"] == "JPEG"
    assert metadata["File:ImageWidth"] == 120
    with pytest.raises(ValueError):
        engine.preview(path, "-overwrite_original")
    with pytest.raises(RuntimeError, match="找不到"):
        ExifTool(str(tmp_path / "missing"), 1).metadata(path)
    with pytest.raises(RuntimeError, match="超时"):
        ExifTool(local_fixtures["exiftool"], 0.000001).metadata(path)
    invalid = tmp_path / "invalid.jpg"
    invalid.write_text("not an image")
    with pytest.raises(ValueError, match="文件类型"):
        engine.metadata(invalid)


@pytest.mark.parametrize(
    "suffix,file_type,accepted",
    [
        (".NEF", "NEF", True),
        (".NEF", "NRW", True),
        (".NEF", "JPEG", False),
        (".jpg", "TXT", False),
        (".jpg", "JPEG", True),
    ],
)
def test_reported_file_type_validation(monkeypatch, suffix, file_type, accepted):
    engine = ExifTool("unused", 1)
    payload = json.dumps([{"File:FileType": file_type}]).encode()
    monkeypatch.setattr(engine, "_run", lambda *args: payload)
    if accepted:
        assert engine.metadata(Path("/sample" + suffix))["metadata"]["File:FileType"] == file_type
    else:
        with pytest.raises(ValueError, match="文件类型"):
            engine.metadata(Path("/sample" + suffix))


@pytest.fixture
def stdin_process(monkeypatch):
    """Real local pipes, fake Popen; no executable, host or network is used."""
    threads, streams = [], []
    received = bytearray()

    def install(payload=b"[]", *, returncode=0, consume=True):
        reader, writer = os.pipe()
        input_stream = os.fdopen(writer, "wb", buffering=0)
        streams.append(input_stream)

        def drain():
            with os.fdopen(reader, "rb", buffering=0) as stream:
                while chunk := stream.read(4096):
                    received.extend(chunk)

        if consume:
            thread = threading.Thread(target=drain)
            thread.start()
            threads.append(thread)
        else:
            os.close(reader)

        def output(data):
            read_fd, write_fd = os.pipe()
            stream = os.fdopen(read_fd, "rb", buffering=0)
            streams.append(stream)
            os.write(write_fd, data)
            os.close(write_fd)
            return stream

        process = Mock(stdin=input_stream, stdout=output(payload), stderr=output(b""))
        def wait(*args, **kwargs):
            if input_stream.closed:
                for thread in threads:
                    thread.join(5)
                    assert not thread.is_alive()
            return returncode

        process.wait.side_effect = wait
        process.poll.return_value = returncode
        popen = Mock(return_value=process)
        monkeypatch.setattr(exiftool_module.subprocess, "Popen", popen)
        return process, popen, received

    yield install
    for stream in streams:
        stream.close()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()


@pytest.mark.parametrize("mode", ["metadata", "preview"])
def test_exiftool_pinned_input_streams_original_bytes_without_paths(
    tmp_path, monkeypatch, stdin_process, mode,
):
    path = tmp_path / "input.NEF"
    raw = b"authorized" * 30_000  # Several input chunks, never a whole-RAW Python buffer in runner.
    path.write_bytes(raw)
    output = json.dumps([{"SourceFile": "-", "File:FileType": "NEF"}]).encode()
    process, popen, received = stdin_process(output if mode == "metadata" else b"jpeg-payload")
    engine = ExifTool("unused", 5)
    pread = os.pread
    sizes = []

    def bounded(fd, size, offset):
        sizes.append(size)
        return pread(fd, size, offset)

    monkeypatch.setattr(os, "pread", bounded)
    with open_pinned_file(path, len(raw)) as pinned:
        path.unlink()
        target = tmp_path / "outside.NEF"
        target.write_bytes(b"forbidden")
        path.symlink_to(target)
        if mode == "metadata":
            assert engine.metadata_fd(pinned) == {
                "path": str(path), "numeric": True, "metadata": {"File:FileType": "NEF"}}
        else:
            assert engine.preview_fd(pinned, "JpgFromRaw") == b"jpeg-payload"
    process.wait.assert_called()
    command = popen.call_args.args[0]
    assert command[-1] == "-" and str(path) not in command
    assert not any("/dev/fd" in arg or "/proc/" in arg for arg in command)
    assert "pass_fds" not in popen.call_args.kwargs
    assert popen.call_args.kwargs["stdin"] == subprocess.PIPE
    assert max(sizes) <= 65536 and sum(sizes) <= len(raw) + 1
    assert process.stdin.closed and process.stdout.closed and process.stderr.closed
    assert received == raw


@pytest.mark.parametrize("failure", ["timeout", "broken_pipe", "nonzero", "cancel", "growth",
                                     "startup_cancel"])
def test_exiftool_pinned_process_cleanup(tmp_path, monkeypatch, stdin_process, failure):
    path = tmp_path / "input.NEF"
    path.write_bytes(b"authorized" * 100)
    process, _, _ = stdin_process(returncode=1 if failure == "nonzero" else 0,
                                  consume=failure != "broken_pipe")
    engine = ExifTool("unused", 1)
    process.poll.return_value = None
    if failure == "timeout":
        monkeypatch.setattr(exiftool_module, "monotonic", Mock(side_effect=[0, 2]))
    elif failure in {"cancel", "startup_cancel"}:
        monkeypatch.setattr(exiftool_module, "monotonic", Mock(side_effect=(
            [0, KeyboardInterrupt("cancel")] if failure == "cancel"
            else KeyboardInterrupt("cancel before selector"))))
    elif failure == "growth":
        pread = os.pread

        def grow(fd, size, offset):
            data = pread(fd, size, offset)
            if offset == 0:
                with path.open("ab") as stream:
                    stream.write(b"overflow")
            return data

        monkeypatch.setattr(os, "pread", grow)
    with pytest.raises((ValueError, RuntimeError, KeyboardInterrupt)):
        with open_pinned_file(path, path.stat().st_size) as pinned:
            engine.preview_fd(pinned, "PreviewImage")
    process.kill.assert_called_once()
    process.wait.assert_called()
    assert process.stdin.closed and process.stdout.closed and process.stderr.closed
    with pytest.raises(OSError):
        os.fstat(pinned.fd)


def test_exiftool_pinned_input_limit_before_process(tmp_path, monkeypatch):
    path = tmp_path / "input.NEF"
    path.write_bytes(b"12345")
    popen = Mock(side_effect=AssertionError("input bound must precede subprocess"))
    monkeypatch.setattr(exiftool_module.subprocess, "Popen", popen)
    monkeypatch.setattr(exiftool_module, "MAX_INPUT_BYTES", 4)
    with open_pinned_file(path, 5) as pinned:
        with pytest.raises(ValueError):
            ExifTool("unused", 1).metadata_fd(pinned)
        with pytest.raises(ValueError):
            ExifTool("unused", 1).preview_fd(pinned, "-overwrite_original")
    popen.assert_not_called()


def assert_histogram_counts(result):
    count = result["analyzed_width"] * result["analyzed_height"]
    assert result["pixel_count"] == count
    assert set(result["histograms"]) == {"luma", "r", "g", "b"}
    for bins in result["histograms"].values():
        assert len(bins) == 256
        assert all(type(value) is int and value >= 0 for value in bins)
        assert sum(bins) == count
    assert not result["xmp_applied"]
    assert "不代表当前 Lightroom 或 XMP 显影效果" in result["warning"]
    assert "base64" not in result
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("shade", [0, 1, 2, 127, 253, 254, 255])
def test_histogram_monochrome_clipping_and_no_mutation(tmp_path, shade):
    path = tmp_path / "solid.jpg"
    Image.new("RGB", (16, 8), (shade,) * 3).save(path, "JPEG", quality=100)
    before = path.read_bytes(), path.stat().st_mtime_ns
    result = histogram(path, 1024, None)
    assert_histogram_counts(result)
    assert result["source"] == "original_jpeg" and result["path"] == str(path)
    assert result["requested_long_edge"] == 1024 and result["analyzed_width"] == 16
    for bins in result["histograms"].values():
        assert bins[shade] == 128
    stats = result["luma_stats"]
    assert stats["mean"] == shade and stats["std"] == 0
    assert all(stats[f"p{p}"] == shade for p in (1, 5, 25, 50, 75, 95, 99))
    assert stats["shadow_clip_ratio"] == (1 if shade <= 1 else 0)
    assert stats["highlight_clip_ratio"] == (1 if shade >= 254 else 0)
    assert stats["dynamic_range_p99_p1"] == 0
    assert result["channel_means"] == dict(r=shade, g=shade, b=shade, r_minus_g=0, b_minus_g=0)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert list(tmp_path.iterdir()) == [path]


def test_histogram_gradient_nearest_rank_and_population_std(tmp_path):
    path = tmp_path / "gradient.jpg"
    image = Image.frombytes("L", (256, 8), bytes(range(256)) * 8)
    image.save(path, "JPEG", quality=100)
    result = histogram(path, 1024, None)
    assert_histogram_counts(result)
    assert result["histograms"]["luma"] == [8] * 256
    stats = result["luma_stats"]
    assert stats["mean"] == 127.5
    assert stats["std"] == pytest.approx((sum((n - 127.5) ** 2 for n in range(256)) / 256) ** .5)
    assert [stats[f"p{p}"] for p in (1, 5, 25, 50, 75, 95, 99)] == [2, 12, 63, 127, 191, 243, 253]
    assert stats["shadow_clip_ratio"] == stats["highlight_clip_ratio"] == 2 / 256
    assert stats["dynamic_range_p99_p1"] == 251


def test_histogram_rec709_half_up_and_color_bias(monkeypatch):
    # Exact .5 tie (0,41,44 -> 32.5): half-up must give 33, not round-to-even 32.
    pixels = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (0, 41, 44), (0, 0, 0), (255, 255, 255)]
    image = Image.frombytes("RGB", (6, 1), bytes(n for pixel in pixels for n in pixel))
    monkeypatch.setattr("palantir_mcp.images._preview_pixels",
                        lambda *args: (image, "test", None, "original_jpeg"))
    result = histogram(Path("/synthetic.jpg"), 1024, None)
    assert_histogram_counts(result)
    expected = [0] * 256
    for value in (54, 182, 18, 33, 0, 255):
        expected[value] += 1
    assert result["histograms"]["luma"] == expected
    means = result["channel_means"]
    assert means["r"] == 510 / 6 and means["g"] == 551 / 6 and means["b"] == 554 / 6
    assert means["r_minus_g"] == pytest.approx(-41 / 6)
    assert means["b_minus_g"] == pytest.approx(3 / 6)


@pytest.mark.parametrize("size", [1, 60, 1024])
def test_histogram_bounded_icc_and_nef_preview_fallback(size):
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    calls = []

    class PreviewEngine:
        def metadata(self, path):
            return {"metadata": {"IFD0:Orientation": 6, "ExifIFD:ColorSpace": 1}}

        def preview(self, path, tag):
            calls.append(tag)
            return b"bad JPEG" if tag == "JpgFromRaw" else jpeg_bytes(profile=profile)

    result = histogram(Path("/synthetic.NEF"), size, PreviewEngine())
    assert_histogram_counts(result)
    assert calls == ["JpgFromRaw", "PreviewImage"]
    assert result["source"] == "embedded:PreviewImage"
    assert "converted from embedded ICC" in result["color_space"]
    assert max(result["analyzed_width"], result["analyzed_height"]) <= size
    assert result["analyzed_width"] <= result["analyzed_height"]


@pytest.mark.parametrize("payload", [b"bad JPEG", b"", jpeg_bytes(mode="CMYK")])
def test_histogram_unsafe_nef_previews_exhausted(payload):
    class PreviewEngine:
        def metadata(self, path):
            return {"metadata": {}}

        def preview(self, path, tag):
            return payload

    with pytest.raises(ValueError, match="内嵌 JPEG.*不执行 RAW 显影"):
        histogram(Path("/synthetic.nef"), 1024, PreviewEngine())


@pytest.mark.parametrize("kind", ["bad", "png", "cmyk", "icc", "oversized",
                                  "bomb-warning", "bomb-error"])
def test_histogram_rejects_bad_or_unsafe_jpeg_before_large_decode(tmp_path, monkeypatch, kind):
    path = tmp_path / "unsafe.jpg"
    path.write_bytes(jpeg_bytes())
    if kind == "bad":
        path.write_bytes(b"not a JPEG")
    elif kind == "png":
        Image.new("RGB", (2, 2)).save(path, "PNG")
    elif kind == "cmyk":
        path.write_bytes(jpeg_bytes(mode="CMYK"))
    elif kind == "icc":
        path.write_bytes(jpeg_bytes(profile=b"invalid ICC"))
    elif kind == "oversized":
        original_open = Image.open

        def open_oversized(*args, **kwargs):
            image = original_open(*args, **kwargs)
            image._size = (10000, 8001)
            return image

        monkeypatch.setattr(Image, "open", open_oversized)
        monkeypatch.setattr(Image.Image, "thumbnail", lambda *a, **k: pytest.fail("large decode"))
    else:
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 6000 if kind == "bomb-warning" else 1000)
    with pytest.raises((ValueError, OSError, ImageCms.PyCMSError,
                        Image.DecompressionBombWarning, Image.DecompressionBombError)):
        histogram(path, 60, None)


def test_histogram_color_jpeg_matches_decoded_pixels_without_reencoding(tmp_path, monkeypatch):
    from collections import Counter
    from decimal import ROUND_HALF_UP, Decimal

    path = tmp_path / "color.jpg"
    source = Image.frombytes("RGB", (32, 8), bytes(
        channel for i in range(256) for channel in (i, (i * 3) % 256, 255 - i)))
    source.save(path, "JPEG", quality=97, subsampling=0)
    with Image.open(path) as decoded:
        pixels = list(zip(*[iter(decoded.convert("RGB").tobytes())] * 3, strict=True))
    expected = {channel: Counter(pixel[i] for pixel in pixels)
                for i, channel in enumerate(("r", "g", "b"))}
    expected["luma"] = Counter(int(sum(
        Decimal(weight) * value for weight, value in zip((".2126", ".7152", ".0722"), pixel,
                                                       strict=True)
    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) for pixel in pixels)
    monkeypatch.setattr(Image.Image, "save", lambda *a, **k: pytest.fail("must not reencode"))
    result = histogram(path, 1024, None)
    assert_histogram_counts(result)
    for channel, counts in expected.items():
        assert result["histograms"][channel] == [counts[i] for i in range(256)]


@pytest.mark.parametrize("bomb_size", [(11, 10), (21, 10)])
def test_histogram_nef_skips_bomb_preview_and_empty_tags(bomb_size, monkeypatch):
    payloads = []
    for size in (bomb_size, (8, 8)):
        data = BytesIO()
        Image.new("RGB", size).save(data, "JPEG")
        payloads.append(data.getvalue())
    calls = []

    class PreviewEngine:
        def metadata(self, path):
            return {"metadata": {"ExifIFD:ColorSpace": 1}}

        def preview(self, path, tag):
            calls.append(tag)
            return {"JpgFromRaw": payloads[0], "PreviewImage": b"",
                    "ThumbnailImage": payloads[1]}[tag]

    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    result = histogram(Path("/synthetic.NEF"), 1024, PreviewEngine())
    assert calls == ["JpgFromRaw", "PreviewImage", "ThumbnailImage"]
    assert result["source"] == "embedded:ThumbnailImage"
    assert result["color_space"] == "sRGB (EXIF)"
    assert_histogram_counts(result)
