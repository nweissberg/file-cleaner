"""Decode an EXR into a PNG in the preview subprocess."""

import ctypes as c
import os
from pathlib import Path
import stat
import struct
import sys
import zlib


MAX_FILE_BYTES = 256 * 1024 * 1024


def _decode(data, max_dimension):
    js = c.CDLL("/System/Library/Frameworks/JavaScriptCore.framework/JavaScriptCore")
    ptr = c.c_void_p
    signatures = {
        "JSGlobalContextCreate": (ptr, ptr),
        "JSGlobalContextRelease": (None, ptr),
        "JSContextGetGlobalObject": (ptr, ptr),
        "JSStringCreateWithUTF8CString": (ptr, c.c_char_p),
        "JSStringRelease": (None, ptr),
        "JSObjectMakeArrayBufferWithBytesNoCopy": (ptr, ptr, ptr, c.c_size_t, ptr, ptr, ptr),
        "JSObjectSetProperty": (None, ptr, ptr, ptr, ptr, c.c_uint, ptr),
        "JSEvaluateScript": (ptr, ptr, ptr, ptr, ptr, c.c_int, ptr),
        "JSObjectGetArrayBufferByteLength": (c.c_size_t, ptr, ptr, ptr),
        "JSObjectGetArrayBufferBytesPtr": (ptr, ptr, ptr, ptr),
    }
    for name, (restype, *argtypes) in signatures.items():
        function = getattr(js, name)
        function.restype = restype
        function.argtypes = argtypes

    # The bytearray keeps the backing memory alive until the context is released.
    backing = (c.c_ubyte * len(data)).from_buffer(data)
    context = js.JSGlobalContextCreate(None)
    if not context:
        raise ValueError("Could not initialize the OpenEXR decoder.")
    try:
        source = js.JSObjectMakeArrayBufferWithBytesNoCopy(context, backing, len(data), None, None, None)
        if not source:
            raise ValueError("Could not load the OpenEXR bytes.")
        name = js.JSStringCreateWithUTF8CString(b"exrBytes")
        try:
            js.JSObjectSetProperty(context, js.JSContextGetGlobalObject(context), name, source, 0, None)
        finally:
            js.JSStringRelease(name)

        assets = Path(__file__).with_name("exr")
        script = b"\n".join(
            (assets / filename).read_bytes()
            for filename in ("fflate.js", "preview.js", "DataUtils.js", "EXRLoader.js")
        )
        script += f"\nmakePreview(exrBytes, {max_dimension});".encode("ascii")
        code = js.JSStringCreateWithUTF8CString(script)
        try:
            result = js.JSEvaluateScript(context, code, None, None, 1, None)
        finally:
            js.JSStringRelease(code)
        if not result:
            raise ValueError("Could not decode the OpenEXR image.")
        length = js.JSObjectGetArrayBufferByteLength(context, result, None)
        pixels = js.JSObjectGetArrayBufferBytesPtr(context, result, None)
        if not pixels or not 8 < length <= 8 + max_dimension**2 * 4:
            raise ValueError("Invalid OpenEXR preview output.")
        return c.string_at(pixels, length)
    finally:
        js.JSGlobalContextRelease(context)


def _write_png(path, preview):
    width, height = struct.unpack_from(">II", preview)
    stride = width * 4
    if not width or not height or len(preview) != 8 + height * stride:
        raise ValueError("Invalid OpenEXR preview dimensions.")

    with open(path, "wb") as png:
        def write_chunk(kind, payload):
            png.write(struct.pack(">I", len(payload)))
            png.write(kind)
            png.write(payload)
            png.write(struct.pack(">I", zlib.crc32(payload, zlib.crc32(kind))))

        png.write(b"\x89PNG\r\n\x1a\n")
        write_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        write_chunk(b"sRGB", b"\x00")
        rows = b"".join(b"\x00" + preview[offset:offset + stride] for offset in range(8, len(preview), stride))
        write_chunk(b"IDAT", zlib.compress(rows, level=1))
        write_chunk(b"IEND", b"")


def main(source, output, max_dimension):
    fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or not 8 <= info.st_size <= MAX_FILE_BYTES:
            raise ValueError("The OpenEXR file is outside the preview size limit.")
        data = bytearray(info.st_size)
        if handle.readinto(data) != len(data) or data[:4] != b"\x76\x2f\x31\x01":
            raise ValueError("Invalid OpenEXR file.")

    try:
        preview = _decode(data, max_dimension)
    except (AttributeError, OSError, ValueError):
        # Retain the system decoder for EXR variants unsupported by Three.js.
        sips = "/usr/bin/sips"
        os.execv(sips, [sips, "-s", "format", "png", "-Z", str(max_dimension), source, "--out", output])
    _write_png(output, preview)


if __name__ == "__main__":
    try:
        main(sys.argv[1], sys.argv[2], min(2400, max(1, int(sys.argv[3]))))
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
