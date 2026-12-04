"""Preview and extract archives using the macOS system libarchive tools."""

import base64
import ctypes as c
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory


ARCHIVE_SUFFIXES = (
    ".zip", ".rar", ".7z", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tbz2",
    ".tar.xz", ".txz", ".tar.zst", ".tzst",
)
ENTRY_LIMIT = 5_000
PREVIEW_LIMIT = 16 * 1024 * 1024
THUMBNAIL_MEMBER_LIMIT = 8 * 1024 * 1024


def extract_archive(path: Path) -> Path:
    """Extract into a new sibling directory and publish it only on success."""
    suffix = next((suffix for suffix in ARCHIVE_SUFFIXES if path.name.lower().endswith(suffix)), "")
    if not suffix:
        raise OSError("This archive format is not supported.")
    name = path.name[:-len(suffix)]
    if not name.strip(". "):
        name = "Extracted Files"

    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise OSError("The archive must be a nonempty regular file.")
        with TemporaryDirectory(prefix=".file-cleaner-extract-", dir=path.parent) as staging:
            contents = Path(staging) / "contents"
            contents.mkdir()
            mode = stat.S_IMODE(contents.stat().st_mode)
            result = subprocess.run(
                ["/usr/bin/tar", "-xf", f"/dev/fd/{fd}",
                 "--no-same-owner", "--no-same-permissions", "--no-mac-metadata",
                 "--no-acls", "--no-xattrs", "--no-fflags", "-C", str(contents)],
                stdin=subprocess.DEVNULL, pass_fds=(fd,),
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
            )
            if result.returncode:
                raise OSError(result.stderr.strip() or "Could not extract this archive.")
            contents.chmod(mode)
            return _publish_extracted_directory(contents, path.parent, name)
    finally:
        os.close(fd)


def _publish_extracted_directory(contents: Path, parent: Path, name: str) -> Path:
    # RENAME_EXCL guarantees that concurrent extractions never replace a destination.
    rename = c.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = (c.c_char_p, c.c_char_p, c.c_uint)
    rename.restype = c.c_int
    index = 1
    while True:
        candidate = parent / (name if index == 1 else f"{name} {index}")
        if rename(os.fsencode(contents), os.fsencode(candidate), 0x00000004) == 0:
            return candidate
        error = c.get_errno()
        if error not in (errno.EEXIST, errno.ENOTEMPTY):
            raise OSError(error, os.strerror(error), str(candidate))
        index += 1


def _load_reader():
    lib = c.CDLL("/usr/lib/libarchive.2.dylib")
    pointer = c.c_void_p
    signatures = {
        "archive_read_new": (pointer,),
        "archive_read_free": (c.c_int, pointer),
        "archive_read_open_fd": (c.c_int, pointer, c.c_int, c.c_size_t),
        "archive_read_next_header": (c.c_int, pointer, c.POINTER(pointer)),
        "archive_error_string": (c.c_char_p, pointer),
        "archive_entry_pathname_utf8": (c.c_char_p, pointer),
        "archive_entry_pathname": (c.c_char_p, pointer),
        "archive_entry_size": (c.c_int64, pointer),
        "archive_entry_filetype": (c.c_ushort, pointer),
        "archive_entry_hardlink": (c.c_char_p, pointer),
        "archive_entry_is_encrypted": (c.c_int, pointer),
        "archive_read_data": (c.c_ssize_t, pointer, pointer, c.c_size_t),
    }
    for name, (restype, *argtypes) in signatures.items():
        function = getattr(lib, name)
        function.restype = restype
        function.argtypes = argtypes
    return lib


def _read_archive(path, requested_index=None, expected_stamp=None, thumbnail_indices=None):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("The archive must be a regular file.")
        stamp = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
        if expected_stamp is not None and stamp != expected_stamp:
            raise OSError("The archive changed. Select it again to reload its contents.")

        lib = _load_reader()
        archive = lib.archive_read_new()
        if not archive:
            raise OSError("Could not initialize the archive reader.")
        try:
            for group, names in (
                ("format", ("zip", "rar", "rar5", "7zip", "tar")),
                ("filter", ("gzip", "bzip2", "xz", "zstd")),
            ):
                for name in names:
                    register = getattr(lib, f"archive_read_support_{group}_{name}", None)
                    if register is not None:
                        register.argtypes = [c.c_void_p]
                        register(archive)

            if lib.archive_read_open_fd(archive, fd, 64 * 1024) != 0:
                raise OSError(_reader_error(lib, archive))
            return _read_entries(lib, archive, requested_index, stamp, thumbnail_indices)
        finally:
            lib.archive_read_free(archive)
    finally:
        os.close(fd)


def _reader_error(lib, archive):
    message = lib.archive_error_string(archive)
    return message.decode("utf-8", "replace") if message else "The archive could not be read."


def _read_entries(lib, archive, requested_index, stamp, thumbnail_indices):
    entries = []
    thumbnails = {}
    thumbnail_budget = PREVIEW_LIMIT
    last_thumbnail = max(thumbnail_indices, default=-1) if thumbnail_indices is not None else None
    entry = c.c_void_p()
    for index in range(ENTRY_LIMIT + 1):
        if last_thumbnail is not None and index > last_thumbnail:
            break
        status = lib.archive_read_next_header(archive, c.byref(entry))
        if status == 1:  # ARCHIVE_EOF
            break
        if status not in (0, -20) or not entry:  # ARCHIVE_OK or ARCHIVE_WARN
            raise OSError(_reader_error(lib, archive))
        if requested_index is None and thumbnail_indices is None and index == ENTRY_LIMIT:
            return entries, stamp, True
        if thumbnail_indices is not None and index not in thumbnail_indices:
            continue
        if requested_index is not None and requested_index != index:
            continue

        size = lib.archive_entry_size(entry)
        filetype = stat.S_IFMT(lib.archive_entry_filetype(entry))
        regular = filetype == stat.S_IFREG and not lib.archive_entry_hardlink(entry)
        encrypted = lib.archive_entry_is_encrypted(entry) == 1
        if thumbnail_indices is not None:
            limit = min(THUMBNAIL_MEMBER_LIMIT, thumbnail_budget)
            if regular and not encrypted and 0 < size <= limit:
                try:
                    data = _read_data(lib, archive, limit)
                except OSError:
                    break
                thumbnails[index] = base64.b64encode(data).decode("ascii")
                thumbnail_budget -= len(data)
            continue
        if requested_index is not None:
            if not regular or encrypted:
                raise OSError("Only regular, unencrypted files can be previewed.")
            if size > PREVIEW_LIMIT:
                raise OSError("This file exceeds the 16 MB preview limit.")
            return _read_data(lib, archive)

        raw_name = lib.archive_entry_pathname_utf8(entry) or lib.archive_entry_pathname(entry) or b""
        name = raw_name[:2048].decode("utf-8", "replace")
        kind = "folder" if filetype == stat.S_IFDIR else "file" if regular else "link or special file"
        entries.append((name, kind, size, encrypted))

    if thumbnail_indices is not None:
        return thumbnails
    if requested_index is not None:
        raise OSError("This entry is no longer in the archive.")
    return entries, stamp, False


def _read_data(lib, archive, limit=PREVIEW_LIMIT):
    data = bytearray()
    buffer = c.create_string_buffer(64 * 1024)
    while True:
        count = lib.archive_read_data(archive, buffer, min(len(buffer), limit + 1 - len(data)))
        if count < 0:
            raise OSError(_reader_error(lib, archive))
        if not count:
            return data
        data.extend(buffer[:count])
        if len(data) > limit:
            raise OSError("This file exceeds the preview size limit.")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 2:
            listing = json.dumps(_read_archive(sys.argv[1]), ensure_ascii=False)
            sys.stdout.buffer.write(listing.encode("utf-8"))
        elif sys.argv[2] == "--thumbnails":
            indices = set(json.loads(sys.argv[3]))
            thumbnails = _read_archive(
                sys.argv[1], expected_stamp=json.loads(sys.argv[4]), thumbnail_indices=indices
            )
            sys.stdout.write(json.dumps(thumbnails))
        else:
            data = _read_archive(sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3]))
            sys.stdout.buffer.write(data)
    except (OSError, AttributeError) as exc:
        sys.exit(str(exc))
