# File Cleaner test disk image

File Cleaner requires Apple silicon and macOS 26 or later with the bundled PySide6 runtime. Open the DMG and drag File Cleaner to Applications. The optional Imaginy 3D Preview app can also be dragged to Applications. File Cleaner includes its own viewer, Python, and Qt.

This test image is ad hoc signed and has no Apple notarization. On a Mac that blocks it, try opening the copied app once, then use **System Settings → Privacy & Security → Open Anyway** if your Mac offers the option.

## Rebuild

Run from the File Cleaner project folder on an Apple silicon Mac with Xcode command-line tools, Python.org Python 3.13, the existing PySide6, Qt WebEngine, Qt PDF and PyObjC packages, and the Imaginy preview export and launcher. The defaults use the workspace File Cleaner bundle, the standalone app in Applications, and the viewer export path recorded in the embedded bundle. Use `--help` for input paths. Use a new output path for each build.

```sh
/Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
  release/build_dmg.py --output release/File-Cleaner-Apple-Silicon-Rebuild.dmg
```

The script stages fresh copies in a local temporary directory so synced-folder metadata cannot interfere with signing. It signs the nested code and apps, creates the compressed image, and verifies its checksum. For a second-Mac check, install File Cleaner by itself, scan a sample folder, and select a local OBJ or GLB. If you also install the standalone viewer, open the same file there.
