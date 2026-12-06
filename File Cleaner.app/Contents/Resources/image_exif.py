"""Read embedded image metadata (macOS ImageIO EXIF + Imaginy Engine fingerprint)."""

from contextlib import ExitStack
import ctypes as c
from functools import lru_cache
import json
import os
from pathlib import Path
import plistlib
import re

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_IMAGINY_EOD = b"<EOD>"
_IMAGINY_MAX_BYTES = 65536
_IMAGINY_KNOWN_KEYS = frozenset({
    "imagine",
    "prompt",
    "description",
    "directedPrompt",
    "directorLabel",
    "referenceMode",
    "forget",
    "negativePrompt",
    "model",
    "provider",
    "seed",
    "steps",
    "ratio",
    "resolution",
    "viewKey",
    "lastEdit",
    "annotations",
})
_REFERENCE_MODE_LABELS = {
    "paintOver": "3D Paint-Over",
    "reimagine": "Reimagine",
    "strictEdit": "Strict Edit",
}
_VIEW_KEY_LABELS = {
    "front": "Front (0°)",
    "right": "Right (+90°)",
    "left": "Left (-90°)",
    "back": "Back (180°)",
}


@lru_cache(maxsize=1)
def _load_image_io():
    frameworks = "/System/Library/Frameworks"
    cf = c.CDLL(f"{frameworks}/CoreFoundation.framework/CoreFoundation")
    image_io = c.CDLL(f"{frameworks}/ImageIO.framework/ImageIO")
    pointer = c.c_void_p
    for library, signatures in (
        (cf, {
            "CFURLCreateFromFileSystemRepresentation": (pointer, pointer, c.c_char_p, c.c_long, c.c_ubyte),
            "CFDataCreate": (pointer, pointer, c.c_char_p, c.c_long),
            "CFPropertyListCreateData": (pointer, pointer, pointer, c.c_long, c.c_ulong, pointer),
            "CFDataGetBytePtr": (pointer, pointer),
            "CFDataGetLength": (c.c_long, pointer),
            "CFRelease": (None, pointer),
        }),
        (image_io, {
            "CGImageSourceCreateWithURL": (pointer, pointer, pointer),
            "CGImageSourceCreateWithData": (pointer, pointer, pointer),
            "CGImageSourceCopyPropertiesAtIndex": (pointer, pointer, c.c_size_t, pointer),
        }),
    ):
        for name, (result, *arguments) in signatures.items():
            function = getattr(library, name)
            function.restype = result
            function.argtypes = arguments
    return cf, image_io


def _read_properties(path, data):
    cf, image_io = _load_image_io()
    with ExitStack() as owned:
        if data is None:
            filename = os.fsencode(path)
            input_ref = cf.CFURLCreateFromFileSystemRepresentation(None, filename, len(filename), False)
            create_source = image_io.CGImageSourceCreateWithURL
        else:
            input_ref = cf.CFDataCreate(None, data, len(data))
            create_source = image_io.CGImageSourceCreateWithData
        if not input_ref:
            return {}
        owned.callback(cf.CFRelease, input_ref)

        source = create_source(input_ref, None)
        if not source:
            return {}
        owned.callback(cf.CFRelease, source)

        properties = image_io.CGImageSourceCopyPropertiesAtIndex(source, 0, None)
        if not properties:
            return {}
        owned.callback(cf.CFRelease, properties)

        binary_plist_format = 200
        plist = cf.CFPropertyListCreateData(None, properties, binary_plist_format, 0, None)
        if not plist:
            return {}
        owned.callback(cf.CFRelease, plist)
        return plistlib.loads(c.string_at(cf.CFDataGetBytePtr(plist), cf.CFDataGetLength(plist)))


def _is_png_source(path, data: bytes | None) -> bool:
    if data is not None:
        return len(data) >= 8 and data[:8] == _PNG_MAGIC
    if path is None:
        return False
    try:
        if Path(path).suffix.lower() == ".png":
            return True
        with open(path, "rb") as fh:
            return fh.read(8) == _PNG_MAGIC
    except OSError:
        return False


def _extract_imaginy_lsb_json(path, data: bytes | None) -> dict | None:
    """Decode Imaginy Engine's Red-channel LSB JSON fingerprint (<EOD>-terminated)."""
    if not _is_png_source(path, data):
        return None
    try:
        from PySide6.QtGui import QImage
    except Exception:
        return None

    img = QImage()
    if data is not None:
        if not img.loadFromData(data, "PNG"):
            return None
    else:
        if not img.load(os.fspath(path)):
            return None
    if img.isNull():
        return None

    if img.format() != QImage.Format.Format_RGBA8888:
        img = img.convertToFormat(QImage.Format.Format_RGBA8888)
    width = img.width()
    height = img.height()
    if width <= 0 or height <= 0:
        return None

    bpl = img.bytesPerLine()
    raw = memoryview(img.constBits())
    expected_row = width * 4
    if bpl == expected_row:
        red = raw[0 : height * expected_row : 4]
    else:
        # Strip row padding only when stride differs from width * 4
        red_buf = bytearray(width * height)
        for row in range(height):
            start = row * bpl
            red_buf[row * width : (row + 1) * width] = raw[start : start + expected_row : 4]
        red = memoryview(red_buf)

    total_pixels = len(red)
    if total_pixels < 64:
        return None

    # Fast 8-pixel bail-out: Imaginy always stores an ASCII JSON object starting with '{'
    first_byte = 0
    for bit_idx in range(8):
        first_byte = (first_byte << 1) | (red[bit_idx] & 1)
    if first_byte != 0x7B:
        return None

    max_bytes = min(_IMAGINY_MAX_BYTES, total_pixels // 8)
    decoded = bytearray([first_byte])
    chunk_bytes = 512
    byte_pos = 1

    while byte_pos < max_bytes:
        end_byte = min(max_bytes, byte_pos + chunk_bytes)
        for b_idx in range(byte_pos, end_byte):
            p = b_idx * 8
            val = (
                ((red[p] & 1) << 7)
                | ((red[p + 1] & 1) << 6)
                | ((red[p + 2] & 1) << 5)
                | ((red[p + 3] & 1) << 4)
                | ((red[p + 4] & 1) << 3)
                | ((red[p + 5] & 1) << 2)
                | ((red[p + 6] & 1) << 1)
                | (red[p + 7] & 1)
            )
            # Bail out immediately on non-ASCII / control bytes (Imaginy encodes ASCII JSON)
            if val < 0x09 or (0x0D < val < 0x20) or val >= 0x7F:
                return None
            decoded.append(val)
        eod_idx = decoded.find(_IMAGINY_EOD)
        if eod_idx != -1:
            try:
                parsed = json.loads(decoded[:eod_idx].decode("ascii"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
            if isinstance(parsed, dict) and (_IMAGINY_KNOWN_KEYS & parsed.keys()):
                return parsed
            return None
        byte_pos = end_byte

    return None


def format_imaginy_metadata(meta: dict) -> str:
    if not isinstance(meta, dict):
        return ""
    lines = ["Imaginy Engine"]

    def _clean(val) -> str:
        return val.strip() if isinstance(val, str) else ""

    prompt = _clean(meta.get("imagine")) or _clean(meta.get("prompt")) or _clean(meta.get("description"))
    if prompt:
        lines.append(f"Prompt: {prompt}")

    directed = _clean(meta.get("directedPrompt"))
    if directed and directed != prompt:
        lines.append(f"Directed prompt: {directed}")

    director = _clean(meta.get("directorLabel"))
    if director:
        lines.append(f"Director: {director}")

    ref_mode = _clean(meta.get("referenceMode"))
    if ref_mode:
        lines.append(f"Reference mode: {_REFERENCE_MODE_LABELS.get(ref_mode, ref_mode)}")

    negative = _clean(meta.get("forget")) or _clean(meta.get("negativePrompt"))
    if negative:
        lines.append(f"Negative prompt: {negative}")

    model_raw = meta.get("model")
    model_name = _clean(model_raw.get("name")) if isinstance(model_raw, dict) else _clean(model_raw)
    provider = _clean(meta.get("provider"))
    if model_name:
        lines.append(f"Model: {model_name}")
    if provider and provider.lower() != model_name.lower():
        lines.append(f"Provider: {provider}")

    ratio = meta.get("ratio")
    ratio_str = ""
    if isinstance(ratio, list) and len(ratio) == 2:
        ratio_str = f"{ratio[0]}:{ratio[1]}"
    elif isinstance(ratio, str) and ratio.strip():
        ratio_str = ratio.strip()

    res = meta.get("resolution")
    if isinstance(res, (int, float)) and res > 0:
        res_txt = f"{int(res)}px"
        lines.append(f"Resolution: {res_txt} ({ratio_str})" if ratio_str else f"Resolution: {res_txt}")
    elif ratio_str:
        lines.append(f"Aspect ratio: {ratio_str}")

    steps = meta.get("steps")
    if isinstance(steps, (int, float)) and steps > 0:
        lines.append(f"Steps: {int(steps)}")

    seed = meta.get("seed")
    if seed is not None and str(seed).strip():
        lines.append(f"Seed: {seed}")

    view_key = _clean(meta.get("viewKey"))
    if view_key:
        lines.append(f"View: {_VIEW_KEY_LABELS.get(view_key, view_key)}")

    last_edit = _clean(meta.get("lastEdit"))
    if last_edit and last_edit != prompt:
        lines.append(f"Last edit: {last_edit}")

    annotations = meta.get("annotations")
    if isinstance(annotations, list):
        pin_texts = [
            f"#{idx + 1}: {pin['comment'].strip()}"
            for idx, pin in enumerate(annotations)
            if isinstance(pin, dict) and isinstance(pin.get("comment"), str) and pin["comment"].strip()
        ]
        if pin_texts:
            lines.append("Pin edits: " + " | ".join(pin_texts))

    return "\n".join(lines) if len(lines) > 1 else ""


def _camera_exif_text(path, data: bytes | None = None) -> str:
    try:
        properties = _read_properties(path, data)
    except (OSError, AttributeError, ValueError, plistlib.InvalidFileException):
        return ""

    tiff = properties.get("{TIFF}", {})
    fields = {
        key: tiff[key]
        for key in ("Make", "Model", "DateTime", "Artist", "Copyright", "Software", "ImageDescription", "Orientation")
        if key in tiff
    }
    fields.update(properties.get("{ExifAux}", {}))
    fields.update(properties.get("{Exif}", {}))
    fields.update({f"GPS {key}": value for key, value in properties.get("{GPS}", {}).items()})

    labels = {
        "Make": "Camera make",
        "Model": "Camera model",
        "DateTimeOriginal": "Date taken",
        "LensModel": "Lens model",
        "FNumber": "Aperture (f-number)",
        "ExposureTime": "Exposure time (s)",
        "FocalLength": "Focal length (mm)",
        "ISOSpeedRatings": "ISO",
        "DateTime": "Image timestamp",
    }
    lines = []
    for key in dict.fromkeys([*labels, *fields]):
        value = fields.get(key)
        if isinstance(value, list):
            value = ", ".join(str(entry) for entry in value if isinstance(entry, (str, int, float)))
        if isinstance(value, (str, int, float)) and str(value).strip():
            label = labels.get(key) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", key)
            lines.append(f"{label}: {value}")
    return "\n".join(lines)


def image_exif_text(path, data: bytes | None = None) -> str:
    sections = []
    try:
        imaginy_meta = _extract_imaginy_lsb_json(path, data)
        if imaginy_meta:
            formatted = format_imaginy_metadata(imaginy_meta)
            if formatted:
                sections.append(formatted)
    except Exception:
        pass

    exif_text = _camera_exif_text(path, data)
    if exif_text:
        sections.append(exif_text)

    return "\n\n".join(sections)
