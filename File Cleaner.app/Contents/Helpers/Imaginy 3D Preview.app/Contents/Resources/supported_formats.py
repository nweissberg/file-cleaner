"""Supported 3D and Imaginy scene file detection and MIME inference."""

from __future__ import annotations

import json
from pathlib import Path
import zipfile

SUPPORTED_3D_EXTENSIONS = frozenset({
    ".blend",
    ".blend1",
    ".glb",
    ".gltf",
    ".obj",
    ".fbx",
    ".stl",
    ".3mf",
    ".ply",
    ".dae",
    ".usdz",
    ".spz",
    ".splat",
    ".ksplat",
    ".sog",
    ".gcode",
    ".gco",
})

ZIP_INNER_MESH_EXTENSIONS = (
    ".glb",
    ".gltf",
    ".ply",
    ".spz",
    ".splat",
    ".ksplat",
    ".sog",
)

MIME_BY_EXTENSION = {
    ".blend": "application/x-blender",
    ".blend1": "application/x-blender",
    ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
    ".obj": "model/obj",
    ".fbx": "model/fbx",
    ".dae": "model/vnd.collada+xml",
    ".usdz": "model/vnd.usdz+zip",
    ".stl": "model/stl",
    ".3mf": "model/3mf",
    ".ply": "model/ply",
    ".spz": "model/vnd.spark.spz",
    ".splat": "model/vnd.spark.splat",
    ".ksplat": "model/vnd.spark.ksplat",
    ".sog": "model/vnd.spark.sog",
    ".gcode": "text/x-gcode",
    ".gco": "text/x-gcode",
    ".zip": "application/zip",
    ".json": "application/json",
}

IMAGINY_JSON_KINDS = (
    "imaginy-3dworld-scene",
    "imaginy-3dworld-selection",
)


def is_imaginy_scene_json(path: Path) -> bool:
    """Return True when path is an exported Imaginy scene or selection JSON."""
    if path.suffix.lower() != ".json" or not path.is_file():
        return False
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            head = handle.read(65536).decode("utf-8", errors="ignore")
    except OSError:
        return False

    if any(f'"{kind}"' in head for kind in IMAGINY_JSON_KINDS):
        return True
    if '"fullScene"' in head and '"cubes"' in head:
        return True

    if size <= 4 * 1024 * 1024:
        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, ValueError):
            return False
        if isinstance(payload, dict):
            kind = payload.get("kind")
            if kind in IMAGINY_JSON_KINDS:
                return True
            if payload.get("fullScene") is True and isinstance(payload.get("cubes"), list):
                return True
    return False


def is_previewable_zip(path: Path) -> bool:
    """Return True when a .zip archive contains a previewable mesh or splat."""
    if path.suffix.lower() != ".zip" or not path.is_file():
        return False
    try:
        with zipfile.ZipFile(path, "r") as archive:
            for member in archive.namelist():
                lower = member.lower()
                if lower.endswith("/") or "__macosx/" in lower:
                    continue
                if lower.endswith(ZIP_INNER_MESH_EXTENSIONS):
                    return True
    except (OSError, zipfile.BadZipFile):
        return False
    return False


def is_previewable_file(path: Path) -> bool:
    """Return True when path can be rendered by Imaginy's 3D/scene previewer."""
    if not path.is_file():
        return False
    lower_name = path.name.lower()
    if lower_name.endswith(".gcode.3mf"):
        return True
    ext = path.suffix.lower()
    if ext in SUPPORTED_3D_EXTENSIONS:
        return True
    if ext == ".json":
        return is_imaginy_scene_json(path)
    if ext == ".zip":
        return is_previewable_zip(path)
    return False


def guess_mime_type(path: Path) -> str:
    lower_name = path.name.lower()
    if lower_name.endswith(".gcode.3mf"):
        return "model/3mf"
    return MIME_BY_EXTENSION.get(path.suffix.lower(), "application/octet-stream")
