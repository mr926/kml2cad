#!/usr/bin/env python
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Sequence

SUPPORTED_EXTS = {".kml", ".kmz"}
GEOMETRY_TAGS = {"Point", "LineString", "LinearRing", "Polygon", "MultiGeometry", "Track"}
INVALID_LAYER_CHARS = re.compile(r'[\x00-\x1F<>/\\":;?*|,=`]')


Coordinate = tuple[float, float, float]
WGS84_A = 6378137.0
WGS84_F = 1.0 / 298.257223563
WGS84_E2 = WGS84_F * (2.0 - WGS84_F)


@dataclass
class GeometryRecord:
    kind: str
    coords: list[Coordinate] = field(default_factory=list)
    rings: list[list[Coordinate]] = field(default_factory=list)


@dataclass
class LocalENUTransform:
    sin_lat0: float
    cos_lat0: float
    sin_lon0: float
    cos_lon0: float
    x0: float
    y0: float
    z0: float


def local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def check_runtime_dependencies(require_pyproj: bool) -> list[str]:
    required = ["ezdxf"]
    if require_pyproj:
        required.append("pyproj")

    missing: list[str] = []
    for module_name in required:
        if importlib.util.find_spec(module_name) is None:
            missing.append(module_name)
    return missing


def sanitize_layer_name(name: str, fallback: str = "KML") -> str:
    clean = INVALID_LAYER_CHARS.sub("_", (name or "").strip())
    clean = clean.strip(" .")
    if not clean:
        clean = fallback
    return clean[:255]


def read_kml_bytes(path: Path) -> bytes:
    suffix = path.suffix.lower()
    if suffix == ".kml":
        return path.read_bytes()
    if suffix != ".kmz":
        raise ValueError(f"Unsupported file type: {path.suffix}")

    with zipfile.ZipFile(path, "r") as zf:
        candidates = [n for n in zf.namelist() if n.lower().endswith(".kml")]
        if not candidates:
            raise ValueError("KMZ archive does not contain any KML file.")
        candidates.sort(key=lambda x: (x.lower() != "doc.kml", len(x), x.lower()))
        return zf.read(candidates[0])


def parse_coordinate_token(token: str) -> Coordinate | None:
    parts = token.split(",")
    if len(parts) < 2:
        return None

    try:
        lon = float(parts[0])
        lat = float(parts[1])
        alt = float(parts[2]) if len(parts) > 2 and parts[2].strip() else 0.0
    except ValueError:
        return None
    return lon, lat, alt


def parse_coordinates_text(text: str | None) -> list[Coordinate]:
    if not text:
        return []
    tokens = text.replace("\n", " ").replace("\t", " ").split()
    coords: list[Coordinate] = []
    for token in tokens:
        parsed = parse_coordinate_token(token)
        if parsed is not None:
            coords.append(parsed)
    return coords


def find_first_child(element: ET.Element, tag_name: str) -> ET.Element | None:
    for child in element:
        if local_name(child.tag) == tag_name:
            return child
    return None


def iter_children(element: ET.Element, tag_name: str) -> Iterator[ET.Element]:
    for child in element:
        if local_name(child.tag) == tag_name:
            yield child


def find_first_descendant(element: ET.Element, tag_name: str) -> ET.Element | None:
    for node in element.iter():
        if local_name(node.tag) == tag_name:
            return node
    return None


def parse_track(track_node: ET.Element) -> GeometryRecord | None:
    points: list[Coordinate] = []
    for child in track_node:
        if local_name(child.tag) != "coord":
            continue
        raw = (child.text or "").strip()
        if not raw:
            continue
        parts = raw.split()
        if len(parts) < 2:
            continue
        try:
            lon = float(parts[0])
            lat = float(parts[1])
            alt = float(parts[2]) if len(parts) > 2 else 0.0
        except ValueError:
            continue
        points.append((lon, lat, alt))

    if not points:
        return None
    if len(points) == 1:
        return GeometryRecord(kind="Point", coords=points)
    return GeometryRecord(kind="LineString", coords=points)


def parse_polygon(polygon_node: ET.Element) -> GeometryRecord | None:
    rings: list[list[Coordinate]] = []

    def read_boundary(boundary_node: ET.Element) -> list[Coordinate]:
        ring_node = find_first_descendant(boundary_node, "LinearRing")
        if ring_node is None:
            return []
        coord_node = find_first_descendant(ring_node, "coordinates")
        return parse_coordinates_text(coord_node.text if coord_node is not None else None)

    outer = find_first_child(polygon_node, "outerBoundaryIs")
    if outer is not None:
        outer_coords = read_boundary(outer)
        if outer_coords:
            rings.append(outer_coords)

    for inner in iter_children(polygon_node, "innerBoundaryIs"):
        inner_coords = read_boundary(inner)
        if inner_coords:
            rings.append(inner_coords)

    if not rings:
        return None
    return GeometryRecord(kind="Polygon", rings=rings)


def extract_geometries(geometry_node: ET.Element) -> Iterator[GeometryRecord]:
    tag = local_name(geometry_node.tag)

    if tag == "Point":
        coord_node = find_first_descendant(geometry_node, "coordinates")
        coords = parse_coordinates_text(coord_node.text if coord_node is not None else None)
        if coords:
            yield GeometryRecord(kind="Point", coords=[coords[0]])
        return

    if tag in {"LineString", "LinearRing"}:
        coord_node = find_first_descendant(geometry_node, "coordinates")
        coords = parse_coordinates_text(coord_node.text if coord_node is not None else None)
        if coords:
            yield GeometryRecord(kind="LineString", coords=coords)
        return

    if tag == "Polygon":
        polygon = parse_polygon(geometry_node)
        if polygon:
            yield polygon
        return

    if tag == "Track":
        track = parse_track(geometry_node)
        if track:
            yield track
        return

    if tag == "MultiGeometry":
        for child in geometry_node:
            if local_name(child.tag) in GEOMETRY_TAGS:
                yield from extract_geometries(child)
        return


def parse_kml(path: Path) -> list[tuple[str, GeometryRecord]]:
    data = read_kml_bytes(path)
    root = ET.fromstring(data)

    items: list[tuple[str, GeometryRecord]] = []
    for placemark in root.iter():
        if local_name(placemark.tag) != "Placemark":
            continue

        name_node = find_first_child(placemark, "name")
        layer_name = (name_node.text or "").strip() if name_node is not None else ""
        if not layer_name:
            layer_name = "Placemark"

        for child in placemark:
            if local_name(child.tag) in GEOMETRY_TAGS:
                for geom in extract_geometries(child):
                    items.append((layer_name, geom))
    return items


def iter_geometry_coords(geometry_obj: GeometryRecord) -> Iterator[Coordinate]:
    if geometry_obj.kind in {"Point", "LineString"}:
        for coord in geometry_obj.coords:
            yield coord
        return

    if geometry_obj.kind == "Polygon":
        for ring in geometry_obj.rings:
            for coord in ring:
                yield coord


def geodetic_to_ecef(lon_deg: float, lat_deg: float, height_m: float) -> Coordinate:
    lon_rad = math.radians(lon_deg)
    lat_rad = math.radians(lat_deg)
    sin_lat = math.sin(lat_rad)
    cos_lat = math.cos(lat_rad)
    cos_lon = math.cos(lon_rad)
    sin_lon = math.sin(lon_rad)

    n = WGS84_A / math.sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
    x = (n + height_m) * cos_lat * cos_lon
    y = (n + height_m) * cos_lat * sin_lon
    z = (n * (1.0 - WGS84_E2) + height_m) * sin_lat
    return x, y, z


def build_local_enu_transform(items: list[tuple[str, GeometryRecord]]) -> LocalENUTransform:
    coords: list[Coordinate] = []
    for _, geometry_obj in items:
        coords.extend(iter_geometry_coords(geometry_obj))

    if not coords:
        raise ValueError("No coordinates found in input.")

    lon0 = sum(c[0] for c in coords) / len(coords)
    lat0 = sum(c[1] for c in coords) / len(coords)
    alt0 = sum(c[2] for c in coords) / len(coords)

    x0, y0, z0 = geodetic_to_ecef(lon0, lat0, alt0)
    lat0_rad = math.radians(lat0)
    lon0_rad = math.radians(lon0)

    return LocalENUTransform(
        sin_lat0=math.sin(lat0_rad),
        cos_lat0=math.cos(lat0_rad),
        sin_lon0=math.sin(lon0_rad),
        cos_lon0=math.cos(lon0_rad),
        x0=x0,
        y0=y0,
        z0=z0,
    )


def build_transformer(epsg: int | None, items: list[tuple[str, GeometryRecord]]):
    if epsg is None:
        return build_local_enu_transform(items)

    from pyproj import Transformer

    return Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)


def import_ezdxf_quietly():
    with open(os.devnull, "w", encoding="utf-8") as devnull:
        with contextlib.redirect_stdout(devnull), contextlib.redirect_stderr(devnull):
            import ezdxf

    return ezdxf


def coord_to_xyz(coord: Coordinate, transformer) -> Coordinate:
    x, y, z = coord
    if isinstance(transformer, LocalENUTransform):
        gx, gy, gz = geodetic_to_ecef(x, y, z)
        dx = gx - transformer.x0
        dy = gy - transformer.y0
        dz = gz - transformer.z0

        east = -transformer.sin_lon0 * dx + transformer.cos_lon0 * dy
        north = (
            -transformer.sin_lat0 * transformer.cos_lon0 * dx
            - transformer.sin_lat0 * transformer.sin_lon0 * dy
            + transformer.cos_lat0 * dz
        )
        up = (
            transformer.cos_lat0 * transformer.cos_lon0 * dx
            + transformer.cos_lat0 * transformer.sin_lon0 * dy
            + transformer.sin_lat0 * dz
        )
        x, y, z = east, north, up
    elif transformer:
        x, y = transformer.transform(x, y)
    return x, y, z


def coord_to_xy(coord: Coordinate, transformer) -> tuple[float, float]:
    x, y, _ = coord_to_xyz(coord, transformer)
    return x, y


def ensure_layer(doc, layer_name: str) -> str:
    layer = sanitize_layer_name(layer_name, fallback="KML")
    if layer not in doc.layers:
        doc.layers.add(layer, color=7)
    return layer


def normalize_ring_vertices(points: list[Coordinate]) -> list[Coordinate]:
    if not points:
        return points
    if len(points) > 1 and points[0] == points[-1]:
        return points[:-1]
    return points


def write_polyline2d(modelspace, coords: list[Coordinate], layer: str, transformer, closed: bool = False) -> int:
    points = [coord_to_xy(c, transformer) for c in coords]
    if not points:
        return 0
    if len(points) == 1:
        x, y = points[0]
        modelspace.add_point((x, y, 0.0), dxfattribs={"layer": layer})
        return 1
    modelspace.add_lwpolyline(points, format="xy", close=closed, dxfattribs={"layer": layer, "elevation": 0.0})
    return 1


def geometry_to_dxf_entities(modelspace, layer: str, geometry_obj: GeometryRecord, transformer) -> int:
    if geometry_obj.kind == "Point":
        if not geometry_obj.coords:
            return 0
        x, y = coord_to_xy(geometry_obj.coords[0], transformer)
        modelspace.add_point((x, y, 0.0), dxfattribs={"layer": layer})
        return 1

    if geometry_obj.kind == "LineString":
        return write_polyline2d(modelspace, geometry_obj.coords, layer, transformer, closed=False)

    if geometry_obj.kind == "Polygon":
        count = 0
        for ring in geometry_obj.rings:
            count += write_polyline2d(modelspace, normalize_ring_vertices(ring), layer, transformer, closed=True)
        return count

    return 0


def write_items_to_dxf(items: list[tuple[str, GeometryRecord]], output_dxf: Path, epsg: int | None) -> tuple[int, int]:
    ezdxf = import_ezdxf_quietly()
    transformer = build_transformer(epsg, items)

    doc = ezdxf.new("R2018")
    doc.units = 6  # 6 = meters
    msp = doc.modelspace()

    geometry_count = 0
    entity_count = 0
    for name, geom in items:
        layer = ensure_layer(doc, name)
        written = geometry_to_dxf_entities(msp, layer, geom, transformer)
        if written > 0:
            geometry_count += 1
            entity_count += written

    output_dxf.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(output_dxf)
    return geometry_count, entity_count


def convert_kml_to_dxf(input_path: Path, output_dxf: Path, epsg: int | None) -> tuple[int, int]:
    items = parse_kml(input_path)
    return write_items_to_dxf(items, output_dxf, epsg)


def pick_files_by_dialog() -> list[Path]:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception:
        return []

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    paths = filedialog.askopenfilenames(
        title="Select KML/KMZ files",
        filetypes=[("KML/KMZ", "*.kml *.kmz"), ("KML", "*.kml"), ("KMZ", "*.kmz"), ("All Files", "*.*")],
    )
    root.destroy()
    return [Path(p) for p in paths]


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Convert Google Earth KML/KMZ to DXF.")
    parser.add_argument("inputs", nargs="*", help="Input files (.kml or .kmz), supports drag-and-drop.")
    parser.add_argument(
        "--epsg",
        type=int,
        default=None,
        help="Optional target EPSG (meters). Default is local ENU meters for better local scale/area accuracy.",
    )
    return parser.parse_args(argv)


def normalize_inputs(raw_inputs: Sequence[str]) -> list[Path]:
    if raw_inputs:
        return [Path(p).expanduser() for p in raw_inputs]
    return pick_files_by_dialog()


def choose_merged_output_path(first_input: Path) -> Path:
    candidate = first_input.with_name(f"{first_input.stem}_merged.dxf")
    if not candidate.exists():
        return candidate

    index = 1
    while True:
        test = first_input.with_name(f"{first_input.stem}_merged_{index}.dxf")
        if not test.exists():
            return test
        index += 1


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    inputs = normalize_inputs(args.inputs)
    if not inputs:
        print("No input files found. Drag KML/KMZ onto this EXE, or run from command line with file paths.")
        return 1

    need_pyproj = args.epsg is not None
    missing = check_runtime_dependencies(require_pyproj=need_pyproj)
    if missing:
        names = ", ".join(missing)
        print(f"[ERROR] Missing dependencies: {names}")
        print("Install them with: pip install -r requirements.txt")
        if need_pyproj:
            print("Tip: pyproj is required only when --epsg is specified.")
        return 1

    has_error = False
    valid_inputs: list[Path] = []
    for raw in inputs:
        src = raw.resolve()
        if not src.exists():
            print(f"[ERROR] File not found: {src}")
            has_error = True
            continue
        if src.suffix.lower() not in SUPPORTED_EXTS:
            print(f"[SKIP] Unsupported extension: {src}")
            continue
        valid_inputs.append(src)

    if not valid_inputs:
        print("Done.")
        return 1

    if len(valid_inputs) == 1:
        src = valid_inputs[0]
        base = src.with_suffix("")
        dxf_target = base.with_suffix(".dxf")
        print(f"Processing: {src}")
        if args.epsg is None:
            print("Coordinate mode: Local ENU meters (auto).")
        else:
            print(f"Coordinate mode: EPSG:{args.epsg}")
        try:
            geom_count, entity_count = convert_kml_to_dxf(src, dxf_target, args.epsg)
            print(f"[OK] DXF: {dxf_target}")
            print(f"     Geometries: {geom_count}, Entities: {entity_count}")
        except Exception as exc:
            print(f"[ERROR] {src}: {exc}")
            has_error = True
    else:
        print(f"Merging {len(valid_inputs)} files into one DXF...")
        if args.epsg is None:
            print("Coordinate mode: Local ENU meters (auto).")
        else:
            print(f"Coordinate mode: EPSG:{args.epsg}")
        merged_items: list[tuple[str, GeometryRecord]] = []
        success_files = 0

        for src in valid_inputs:
            print(f"Reading: {src}")
            try:
                parsed_items = parse_kml(src)
                prefix = sanitize_layer_name(src.stem, fallback="SRC")
                for layer_name, geom in parsed_items:
                    merged_items.append((f"{prefix}_{layer_name}", geom))
                success_files += 1
            except Exception as exc:
                print(f"[ERROR] {src}: {exc}")
                has_error = True

        if success_files == 0:
            print("Done.")
            return 1

        merged_output = choose_merged_output_path(valid_inputs[0])
        try:
            geom_count, entity_count = write_items_to_dxf(merged_items, merged_output, args.epsg)
            print(f"[OK] Merged DXF: {merged_output}")
            print(f"     Source files: {success_files}/{len(valid_inputs)}")
            print(f"     Geometries: {geom_count}, Entities: {entity_count}")
        except Exception as exc:
            print(f"[ERROR] Merge failed: {exc}")
            has_error = True

    print("Done.")
    return 1 if has_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
