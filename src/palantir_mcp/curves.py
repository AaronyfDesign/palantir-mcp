"""Shared curve adapters, D31 comparison, and conservative write policy.

Public SDK/XMP snapshots require a nonempty curve. The explicit reload adapters
also preserve D31's empty Seq/empty SDK array representation; neither entry
point applies target-only endpoint, range, point-count, or monotonicity policy.
The write limits below are Palantir policy, not Lightroom's official limits.
"""

from .xmp import CRS, RDF

CURVE_NAMES = ("ToneCurvePV2012", "ToneCurvePV2012Red",
               "ToneCurvePV2012Green", "ToneCurvePV2012Blue")
CURVES = frozenset(CURVE_NAMES)
CURVE_NAME = "ToneCurveName2012"
CURVE_ENABLE = "EnableToneCurve"
MIN_POINTS = 2
MAX_POINTS = 64
XML_BLANK = " \t\r\n"


class CurveError(ValueError):
    """The representation cannot be mapped losslessly, or a target is unsafe."""


def scope_number(text):
    # params owns the scalar grammar. Delay the import to avoid params -> curves
    # -> params initialization cycles while keeping exactly one numeric grammar.
    from .params import DEVELOP_NUMBER, finite

    if not isinstance(text, str) or not DEVELOP_NUMBER.fullmatch(text):
        raise CurveError("unverifiable_reload_scope")
    number = float(text)
    if not finite(number):
        raise CurveError("unverifiable_reload_scope")
    return number


def _xmp_point(text):
    if not isinstance(text, str):
        raise CurveError("unverifiable_reload_scope")
    parts = text.split(",")
    if len(parts) != 2:
        raise CurveError("unverifiable_reload_scope")
    return [scope_number(part.strip(XML_BLANK)) for part in parts]


def _sdk_curve(value, *, allow_empty):
    from .params import finite

    if not isinstance(value, list) or not allow_empty and not value or len(value) % 2:
        raise CurveError("unverifiable_reload_scope")
    if not all(finite(item) for item in value):
        raise CurveError("unverifiable_reload_scope")
    return [float(item) for item in value]


def sdk_curve(value):
    """One nonempty, flat, finite non-bool SDK array; no write-policy filtering."""
    return _sdk_curve(value, allow_empty=False)


def reload_sdk_curve(value):
    """D31 SDK representation, including an explicitly empty array."""
    return _sdk_curve(value, allow_empty=True)


def _xml_blank(value):
    """Only absent text or XML formatting whitespace, never coerced/mixed content."""
    return value is None or isinstance(value, str) and not value.strip(XML_BLANK)


def _curve_node(value, tag):
    """Validate the complete parser node shape before accessing its children."""
    if (not isinstance(value, dict)
            or value.keys() != {"tag", "attributes", "text", "tail", "children"}
            or value.get("tag") != tag or value.get("attributes") != {}
            or not isinstance(value.get("children"), list)
            or value.get("text") is not None and not isinstance(value["text"], str)
            or not _xml_blank(value.get("tail"))):
        raise CurveError("unverifiable_reload_scope")
    return value


def _xmp_curve(name, value, *, allow_empty):
    if not isinstance(name, str) or name not in CURVES:
        raise CurveError("unverifiable_reload_scope")
    value = _curve_node(value, f"{{{CRS}}}{name}")
    if not _xml_blank(value.get("text")) or len(value["children"]) != 1:
        raise CurveError("unverifiable_reload_scope")
    sequence = _curve_node(value["children"][0], f"{{{RDF}}}Seq")
    if not _xml_blank(sequence.get("text")):
        raise CurveError("unverifiable_reload_scope")
    points = []
    for item in sequence["children"]:
        item = _curve_node(item, f"{{{RDF}}}li")
        if item["children"] or not isinstance(item.get("text"), str):
            raise CurveError("unverifiable_reload_scope")
        points.extend(_xmp_point(item["text"]))
    return _sdk_curve(points, allow_empty=allow_empty)


def xmp_curve(name, value):
    """Strict, nonempty crs:curve/rdf:Seq/rdf:li 'x, y' -> SDK flat array."""
    return _xmp_curve(name, value, allow_empty=False)


def reload_xmp_curve(name, value):
    """D31 XMP representation; an empty Seq stays empty, never a default curve."""
    return _xmp_curve(name, value, allow_empty=True)


def exiftool_curve(value):
    """ExifTool JSON's ordered list of XMP point strings -> the same SDK array."""
    if not isinstance(value, list) or not value:
        raise CurveError("unverifiable_reload_scope")
    return sdk_curve([number for point in value for number in _xmp_point(point)])


def read_curve(name, value):
    """Decode a nonempty preserved XMP node or an already-flat SDK/JSON value."""
    return xmp_curve(name, value) if isinstance(value, dict) else sdk_curve(value)


def reload_curve(name, value):
    """Decode either D31 representation without dropping an explicit empty curve."""
    return reload_xmp_curve(name, value) if isinstance(value, dict) else reload_sdk_curve(value)


def write_curve(value):
    """Validate our conservative target constraints without repairing any points."""
    numbers = sdk_curve(value)
    if not MIN_POINTS * 2 <= len(numbers) <= MAX_POINTS * 2:
        raise CurveError("曲线必须包含 2..64 个点（4..128 个数字）")
    if any(not 0 <= number <= 255 for number in numbers):
        raise CurveError("曲线坐标必须在 0..255")
    # Endpoint X is exact; free Y is still subject to range and monotonicity.
    # D31 readback tolerance is not permission to repair or relax a write target.
    if numbers[0] != 0 or numbers[-2] != 255:
        raise CurveError("曲线首末 x 必须为 0 和 255；端点 y 可在 0..255 内非递减")
    if any(numbers[i] <= numbers[i - 2] or numbers[i + 1] < numbers[i - 1]
           for i in range(2, len(numbers), 2)):
        raise CurveError("曲线 x 必须严格递增，y 必须非递减（Palantir 保守写入约束）")
    return numbers


def equal_value(left, right):
    from .params import finite

    if isinstance(left, str) and isinstance(right, str) and left == right:
        return True
    try:
        a = float(left) if isinstance(left, str) else left
        b = float(right) if isinstance(right, str) else right
        return finite(a) and finite(b) and abs(a - b) <= 0.000001
    except (ValueError, OverflowError):
        return False


def scope_equal(name, expected, observed):
    """D31 comparison: curves at 1e-6 (including empty), exact names, scalar fallback."""
    if name in CURVES:
        try:
            left = _sdk_curve(expected, allow_empty=True)
            right = _sdk_curve(observed, allow_empty=True)
        except CurveError:
            return False
        return len(left) == len(right) and all(
            abs(a - b) <= 0.000001 for a, b in zip(left, right, strict=True))
    if name == CURVE_NAME:
        return isinstance(expected, str) and isinstance(observed, str) and expected == observed
    return equal_value(expected, observed)
