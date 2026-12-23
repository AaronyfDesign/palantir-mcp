import json
import subprocess
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from defusedxml.common import DefusedXmlException

from palantir_mcp.xmp import CRS, RDF, develop_params, read_xmp

HEADER = f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF}" xmlns:c="{CRS}">'
FOOTER = "</rdf:RDF></x:xmpmeta>"
SYNTHETIC_RICH_XMP = (
    Path(__file__).resolve().parents[1] / "tests/fixtures/synthetic-lr15-rich-crs.xmp"
)


def document(tmp_path, body):
    path = tmp_path / "sample.xmp"
    path.write_text(HEADER + body + FOOTER)
    return path


def test_namespaces_containers_and_unknown_fields(tmp_path):
    path = document(
        tmp_path,
        """<rdf:Description rdf:about="" c:ProcessVersion="11.0"
        c:Exposure2012="+0.70" xmlns:u="urn:unknown" u:custom="keep">
        <c:Tint>-11</c:Tint><c:IncrementalTemperature>9</c:IncrementalTemperature>
        <c:ToneCurvePV2012><rdf:Seq>
        <rdf:li>0, 0</rdf:li><rdf:li>255, 255</rdf:li></rdf:Seq></c:ToneCurvePV2012>
        <c:Name><rdf:Alt><rdf:li xml:lang="x-default">名称</rdf:li></rdf:Alt></c:Name>
        <c:Look><rdf:Description c:Exposure2012="2"/></c:Look>
        </rdf:Description>""",
    )
    original = path.read_bytes()
    result = read_xmp(path, 16384)
    params = develop_params(result)["params"]
    assert params["Exposure2012"] == "+0.70"
    assert params["ProcessVersion"] == "11.0"
    assert params["Tint"] == "-11"
    assert params["IncrementalTemperature"] == "9"
    assert "Temperature" not in params and "Temp" not in params
    points = params["ToneCurvePV2012"]["children"][0]["children"]
    assert [point["text"] for point in points] == ["0, 0", "255, 255"]
    assert params["Name"]["children"][0]["children"][0]["attributes"] == {
        "{http://www.w3.org/XML/1998/namespace}lang": "x-default",
    }
    assert result["descriptions"][0]["properties"][2]["name"] == "{urn:unknown}custom"
    assert path.read_bytes() == original
    json.dumps(result, ensure_ascii=False, allow_nan=False)


@pytest.fixture
def synthetic_rich_document():
    """Hand-authored structural regression, not a Lightroom round-trip fixture."""
    original = SYNTHETIC_RICH_XMP.read_bytes()
    assert b"SYNTHETIC" in original and b"NOT an SDK write" in original
    result = read_xmp(SYNTHETIC_RICH_XMP, 16384)
    yield result
    assert SYNTHETIC_RICH_XMP.read_bytes() == original
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_synthetic_lr15_scalars_keep_spelling_and_do_not_infer_defaults(synthetic_rich_document):
    params = develop_params(synthetic_rich_document)["params"]
    expected = {
        "ProcessVersion": "15.4", "WhiteBalance": "Custom", "Temperature": "5500", "Tint": "+10",
        "Exposure2012": "+0.00", "Contrast2012": "0", "Highlights2012": "-2", "Shadows2012": "3",
        "Whites2012": "0", "Blacks2012": "0", "Clarity2012": "5", "Sharpness": "40",
        "Vibrance": "0", "Saturation": "0", "Texture": "0", "ToneCurveName2012": "Custom",
        "PerspectiveUpright": "0", "PerspectiveVertical": "0", "PerspectiveHorizontal": "0",
        "PerspectiveRotate": "0.0", "PerspectiveAspect": "0", "PerspectiveScale": "100",
        "PerspectiveX": "+0.00", "PerspectiveY": "-0.00",
    }
    assert {key: value for key, value in params.items() if isinstance(value, str)} == expected
    assert params.keys() == expected.keys() | {
        "ToneCurvePV2012", "ToneCurvePV2012Red", "ToneCurvePV2012Green", "ToneCurvePV2012Blue",
        "PointColors", "ColorVariance", "Look",
    }
    properties = {p["name"]: p for p in synthetic_rich_document["descriptions"][0]["properties"]}
    for key, value in expected.items():
        assert properties[f"{{{CRS}}}{key}"] == {
            "name": f"{{{CRS}}}{key}", "value": value, "form": "attribute",
        }


@pytest.mark.parametrize(("key", "top_points", "look_points"), [
    ("ToneCurvePV2012", ["0, 0", "64, 48", "255, 255"],
     ["0, 0", "32, 24", "224, 232", "255, 255"]),
    ("ToneCurvePV2012Red", ["0, 0", "96, 80", "255, 255"], ["0, 0", "255, 255"]),
    ("ToneCurvePV2012Green", ["0, 0", "128, 136", "255, 255"], ["0, 0", "255, 255"]),
    ("ToneCurvePV2012Blue", ["0, 0", "192, 208", "255, 255"], ["0, 0", "255, 255"]),
])
def test_synthetic_lr15_top_and_look_curves_remain_distinct_ordered_sequences(
    synthetic_rich_document, key, top_points, look_points,
):
    params = develop_params(synthetic_rich_document)["params"]
    look_description, = params["Look"]["children"]
    nested = next(n for n in look_description["children"] if n["tag"] == f"{{{CRS}}}Parameters")
    nested_description, = nested["children"]
    look_curve = next(n for n in nested_description["children"] if n["tag"] == f"{{{CRS}}}{key}")
    for curve, points in ((params[key], top_points), (look_curve, look_points)):
        assert curve["tag"] == f"{{{CRS}}}{key}" and curve["attributes"] == {}
        sequence, = curve["children"]
        assert sequence["tag"] == f"{{{RDF}}}Seq" and sequence["attributes"] == {}
        assert [node["text"] for node in sequence["children"]] == points
        assert all(node["tag"] == f"{{{RDF}}}li" and node["attributes"] == {}
                   and node["children"] == [] for node in sequence["children"])
    assert params[key] != look_curve


def test_synthetic_lr15_look_keeps_resource_attributes_language_and_nested_scope(
    synthetic_rich_document,
):
    params = develop_params(synthetic_rich_document)["params"]
    look = params["Look"]
    assert look["tag"] == f"{{{CRS}}}Look" and look["attributes"] == {}
    description, = look["children"]
    assert description["tag"] == f"{{{RDF}}}Description"
    assert description["attributes"] == {
        f"{{{CRS}}}{key}": value for key, value in {
            "Name": "Synthetic look", "Amount": "1", "UUID": "synthetic-look-id",
            "SupportsAmount": "false", "SupportsMonochrome": "false",
            "SupportsOutputReferred": "false", "Copyright": "Synthetic test data",
        }.items()
    }
    group, parameters = description["children"]
    assert group["tag"] == f"{{{CRS}}}Group" and group["attributes"] == {}
    alternative, = group["children"]
    assert alternative["tag"] == f"{{{RDF}}}Alt" and alternative["attributes"] == {}
    label, = alternative["children"]
    assert label["tag"] == f"{{{RDF}}}li" and label["children"] == []
    assert label["attributes"] == {"{http://www.w3.org/XML/1998/namespace}lang": "x-default"}
    assert label["text"] == "Synthetic profiles"
    assert parameters["tag"] == f"{{{CRS}}}Parameters" and parameters["attributes"] == {}
    nested, = parameters["children"]
    assert nested["tag"] == f"{{{RDF}}}Description"
    assert nested["attributes"] == {
        f"{{{CRS}}}{key}": value for key, value in {
            "Version": "18.4", "ProcessVersion": "15.4", "ConvertToGrayscale": "False",
            "CameraProfile": "Synthetic profile", "LookTable": "synthetic-look-table-id",
        }.items()
    }
    assert [node["tag"] for node in nested["children"]] == [
        f"{{{CRS}}}ToneCurvePV2012{suffix}" for suffix in ("", "Red", "Green", "Blue")
    ]
    assert not params.keys() & {"Version", "ConvertToGrayscale", "CameraProfile", "LookTable"}


def test_synthetic_lr15_point_colors_and_color_variance_keep_literal_payload(
    synthetic_rich_document,
):
    params = develop_params(synthetic_rich_document)["params"]
    for key, text in (("PointColors", ", ".join(["-1.000000"] * 19)),
                      ("ColorVariance", "-50.000000")):
        node = params[key]
        assert node["tag"] == f"{{{CRS}}}{key}" and node["attributes"] == {}
        sequence, = node["children"]
        assert sequence["tag"] == f"{{{RDF}}}Seq" and sequence["attributes"] == {}
        item, = sequence["children"]
        assert item["tag"] == f"{{{RDF}}}li" and item["attributes"] == {}
        assert item["text"] == text and item["children"] == []
        # A preserved sentinel string is not an empty SDK object or a proven mapping.
        assert node != {} and node != []


@pytest.mark.parametrize("form", ["absent", "empty-element", "empty-sequence"])
def test_synthetic_point_colors_absence_is_not_an_empty_value_or_sequence(tmp_path, form):
    children = {
        "absent": "", "empty-element": "<c:PointColors/>",
        "empty-sequence": "<c:PointColors><rdf:Seq/></c:PointColors>",
    }
    path = document(tmp_path, f'<rdf:Description rdf:about="">{children[form]}</rdf:Description>')
    original = path.read_bytes()
    params = develop_params(read_xmp(path, 16384))["params"]
    if form == "absent":
        assert params == {}
    elif form == "empty-element":
        assert params == {"PointColors": ""}
    else:
        assert params.keys() == {"PointColors"}
        assert params["PointColors"]["tag"] == f"{{{CRS}}}PointColors"
        assert params["PointColors"]["attributes"] == {}
        sequence, = params["PointColors"]["children"]
        assert sequence == {"tag": f"{{{RDF}}}Seq", "attributes": {}, "text": None,
                            "tail": None, "children": []}
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "body",
    [
        '<rdf:Description c:Tint="1"><c:Tint>2</c:Tint></rdf:Description>',
        '<rdf:Description rdf:about="a" c:Tint="1"/><rdf:Description rdf:about="b" c:Texture="2"/>',
        '<rdf:Description c:Tint="1"/><rdf:Description c:Texture="2"/>',
    ],
)
def test_ambiguous_develop_rejected_but_full_read_preserved(tmp_path, body):
    result = read_xmp(document(tmp_path, body), 16384)
    assert result["descriptions"]
    with pytest.raises(ValueError):
        develop_params(result)


def test_same_subject_disjoint_descriptions_and_no_defaults(tmp_path):
    result = read_xmp(
        document(
            tmp_path,
            '<rdf:Description rdf:about="" c:Tint="1"/>'
            '<rdf:Description rdf:about="" c:Texture="2"/>',
        ),
        16384,
    )
    assert develop_params(result)["params"] == {"Tint": "1", "Texture": "2"}
    empty = read_xmp(document(tmp_path, '<rdf:Description rdf:about=""/>'), 16384)
    assert develop_params(empty)["params"] == {}


@pytest.mark.parametrize(
    "xml",
    [
        '<!DOCTYPE foo [<!ENTITY secret SYSTEM "file:///etc/passwd">]><foo>&secret;</foo>',
        "<!DOCTYPE foo><foo/>",
        "<broken>",
        "<not-xmp/>",
    ],
)
def test_unsafe_or_invalid_xml_rejected(tmp_path, xml):
    path = tmp_path / "unsafe.xmp"
    path.write_text(xml)
    with pytest.raises((ValueError, ET.ParseError, DefusedXmlException)):
        read_xmp(path, 16384)


def test_xmp_resource_limits(tmp_path):
    path = document(tmp_path, "<rdf:Description/>")
    with pytest.raises(ValueError, match="文件大小"):
        read_xmp(path, 2)
    path = document(tmp_path, "<a>" * 70 + "</a>" * 70)
    with pytest.raises(ValueError, match="64"):
        read_xmp(path, 16384)
    path = document(tmp_path, "<rdf:Description>" + "<a/>" * 10000 + "</rdf:Description>")
    with pytest.raises(ValueError, match="10000"):
        read_xmp(path, 100000)


@pytest.mark.integration
def test_real_preset_matches_every_exiftool_xml_crs_field(local_fixtures):
    path = local_fixtures["preset"]
    before = path.read_bytes()
    result = read_xmp(path, 16 * 1024 * 1024)
    params = develop_params(result)["params"]
    assert params["Name"] == "Negative T 01a"
    assert params["Contrast2012"] == "-25"
    assert params["Highlights2012"] == "-10"
    assert params["Sharpness"] == "18"
    xml = subprocess.run(
        [local_fixtures["exiftool"], "-config", "", "-X", "-n", str(path)],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout
    namespace = "{http://ns.exiftool.org/XMP/XMP-crs/1.0/}"
    expected = {
        node.tag.removeprefix(namespace): node.text or ""
        for node in ET.fromstring(xml).iter()
        if node.tag.startswith(namespace)
    }
    assert len(expected) == 66
    assert params == expected
    assert path.read_bytes() == before


@pytest.mark.integration
def test_all_local_presets_parse(local_fixtures):
    paths = sorted((local_fixtures["root"] / "color_cloud_xmp").glob("*.xmp"))
    assert paths
    for path in paths:
        params = develop_params(read_xmp(path, 16 * 1024 * 1024))["params"]
        assert "ProcessVersion" in params, path.name
        assert "Exposure2012" in params, path.name
