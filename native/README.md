# File Cleaner preview build

The app bundle contains both universal macOS helpers. Assimp and Draco are statically linked into Model Import, so the preview needs no Homebrew installation or network access. The app uses the Python.org runtime already required by File Cleaner.

To rebuild the preview helpers, run the following from the project folder with CMake and the macOS command-line developer tools installed.

```sh
./native/build_preview.sh "./File Cleaner.app"
```

The build uses the vendored Assimp 6.0.6 source archive. It enables the OBJ, FBX, and glTF importers and the bundled Draco decoder, with exporters and upstream tests disabled. The build copies the license notices into the app and signs the two helpers and bundle with an ad hoc signature.

- [Assimp release v6.0.6](https://github.com/assimp/assimp/releases/tag/v6.0.6) at commit `a79ff6bbce54d3e01186a918dc6374ed55317426`.
- The upstream GitHub source archive SHA-256 was `5f7ed412b76575621df0525a762b31da5874afff352b3a890c6308db4ac7204c`. The vendored copy omits upstream sample directories and test model assets. The build checks its SHA-256 before extraction.

The 3D viewer displays static geometry and material colors. It reads one file at a time inside a restricted process and supports source files up to 256 MiB and up to one million triangles. Content that needs sidecar files, textures, or animation should be opened in a dedicated 3D app. Quick Look handles other formats according to what the local macOS installation supports.
