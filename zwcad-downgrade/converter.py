"""Downgrade DWG/DXF so ZWCAD 2008 can open the drawing without dropping geometry."""

from __future__ import annotations

import io
import math
import os
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import ezdxf
from ezdxf import bbox, const, proxygraphic, recover
from ezdxf.addons.r12export import (
    ellipse_to_polyline,
    lwpolyline_to_polyline,
    spline_to_polyline,
)
from ezdxf.colors import aci2rgb, int2rgb
from ezdxf.entities.acad_table import acad_table_to_block
from ezdxf.enums import TextEntityAlignment
from ezdxf.lldxf.const import BLK_XREF, BLK_XREF_OVERLAY
from ezdxf.math import Matrix44, Vec3

VENDOR = Path(__file__).resolve().parent / "vendor"
MAX_BYTES = 40 * 1024 * 1024
MAX_HATCH_LINES = 100_000
MAX_FLATTEN = 20_000

VERSIONS = ("R12", "R2000", "R2004", "R2007")
FORMATS = ("dxf", "dwg")
VERSION_CODE = {
    "R12": "AC1009",
    "R2000": "AC1015",
    "R2004": "AC1018",
    "R2007": "AC1021",
}
VERSION_LABEL = {
    "R12": "R12",
    "R2000": "2000",
    "R2004": "2004",
    "R2007": "2007",
}
LIBREDWG_AS = {
    "R12": "r12",
    "R2000": "r2000",
    "R2004": "r2004",
    "R2007": "r2007",
}
DXF_RANK = {
    "AC1006": 10,
    "AC1009": 12,
    "AC1012": 13,
    "AC1014": 14,
    "AC1015": 2000,
    "AC1018": 2004,
    "AC1021": 2007,
    "AC1024": 2010,
    "AC1027": 2013,
    "AC1032": 2018,
}
# ZWCAD 2008 opens the file format, but these objects are blank or proxy-only.
ALWAYS_EXPLODE = {
    "MLEADER",
    "MULTILEADER",
    "ACAD_TABLE",
    "MESH",
    "MPOLYGON",
    "HELIX",
    "PDFUNDERLAY",
    "DGNUNDERLAY",
    "DWFUNDERLAY",
    "SECTIONOBJECT",
    "PLANESURFACE",
    "EXTRUDEDSURFACE",
    "LOFTEDSURFACE",
    "REVOLVEDSURFACE",
    "SWEPTSURFACE",
    "NURBSURFACE",
    "ACAD_PROXY_ENTITY",
    "ACAD_PROXY_OBJECT",
}
NON_GRAPHIC = {
    "LIGHT",
    "SUN",
    "CAMERA",
    "GEODATA",
    "MATERIAL",
    "VISUALSTYLE",
    "SCALE",
    "ACDBPLACEHOLDER",
    "DIMASSOC",
}
SKIP_TYPES = {"VERTEX", "SEQEND"}
ACI_RGB = [None, *[aci2rgb(i) for i in range(1, 256)]]


class ConversionError(Exception):
    pass


@dataclass
class OutputFile:
    version: str
    fmt: str
    filename: str
    data: bytes
    exploded: dict
    warnings: list
    entities: int


@dataclass
class ConvertResult:
    source_name: str
    source_version: str
    source_entities: int
    layouts: list
    warnings: list
    files: list = field(default_factory=list)

    def report_text(self) -> str:
        lines = [
            "ZWCAD 2008 降版報告",
            f"來源：{self.source_name}",
            f"來源版本：{self.source_version}",
            f"來源圖元：{self.source_entities}",
            f"配置：{', '.join(self.layouts) if self.layouts else '（無）'}",
        ]
        if self.warnings:
            lines.append("來源注意：")
            lines.extend(f"- {item}" for item in self.warnings)
        for item in self.files:
            lines.append("")
            lines.append(f"{item.filename}  圖元 {item.entities}")
            if item.exploded:
                parts = [f"{name}×{count}" for name, count in sorted(item.exploded.items())]
                lines.append("已改寫成舊圖元：" + "、".join(parts))
            for warning in item.warnings:
                lines.append(f"- {warning}")
        lines.append("")
        lines.append("2007 / 2004 / 2000 會保留填充、標註、圖塊、配置與視埠。")
        lines.append("R12 沒有的物件會改成線、聚合線、實心或單行文字，幾何與文字仍留在圖上。")
        return "\n".join(lines) + "\n"


def _tool(name: str) -> str:
    bundled = VENDOR / name
    if bundled.is_file():
        return str(bundled)
    found = os.environ.get(f"LIBREDWG_{name.upper()}")
    if found and Path(found).is_file():
        return found
    raise ConversionError(f"找不到轉換程式 {name}")


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = str(VENDOR) + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=180,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConversionError("轉換逾時，檔案可能太大或已損壞") from exc


def _stderr(proc: subprocess.CompletedProcess) -> str:
    text = (proc.stderr or b"").decode("utf-8", "replace").strip()
    return text[-500:]


def dwg_to_dxf_bytes(data: bytes) -> bytes:
    with tempfile.TemporaryDirectory(prefix="zwcad-") as folder:
        src = Path(folder) / "in.dwg"
        dst = Path(folder) / "out.dxf"
        src.write_bytes(data)
        proc = _run(
            [_tool("dwg2dxf"), "--as", "r2018", "-y", "-o", str(dst), str(src)],
            Path(folder),
        )
        if not dst.is_file() or dst.stat().st_size < 32:
            proc = _run(
                [_tool("dwg2dxf"), "-y", "-o", str(dst), str(src)],
                Path(folder),
            )
        if not dst.is_file() or dst.stat().st_size < 32:
            raise ConversionError("這個 DWG 讀不出來。" + _stderr(proc))
        return dst.read_bytes()


def dxf_to_dwg_bytes(dxf: bytes, version: str) -> tuple[bytes, str]:
    with tempfile.TemporaryDirectory(prefix="zwcad-") as folder:
        src = Path(folder) / "in.dxf"
        dst = Path(folder) / "out.dwg"
        src.write_bytes(dxf)
        proc = _run(
            [
                _tool("dxf2dwg"),
                "--as",
                LIBREDWG_AS[version],
                "-y",
                "-o",
                str(dst),
                str(src),
            ],
            Path(folder),
        )
        if not dst.is_file() or dst.stat().st_size < 64:
            raise ConversionError(f"{VERSION_LABEL[version]} DWG 寫出失敗。" + _stderr(proc))
        note = ""
        if proc.returncode not in (0,):
            note = f"DWG 寫入結束碼 {proc.returncode}，請先用同版 DXF 核對。"
        magic = dst.read_bytes()[:6]
        expect = VERSION_CODE[version].encode("ascii")
        if magic != expect:
            raise ConversionError(
                f"DWG 版本標頭是 {magic!r}，不是 {expect.decode()}。"
            )
        return dst.read_bytes(), note


def _load_dxf(data: bytes):
    try:
        doc, _auditor = recover.read(io.BytesIO(data))
    except Exception as first:
        with tempfile.TemporaryDirectory(prefix="zwcad-") as folder:
            src = Path(folder) / "in.dxf"
            dst = Path(folder) / "out.dxf"
            src.write_bytes(data)
            proc = _run(
                [_tool("dxfwrite"), "--as", "r2018", "-y", "-o", str(dst), str(src)],
                Path(folder),
            )
            if not dst.is_file():
                raise ConversionError("這個 DXF 讀不出來。" + _stderr(proc)) from first
            try:
                doc, _auditor = recover.read(dst)
            except Exception as exc:
                raise ConversionError("這個 DXF 讀不出來。") from exc
    return doc


def _rank(code: str) -> int:
    return DXF_RANK.get(str(code), 2018)


def _rgb(value) -> tuple[int, int, int]:
    if hasattr(value, "r"):
        return int(value.r), int(value.g), int(value.b)
    return int(value[0]), int(value[1]), int(value[2])


def nearest_aci(value) -> int:
    red, green, blue = _rgb(value)
    best = 7
    best_dist = 10**9
    for index in range(1, 256):
        color = ACI_RGB[index]
        dist = (color.r - red) ** 2 + (color.g - green) ** 2 + (color.b - blue) ** 2
        if dist < best_dist:
            best = index
            best_dist = dist
    return best


def _attribs(entity, version: str) -> dict:
    names = ["layer", "linetype", "color", "ltscale"]
    if version != "R12":
        names.extend(["lineweight", "true_color"])
    values = {}
    for name in names:
        if entity.dxf.hasattr(name):
            values[name] = entity.dxf.get(name)
    values.setdefault("layer", "0")
    return values


def _anchor(entity) -> Vec3:
    for name in ("insert", "location", "start", "center", "defpoint"):
        if entity.dxf.hasattr(name):
            return Vec3(entity.dxf.get(name))
    return Vec3(0, 0, 0)


def _sagitta(entity) -> float:
    try:
        ext = bbox.extents([entity], fast=True)
        diag = (ext.extmax - ext.extmin).magnitude if ext.has_data else 100.0
    except Exception:
        diag = 100.0
    if not math.isfinite(diag) or diag <= 0:
        diag = 100.0
    return min(max(diag / 2000.0, 0.05), 10.0)


def _flatten(entity) -> list:
    step = _sagitta(entity)
    try:
        points = list(entity.flattening(step, 8))
    except Exception:
        return []
    if len(points) > MAX_FLATTEN:
        try:
            points = list(entity.flattening(step * (len(points) / MAX_FLATTEN), 8))
        except Exception:
            points = points[:: max(1, len(points) // MAX_FLATTEN)]
    return points


def _add(layout, entity) -> None:
    if getattr(entity, "doc", None) is not None:
        entity = entity.copy()
    layout.add_entity(entity)


def _plain(entity) -> str:
    kind = entity.dxftype()
    if kind == "MTEXT":
        try:
            return entity.plain_text()
        except Exception:
            return str(entity.dxf.get("text", ""))
    if kind in {"TEXT", "ATTRIB", "ATTDEF"}:
        return str(entity.dxf.get("text", ""))
    return ""


def _snapshot_texts(doc) -> list[dict]:
    items = []
    for block in doc.blocks:
        for entity in block:
            text = _plain(entity).strip()
            if not text:
                continue
            height = 2.5
            if entity.dxf.hasattr("char_height"):
                height = float(entity.dxf.char_height or 2.5)
            elif entity.dxf.hasattr("height"):
                height = float(entity.dxf.height or 2.5)
            items.append(
                {
                    "text": text,
                    "insert": _anchor(entity),
                    "height": height,
                    "rotation": float(entity.dxf.rotation if entity.dxf.hasattr("rotation") else 0),
                    "layer": entity.dxf.get("layer", "0"),
                    "style": entity.dxf.get("style", "Standard") if entity.dxf.hasattr("style") else "Standard",
                    "block": block.name,
                }
            )
    return items


def _all_text(doc) -> list[str]:
    found = []
    for block in doc.blocks:
        for entity in block:
            text = _plain(entity).strip()
            if text:
                found.append(text)
    return found


def _text_present(needle: str, found: list[str], blob: str) -> bool:
    if any(needle == item or needle in item for item in found):
        return True
    return len(needle) >= 2 and needle in blob


def _graphic_count(doc) -> int:
    total = 0
    for block in doc.blocks:
        for entity in block:
            if entity.dxftype() not in SKIP_TYPES:
                total += 1
    return total


def _allowed(entity, version: str) -> bool:
    kind = entity.dxftype()
    if kind in SKIP_TYPES:
        return True
    if kind in NON_GRAPHIC or kind in ALWAYS_EXPLODE:
        return False
    minimum = getattr(type(entity), "MIN_DXF_VERSION_FOR_EXPORT", "AC1009")
    return _rank(minimum) <= _rank(VERSION_CODE[version])


def _explode_proxy(layout, entity) -> bool:
    raw = getattr(entity, "proxy_graphic", None)
    if not raw:
        return False
    try:
        graphic = proxygraphic.ProxyGraphic(raw)
        produced = list(graphic.virtual_entities())
    except Exception:
        return False
    if not produced:
        return False
    for item in produced:
        _add(layout, item)
    layout.delete_entity(entity)
    return True


def _explode_virtual(layout, entity) -> bool:
    if not hasattr(entity, "virtual_entities"):
        return False
    try:
        produced = list(entity.virtual_entities())
    except Exception:
        return False
    if not produced:
        return False
    for item in produced:
        _add(layout, item)
    layout.delete_entity(entity)
    return True


def _add_polyline(layout, entity, version: str, points, closed: bool = False) -> bool:
    if len(points) < 2:
        return False
    attribs = _attribs(entity, version)
    if version == "R12":
        poly = layout.add_polyline3d(points, dxfattribs=attribs)
        if closed:
            poly.close()
        return True
    layout.add_lwpolyline([(p.x, p.y) for p in points], close=closed, dxfattribs=attribs)
    return True


def _explode_curve(layout, entity, version: str) -> bool:
    if version != "R12" and entity.dxftype() == "HELIX":
        points = [Vec3(point) for point in entity.control_points]
        attribs = _attribs(entity, version)
        if len(points) >= 2:
            layout.add_spline(
                control_points=points,
                degree=int(entity.dxf.get("degree", 3) or 3),
                dxfattribs=attribs,
            )
            layout.delete_entity(entity)
            return True
    points = _flatten(entity)
    if entity.dxftype() in {"SPLINE", "HELIX"} and getattr(entity, "closed", False) and points:
        points.append(points[0])
    if not _add_polyline(layout, entity, version, points, closed=False):
        return False
    layout.delete_entity(entity)
    return True


def _explode_polygon(layout, entity, version: str) -> bool:
    attribs = _attribs(entity, version)
    produced = 0
    solid = bool(getattr(entity.dxf, "solid_fill", 0))
    try:
        if solid:
            for vertices in entity.triangulate(_sagitta(entity), 8):
                layout.add_solid(list(vertices), dxfattribs=attribs)
                produced += 1
        else:
            for start, end in entity.render_pattern_lines():
                if produced >= MAX_HATCH_LINES:
                    break
                layout.add_line(start, end, dxfattribs=attribs)
                produced += 1
    except Exception:
        produced = 0
    if produced == 0:
        try:
            from ezdxf import path as ezpath

            ezpath.render_polylines2d(
                layout,
                ezpath.from_hatch(entity),
                distance=_sagitta(entity),
                dxfattribs=attribs,
            )
            produced = 1
        except Exception:
            produced = 0
    if produced == 0:
        return False
    layout.delete_entity(entity)
    return True


def _frame_points(entity) -> list[Vec3] | None:
    if hasattr(entity, "boundary_path_wcs"):
        try:
            points = [Vec3(point) for point in entity.boundary_path_wcs()]
        except Exception:
            points = []
        if len(points) >= 2:
            return points
    return None


def _explode_frame(layout, entity, version: str, label: str) -> bool:
    points = _frame_points(entity)
    attribs = _attribs(entity, version)
    wrote = False
    if points:
        if points[0] != points[-1]:
            points = points + [points[0]]
        if version == "R12":
            poly = lwpolyline_to_polyline(
                _temporary_lwpolyline(points, attribs)
            )
            _copy_extra(poly, attribs)
            _add(layout, poly)
        else:
            layout.add_lwpolyline(
                [(point.x, point.y) for point in points],
                close=True,
                dxfattribs=attribs,
            )
        wrote = True
    if label:
        layout.add_text(
            label[:200],
            dxfattribs={
                "insert": _anchor(entity),
                "height": 2.5,
                "layer": attribs.get("layer", "0"),
            },
        )
        wrote = True
    if not wrote:
        return False
    layout.delete_entity(entity)
    return True


def _temporary_lwpolyline(points, attribs):
    doc = ezdxf.new("R2018")
    poly = doc.modelspace().add_lwpolyline(
        [(point.x, point.y) for point in points],
        close=True,
        dxfattribs=attribs,
    )
    return poly


def _copy_extra(entity, attribs: dict) -> None:
    for name in ("lineweight", "true_color", "extrusion"):
        if name in attribs:
            try:
                entity.dxf.set(name, attribs[name])
            except Exception:
                pass


def _explode_mtext(layout, entity, version: str) -> bool:
    try:
        raw = entity.plain_text()
    except Exception:
        raw = str(entity.dxf.get("text", ""))
    height = float(entity.dxf.get("char_height", 2.5) or 2.5)
    width = float(entity.dxf.get("width", 0) or 0)
    lines = _wrap(raw, width, height)
    if not any(line.strip() for line in lines):
        return False
    rotation = math.radians(float(entity.dxf.get("rotation", 0) or 0))
    down = Vec3(math.sin(rotation), -math.cos(rotation), 0)
    origin = Vec3(entity.dxf.insert)
    attribs = _attribs(entity, version)
    attribs["style"] = entity.dxf.get("style", "Standard")
    attribs["height"] = height
    attribs["rotation"] = float(entity.dxf.get("rotation", 0) or 0)
    gap = height * float(entity.dxf.get("line_spacing_factor", 1) or 1) * 1.6
    for index, line in enumerate(lines):
        if not line:
            continue
        insert = origin + down * (gap * index)
        text = layout.add_text(line[:250], dxfattribs={**attribs, "insert": insert})
        try:
            text.set_placement(insert, align=TextEntityAlignment.LEFT)
        except Exception:
            pass
        # set_placement may clear rotation; put it back along the local axis
        text.dxf.rotation = attribs["rotation"]
        text.dxf.insert = insert
    layout.delete_entity(entity)
    return True


def _wrap(text: str, width: float, height: float) -> list[str]:
    lines = []
    for paragraph in text.replace("\r", "").split("\n"):
        if width <= 0 or height <= 0 or not paragraph:
            lines.append(paragraph)
            continue
        current = ""
        used = 0.0
        for char in paragraph:
            step = height if ord(char) > 127 else height * 0.6
            if current and used + step > width:
                lines.append(current)
                current = char
                used = step
            else:
                current += char
                used += step
        lines.append(current)
    return lines or [""]


def _explode_infinite(layout, entity, version: str, doc) -> bool:
    start = Vec3(entity.dxf.start)
    direction = Vec3(entity.dxf.unit_vector)
    if direction.magnitude < 1e-12:
        return False
    direction = direction.normalize()
    try:
        ext = bbox.extents(list(doc.modelspace()), fast=True)
        diag = (ext.extmax - ext.extmin).magnitude if ext.has_data else 0
    except Exception:
        diag = 0
    length = max(diag * 2, 1000)
    attribs = _attribs(entity, version)
    if entity.dxftype() == "RAY":
        layout.add_line(start, start + direction * length, dxfattribs=attribs)
    else:
        layout.add_line(
            start - direction * length,
            start + direction * length,
            dxfattribs=attribs,
        )
    layout.delete_entity(entity)
    return True


def _image_label(entity) -> str:
    image_def = getattr(entity, "image_def", None)
    if image_def is not None and image_def.is_alive:
        return str(image_def.dxf.get("filename", ""))
    for name in ("filename", "name"):
        if entity.dxf.hasattr(name):
            return str(entity.dxf.get(name))
    return entity.dxftype()


def _convert_entity(layout, entity, version: str, doc) -> bool:
    kind = entity.dxftype()
    if kind == "ACAD_TABLE":
        before = entity.is_alive
        acad_table_to_block(entity)
        return before and not entity.is_alive
    if kind in {"SPLINE", "ELLIPSE", "HELIX"} and (version == "R12" or kind == "HELIX"):
        if kind == "ELLIPSE" and version == "R12":
            poly = ellipse_to_polyline(entity, _sagitta(entity), 8)
            _copy_extra(poly, _attribs(entity, version))
            _add(layout, poly)
            layout.delete_entity(entity)
            return True
        if kind == "SPLINE" and version == "R12":
            poly = spline_to_polyline(entity, _sagitta(entity), 8)
            _copy_extra(poly, _attribs(entity, version))
            _add(layout, poly)
            layout.delete_entity(entity)
            return True
        return _explode_curve(layout, entity, version)
    if kind == "LWPOLYLINE" and version == "R12":
        poly = lwpolyline_to_polyline(entity)
        _copy_extra(poly, _attribs(entity, version))
        _add(layout, poly)
        layout.delete_entity(entity)
        return True
    if kind == "MTEXT" and version == "R12":
        return _explode_mtext(layout, entity, version)
    if kind in {"HATCH", "MPOLYGON"} and (kind == "MPOLYGON" or version == "R12"):
        return _explode_polygon(layout, entity, version)
    if kind == "MESH":
        try:
            from ezdxf.render.mesh import MeshBuilder

            MeshBuilder.from_mesh(entity).render_polyface(
                layout, dxfattribs=_attribs(entity, version)
            )
            layout.delete_entity(entity)
            return True
        except Exception:
            return _explode_proxy(layout, entity) or _explode_virtual(layout, entity)
    if kind in {"MLEADER", "MULTILEADER"} or (
        kind in {"LEADER", "MLINE"} and version == "R12"
    ):
        return _explode_virtual(layout, entity) or _explode_proxy(layout, entity)
    if kind in {"IMAGE", "WIPEOUT"} and version == "R12":
        label = _image_label(entity) if kind == "IMAGE" else ""
        return _explode_frame(layout, entity, version, label)
    if kind in {"PDFUNDERLAY", "DGNUNDERLAY", "DWFUNDERLAY"}:
        return _explode_frame(layout, entity, version, _image_label(entity) or kind)
    if kind in {"XLINE", "RAY"} and version == "R12":
        return _explode_infinite(layout, entity, version, doc)
    if kind in {"3DSOLID", "BODY", "REGION"} and version == "R12":
        return _explode_proxy(layout, entity)
    if _explode_proxy(layout, entity):
        return True
    return _explode_virtual(layout, entity)


def _flatten_gradients(doc, exploded: Counter) -> None:
    for block in doc.blocks:
        for entity in list(block):
            if entity.dxftype() != "HATCH" or not entity.gradient:
                continue
            color = nearest_aci(entity.gradient.color1)
            try:
                entity.set_solid_fill(color=color, rgb=_rgb(entity.gradient.color1))
            except Exception:
                entity.set_solid_fill(color=color)
            exploded["GRADIENT_HATCH"] += 1


def _unbind_hatches(doc) -> None:
    for block in doc.blocks:
        for entity in block:
            if entity.dxftype() == "HATCH" and entity.dxf.hasattr("associative"):
                entity.dxf.associative = 0


def _downgrade_colors(doc) -> None:
    for layer in doc.layers:
        if layer.dxf.hasattr("true_color"):
            layer.dxf.color = nearest_aci(int2rgb(layer.dxf.true_color))
            layer.dxf.discard("true_color")
    for block in doc.blocks:
        for entity in block:
            if entity.dxf.hasattr("true_color"):
                entity.dxf.color = nearest_aci(int2rgb(entity.dxf.true_color))
                entity.dxf.discard("true_color")


def _active_paperspace(doc):
    try:
        layout = doc.layouts.active_layout()
    except Exception:
        layout = None
    if layout is not None and layout.name != "Model":
        return layout
    for item in doc.layouts:
        if item.is_any_paperspace:
            return item
    return None


def _merge_r12_layouts(doc, warnings: list) -> None:
    papers = [layout for layout in doc.layouts if layout.is_any_paperspace]
    if len(papers) <= 1:
        return
    active = _active_paperspace(doc)
    if active is None:
        return
    doc.layouts.set_active_layout(active.name)
    try:
        active_ext = bbox.extents(active, fast=True)
        cursor = active_ext.extmax.x if active_ext.has_data else 0.0
    except Exception:
        cursor = 0.0
    moved = []
    for layout in papers:
        if layout is active:
            continue
        try:
            ext = bbox.extents(layout, fast=True)
        except Exception:
            ext = None
        if ext is None or not ext.has_data:
            continue
        gap = max((ext.extmax.x - ext.extmin.x) * 0.05, 20)
        shift = Vec3(cursor + gap - ext.extmin.x, 0, 0)
        for entity in list(layout):
            clone = entity.copy()
            if clone.dxftype() == "VIEWPORT":
                center = Vec3(clone.dxf.center) + shift
                clone.dxf.center = center
            else:
                try:
                    clone.transform(Matrix44.translate(shift.x, shift.y, shift.z))
                except Exception:
                    continue
            active.add_entity(clone)
        label_at = Vec3(ext.extmin.x, ext.extmax.y, 0) + shift + Vec3(0, 5, 0)
        active.add_text(
            layout.name,
            dxfattribs={"insert": label_at, "height": 5, "layer": "0"},
        )
        moved.append(layout.name)
        cursor = ext.extmax.x + shift.x
    if moved:
        warnings.append(
            "R12 只有一個圖紙空間，已把這些配置排到使用中的圖紙上：" + "、".join(moved)
        )


def _restore_texts(doc, version: str, snapshots: list[dict], warnings: list) -> None:
    found = _all_text(doc)
    blob = "\n".join(found)
    missing = 0
    for item in snapshots:
        needle = item["text"].strip()
        if _text_present(needle, found, blob):
            continue
        for line in needle.splitlines() or [needle]:
            line = line.strip()
            if not line or _text_present(line, found, blob):
                continue
            block = doc.blocks.get(item["block"])
            if version == "R12" and item["block"].startswith("*Paper_Space"):
                active = _active_paperspace(doc)
                block = active.block if active is not None else doc.modelspace()
            if block is None:
                block = doc.modelspace()
            block.add_text(
                line[:250],
                dxfattribs={
                    "insert": item["insert"],
                    "height": item["height"] or 2.5,
                    "rotation": item["rotation"],
                    "layer": item["layer"],
                    "style": item["style"] if item["style"] in doc.styles else "Standard",
                },
            )
            found.append(line)
            blob += "\n" + line
            missing += 1
    if missing:
        warnings.append(f"有 {missing} 段文字在拆解後補回圖面。")


def _replace_leftovers(doc, version: str, exploded: Counter, warnings: list) -> None:
    for block in list(doc.blocks):
        for entity in list(block):
            if not entity.is_alive or _allowed(entity, version):
                continue
            kind = entity.dxftype()
            if kind in NON_GRAPHIC:
                block.delete_entity(entity)
                exploded[kind] += 1
                continue
            if _convert_entity(block, entity, version, doc):
                exploded[kind] += 1
                continue
            block.add_text(
                f"[{kind}]",
                dxfattribs={
                    "insert": _anchor(entity),
                    "height": 2.5,
                    "layer": entity.dxf.get("layer", "0"),
                },
            )
            block.delete_entity(entity)
            exploded[kind] += 1
            warnings.append(f"{kind} 無法拆成舊圖元，已在原位置留下標記。")


def _update_extents(doc) -> None:
    entities = []
    for block in doc.blocks:
        entities.extend(list(block))
    try:
        ext = bbox.extents(entities, fast=True)
    except Exception:
        return
    if ext.has_data:
        doc.header["$EXTMIN"] = ext.extmin
        doc.header["$EXTMAX"] = ext.extmax


def prepare(doc, version: str) -> tuple[Counter, list[str], list[dict]]:
    exploded: Counter = Counter()
    warnings: list[str] = []
    texts = _snapshot_texts(doc)
    _flatten_gradients(doc, exploded)
    _unbind_hatches(doc)
    for _ in range(8):
        changed = False
        for block in list(doc.blocks):
            for entity in list(block):
                if not entity.is_alive or _allowed(entity, version):
                    continue
                if entity.dxftype() in NON_GRAPHIC:
                    continue
                kind = entity.dxftype()
                if _convert_entity(block, entity, version, doc):
                    exploded[kind] += 1
                    changed = True
        if not changed:
            break
    if version == "R12":
        _merge_r12_layouts(doc, warnings)
    if version in {"R12", "R2000"}:
        _downgrade_colors(doc)
    _replace_leftovers(doc, version, exploded, warnings)
    _restore_texts(doc, version, texts, warnings)
    _update_extents(doc)
    try:
        doc.audit()
    except Exception:
        pass
    return exploded, warnings, texts


def _choose_codepage(doc) -> tuple[str, str]:
    chunks = []
    for block in doc.blocks:
        for entity in block:
            text = _plain(entity)
            if text:
                chunks.append(text)
    for style in doc.styles:
        chunks.append(str(style.dxf.get("font", "")))
        chunks.append(str(style.dxf.get("bigfont", "")))
    for layer in doc.layers:
        chunks.append(layer.dxf.name)
    blob = "\n".join(chunks)
    if blob.isascii():
        return "ANSI_1252", "cp1252"

    def fits(encoding: str) -> bool:
        try:
            blob.encode(encoding)
            return True
        except UnicodeEncodeError:
            return False

    traditional = any("\u4e00" <= char <= "\u9fff" for char in blob)
    # Prefer a real R12 code page. Traditional text that also fits Big5 stays Big5;
    # GBK is the fallback ZWCAD 2008 installs commonly use.
    if traditional and fits("cp950"):
        # Characters present in both code pages: keep Big5 when every character fits,
        # otherwise GBK if that one can hold the whole drawing.
        if fits("cp950"):
            only_gbk = False
            try:
                blob.encode("cp950")
            except UnicodeEncodeError:
                only_gbk = True
            if not only_gbk:
                return "ANSI_950", "cp950"
    if fits("cp936"):
        return "ANSI_936", "cp936"
    if fits("cp950"):
        return "ANSI_950", "cp950"
    return "ANSI_936", "cp936"


def save_dxf(doc, version: str) -> bytes:
    doc.dxfversion = VERSION_CODE[version]
    if version == "R2007":
        codepage, encoding = "UTF-8", "utf-8"
    elif version == "R12":
        codepage, encoding = _choose_codepage(doc)
    else:
        # AutoCAD 2000+ and ZWCAD 2008 both render \U+XXXX, independent of Big5/GBK.
        codepage, encoding = "ANSI_1252", "cp1252"
    doc.header["$DWGCODEPAGE"] = codepage
    doc.encoding = encoding
    with tempfile.TemporaryDirectory(prefix="zwcad-dxf-") as folder:
        path = Path(folder) / "out.dxf"
        doc.saveas(path, encoding=encoding, fmt="asc")
        text = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        if not text.endswith(b"\r\n"):
            text += b"\r\n"
        if version == "R2007":
            text = _set_header_codepage(text, "UTF-8")
        return text


def _set_header_codepage(data: bytes, codepage: str) -> bytes:
    marker = b"$DWGCODEPAGE\r\n  3\r\n"
    start = data.find(marker)
    if start < 0:
        return data
    value_at = start + len(marker)
    end = data.find(b"\r\n", value_at)
    if end < 0:
        return data
    return data[:value_at] + codepage.encode("ascii") + data[end:]


def _source_warnings(doc) -> list[str]:
    warnings = []
    images = 0
    solids = 0
    xrefs = []
    for block in doc.blocks:
        flags = 0
        try:
            flags = int(block.block.dxf.get("flags", 0) or 0)
        except Exception:
            flags = 0
        if flags & (BLK_XREF | BLK_XREF_OVERLAY):
            xrefs.append(block.name)
        for entity in block:
            kind = entity.dxftype()
            if kind == "IMAGE":
                images += 1
            elif kind in {"3DSOLID", "BODY", "REGION"}:
                solids += 1
    if images:
        warnings.append(f"有 {images} 個影像，檔內只保留路徑，圖檔要跟輸出放在一起。")
    if xrefs:
        warnings.append("外部參考需另外轉檔：" + "、".join(xrefs))
    if solids:
        warnings.append(
            f"有 {solids} 個 3D 實體或面域。2000 以上會保留實體資料；"
            "若原檔使用比 2008 新的實體核心，ZWCAD 2008 可能只顯示線框。"
        )
    return warnings


def _layouts(doc) -> list[str]:
    return [layout.name for layout in doc.layouts]


def downgrade_dxf(data: bytes, filename: str, versions: list[str]) -> ConvertResult:
    """Rewrite a DXF into older DXF versions. The browser uses this path."""
    if not data:
        raise ConversionError("檔案是空的。")
    if len(data) > MAX_BYTES:
        raise ConversionError("檔案超過 40 MB。")
    versions = [item for item in VERSIONS if item in versions]
    if not versions:
        raise ConversionError("請至少選一個版本和一種格式。")
    source = _load_dxf(data)
    result = ConvertResult(
        source_name=Path(filename).name or "drawing.dxf",
        source_version=str(source.dxfversion),
        source_entities=_graphic_count(source),
        layouts=_layouts(source),
        warnings=_source_warnings(source),
    )
    stem = _stem(filename)
    for version in versions:
        doc = _load_dxf(data)
        exploded, warnings, _texts = prepare(doc, version)
        if result.source_entities and _graphic_count(doc) == 0:
            raise ConversionError(f"{VERSION_LABEL[version]} 轉換後沒有圖元。")
        dxf_data = save_dxf(doc, version)
        _assert_dxf_version(dxf_data, version)
        result.files.append(
            OutputFile(
                version=version,
                fmt="dxf",
                filename=f"{stem}_{VERSION_LABEL[version]}.dxf",
                data=dxf_data,
                exploded=dict(exploded),
                warnings=list(warnings),
                entities=_graphic_count(doc),
            )
        )
    return result


def convert(
    data: bytes,
    filename: str,
    versions: list[str],
    formats: list[str],
) -> ConvertResult:
    if not data:
        raise ConversionError("檔案是空的。")
    if len(data) > MAX_BYTES:
        raise ConversionError("檔案超過 40 MB。")
    versions = [item for item in VERSIONS if item in versions]
    formats = [item for item in FORMATS if item in formats]
    if not versions or not formats:
        raise ConversionError("請至少選一個版本和一種格式。")

    suffix = Path(filename).suffix.lower()
    if suffix not in {".dwg", ".dxf"}:
        head = data[:6]
        suffix = ".dwg" if head.startswith(b"AC") else ".dxf"

    header_version = ""
    if suffix == ".dwg":
        header_version = data[:6].decode("ascii", "replace")
        dxf_master = dwg_to_dxf_bytes(data)
    else:
        dxf_master = data

    source = _load_dxf(dxf_master)
    result = ConvertResult(
        source_name=Path(filename).name or "drawing",
        source_version=header_version or str(source.dxfversion),
        source_entities=_graphic_count(source),
        layouts=_layouts(source),
        warnings=_source_warnings(source),
    )
    stem = _stem(filename)

    for version in versions:
        doc = _load_dxf(dxf_master)
        exploded, warnings, _texts = prepare(doc, version)
        if result.source_entities and _graphic_count(doc) == 0:
            raise ConversionError(f"{VERSION_LABEL[version]} 轉換後沒有圖元。")
        dxf_data = save_dxf(doc, version)
        _assert_dxf_version(dxf_data, version)
        if "dxf" in formats:
            result.files.append(
                OutputFile(
                    version=version,
                    fmt="dxf",
                    filename=f"{stem}_{VERSION_LABEL[version]}.dxf",
                    data=dxf_data,
                    exploded=dict(exploded),
                    warnings=list(warnings),
                    entities=_graphic_count(doc),
                )
            )
        if "dwg" in formats:
            dwg_data, note = dxf_to_dwg_bytes(dxf_data, version)
            dwg_warnings = list(warnings)
            if note:
                dwg_warnings.append(note)
            result.files.append(
                OutputFile(
                    version=version,
                    fmt="dwg",
                    filename=f"{stem}_{VERSION_LABEL[version]}.dwg",
                    data=dwg_data,
                    exploded=dict(exploded),
                    warnings=dwg_warnings,
                    entities=_graphic_count(doc),
                    )
            )
    return result


def _assert_dxf_version(data: bytes, version: str) -> None:
    text = data.decode("utf-8", "replace")
    code = VERSION_CODE[version]
    if code not in text:
        raise ConversionError(f"DXF 沒有寫入版本 {code}。")
    if version == "R12" and "\nCLASSES\n" in text.replace("\r\n", "\n"):
        raise ConversionError("R12 DXF 含有 CLASSES 區段，ZWCAD 2008 可能拒讀。")


def _stem(filename: str) -> str:
    stem = Path(Path(filename).name).stem
    cleaned = []
    for char in stem:
        if char.isalnum() or char in "._-" or "\u4e00" <= char <= "\u9fff":
            cleaned.append(char)
        else:
            cleaned.append("_")
    text = "".join(cleaned).strip("._") or "drawing"
    return text[:60]


def build_sample_document():
    doc = ezdxf.new("R2018", setup=True)
    doc.layers.add("牆", color=1)
    doc.styles.add("中文", font="txt.shx")
    style = doc.styles.get("中文")
    style.dxf.bigfont = "gbcbig.shx"
    msp = doc.modelspace()
    msp.add_mtext(
        "中文標註\\P第二行",
        dxfattribs={
            "char_height": 3,
            "width": 30,
            "layer": "牆",
            "style": "中文",
            "insert": (0, 30),
        },
    )
    msp.add_circle((0, 0), 5, dxfattribs={"layer": "牆"})
    msp.add_lwpolyline(
        [(0, 10), (10, 10, 1), (10, 20)],
        format="xyb",
        dxfattribs={"layer": "牆"},
    )
    msp.add_ellipse(center=(30, 10), major_axis=(8, 0), ratio=0.5, dxfattribs={"layer": "牆"})
    msp.add_spline(fit_points=[(40, 0), (45, 10), (50, 0)], dxfattribs={"layer": "牆"})
    msp.add_line((0, 0), (20, 0), dxfattribs={"layer": "牆"})
    pattern = msp.add_hatch(color=1, dxfattribs={"layer": "牆"})
    pattern.paths.add_polyline_path([(60, 0), (80, 0), (80, 20), (60, 20)], is_closed=True)
    pattern.set_pattern_fill("ANSI31", scale=1)
    solid = msp.add_hatch(color=3, dxfattribs={"layer": "牆"})
    solid.paths.add_polyline_path([(60, 30), (80, 30), (80, 50), (60, 50)], is_closed=True)
    solid.set_solid_fill(color=3)
    gradient = msp.add_hatch(dxfattribs={"layer": "牆"})
    gradient.paths.add_polyline_path([(90, 0), (110, 0), (110, 20), (90, 20)], is_closed=True)
    gradient.set_gradient((255, 0, 0), (0, 0, 255))
    block = doc.blocks.new("框")
    block.add_line((0, 0), (12, 0))
    block.add_text("塊內文字", dxfattribs={"height": 2.5, "style": "中文", "insert": (0, 1)})
    msp.add_blockref("框", (0, 40))
    dim = msp.add_linear_dim(base=(0, -8), p1=(0, 0), p2=(20, 0), dxfattribs={"layer": "牆"})
    dim.set_text("20")
    dim.render()
    msp.add_leader([(0, -12), (18, -22), (36, -22)])
    msp.add_point((5, 5), dxfattribs={"layer": "牆"})
    msp.add_xline((0, -30), unit_vector=(1, 0))
    for name, origin in (("圖紙A", (0, 0)), ("圖紙B", (200, 0))):
        layout = doc.layouts.new(name)
        layout.add_viewport(
            center=(origin[0] + 120, origin[1] + 140),
            size=(90, 70),
            view_center_point=(40, 20),
            view_height=90,
        )
        layout.add_text(
            name,
            dxfattribs={"insert": (origin[0] + 80, origin[1] + 190), "height": 6, "style": "中文"},
        )
    return doc


def sample_dxf_bytes() -> bytes:
    stream = io.StringIO()
    build_sample_document().write(stream)
    return stream.getvalue().encode("utf-8")
