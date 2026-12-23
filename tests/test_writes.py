import json
import multiprocessing
import os
import subprocess
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

import pytest
from test_params import (
    A_NAMES,
    A_RANGES,
    B_BAD_TARGETS,
    B_LINEAR,
    B_NAMES,
    B_NONEDITABLE_CURVES,
    B_RGB_SUBTRACTIVE,
    B_TARGET,
    P8_BAD_MODE_VALUES,
    P8_MODES,
    P8_RELATIVE,
    b_curve_xml,
)
from test_server import records
from test_xmp import document

from palantir_mcp.audit import AuditLog
from palantir_mcp.curves import xmp_curve
from palantir_mcp.exiftool import ExifTool
from palantir_mcp.files import FilePolicy
from palantir_mcp.params import current_params, plan_check
from palantir_mcp.settings import Level, Settings
from palantir_mcp.writes import XmpWriter, revision
from palantir_mcp.xmp import CRS, RDF, develop_params, read_xmp


@pytest.fixture
def writer(settings, tmp_path):
    config = replace(settings, level=Level.PATCH, allow_roots=(tmp_path,))
    return XmpWriter(config, AuditLog(config.log_dir))


@pytest.fixture
def sidecar(tmp_path):
    return document(tmp_path, '''<rdf:Description rdf:about="" c:Exposure2012="0.00"
        c:Contrast2012="0" c:Sharpness="18" c:Temperature="5500" c:Tint="10"
        c:WhiteBalance="As Shot" c:ProcessVersion="11.0"/>''')


def params(path):
    return develop_params(read_xmp(path, 16 * 1024 * 1024))["params"]


def test_diff_is_pure_and_explicit_about_pairing(writer, sidecar):
    original = sidecar.read_bytes()
    result = writer.diff(str(sidecar), {"Temp": 6000})
    assert result["current"] == {"Temp": 5500}
    assert result["target"] == {"Temp": 6000}
    assert result["before"] == {"Temperature": "5500", "Tint": "10", "WhiteBalance": "As Shot"}
    assert result["after"] == {"Temperature": "6000", "Tint": "10", "WhiteBalance": "Custom"}
    assert result["changes"][1]["source"] == "white_balance_pairing"
    assert sidecar.read_bytes() == original
    assert not writer.storage(sidecar).exists()
    assert not writer.settings.log_dir.exists()


@pytest.mark.parametrize("targets", [{}, {"Exposure2012": 0}, {"Temp": 5500}])
def test_noop_patch_keeps_bytes_and_no_backup(writer, sidecar, targets):
    original = sidecar.read_bytes()
    inode = sidecar.stat().st_ino
    result = writer.patch(str(sidecar), targets)
    assert not result["changed"] and result["backup_path"] is None
    assert sidecar.read_bytes() == original
    assert sidecar.stat().st_ino == inode
    assert list(writer.storage(sidecar).glob("*.bak")) == []


@pytest.mark.parametrize("targets", [
    {"ToneCurve": 0}, {"Sharpness": -1}, {"Exposure2012": 5.01},
    {"Exposure2012": 0.001}, {"Contrast2012": True}, {"Exposure2012": "1"},
    {"Exposure2012": float("nan")}, {"Exposure2012": 10**400},
    {"Exposure2012": 1, "Tint": 151}, {"Texture": 1},
])
def test_invalid_patch_never_changes_file_or_backs_up(writer, sidecar, targets):
    original = sidecar.read_bytes()
    with pytest.raises(ValueError, match="可用参数"):
        writer.patch(str(sidecar), targets)
    assert sidecar.read_bytes() == original
    assert not list(writer.storage(sidecar).glob("*.bak"))


@pytest.mark.parametrize("mode", ["As Shot", "Auto", "Custom"])
@pytest.mark.parametrize("target", [{"Temp": 6000}, {"Tint": -20}, {"Temp": 6000, "Tint": -20}])
def test_wb_patch_read_restore(writer, sidecar, mode, target):
    sidecar.write_bytes(sidecar.read_bytes().replace(b"As Shot", mode.encode()))
    original = sidecar.read_bytes()
    result = writer.patch(str(sidecar), target)
    after = params(sidecar)
    assert after["Temperature"] == str(target.get("Temp", 5500))
    assert after["Tint"] == str(target.get("Tint", 10))
    assert after["WhiteBalance"] == "Custom"
    assert "Temp" not in after
    assert Path(result["backup_path"]).read_bytes() == original
    writer.restore(str(sidecar), result["backup_path"])
    assert sidecar.read_bytes() == original


@pytest.mark.integration
def test_wb_independent_exiftool(writer, sidecar):
    # Only synthetic XMP is needed; do not make this check open a real photo library.
    original = sidecar.read_bytes()
    result = writer.patch(str(sidecar), {"Temp": 6200})
    data = subprocess.run([writer.settings.exiftool, "-config", "", "-s", "-j", "-n",
                           str(sidecar)], capture_output=True, check=True, timeout=30).stdout
    actual = {key.replace(" ", ""): value for key, value in json.loads(data)[0].items()}
    # ExifTool's -s tag for crs:Temperature is ColorTemperature, not Temperature.
    assert actual["ColorTemperature"] == 6200
    assert actual["Tint"] == 10
    assert actual["WhiteBalance"] == "Custom"
    writer.restore(str(sidecar), result["backup_path"])
    assert sidecar.read_bytes() == original


@pytest.mark.parametrize("body", [
    '<rdf:Description c:Exposure2012="0"><c:Exposure2012>1</c:Exposure2012></rdf:Description>',
    '<rdf:Description rdf:about="a" c:Exposure2012="0"/>'
    '<rdf:Description rdf:about="b" c:Tint="0"/>',
    '<rdf:Description><c:Exposure2012 rdf:resource="0"/></rdf:Description>',
    '<rdf:Description><c:Exposure2012><rdf:Seq/></c:Exposure2012></rdf:Description>',
])
def test_ambiguous_or_structured_targets_fail_closed(writer, tmp_path, body):
    path = document(tmp_path, body)
    original = path.read_bytes()
    with pytest.raises(ValueError):
        writer.patch(str(path), {"Exposure2012": 1})
    assert path.read_bytes() == original


def test_preserve_unknown_fields_qnames_containers_comments_and_pi(writer, tmp_path):
    path = document(tmp_path, '''<?example retain?><rdf:Description rdf:about=""
        xmlns:u="urn:unknown" u:kind="u:Photo" c:Exposure2012="0" c:Temperature="5500">
        <!--do not discard--><c:Tint>10</c:Tint><u:Field xml:lang="en">keep &amp; hold</u:Field>
        <c:ToneCurvePV2012><rdf:Seq><rdf:li>0, 0</rdf:li><rdf:li>255, 255</rdf:li>
        </rdf:Seq></c:ToneCurvePV2012><c:Look><rdf:Description c:Exposure2012="9"/></c:Look>
        </rdf:Description><rdf:Description rdf:about="" c:WhiteBalance="Auto"/>''')
    original = path.read_bytes()
    before = params(path)
    result = writer.patch(str(path), {"Exposure2012": 0.75, "Temp": 6000})
    after = params(path)
    assert after == {**before, "Exposure2012": "0.75", "Temperature": "6000",
                     "Tint": "10", "WhiteBalance": "Custom"}
    data = path.read_bytes()
    for preserved in (b'xmlns:u="urn:unknown"', b'u:kind="u:Photo"',
                      b'<!--do not discard-->', b'<?example retain?>'):
        assert preserved in data
    writer.restore(str(path), result["backup_path"])
    assert path.read_bytes() == original


def test_nt_and_unknown_crs_payloads_survive_scalar_and_curve_round_trips(writer, tmp_path):
    path = document(tmp_path, """<?nt-engine retain?><rdf:Description rdf:about=""
        xmlns:nt="urn:nt:recipe" xmlns:vendor="urn:vendor:private"
        nt:Engine="NT Studio" nt:RecipeRef="nt:perceptual" vendor:private="keep"
        c:Exposure2012="0" c:ToneCurveName2012="Custom" c:FutureScalar="opaque">
        <!--cross-engine payload--><c:FutureStruct nt:mode="nt:perceptual">
        <rdf:Description c:FutureNested="7" nt:future="keep"><nt:Payload>
        <rdf:Bag><rdf:li vendor:state="opaque">v1</rdf:li></rdf:Bag>
        </nt:Payload></rdf:Description></c:FutureStruct>
        <c:ToneCurvePV2012><rdf:Seq><rdf:li>0, 0</rdf:li><rdf:li>255, 255</rdf:li>
        </rdf:Seq></c:ToneCurvePV2012></rdf:Description>""")
    original = path.read_bytes()

    def opaque_payloads(data):
        root = ET.fromstring(data)
        description = root.find(f"{{{RDF}}}RDF/{{{RDF}}}Description")
        attributes = dict(description.attrib)
        attributes.pop(f"{{{CRS}}}Exposure2012")
        return attributes, ET.tostring(description.find(f"{{{CRS}}}FutureStruct"))

    expected_opaque = opaque_payloads(original)
    for target in ({"Exposure2012": 1.25}, {"ToneCurvePV2012": [0, 0, 128, 140, 255, 255]}):
        result = writer.patch(str(path), target)
        updated = path.read_bytes()
        assert opaque_payloads(updated) == expected_opaque
        assert b"xmlns:nt=\"urn:nt:recipe\"" in updated
        assert b"nt:RecipeRef=\"nt:perceptual\"" in updated
        assert b"<!--cross-engine payload-->" in updated and b"<?nt-engine retain?>" in updated
        assert Path(result["backup_path"]).read_bytes() == original
        writer.restore(str(path), result["backup_path"])
        assert path.read_bytes() == original


def test_atomic_replace_observes_complete_old_and_complete_new(writer, sidecar, monkeypatch):
    original = sidecar.read_bytes()
    original_inode = sidecar.stat().st_ino
    sidecar.chmod(0o640)
    actual_replace = os.replace
    observed = []

    def inspect_replace(source, destination):
        source, destination = Path(source), Path(destination)
        assert destination == sidecar
        assert source.parent == sidecar.parent
        assert source.name.startswith(".palantir-") and source.suffix == ".tmp"
        assert destination.read_bytes() == original
        assert params(source)["Exposure2012"] == "1.25"
        assert list(writer.storage(sidecar).glob("*.bak"))[0].read_bytes() == original
        assert records(writer.settings.log_dir)[-1]["status"] == "prepared"
        observed.append(source)
        actual_replace(source, destination)

    monkeypatch.setattr("palantir_mcp.writes.os.replace", inspect_replace)
    writer.patch(str(sidecar), {"Exposure2012": 1.25})
    assert len(observed) == 1 and not observed[0].exists()
    assert sidecar.stat().st_ino != original_inode
    assert sidecar.stat().st_mode & 0o777 == 0o640
    assert params(sidecar)["Exposure2012"] == "1.25"


@pytest.mark.parametrize("point", ["backup", "audit", "replace"])
def test_failure_before_replace_keeps_original_and_cleans_temps(
    writer, sidecar, monkeypatch, point,
):
    original = sidecar.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("injected failure")

    if point == "backup":
        monkeypatch.setattr(writer, "backup", fail)
    elif point == "audit":
        monkeypatch.setattr(writer.audit, "append", fail)
    else:
        monkeypatch.setattr("palantir_mcp.writes.os.replace", fail)
    with pytest.raises(OSError, match="injected failure"):
        writer.patch(str(sidecar), {"Exposure2012": 1})
    assert sidecar.read_bytes() == original
    assert not list(sidecar.parent.rglob(".palantir-*.tmp"))


def test_external_change_detected_before_commit(writer, sidecar, monkeypatch):
    original = sidecar.read_bytes()
    external = original.replace(b'c:Exposure2012="0.00"', b'c:Exposure2012="2"')
    original_record = writer.record

    def race(action, status, result):
        original_record(action, status, result)
        if status == "prepared":
            sidecar.write_bytes(external)

    monkeypatch.setattr(writer, "record", race)
    with pytest.raises(ValueError, match="其他写入者"):
        writer.patch(str(sidecar), {"Exposure2012": 1})
    assert sidecar.read_bytes() == external
    assert list(writer.storage(sidecar).glob("*.bak"))[0].read_bytes() == original


def test_audit_failure_after_replace_reports_committed(writer, sidecar, monkeypatch):
    original_record = writer.record

    def fail(action, status, result):
        if status == "committed":
            raise OSError("completion log failed")
        original_record(action, status, result)

    monkeypatch.setattr(writer, "record", fail)
    with pytest.raises(RuntimeError, match="已原子替换"):
        writer.patch(str(sidecar), {"Exposure2012": 1})
    assert params(sidecar)["Exposure2012"] == "1"
    assert records(writer.settings.log_dir)[-1]["committed"]


def test_backup_history_restore_idempotence_and_undo_restore(writer, sidecar):
    original = sidecar.read_bytes()
    first = writer.patch(str(sidecar), {"Exposure2012": 1})
    intermediate = sidecar.read_bytes()
    second = writer.patch(str(sidecar), {"Contrast2012": 2})
    latest = sidecar.read_bytes()
    assert Path(first["backup_path"]).read_bytes() == original
    assert Path(second["backup_path"]).read_bytes() == intermediate
    restored = writer.restore(str(sidecar), first["backup_path"])
    assert sidecar.read_bytes() == original
    assert Path(restored["backup_path"]).read_bytes() == latest
    backups = list(writer.storage(sidecar).glob("*.bak"))
    assert len(backups) == 3
    for path in backups:
        assert path.stem == revision(path.read_bytes())
        assert path.stat().st_mode & 0o777 == 0o600
    again = writer.restore(str(sidecar), first["backup_path"])
    assert not again["changed"] and again["backup_path"] is None
    assert list(writer.storage(sidecar).glob("*.bak")) == backups
    writer.restore(str(sidecar), restored["backup_path"])
    assert sidecar.read_bytes() == latest


@pytest.mark.parametrize("bad", ["corrupt", "wrong-file", "symlink", "hardlink", "relative"])
def test_restore_rejects_untrusted_backup(writer, sidecar, tmp_path, bad):
    result = writer.patch(str(sidecar), {"Exposure2012": 1})
    backup = Path(result["backup_path"])
    original = sidecar.read_bytes()
    if bad == "corrupt":
        backup.write_bytes(b"corrupt")
    elif bad == "wrong-file":
        other = tmp_path / "other.xmp"
        other.write_bytes(original)
        backup = Path(writer.patch(str(other), {"Exposure2012": 2})["backup_path"])
    elif bad in ("symlink", "hardlink"):
        copy = tmp_path / "backup-copy"
        copy.write_bytes(backup.read_bytes())
        backup.unlink()
        if bad == "symlink":
            backup.symlink_to(copy)
        else:
            os.link(copy, backup)
    else:
        backup = Path(backup.name)
    with pytest.raises((ValueError, OSError)):
        writer.restore(str(sidecar), str(backup))
    assert sidecar.read_bytes() == original


def test_restore_replaces_malformed_current_with_valid_backup(writer, sidecar):
    original = sidecar.read_bytes()
    result = writer.patch(str(sidecar), {"Exposure2012": 1})
    sidecar.write_bytes(b"<broken>")
    restored = writer.restore(str(sidecar), result["backup_path"])
    assert sidecar.read_bytes() == original
    assert restored["before_parse_error"] == "ParseError"
    assert Path(restored["backup_path"]).read_bytes() == b"<broken>"


@pytest.mark.parametrize("kind", ["root", "lock", "backup-directory", "target-hardlink"])
def test_symlink_and_hardlink_storage_attacks_rejected(writer, sidecar, tmp_path, kind):
    directory = writer.storage(sidecar)
    protected = tmp_path / "protected"
    protected.mkdir()
    original = sidecar.read_bytes()
    if kind == "root":
        directory.parent.symlink_to(protected)
    elif kind == "backup-directory":
        directory.parent.mkdir()
        directory.symlink_to(protected)
    elif kind == "lock":
        directory.mkdir(parents=True)
        target = protected / "target"
        target.write_bytes(b"untouched")
        (directory / "write.lock").symlink_to(target)
    else:
        os.link(sidecar, protected / "alias.xmp")
    with pytest.raises((OSError, ValueError)):
        writer.patch(str(sidecar), {"Exposure2012": 1})
    assert sidecar.read_bytes() == original
    assert not list(protected.glob("*.bak"))


def test_allow_root_gate_for_patch_and_restore(writer, sidecar, settings, tmp_path):
    result = writer.patch(str(sidecar), {"Exposure2012": 1})
    original = sidecar.read_bytes()
    no_roots = XmpWriter(replace(settings, level=Level.PATCH), writer.audit)
    for operation in (lambda: no_roots.patch(str(sidecar), {"Exposure2012": 2}),
                      lambda: no_roots.restore(str(sidecar), result["backup_path"])):
        with pytest.raises(ValueError, match="需 --allow-root 指定可写目录"):
            operation()
    sub = tmp_path / "allowed"
    sub.mkdir()
    (sub / "escape.xmp").symlink_to(sidecar)
    policy = FilePolicy(replace(settings, level=Level.FULL, allow_roots=(sub,)))
    with pytest.raises(ValueError, match="范围"):
        policy.writable_sidecar(str(sub / "escape.xmp"))
    with pytest.raises(ValueError, match="备份存储"):
        writer.patch(result["backup_path"], {})
    assert sidecar.read_bytes() == original


def test_threads_serialize_same_file_without_lost_updates(writer, sidecar):
    barrier = Barrier(2)

    def patch(target):
        barrier.wait(timeout=5)
        return writer.patch(str(sidecar), target)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(patch, [{"Exposure2012": 1}, {"Contrast2012": 2}]))
    assert params(sidecar)["Exposure2012"] == "1"
    assert params(sidecar)["Contrast2012"] == "2"
    assert len({r["backup_path"] for r in results}) == 2
    events = records(writer.settings.log_dir)
    assert [r["status"] for r in events] == ["prepared", "committed", "prepared", "committed"]
    assert events[1]["after_revision"] == events[2]["before_revision"]


def process_patch(path, root, log, target):
    config = Settings(level=Level.PATCH, allow_roots=(Path(root),), log_dir=Path(log))
    return XmpWriter(config, AuditLog(config.log_dir)).patch(path, target)


def test_processes_and_case_alias_share_stable_lock(writer, sidecar):
    alias = sidecar.with_name(sidecar.name.upper())
    if not alias.exists():
        alias = sidecar  # Also test on case-sensitive volumes.
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=2, mp_context=context) as pool:
        jobs = [pool.submit(process_patch, str(path), str(sidecar.parent),
                            str(writer.settings.log_dir), target)
                for path, target in [(sidecar, {"Exposure2012": 1}),
                                     (alias, {"Contrast2012": 2})]]
        results = [job.result(timeout=30) for job in jobs]
    assert len({r["backup_path"] for r in results}) == 2
    assert params(sidecar)["Exposure2012"] == "1"
    assert params(sidecar)["Contrast2012"] == "2"
    events = records(writer.settings.log_dir)
    assert [r["status"] for r in events] == ["prepared", "committed", "prepared", "committed"]


def killed_patch(path, root, log, connection):
    config = Settings(level=Level.PATCH, allow_roots=(Path(root),), log_dir=Path(log))
    writer = XmpWriter(config, AuditLog(config.log_dir))

    def wait_before_replace(source, destination):
        connection.send(str(source))
        connection.recv()  # Parent kills us with SIGKILL at the publish boundary.

    os.replace = wait_before_replace
    writer.patch(path, {"Exposure2012": 1})


def test_sigkill_before_replace_never_publishes_partial_sidecar(writer, sidecar):
    original = sidecar.read_bytes()
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=killed_patch, args=(str(sidecar), str(sidecar.parent),
                                                        str(writer.settings.log_dir), child))
    process.start()
    child.close()
    try:
        assert parent.poll(15), "child did not reach atomic replace"
        temp = Path(parent.recv())
        assert temp.parent == sidecar.parent
        assert params(temp)["Exposure2012"] == "1"
        assert sidecar.read_bytes() == original
        process.kill()
        process.join(10)
        assert process.exitcode == -9
        assert sidecar.read_bytes() == original
        assert list(writer.storage(sidecar).glob("*.bak"))[0].read_bytes() == original
        # The OS releases flock even on SIGKILL; a subsequent writer can proceed.
        writer.patch(str(sidecar), {"Contrast2012": 2})
        assert params(sidecar)["Contrast2012"] == "2"
        ET.fromstring(sidecar.read_bytes())
    finally:
        if process.is_alive():
            process.kill()
            process.join(10)
        parent.close()
        for path in sidecar.parent.glob(".palantir-*.tmp"):
            path.unlink()


@pytest.mark.parametrize("references,decoded", [
    ("&#13;", "\r"),
    ("&#13;&#10;&#9;", "\r\n\t"),
    ("&#xD;&#xA;&#x9;", "\r\n\t"),
])
def test_review_unknown_xml_character_reference_semantics(writer, tmp_path, references, decoded):
    path = document(tmp_path, f'''<rdf:Description rdf:about="" xmlns:u="urn:unknown"
        c:Exposure2012="0" u:spacing="start{references}end" u:kind="u:Photo">
        <u:Memo u:spacing="start{references}end">start{references}end<u:Child/>
        tail{references}end</u:Memo>
        <c:ToneCurvePV2012><rdf:Seq><rdf:li>0, 0</rdf:li><rdf:li>255, 255</rdf:li>
        </rdf:Seq></c:ToneCurvePV2012>
        <c:Look><rdf:Description c:Exposure2012="9" u:spacing="start{references}end"/></c:Look>
        </rdf:Description>''')
    original = path.read_bytes()
    expected = ET.fromstring(original)
    description = expected[0][0]
    memo = description.find("{urn:unknown}Memo")
    assert memo is not None
    assert description.get("{urn:unknown}spacing") == f"start{decoded}end"
    assert memo.get("{urn:unknown}spacing") == memo.text == f"start{decoded}end"
    assert memo[0].tail == f"\n        tail{decoded}end"
    exposure = next(name for name in description.attrib if name.endswith("}Exposure2012"))
    description.set(exposure, "1.25")

    result = writer.patch(str(path), {"Exposure2012": 1.25})

    # Compare the entire independently parsed tree, not just the patched CRS field.
    assert ET.tostring(ET.fromstring(path.read_bytes())) == ET.tostring(expected)
    assert b'xmlns:u="urn:unknown"' in path.read_bytes()
    assert b'u:kind="u:Photo"' in path.read_bytes()
    assert Path(result["backup_path"]).read_bytes() == original
    writer.restore(str(path), result["backup_path"])
    assert path.read_bytes() == original


@pytest.mark.parametrize("content", [
    '0<!--retain--><?vendor keep?>',
    '<!--leading-->0.<?vendor key="value"?>0<!--trailing-->',
    '<![CDATA[0]]><!--retain--><?vendor keep?>',
])
def test_review_edited_scalar_preserves_internal_comments_and_pi(writer, tmp_path, content):
    from xml.dom import Node, minidom

    path = document(tmp_path, f'''<rdf:Description rdf:about="" c:Contrast2012="0">
        <c:Exposure2012>{content}</c:Exposure2012></rdf:Description>''')
    original = path.read_bytes()

    def scalar_nodes(data):
        dom = minidom.parseString(data)
        try:
            field = dom.getElementsByTagName("c:Exposure2012")[0]
            retained = [(node.nodeType, node.nodeName, node.data) for node in field.childNodes
                        if node.nodeType in (Node.COMMENT_NODE, Node.PROCESSING_INSTRUCTION_NODE)]
            text = "".join(node.data for node in field.childNodes
                           if node.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE))
            return retained, text
        finally:
            dom.unlink()

    retained, text = scalar_nodes(original)
    assert float(text) == 0
    assert {node[0] for node in retained} == {Node.COMMENT_NODE, Node.PROCESSING_INSTRUCTION_NODE}
    result = writer.patch(str(path), {"Exposure2012": 1.25})
    assert scalar_nodes(path.read_bytes()) == (retained, "1.25")
    assert params(path)["Contrast2012"] == "0"
    assert params(path)["Exposure2012"] == "1.25"
    writer.restore(str(path), result["backup_path"])
    assert path.read_bytes() == original


def review_pause_after_backup_rename(path, root, log, connection):
    """Spawn target: publish a real backup, then pause before rename returns."""
    config = Settings(level=Level.PATCH, allow_roots=(Path(root),), log_dir=Path(log))
    writer = XmpWriter(config, AuditLog(config.log_dir))
    actual_rename = os.rename

    def publish_and_wait(source, destination):
        actual_rename(source, destination)
        connection.send((str(source), str(destination)))
        connection.recv()  # The parent sends SIGKILL after observing the published backup.

    os.rename = publish_and_wait
    try:
        writer.patch(path, {"Exposure2012": 1})
    finally:
        os.rename = actual_rename
        connection.close()


def test_review_sigkill_after_backup_rename_allows_lock_and_backup_retry(writer, sidecar):
    import fcntl
    import signal

    original = sidecar.read_bytes()
    original_inode = sidecar.stat().st_ino
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=review_pause_after_backup_rename, args=(
        str(sidecar), str(sidecar.parent), str(writer.settings.log_dir), child,
    ))
    process.start()
    child.close()
    try:
        assert parent.poll(15), "child did not publish its backup with os.rename"
        temp_name, backup_name = parent.recv()
        temp, backup = Path(temp_name), Path(backup_name)
        assert backup.parent.samefile(writer.storage(sidecar))
        assert backup.name == f"{revision(original)}.bak"
        assert backup.read_bytes() == original
        assert backup.stat().st_nlink == 1
        assert backup.stat().st_mode & 0o777 == 0o600
        backup_inode = backup.stat().st_ino
        lock = backup.parent / "write.lock"
        lock_inode = lock.stat().st_ino
        assert not temp.exists()
        assert sidecar.read_bytes() == original
        assert sidecar.stat().st_ino == original_inode

        process.kill()
        process.join(10)
        assert process.exitcode == -signal.SIGKILL
        # A nonblocking probe fails promptly instead of hanging pytest if flock leaks.
        with lock.open("r+b") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

        result = writer.patch(str(sidecar), {"Contrast2012": 2})
        assert Path(result["backup_path"]).samefile(backup)
        assert backup.stat().st_ino == backup_inode
        assert backup.stat().st_nlink == 1
        assert backup.read_bytes() == original
        assert lock.stat().st_ino == lock_inode
        assert params(sidecar)["Exposure2012"] == "0.00"
        assert params(sidecar)["Contrast2012"] == "2"
        assert not list(sidecar.parent.rglob(".palantir-*.tmp"))
        assert [row["status"] for row in records(writer.settings.log_dir)] == [
            "prepared", "committed",
        ]
        writer.restore(str(sidecar), str(backup))
        assert sidecar.read_bytes() == original
        assert not writer.restore(str(sidecar), str(backup))["changed"]
        assert all(item.stat().st_nlink == 1 for item in backup.parent.glob("*.bak"))
    finally:
        if process.is_alive():
            process.kill()
            process.join(10)
        parent.close()
        if process.exitcode is not None:
            process.close()


@pytest.mark.parametrize("existing_record", [False, True], ids=["empty-log", "existing-log"])
@pytest.mark.parametrize("reopen", [False, True], ids=["same-instance", "new-instance"])
def test_review_audit_short_write_enospc_blocks_future_append(
    tmp_path, monkeypatch, existing_record, reopen,
):
    import errno

    log = AuditLog(tmp_path / "review-audit")
    prefix = b""
    if existing_record:
        log.append({"event": "review/complete"})
        prefix = next(log.directory.glob("*.jsonl")).read_bytes()
    actual_write = os.write
    writes = 0

    def short_then_full(fd, data):
        nonlocal writes
        writes += 1
        if writes == 1:
            return actual_write(fd, data[:13])
        raise OSError(errno.ENOSPC, "injected full audit device")

    with monkeypatch.context() as fault:
        fault.setattr("palantir_mcp.audit.os.write", short_then_full)
        with pytest.raises(OSError) as error:
            log.append({"event": "review/interrupted"})
    assert error.value.errno == errno.ENOSPC
    assert writes == 2
    path = next(log.directory.glob("*.jsonl"))
    damaged = path.read_bytes()
    assert damaged.startswith(prefix)
    assert len(damaged) == len(prefix) + 13
    assert not damaged.endswith(b"\n")
    with pytest.raises(json.JSONDecodeError):
        json.loads(damaged[len(prefix):])

    candidate = AuditLog(log.directory) if reopen else log

    def forbidden_write(*args, **kwargs):
        pytest.fail("incomplete audit tail must be rejected before another os.write")

    # The simulated disk failure has ended; persistent tail damage alone blocks access.
    with monkeypatch.context() as guard:
        guard.setattr("palantir_mcp.audit.os.write", forbidden_write)
        for _ in range(2):
            with pytest.raises(OSError, match="尾记录不完整"):
                candidate.append({"event": "review/must-not-append"})
    assert path.read_bytes() == damaged
    if existing_record:
        assert json.loads(damaged.splitlines()[0])["event"] == "review/complete"


@pytest.mark.parametrize("alias_target", [True, False], ids=["target-alias", "backup-dir-alias"])
def test_review_case_alias_restore_uses_directory_identity(writer, sidecar, alias_target):
    alias = sidecar.with_name(sidecar.name.upper())
    if not alias.exists() or not alias.samefile(sidecar):
        pytest.skip("case-sensitive volume has no case alias for this sidecar")
    original = sidecar.read_bytes()
    result = writer.patch(str(sidecar), {"Exposure2012": 1})
    backup = Path(result["backup_path"])
    lock = writer.storage(sidecar) / "write.lock"
    lock_inode = lock.stat().st_ino
    assert writer.storage(alias).samefile(backup.parent)
    if alias_target:
        target, source = alias, backup
    else:
        target = sidecar
        source = (sidecar.parent / ".PALANTIR-BACKUPS" / alias.name / backup.name)
    assert source.samefile(backup)

    restored = writer.restore(str(target), str(source))
    assert restored["changed"]
    assert sidecar.read_bytes() == original
    assert alias.samefile(sidecar)
    assert lock.stat().st_ino == lock_inode
    before_repeat = set(backup.parent.glob("*.bak"))
    again = writer.restore(str(target), str(source))
    assert not again["changed"] and again["backup_path"] is None
    assert set(backup.parent.glob("*.bak")) == before_repeat


@pytest.mark.parametrize("configured_alias", [False, True], ids=["input-alias", "root-alias"])
def test_review_case_alias_allow_root_uses_identity_not_spelling(
    writer, tmp_path, configured_alias,
):
    root = tmp_path / "ReviewAllowed"
    root.mkdir()
    alias_root = root.with_name(root.name.swapcase())
    if not alias_root.exists() or not alias_root.samefile(root):
        pytest.skip("case-sensitive volume has no case alias for this allow-root")
    path = document(root, '<rdf:Description rdf:about="" c:Exposure2012="0"/>')
    original = path.read_bytes()
    config = replace(writer.settings, allow_roots=(alias_root if configured_alias else root,))
    scoped = XmpWriter(config, AuditLog(config.log_dir))
    candidate = (root if configured_alias else alias_root) / path.name.upper()
    assert candidate.samefile(path)
    assert scoped.policy.writable_sidecar(str(candidate)).samefile(path)
    result = scoped.patch(str(candidate), {"Exposure2012": 1})
    assert params(path)["Exposure2012"] == "1"
    scoped.restore(str(path), result["backup_path"])
    assert path.read_bytes() == original

    outside = tmp_path / "ReviewAllowed-other"
    outside.mkdir()
    outsider = document(outside, '<rdf:Description rdf:about="" c:Exposure2012="0"/>')
    outside_bytes = outsider.read_bytes()
    with pytest.raises(ValueError, match="范围"):
        scoped.patch(str(outsider), {"Exposure2012": 1})
    assert outsider.read_bytes() == outside_bytes
    assert not scoped.storage(outsider).exists()


@pytest.mark.parametrize("name,minimum,maximum,step", A_RANGES)
@pytest.mark.parametrize("form", ["attribute", "element"])
def test_a_each_key_patch_restore_and_unrequested_fields(writer, tmp_path, name, minimum,
                                                       maximum, step, form):
    attrs = " ".join(f'c:{key}="1"' for key in A_NAMES if key != name)
    target = f'c:{name}="0"' if form == "attribute" else ""
    child = f'<c:{name}>0</c:{name}>' if form == "element" else ""
    path = document(tmp_path, f'''<rdf:Description rdf:about="" {attrs} {target}
        xmlns:u="urn:untouched" u:flag="keep" c:Exposure2012="0.25" c:Temperature="5500"
        c:Tint="10" c:WhiteBalance="As Shot"><!--keep-->{child}
        <c:Unknown><rdf:Seq><rdf:li>opaque</rdf:li></rdf:Seq></c:Unknown>
        </rdf:Description>''')
    original, before = path.read_bytes(), params(path)
    for value in (minimum, maximum):
        result = writer.patch(str(path), {name: value})
        expected = {**before, name: str(value)}
        assert params(path) == expected  # Includes all 44 unrequested A keys and WB.
        tree = ET.fromstring(original)
        description = tree[0][0]
        key = "{http://ns.adobe.com/camera-raw-settings/1.0/}" + name
        if form == "attribute":
            description.set(key, str(value))
        else:
            description.find(key).text = str(value)
        assert ET.tostring(ET.fromstring(path.read_bytes())) == ET.tostring(tree)
        assert b"<!--keep-->" in path.read_bytes()
        assert result["changed"] is (value != 0)
        if value != 0:
            assert result["before"] == {name: "0"}
            assert result["after"] == {name: str(value)}
            assert Path(result["backup_path"]).read_bytes() == original
            restored = writer.restore(str(path), result["backup_path"])
            assert restored["before"][name] == str(value)
            assert restored["after"][name] == "0"
        assert path.read_bytes() == original
    noop = writer.patch(str(path), {name: 0})
    assert noop["changed"] is False and noop["backup_path"] is None
    assert path.read_bytes() == original


@pytest.mark.parametrize("name,minimum,maximum,step", A_RANGES)
@pytest.mark.parametrize("case", ["missing", "malformed", "structured", "low", "high", "step"])
def test_a_each_key_invalid_patch_is_atomic(writer, tmp_path, name, minimum, maximum, step, case):
    field = "" if case == "missing" else f'c:{name}=" 1"' if case == "malformed" else (
        "" if case == "structured" else f'c:{name}="0"')
    child = f'<c:{name}><rdf:Seq/></c:{name}>' if case == "structured" else ""
    path = document(tmp_path, f'<rdf:Description c:Exposure2012="0" {field}>'
                             + child + '</rdf:Description>')
    value = {"low": minimum - step, "high": maximum + step,
             "step": minimum + step / 2}.get(case, 1)
    original = path.read_bytes()
    with pytest.raises(ValueError):
        writer.patch(str(path), {"Exposure2012": 1, name: value})
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert not writer.settings.log_dir.exists()


def b_sidecar(tmp_path, name, *, mode="Linear", all_channels=True):
    channels = B_NAMES if all_channels else (name,)
    return document(tmp_path, '<rdf:Description rdf:about="" c:Exposure2012="0" '
                    f'c:ToneCurveName2012="{mode}" xmlns:u="urn:untouched" u:flag="u:Photo">'
                    '<!--keep--><?vendor keep?>' + ''.join(
                        b_curve_xml(key, B_LINEAR) for key in channels)
                    + '<c:Look><rdf:Description><c:ToneCurvePV2012><rdf:Seq>'
                    '<rdf:li>0, 12</rdf:li><rdf:li>255, 200</rdf:li>'
                    '</rdf:Seq></c:ToneCurvePV2012></rdf:Description></c:Look>'
                    '</rdf:Description>')


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("all_channels", [False, True])
def test_b_each_curve_atomic_patch_receipt_unrequested_preservation_and_restore(
    writer, tmp_path, monkeypatch, name, all_channels,
):
    path = b_sidecar(tmp_path, name, all_channels=all_channels)
    original, before = path.read_bytes(), params(path)
    inode = path.stat().st_ino
    real_replace = os.replace
    replacements = []

    def publish(source, destination):
        assert path.read_bytes() == original
        staged = params(Path(source))
        assert xmp_curve(name, staged[name]) == B_TARGET
        assert staged["ToneCurveName2012"] == "Custom"
        assert list(writer.storage(path).glob("*.bak"))[0].read_bytes() == original
        replacements.append((source, destination))
        real_replace(source, destination)

    pure = writer.diff(str(path), {name: B_TARGET})
    assert path.read_bytes() == original and not writer.storage(path).exists()
    assert pure["current"] == {name: B_LINEAR}
    assert pure["before"] == {name: B_LINEAR, "ToneCurveName2012": "Linear"}
    assert pure["after"] == {name: B_TARGET, "ToneCurveName2012": "Custom"}
    assert pure["changes"][1]["source"] == "curve_name"
    with monkeypatch.context() as patch:
        patch.setattr("palantir_mcp.writes.os.replace", publish)
        receipt = writer.patch(str(path), {name: B_TARGET})
    assert len(replacements) == 1 and path.stat().st_ino != inode
    after = params(path)
    assert xmp_curve(name, after[name]) == B_TARGET
    assert {k: v for k, v in after.items() if k not in (name, "ToneCurveName2012")} == {
        k: v for k, v in before.items() if k not in (name, "ToneCurveName2012")}
    for text in (b'<!--keep-->', b'<?vendor keep?>', b'u:flag="u:Photo"'):
        assert text in path.read_bytes()
    # The serialized curve is a Seq of li point strings, never an attribute/flat string.
    element = ET.fromstring(path.read_bytes()).find(f".//{{{CRS}}}{name}")
    assert element is not None and element[0].tag == f"{{{RDF}}}Seq"
    assert [item.text for item in element[0]] == ["0, 0", "32.5, 12.25", "128, 160", "255, 255"]
    restored = writer.restore(str(path), receipt["backup_path"])
    assert restored["before"][name] == B_TARGET and restored["after"][name] == B_LINEAR
    assert restored["before"]["ToneCurveName2012"] == "Custom"
    assert restored["after"]["ToneCurveName2012"] == "Linear"
    assert path.read_bytes() == original


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("target", [
    [0, 24, 128, 140, 255, 255], [0, 0, 128, 100, 255, 230],
    [0, 24, 128, 100, 255, 230], [0, 1, 255, 255], [0, 0, 255, 254],
])
def test_free_y_atomic_xml_roundtrip_preserves_unrequested(writer, tmp_path, name, target):
    path = b_sidecar(tmp_path, name)
    original, before = path.read_bytes(), params(path)
    result = writer.patch(str(path), {name: target})
    after = params(path)
    assert xmp_curve(name, after[name]) == target
    assert after["ToneCurveName2012"] == "Custom"
    assert {k: v for k, v in after.items() if k not in (name, "ToneCurveName2012")} == {
        k: v for k, v in before.items() if k not in (name, "ToneCurveName2012")}
    element = ET.fromstring(path.read_bytes()).find(f".//{{{CRS}}}{name}")
    assert [item.text for item in element[0]] == [
        f"{x}, {y}" for x, y in zip(target[::2], target[1::2], strict=True)]
    assert Path(result["backup_path"]).read_bytes() == original
    writer.restore(str(path), result["backup_path"])
    assert path.read_bytes() == original


@pytest.mark.parametrize("with_composite", [False, True])
def test_free_y_rgb_mix_xml_roundtrip_keeps_other_fields(writer, tmp_path, with_composite):
    targets = {name: list(value) for name, value in B_RGB_SUBTRACTIVE.items()}
    if with_composite:
        targets["ToneCurvePV2012"] = [0, 24, 128, 140, 255, 255]
    path = b_sidecar(tmp_path, B_NAMES[0])
    original, before = path.read_bytes(), params(path)
    result = writer.patch(str(path), targets)
    after = params(path)
    assert after["ToneCurveName2012"] == "Custom"
    for name, target in targets.items():
        assert xmp_curve(name, after[name]) == target
        element = ET.fromstring(path.read_bytes()).find(f".//{{{CRS}}}{name}")
        assert [item.text for item in element[0]] == [
            f"{x}, {y}" for x, y in zip(target[::2], target[1::2], strict=True)]
    assert {k: v for k, v in after.items() if k not in {*targets, "ToneCurveName2012"}} == {
        k: v for k, v in before.items() if k not in {*targets, "ToneCurveName2012"}}
    assert Path(result["backup_path"]).read_bytes() == original
    noop = writer.patch(str(path), targets)
    assert not noop["changed"] and noop["backup_path"] is None
    writer.restore(str(path), result["backup_path"])
    assert path.read_bytes() == original


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("coordinate", [1, 5])
@pytest.mark.parametrize("delta", [0.000002, 1])
def test_free_y_endpoint_readback_mismatch_never_publishes(
    writer, tmp_path, monkeypatch, name, coordinate, delta,
):
    from palantir_mcp.writes import merge_fields

    target = [0, 24, 128, 140, 255, 230]
    path = b_sidecar(tmp_path, name)
    original = path.read_bytes()

    def drift(data, fields):
        observed = list(fields[name])
        observed[coordinate] += delta
        return merge_fields(data, {**fields, name: observed})

    monkeypatch.setattr("palantir_mcp.writes.merge_fields", drift)
    with pytest.raises(ValueError, match="读回校验失败"):
        writer.patch(str(path), {name: target})
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert target == [0, 24, 128, 140, 255, 230]


@pytest.mark.parametrize("name", B_NAMES)
def test_b_same_curve_keeps_requested_channel_then_true_noop(writer, tmp_path, name):
    path = b_sidecar(tmp_path, name)
    before = params(path)
    result = writer.patch(str(path), {name: B_LINEAR})
    assert result["before"] == {name: B_LINEAR, "ToneCurveName2012": "Linear"}
    assert result["after"] == {name: B_LINEAR, "ToneCurveName2012": "Custom"}
    assert result["changes"][0]["source"] == "request.params"
    assert [row["param"] for row in result["differences"]] == ["ToneCurveName2012"]
    assert params(path) == {**before, "ToneCurveName2012": "Custom"}
    data, inode = path.read_bytes(), path.stat().st_ino
    noop = writer.patch(str(path), {name: B_LINEAR})
    assert not noop["changed"] and noop["backup_path"] is None
    assert path.read_bytes() == data and path.stat().st_ino == inode


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("bad", B_BAD_TARGETS)
def test_b_curve_invalid_patch_never_partially_writes(writer, tmp_path, name, bad):
    path = b_sidecar(tmp_path, name)
    original = path.read_bytes()
    with pytest.raises(ValueError):
        writer.patch(str(path), {"Exposure2012": 1, name: bad})
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert not writer.settings.log_dir.exists()


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("case", ["missing-name", "missing-channel", "bad-seq", "duplicate",
                                  "attribute", "empty", "nested", "bad-name"])
def test_b_curve_missing_and_malformed_original_are_not_repaired(writer, tmp_path, name, case):
    path = b_sidecar(tmp_path, name, all_channels=False)
    original = path.read_text()
    if case == "missing-name":
        original = original.replace('c:ToneCurveName2012="Linear"', '')
    elif case == "missing-channel":
        original = original.replace(b_curve_xml(name, B_LINEAR), '')
    elif case == "bad-seq":
        original = original.replace('rdf:Seq', 'rdf:Bag')
    elif case == "duplicate":
        original = original.replace(b_curve_xml(name, B_LINEAR), b_curve_xml(name, B_LINEAR) * 2)
    elif case == "attribute":
        original = original.replace(b_curve_xml(name, B_LINEAR), '')
        original = original.replace('c:Exposure2012="0"', f'c:Exposure2012="0" c:{name}="0, 0"')
    elif case == "empty":
        original = original.replace(b_curve_xml(name, B_LINEAR), f'<c:{name}><rdf:Seq/></c:{name}>')
    elif case == "nested":
        original = original.replace('<rdf:li>0, 0</rdf:li>',
                                    '<rdf:li><rdf:li>0, 0</rdf:li></rdf:li>')
    else:
        original = original.replace('c:ToneCurveName2012="Linear"', 'c:ToneCurveName2012=" "')
    path.write_text(original)
    with pytest.raises(ValueError):
        writer.patch(str(path), {"Exposure2012": 1, name: B_TARGET})
    assert path.read_text() == original
    assert not list(writer.storage(path).glob("*.bak"))


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("field", ["curve", "name"])
def test_b_curve_or_name_readback_mismatch_blocks_commit(
    writer, tmp_path, monkeypatch, name, field,
):
    from palantir_mcp.writes import merge_fields

    path = b_sidecar(tmp_path, name)
    original = path.read_bytes()

    def omit(data, fields):
        return merge_fields(data, {k: v for k, v in fields.items()
                                   if k != (name if field == "curve" else "ToneCurveName2012")})

    monkeypatch.setattr("palantir_mcp.writes.merge_fields", omit)
    with pytest.raises(ValueError, match="读回校验失败"):
        writer.patch(str(path), {name: B_TARGET})
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))


@pytest.mark.parametrize("name", B_NAMES)
def test_b_unrequested_malformed_channel_and_name_are_preserved_by_scalar_write(
    writer, tmp_path, name,
):
    path = document(tmp_path, '<rdf:Description c:Exposure2012="0">'
                    f'<c:{name}><rdf:Seq/></c:{name}>'
                    '<c:ToneCurveName2012><rdf:Bag/></c:ToneCurveName2012></rdf:Description>')
    original, before = path.read_bytes(), params(path)
    # A malformed existing curve must not prevent scalar reads or edits.
    assert writer.diff(str(path), {"Exposure2012": 1})["current"] == {"Exposure2012": 0}
    receipt = writer.patch(str(path), {"Exposure2012": 1})
    assert params(path) == {**before, "Exposure2012": "1"}
    saved = path.read_bytes()
    # Restoration is byte recovery, not a curve edit or a repair opportunity.
    restored = writer.restore(str(path), receipt["backup_path"])
    assert path.read_bytes() == original
    assert restored["after"] == before
    assert restored["before"] == {**before, "Exposure2012": "1"}
    assert restored["before_parse_error"] is None
    assert Path(restored["backup_path"]).read_bytes() == saved
    assert not writer.restore(str(path), receipt["backup_path"])["changed"]
    with pytest.raises(ValueError):
        writer.patch(str(path), {"Exposure2012": 1, name: B_TARGET})
    assert path.read_bytes() == original


@pytest.mark.parametrize("name", B_NAMES)
def test_b_unrequested_bad_or_missing_channels_never_block_or_get_completed(
    writer, tmp_path, name,
):
    other = next(key for key in B_NAMES if key != name)
    path = document(tmp_path, '<rdf:Description c:ToneCurveName2012="Linear">'
                    + b_curve_xml(name, B_LINEAR)
                    + f'<c:{other}><rdf:Seq/></c:{other}></rdf:Description>')
    before = params(path)
    writer.patch(str(path), {name: B_TARGET})
    after = params(path)
    assert after.keys() == before.keys()
    assert after[other] == before[other]
    assert xmp_curve(name, after[name]) == B_TARGET


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("values", B_NONEDITABLE_CURVES)
def test_b_readable_historical_curve_accepts_valid_target_and_can_be_restored(
    writer, tmp_path, name, values,
):
    from palantir_mcp.writes import merge_fields

    path = document(tmp_path, '<rdf:Description c:Exposure2012="0" '
                    'c:ToneCurveName2012="Linear">'
                    + b_curve_xml(name, values) + '</rdf:Description>')
    original = path.read_bytes()
    assert writer.diff(str(path), {"Exposure2012": 1})["changed"]
    with pytest.raises(ValueError):
        writer.patch(str(path), {"Exposure2012": 1, name: values})
    merged = merge_fields(original, {name: B_TARGET, "ToneCurveName2012": "Custom"})
    assert merged != original
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert not writer.settings.log_dir.exists()
    receipt = writer.patch(str(path), {"Exposure2012": 1, name: B_TARGET})
    assert xmp_curve(name, params(path)[name]) == B_TARGET
    assert receipt["before"][name] == values
    restored = writer.restore(str(path), receipt["backup_path"])
    assert restored["after"][name] == values
    assert path.read_bytes() == original


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("shape", [
    '<c:{name}><rdf:Bag><rdf:li>0, 0</rdf:li></rdf:Bag></c:{name}>',
    '<c:{name}><rdf:Seq/></c:{name}>',
    '<c:{name}><rdf:Seq><rdf:li>0, 0, 0</rdf:li></rdf:Seq></c:{name}>',
    '<c:{name}><rdf:Seq><rdf:li>0, NaN</rdf:li></rdf:Seq></c:{name}>',
    '<c:{name}><rdf:Seq><rdf:li>0, 1e999</rdf:li></rdf:Seq></c:{name}>',
    '<c:{name}><rdf:Seq><rdf:li><rdf:li>0, 0</rdf:li></rdf:li></rdf:Seq></c:{name}>',
    '<c:{name} rdf:parseType="Resource"><rdf:Seq/></c:{name}>',
    '<c:{name}>unmapped scalar</c:{name}>',
])
def test_b_malformed_curve_backup_restores_bytes_without_weakening_writes(
    writer, tmp_path, name, shape,
):
    other = next(key for key in B_NAMES if key != name)
    path = document(tmp_path, '<rdf:Description c:Exposure2012="0" '
                    'c:ToneCurveName2012="Linear">' + shape.format(name=name)
                    + b_curve_xml(other, B_LINEAR) + '</rdf:Description>')
    original, raw = path.read_bytes(), params(path)
    with pytest.raises(ValueError):
        writer.patch(str(path), {"Exposure2012": 1, name: B_TARGET})
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    receipt = writer.patch(str(path), {"Exposure2012": 1})
    saved = path.read_bytes()
    restored = writer.restore(str(path), receipt["backup_path"])
    assert path.read_bytes() == original
    assert restored["after"] == {**raw, other: B_LINEAR}
    assert restored["before"] == {**raw, other: B_LINEAR, "Exposure2012": "1"}
    assert Path(restored["backup_path"]).read_bytes() == saved
    assert not writer.restore(str(path), receipt["backup_path"])["changed"]
    assert not list(path.parent.rglob(".palantir-*.tmp"))


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("field", ["curve", "scalar", "extra"])
def test_b_unrequested_readback_mutation_blocks_atomic_commit(
    writer, tmp_path, monkeypatch, name, field,
):
    from palantir_mcp.writes import merge_fields

    path = b_sidecar(tmp_path, name)
    original = path.read_bytes()
    other = next(key for key in B_NAMES if key != name)
    injected = {"curve": {other: B_TARGET}, "scalar": {"Exposure2012": 1},
                "extra": {"UnknownParameter": 1}}[field]

    def corrupt(data, fields):
        return merge_fields(data, {**fields, **injected})

    monkeypatch.setattr("palantir_mcp.writes.merge_fields", corrupt)
    with pytest.raises(ValueError, match="未请求字段"):
        writer.patch(str(path), {name: B_TARGET})
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert not writer.settings.log_dir.exists()


@pytest.mark.integration
@pytest.mark.parametrize("name", B_NAMES)
def test_b_written_curve_independent_real_exiftool_roundtrip(writer, tmp_path, name):
    path = b_sidecar(tmp_path, name)
    original = path.read_bytes()
    result = writer.patch(str(path), {name: B_TARGET})
    actual = ExifTool(writer.settings.exiftool, 10).develop(path)
    assert actual == {"Exposure2012": 0, "ToneCurveName2012": "Custom",
                      **{key: B_TARGET if key == name else B_LINEAR for key in B_NAMES}}
    writer.restore(str(path), result["backup_path"])
    assert path.read_bytes() == original


@pytest.mark.integration
def test_b_write_all_four_maximum_size_curves_one_transaction(writer, tmp_path):
    path = b_sidecar(tmp_path, B_NAMES[0])
    targets = {name: [value for i in range(64) for value in (
        i * 255 / 63, 255 if i == 63 else i * (channel + 1))]
        for channel, name in enumerate(B_NAMES)}
    result = writer.patch(str(path), targets)
    assert set(result["after"]) == {*B_NAMES, "ToneCurveName2012"}
    observed = ExifTool(writer.settings.exiftool, 10).develop(path)
    for name in B_NAMES:
        assert len(observed[name]) == 128
        assert observed[name] == pytest.approx(targets[name], abs=1e-6)
    assert len(list(writer.storage(path).glob("*.bak"))) == 1


@pytest.mark.parametrize("name", A_NAMES)
def test_a_each_key_in_memory_readback_mismatch_never_commits(writer, tmp_path, monkeypatch, name):
    path = document(tmp_path, f'<rdf:Description c:{name}="0"/>')
    original = path.read_bytes()
    monkeypatch.setattr("palantir_mcp.writes.merge_fields", lambda data, fields: data)
    with pytest.raises(ValueError, match="读回校验失败"):
        writer.patch(str(path), {name: 1})
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert not writer.settings.log_dir.exists()


@pytest.mark.parametrize("name,kind,group,old,new", P8_MODES)
@pytest.mark.parametrize("form", ["attribute", "element"])
def test_p8_mode_patch_lexemes_unrequested_preservation_and_restore(
    writer, tmp_path, name, kind, group, old, new, form,
):
    attrs = f'c:{name}={quoteattr(str(old))}' if form == "attribute" else ""
    child = f'<c:{name}>{escape(str(old))}</c:{name}>' if form == "element" else ""
    path = document(tmp_path, f'<rdf:Description {attrs} c:Exposure2012="0" '
                    'c:WhiteBalance="Auto"><!--keep--><?vendor keep?>'
                    + child + '<c:Look><rdf:Description c:Name="Opaque"/></c:Look>'
                    '</rdf:Description>')
    original, before = path.read_bytes(), params(path)
    checked = plan_check({name: new}, before)
    assert checked["ok"] and checked["valid"][0]["kind"] == kind
    pure = writer.diff(str(path), {name: new})
    assert pure["current"] == {name: old} and pure["after"] == {name: str(new)}
    assert path.read_bytes() == original and not writer.storage(path).exists()
    result = writer.patch(str(path), {name: new})
    assert params(path) == {**before, name: str(new)}
    assert current_params(params(path))[name] == new
    assert type(current_params(params(path))[name]) is type(new)
    assert result["changes"] == [{"param": name, "before": str(old), "after": str(new),
                                  "source": "request.params"}]
    for retained in (b"<!--keep-->", b"<?vendor keep?>"):
        assert retained in path.read_bytes()
    data, inode = path.read_bytes(), path.stat().st_ino
    noop = writer.patch(str(path), {name: new})
    assert not noop["changed"] and noop["backup_path"] is None
    assert path.read_bytes() == data and path.stat().st_ino == inode
    restored = writer.restore(str(path), result["backup_path"])
    assert restored["before"][name] == str(new) and restored["after"][name] == str(old)
    assert path.read_bytes() == original
    reverse = writer.patch(str(path), {name: new})
    writer.patch(str(path), {name: old})
    assert params(path)[name] == str(old)  # False/0 are not omitted or mistaken for missing.
    writer.restore(str(path), reverse["backup_path"])
    assert path.read_bytes() == original


@pytest.mark.parametrize("form", ["attribute", "element"])
def test_p8_profile_xml_escaping_roundtrips_exactly(writer, tmp_path, form):
    old = 'Original & "neutral"'
    new = '胶片 & <crs:Look> "A" \'B\' > end'
    field = f'c:CameraProfile={quoteattr(old)}' if form == "attribute" else ""
    child = f'<c:CameraProfile>{escape(old)}</c:CameraProfile>' if form == "element" else ""
    path = document(tmp_path, f'<rdf:Description {field} c:Contrast2012="7">'
                    + child + '</rdf:Description>')
    original = path.read_bytes()
    result = writer.patch(str(path), {"CameraProfile": new})
    assert params(path) == {"CameraProfile": new, "Contrast2012": "7"}
    tree = ET.fromstring(path.read_bytes())
    assert tree.find(f".//{{{CRS}}}Look") is None
    assert b"&amp;" in path.read_bytes() and b"&lt;crs:Look&gt;" in path.read_bytes()
    assert result["after"] == {"CameraProfile": new}
    writer.restore(str(path), result["backup_path"])
    assert path.read_bytes() == original


@pytest.mark.parametrize("name", P8_RELATIVE)
@pytest.mark.parametrize("mode", ["As Shot", "Auto", "Custom"])
@pytest.mark.parametrize("form", ["attribute", "element"])
def test_p8_relative_patch_pairs_with_custom_and_restores(writer, tmp_path, name, mode, form):
    companion = next(key for key in P8_RELATIVE if key != name)
    attrs = ' '.join(f'c:{key}="0"' for key in P8_RELATIVE) if form == "attribute" else ""
    children = ''.join(f'<c:{key}>0</c:{key}>' for key in P8_RELATIVE) if form == "element" else ""
    path = document(tmp_path, f'<rdf:Description {attrs} c:WhiteBalance="{mode}" '
                    'c:Exposure2012="0.25" c:CameraProfile="Adobe Color">'
                    + children + '</rdf:Description>')
    original, before = path.read_bytes(), params(path)
    pure = writer.diff(str(path), {name: -100})
    assert path.read_bytes() == original and not writer.storage(path).exists()
    assert pure["current"] == {name: 0}
    assert pure["after"] == {name: "-100", companion: "0", "WhiteBalance": "Custom"}
    assert {item["param"]: item["source"] for item in pure["changes"]} == {
        name: "request.params", companion: "white_balance_pairing",
        "WhiteBalance": "white_balance_pairing"}
    result = writer.patch(str(path), {name: -100})
    assert params(path) == {**before, **pure["after"]}
    assert not {"Temperature", "Tint"} & params(path).keys()
    data, inode = path.read_bytes(), path.stat().st_ino
    noop = writer.patch(str(path), {name: -100})
    assert not noop["changed"] and noop["backup_path"] is None
    assert path.read_bytes() == data and path.stat().st_ino == inode
    restored = writer.restore(str(path), result["backup_path"])
    assert restored["before"][name] == "-100" and restored["after"][name] == "0"
    assert path.read_bytes() == original
    noop = writer.patch(str(path), dict.fromkeys(P8_RELATIVE, 0))
    assert not noop["changed"] and params(path)["WhiteBalance"] == mode


@pytest.mark.parametrize("name", P8_RELATIVE)
def test_p8_fractional_relative_companion_is_preserved_without_rounding(writer, tmp_path, name):
    companion = next(key for key in P8_RELATIVE if key != name)
    path = document(tmp_path, f'<rdf:Description c:{name}="0" c:{companion}="-2.5"/>')
    result = writer.patch(str(path), {name: 100})
    assert result["after"] == {name: "100", companion: "-2.5", "WhiteBalance": "Custom"}
    assert params(path) == result["after"]


@pytest.mark.parametrize("name,value", P8_BAD_MODE_VALUES + [
    (name, value) for name in P8_RELATIVE for value in
    (-101, 101, True, False, 1.0, 0.5, "1", None, [], {}, float("nan"), float("inf"))])
def test_p8_invalid_request_rejects_whole_patch_before_backup(writer, tmp_path, name, value):
    path = document(tmp_path, '<rdf:Description c:Exposure2012="0" '
                    'c:IncrementalTemperature="0" c:IncrementalTint="0" '
                    'c:ConvertToGrayscale="False" c:LensProfileEnable="0" '
                    'c:AutoLateralCA="0" c:CameraProfile="Adobe Color"/>')
    original = path.read_bytes()
    for operation in (writer.diff, writer.patch):
        with pytest.raises(ValueError):
            operation(str(path), {"Exposure2012": 1, name: value})
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert not writer.settings.log_dir.exists()


@pytest.mark.parametrize("name,target", [(row[0], row[4]) for row in P8_MODES]
                         + [(name, 1) for name in P8_RELATIVE])
@pytest.mark.parametrize("case", ["missing", "invalid", "structured", "duplicate"])
def test_p8_unavailable_current_never_repaired(writer, tmp_path, name, target, case):
    companion = next((key for key in P8_RELATIVE if key != name), "IncrementalTint")
    attrs = f'c:{companion}="0"' if name in P8_RELATIVE else ""
    field = f'c:{name}=" "' if case == "invalid" else ""
    child = f'<c:{name}><rdf:Seq/></c:{name}>' if case == "structured" else ""
    if case == "duplicate":
        field, child = f'c:{name}="0"', f'<c:{name}>0</c:{name}>'
    path = document(tmp_path, f'<rdf:Description {attrs} {field} c:Exposure2012="0">'
                    + child + '</rdf:Description>')
    original = path.read_bytes()
    with pytest.raises(ValueError):
        writer.patch(str(path), {"Exposure2012": 1, name: target})
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert not writer.settings.log_dir.exists()


@pytest.mark.parametrize("absolute", ["Temp", "Tint"])
@pytest.mark.parametrize("relative", P8_RELATIVE)
@pytest.mark.parametrize("mixed_current", [False, True])
def test_p8_mixed_wb_request_or_current_never_writes(writer, tmp_path, absolute, relative,
                                                   mixed_current):
    extra = 'c:Temperature="5500" c:Tint="0"' if mixed_current else ""
    path = document(tmp_path, '<rdf:Description c:IncrementalTemperature="0" '
                    f'c:IncrementalTint="0" c:Exposure2012="0" {extra}/>')
    original = path.read_bytes()
    targets = {relative: 1, "Exposure2012": 1}
    if not mixed_current:
        targets[absolute] = 5500 if absolute == "Temp" else 0
    with pytest.raises(ValueError):
        writer.patch(str(path), targets)
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert not writer.settings.log_dir.exists()


@pytest.mark.parametrize("name,target", [(row[0], row[4]) for row in P8_MODES]
                         + [(name, 10) for name in P8_RELATIVE] + [("WhiteBalance", "Custom")])
def test_p8_readback_mismatch_blocks_commit(writer, tmp_path, monkeypatch, name, target):
    from palantir_mcp.writes import merge_fields

    path = document(tmp_path, '<rdf:Description c:IncrementalTemperature="0" '
                    'c:IncrementalTint="0" c:WhiteBalance="Auto" c:ConvertToGrayscale="False" '
                    'c:LensProfileEnable="0" c:AutoLateralCA="0" c:CameraProfile="Adobe Color"/>')
    original = path.read_bytes()

    def omit(data, fields):
        return merge_fields(data, {key: value for key, value in fields.items() if key != name})

    monkeypatch.setattr("palantir_mcp.writes.merge_fields", omit)
    targets = {"IncrementalTemperature": 10} if name == "WhiteBalance" else {name: target}
    with pytest.raises(ValueError, match="读回校验失败"):
        writer.patch(str(path), targets)
    assert path.read_bytes() == original
    assert not list(writer.storage(path).glob("*.bak"))
    assert not writer.settings.log_dir.exists()


@pytest.mark.parametrize("name,value", [
    ("IncrementalTemperature", "0"), ("IncrementalTint", "0"),
    ("ConvertToGrayscale", "True"), ("LensProfileEnable", "1"),
    ("AutoLateralCA", "1"), ("CameraProfile", "Adobe Color"),
    ("Look", "opaque"), ("PointColors", "opaque"), ("ColorVariance", "opaque"),
    ("LensProfileSetup", "Auto"), ("LensProfileName", "Lens"),
])
def test_p8_d4_reload_scope_still_fails_closed_for_unclassified_fields(name, value):
    from palantir_mcp.sidecar_sync import SyncFailure, reload_scope
    from palantir_mcp.xmp import parse_xmp

    data = (f'<rdf:RDF xmlns:rdf="{RDF}" xmlns:c="{CRS}"><rdf:Description '
            f'c:{name}={quoteattr(value)}/></rdf:RDF>').encode()
    doc = parse_xmp(data, Path("synthetic.xmp"), 4096)
    raw = develop_params(doc)["params"]
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope(raw, doc, dict(raw), {"after": {}})


def test_p8_raw_dng_write_boundary_remains_fail_closed(writer, tmp_path):
    path = tmp_path / "synthetic.dng"
    path.write_bytes(b"synthetic placeholder, not a real photo")
    original = path.read_bytes()
    with pytest.raises(ValueError, match="文件类型"):
        writer.patch(str(path), {"IncrementalTemperature": 10})
    assert path.read_bytes() == original and not writer.storage(path).exists()
