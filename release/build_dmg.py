#!/usr/bin/env python3
"""Stage and ad-hoc sign a relocatable Apple silicon test DMG."""
import argparse
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import tempfile

PROJECT = Path(__file__).resolve().parent.parent
MAIN = PROJECT / "File Cleaner.app"
VIEWER_NAME = "Imaginy 3D Preview.app"
EMBEDDED = Path("Contents", "Helpers", VIEWER_NAME)
PY_VERSION = "3.13"
QT_MODULES = (
    "Core", "Gui", "Widgets", "Multimedia", "MultimediaWidgets", "Network", "Pdf",
    "PdfWidgets", "PrintSupport", "WebChannel", "WebEngineCore", "WebEngineWidgets",
)
QT_PLUGINS = ("platforms", "styles", "imageformats", "iconengines", "tls", "networkinformation")
IGNORED = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store", "_CodeSignature", ":-")
MACHO = {b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"}


def run(*args, capture=False):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE if capture else None).stdout


def copy_file(source, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Copy contents and mode without carrying the source file's quarantine or Finder metadata.
    shutil.copyfile(source, target)
    shutil.copymode(source, target)


def copy_tree(source, target, ignore=IGNORED):
    shutil.copytree(source, target, symlinks=True, ignore=ignore, copy_function=copy_file)


def macho_files(directory):
    for path in sorted(directory.rglob("*")):
        if not path.is_symlink() and path.is_file():
            with path.open("rb") as handle:
                if handle.read(4) in MACHO:
                    yield path


def dependencies(path):
    for row in run("otool", "-arch", "arm64", "-L", path, capture=True).splitlines()[1:]:
        if row.startswith("\t"):
            yield row.strip().split(" (compatibility version ", 1)[0]


def thin(path):
    architectures = run("lipo", "-archs", path, capture=True).split()
    if "arm64" not in architectures:
        raise RuntimeError(f"No arm64 slice in {path}")
    if len(architectures) > 1:
        output = path.with_suffix(path.suffix + ".thin")
        run("lipo", path, "-thin", "arm64", "-output", output)
        output.chmod(path.stat().st_mode & 0o777)
        output.replace(path)


SIGN_IDENTITY = os.environ.get("SIGN_IDENTITY", "-")


def sign(path, entitlements=None):
    options = ["--entitlements", entitlements] if entitlements else []
    run("codesign", "--force", "--sign", SIGN_IDENTITY, *options, path)


def patch_python_binary(path, home, original):
    changes = []
    for dep in dependencies(path):
        original_dep = Path(dep)
        if not original_dep.is_relative_to(original):
            continue
        target = home / original_dep.relative_to(original)
        if target == path:
            changes += ["-id", f"@rpath/{path.name}"]
        else:
            if not target.is_file():
                raise RuntimeError(f"Missing bundled dependency {dep} for {path.name}")
            relative = os.path.relpath(target, path.parent)
            changes += ["-change", dep, f"@loader_path/{relative}"]
    if changes:
        run("install_name_tool", *changes, path)


def python_runtime(app, original, command_line=False):
    home = app / "Contents/Frameworks/Python.framework/Versions" / PY_VERSION
    stdlib = f"python{PY_VERSION}"
    copy_file(original / "Python", home / "Python")
    copy_tree(original / "Resources", home / "Resources", shutil.ignore_patterns("Python.app", "_CodeSignature"))
    copy_tree(
        original / "lib" / stdlib, home / "lib" / stdlib,
        shutil.ignore_patterns(
            "site-packages", "__pycache__", "*.pyc", "test", "tests", "idlelib",
            "tkinter", "turtledemo", "ensurepip", "config-*", "_tkinter.*", "_test*.so",
        ),
    )
    for name in ("libcrypto.3", "libssl.3", "libncurses.6", "libpanel.6"):
        copy_file(original / f"lib/{name}.dylib", home / f"lib/{name}.dylib")
    framework = home.parent.parent
    (home.parent / "Current").symlink_to(PY_VERSION)
    for name in ("Python", "Resources"):
        (framework / name).symlink_to(f"Versions/Current/{name}")
    for path in tuple(macho_files(home)):
        thin(path)
        patch_python_binary(path, home, original)
    if command_line:
        executable = app / "Contents/Helpers/File Cleaner Python"
        executable.parent.mkdir(exist_ok=True)
        run("xcrun", "clang", "-arch", "arm64", "-mmacosx-version-min=14.4",
            PROJECT / "release/python_tool.c", "-o", executable)
    notices = app / "Contents/Resources/Third-Party Notices"
    copy_file(home / "lib" / stdlib / "LICENSE.txt", notices / "Python.txt")
    return home


def qt_runtime(app, original):
    installed = original / f"lib/python{PY_VERSION}/site-packages"
    site = app / "Contents/Resources/python-packages"
    source = installed / "PySide6"
    pyside = site / "PySide6"
    qt = pyside / "Qt"
    source_lib = source / "Qt/lib"
    target_lib = qt / "lib"
    for pkg in ("shiboken6", "pygments", "Foundation", "CoreFoundation", "AppKit", "PyObjCTools", "objc"):
        origin = installed / pkg
        if pkg != "pygments" and pkg != "shiboken6" and not origin.exists():
            continue
        copy_tree(origin, site / pkg, shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyi", "include", "lib"))
    for name in ("__init__.py", "_config.py", "_git_pyside_version.py"):
        if (source / name).exists():
            copy_file(source / name, pyside / name)
    copy_tree(source / "support", pyside / "support")
    for dylib in source.glob("libpyside6.abi3*.dylib"):
        copy_file(dylib, pyside / dylib.name)
    for module in QT_MODULES:
        copy_file(source / f"Qt{module}.abi3.so", pyside / f"Qt{module}.abi3.so")
    for plugin in QT_PLUGINS:
        copy_tree(source / "Qt/plugins" / plugin, qt / "plugins" / plugin)
    copy_file(source / "Qt/plugins/multimedia/libdarwinmediaplugin.dylib",
              qt / "plugins/multimedia/libdarwinmediaplugin.dylib")
    copy_tree(source / "Qt/translations", qt / "translations")
    target_lib.mkdir()
    pending = list(macho_files(site))
    checked = set()
    copied = set()
    while pending:
        binary = pending.pop()
        if binary in checked:
            continue
        checked.add(binary)
        for dep in dependencies(binary):
            if not dep.startswith("@rpath/"):
                if dep.startswith(("/Library/", "/Users/", "/opt/", "/usr/local/")):
                    raise RuntimeError(f"Unbundled library {dep} required by {binary.name}")
                continue
            name = dep.split("/")[1]
            if name in copied or not (source_lib / name).exists():
                continue
            copied.add(name)
            origin = source_lib / name
            destination = target_lib / name
            if origin.is_dir():
                version = destination / "Versions/A"
                copy_tree(origin / "Versions/A", version)
                (version.parent / "Current").symlink_to("A")
                for item in version.iterdir():
                    (destination / item.name).symlink_to(f"Versions/Current/{item.name}")
                pending.extend(macho_files(version))
            else:
                copy_file(origin.resolve(), destination)
                pending.append(destination)
    for meta in installed.glob("*.dist-info"):
        if meta.name.lower().startswith(("pyside6", "shiboken6", "pygments", "pyobjc")):
            for item in meta.iterdir():
                if item.name.lower().startswith(("license", "copying", "notice")):
                    dest = app / "Contents/Resources/Third-Party Notices" / meta.name / item.name
                    if item.is_dir():
                        copy_tree(item, dest)
                    else:
                        copy_file(item, dest)
    webengine = target_lib / "QtWebEngineCore.framework/Versions/A"
    helper = webengine / "Helpers/QtWebEngineProcess.app/Contents/MacOS/QtWebEngineProcess"
    resources = webengine / "Resources"
    if not helper.is_file() or not (resources / "icudtl.dat").is_file():
        raise RuntimeError("Qt WebEngine helper or resources missing")
    return helper, resources


def viewer_assets(viewer, export):
    resource = viewer / "Contents/Resources"
    target = resource / "imaginy-static"
    copy_file(export / "3dworld/embed/preview.html", target / "3dworld/embed/preview.html")
    for relative in ("_next/static", "hdri", "matcaps", "workers", "image/engine", "image/icon"):
        source = export / relative
        if source.is_dir():
            copy_tree(source, target / relative)
    (resource / "default_static_dir.txt").unlink(missing_ok=True)
    for path in target.rglob("*"):
        if path.is_symlink() and not path.resolve().is_relative_to(target):
            raise RuntimeError(f"External link in viewer assets: {path}")


def substitute(path, old, new):
    source = path.read_text()
    if source.count(old) != 1:
        raise RuntimeError(f"Expected one occurrence of {old!r} in {path}")
    path.write_text(source.replace(old, new))


def build_launcher(app, launcher, workspace, *, viewer=False, embedded=False, webengine=None):
    resources = app / "Contents/Resources"
    text = launcher.read_text()
    frame = '@"/Library/Frameworks/Python.framework/Versions/Current"'
    base = "[[NSBundle mainBundle] bundlePath]"
    relative = "Contents/../../../Frameworks" if embedded else "Contents/Frameworks"
    text = text.replace(frame, (
        f'[[{base} stringByAppendingPathComponent:@"{relative}/Python.framework/Versions/{PY_VERSION}"] '
        'stringByStandardizingPath]'
    ))
    text = re.sub(r'return showError\(@"[^"\n]*python\.org[^"\n]*"\);',
                  'return showError(@"The bundled Python runtime could not be loaded.");', text)
    if viewer:
        text = text.replace('pyArgc = 3 +', 'pyArgc = 4 +')
        text = text.replace('pyArgv[2] = (char *)script.fileSystemRepresentation;',
                            'pyArgv[2] = "-s";\n        pyArgv[3] = (char *)script.fileSystemRepresentation;')
        text = text.replace("pyArgv[2 + i]", "pyArgv[3 + i]")
    else:
        helper, data = webengine
        settings = {
            "PYTHONPATH": resources / "python-packages",
            "QTWEBENGINEPROCESS_PATH": helper,
            "QTWEBENGINE_RESOURCES_PATH": data,
            "QTWEBENGINE_LOCALES_PATH": data / "qtwebengine_locales",
        }
        qt_settings = "\n        ".join(
            f'setenv("{key}", [[bundle bundlePath] stringByAppendingPathComponent:'
            f'@"{path.relative_to(app)}"].fileSystemRepresentation, 1);' for key, path in settings.items()
        )
        text = text.replace('unsetenv("PYTHONPATH");', qt_settings)
    staged = workspace / ("viewer.m" if viewer else "file_cleaner.m")
    staged.write_text(text)
    executable = "Imaginy 3D Preview" if viewer else "File Cleaner"
    flags = ["-framework", "AppKit"]
    inputs = [staged]
    if not viewer:
        flags += ["-framework", "QuartzCore", "-framework", "QuickLookThumbnailing",
                  "-framework", "UniformTypeIdentifiers"]
        inputs.append(resources / "glass_views.m")
    run("xcrun", "clang", "-arch", "arm64", "-mmacosx-version-min=14.4", "-fobjc-arc",
        *inputs, *flags, "-o", app / "Contents/MacOS" / executable)


def update_info(app, *, minimum="14.4", embedded=False):
    path = app / "Contents/Info.plist"
    info = plistlib.loads(path.read_bytes())
    info["LSMinimumSystemVersion"] = minimum
    info["LSArchitecturePriority"] = ["arm64"]
    if embedded:
        info["CFBundleIdentifier"] = "local.nyco3d.file-cleaner.imaginy-preview"
        info.pop("CFBundleDocumentTypes", None)
    path.write_bytes(plistlib.dumps(info))


def sign_bundle(app):
    frameworks = []
    bundles = []
    for item in app.rglob("*"):
        if item.is_symlink() or not item.is_dir() or item == app:
            continue
        if item.suffix == ".framework":
            frameworks.append(item)
        elif item.suffix == ".app":
            bundles.append(item)
    wrapped_executables = set()
    for framework in frameworks:
        version = (framework / "Versions/Current").resolve()
        info = plistlib.loads((version / "Resources/Info.plist").read_bytes())
        wrapped_executables.add(version / info["CFBundleExecutable"])
    for bundle in [app, *bundles]:
        info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
        wrapped_executables.add(bundle / "Contents/MacOS" / info["CFBundleExecutable"])
    for binary in tuple(macho_files(app)):
        thin(binary)
        if binary not in wrapped_executables:
            sign(binary)
    for item in sorted(frameworks + bundles, key=lambda path: len(path.parts), reverse=True):
        entitlements = item / "Contents/Resources/QtWebEngineProcess.entitlements"
        sign(item, entitlements if entitlements.is_file() else None)
    sign(app)
    run("codesign", "--verify", "--deep", "--strict", app)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python-framework", type=Path,
                        default=Path("/Library/Frameworks/Python.framework/Versions/3.13"))
    parser.add_argument("--standalone", type=Path, default=Path("/Applications") / VIEWER_NAME)
    parser.add_argument("--viewer-export", type=Path)
    parser.add_argument("--viewer-launcher", type=Path)
    parser.add_argument("--output", type=Path, default=PROJECT / "release/File-Cleaner-Apple-Silicon-Test.dmg")
    args = parser.parse_args()
    if platform.machine() != "arm64":
        parser.error("Use a native arm64 Python on an Apple silicon build Mac")
    marker = MAIN / EMBEDDED / "Contents/Resources/default_static_dir.txt"
    export = (args.viewer_export or Path(marker.read_text().strip())).resolve()
    launcher = args.viewer_launcher or export.parent / "tools/imaginy-3d-preview/launcher.m"
    original = args.python_framework.resolve()
    output = args.output.resolve()
    if output.exists():
        parser.error(f"Output exists. Choose a new --output: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="file-cleaner-dmg-") as directory:
        workspace = Path(directory)
        volume = workspace / "volume"
        volume.mkdir()
        main_app = volume / MAIN.name
        standalone = volume / VIEWER_NAME
        copy_tree(MAIN, main_app)
        copy_tree(args.standalone.resolve(), standalone)
        embedded = main_app / EMBEDDED
        for viewer in (embedded, standalone):
            viewer_assets(viewer, export)
            path = viewer / "Contents/Resources/imaginy_preview.py"
            substitute(path, "    env_dir = os.environ.get(\"IMAGINY_STATIC_DIR\")",
                       "    local = Path(__file__).resolve().parent / \"imaginy-static\"\n"
                       "    if (local / \"3dworld/embed/preview.html\").is_file():\n"
                       "        return local\n"
                       "    env_dir = os.environ.get(\"IMAGINY_STATIC_DIR\")")
            build_launcher(viewer, launcher, workspace, viewer=True, embedded=viewer == embedded)
            update_info(viewer, embedded=viewer == embedded)
        preview_panel = main_app / "Contents/Resources/preview_panel.py"
        if 'fallback_static = None\n' in preview_panel.read_text():
            substitute(preview_panel, '            fallback_static = None\n',
                       '            fallback_static = helper_res / "imaginy-static"\n'
                       '            if not (fallback_static / "3dworld/embed/preview.html").is_file():\n'
                       '                fallback_static = None\n')
            substitute(preview_panel, "            if env_dir:\n", "            if fallback_static is None and env_dir:\n")
        source = preview_panel.read_text()
        tool = 'Path(__file__).resolve().parents[1] / "Helpers/File Cleaner Python"'
        if 'Path(sys.base_prefix) / "bin" / "python3"' not in source:
            raise RuntimeError("Could not find File Cleaner's Python worker entry point")
        preview_panel.write_text(source.replace('Path(sys.base_prefix) / "bin" / "python3"', tool))
        python_runtime(main_app, original, command_line=True)
        python_runtime(standalone, original)
        webengine = qt_runtime(main_app, original)
        resources = main_app / "Contents/Resources"
        build_launcher(main_app, resources / "launcher.m", workspace, webengine=webengine)
        # The current PySide6 and Shiboken wheels declare macOS 26.
        update_info(main_app, minimum="26.0")
        for app in (main_app, standalone):
            sign_bundle(app)
        (volume / "Applications").symlink_to("/Applications", target_is_directory=True)
        image = workspace / output.name
        run("hdiutil", "create", "-volname", "File Cleaner Test (macOS 26)", "-srcfolder", volume,
            "-fs", "APFS", "-format", "UDZO", image)
        run("hdiutil", "verify", image)
        shutil.move(image, output)
    print(output, flush=True)


if __name__ == "__main__":
    main()
