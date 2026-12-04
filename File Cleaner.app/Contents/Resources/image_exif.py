"""Read embedded image metadata with macOS ImageIO."""

from contextlib import ExitStack
import ctypes as c
from functools import lru_cache
import os
import plistlib
import re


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


def image_exif_text(path, data: bytes | None = None) -> str:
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
