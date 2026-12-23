"""Namespace-aware XMP reader preserving unknown fields and RDF containers.

Scalar values stay strings: do not guess whether ProcessVersion/IDs are numbers,
fill absent settings with defaults, or flatten localized/structured properties.
"""

import json
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as SafeET

CRS = "http://ns.adobe.com/camera-raw-settings/1.0/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"


def node_json(node: Element, depth: int = 0) -> dict:
    if depth > 64:
        raise ValueError("XMP 嵌套超过 64 层")
    return {
        "tag": node.tag,
        "attributes": dict(node.attrib),
        "text": node.text,
        "tail": node.tail,
        "children": [node_json(child, depth + 1) for child in node],
    }


def read_xmp(path: Path, max_bytes: int) -> dict:
    with path.open("rb") as stream:
        data = stream.read(max_bytes + 1)
    return parse_xmp(data, path, max_bytes)


def parse_xmp(data: bytes, path: Path, max_bytes: int) -> dict:
    """Parse one bounded snapshot; writers must not reread a changing path."""
    if len(data) > max_bytes:
        raise ValueError("XMP 超过允许的文件大小（默认 16 MiB）")
    events = SafeET.iterparse(
        BytesIO(data),
        events=("start-ns", "start", "end"),
        forbid_dtd=True,
        forbid_entities=True,
        forbid_external=True,
    )
    namespaces = []
    depth = 0
    nodes = 0
    for event, value in events:
        if event == "start-ns":
            item = {"prefix": value[0], "uri": value[1]}
            if item not in namespaces:
                namespaces.append(item)
        elif event == "start":
            depth += 1
            nodes += 1
            if nodes > 10000:
                raise ValueError("XMP 节点超过 10000 个")
            if depth > 64:
                raise ValueError("XMP 嵌套超过 64 层")
        else:
            depth -= 1
    root = events.root
    # Build the complete XML data tree, plus direct RDF descriptions for consumers.
    tree = node_json(root)
    rdf_nodes = [root] if root.tag == f"{{{RDF}}}RDF" else list(root.findall(f"{{{RDF}}}RDF"))
    if not rdf_nodes:
        raise ValueError("未找到 XMP rdf:RDF 根结构")
    descriptions = []
    for rdf in rdf_nodes:
        for description in rdf.findall(f"{{{RDF}}}Description"):
            properties = []
            for name, text in description.attrib.items():
                if not name.startswith(f"{{{RDF}}}"):
                    properties.append({"name": name, "value": text, "form": "attribute"})
            for child in description:
                simple = not len(child) and not child.attrib
                properties.append(
                    {
                        "name": child.tag,
                        "value": (child.text or "") if simple else node_json(child),
                        "form": "element",
                    }
                )
            descriptions.append(
                {
                    "about": description.get(f"{{{RDF}}}about"),
                    "properties": properties,
                }
            )
    result = {
        "path": str(path),
        "bytes": len(data),
        "namespaces": namespaces,
        "descriptions": descriptions,
        "tree": tree,
        "scalar_encoding": "strings (no inferred defaults or numeric coercion)",
    }
    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > 8 * 1024 * 1024:
        raise ValueError("结构化 XMP 响应超过 8 MiB")
    return result


def develop_params(document: dict) -> dict:
    groups = []
    subjects = []
    for description in document["descriptions"]:
        properties = [p for p in description["properties"] if p["name"].startswith(f"{{{CRS}}}")]
        if properties:
            groups.append(properties)
            subjects.append(description["about"])
    if len(groups) > 1 and (None in subjects or len(set(subjects)) != 1):
        raise ValueError("多个 RDF 主体含显影参数，拒绝合并歧义设置；请使用 xmp.read")
    params = {}
    for prop in (prop for group in groups for prop in group):
        name = prop["name"].split("}", 1)[1]
        if name in params:
            raise ValueError(f"重复 CRS 参数 {name}；请使用 xmp.read 查看原始结构")
        params[name] = prop["value"]
    return {
        "path": document["path"],
        "namespace": CRS,
        "params": params,
        "source": "sidecar (not Lightroom catalog or a rendered image)",
        "scalar_encoding": document["scalar_encoding"],
    }
