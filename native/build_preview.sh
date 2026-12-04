#!/bin/bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
    printf 'Usage: %s "/path/to/File Cleaner.app"\n' "$0" >&2
    exit 2
fi

native_dir="$(cd "$(dirname "$0")" && pwd)"
bundle="$(cd "$1" && pwd)"
identifier="$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$bundle/Contents/Info.plist")"
[[ "$identifier" == local.nyco3d.file-cleaner ]]
archive="$native_dir/vendor/assimp-6.0.6-source.tar.gz"
expected=44cf040023f2eebfaf77c1a77272af8866f60e9af48efe3cd952c865f87c4599
printf '%s  %s\n' "$expected" "$archive" | /usr/bin/shasum -a 256 -c -

build_dir="$(mktemp -d)"
trap 'rm -rf "$build_dir"' EXIT
tar -xzf "$archive" -C "$build_dir"
source_dir="$build_dir/assimp-6.0.6"
assimp_build="$build_dir/assimp-build"
cmake_bin="${FILE_CLEANER_CMAKE:-cmake}"

"$cmake_bin" -S "$source_dir" -B "$assimp_build" \
    -DCMAKE_BUILD_TYPE=Release '-DCMAKE_OSX_ARCHITECTURES=arm64;x86_64' -DCMAKE_OSX_DEPLOYMENT_TARGET=12.0 \
    -DBUILD_SHARED_LIBS=OFF -DASSIMP_NO_EXPORT=ON -DASSIMP_BUILD_ALL_IMPORTERS_BY_DEFAULT=OFF \
    -DASSIMP_BUILD_OBJ_IMPORTER=ON -DASSIMP_BUILD_FBX_IMPORTER=ON -DASSIMP_BUILD_GLTF_IMPORTER=ON \
    -DASSIMP_BUILD_DRACO=ON -DASSIMP_BUILD_DRACO_STATIC=ON -DASSIMP_BUILD_TESTS=OFF -DASSIMP_INSTALL=OFF \
    -DASSIMP_WARNINGS_AS_ERRORS=OFF -DASSIMP_IGNORE_GIT_HASH=ON
"$cmake_bin" --build "$assimp_build" --parallel "${FILE_CLEANER_BUILD_JOBS:-8}"

/usr/bin/xcrun clang -fobjc-arc -Wall -Wextra -Wno-unused-parameter -Wno-deprecated-declarations \
    -arch arm64 -arch x86_64 -mmacosx-version-min=12.0 \
    -framework AppKit -framework QuickLookUI -framework SceneKit -framework UniformTypeIdentifiers \
    "$native_dir/file_preview.m" -o "$build_dir/File Preview"
/usr/bin/xcrun clang++ -std=c++17 -O2 -Wl,-dead_strip -Wall -Wextra -Wno-deprecated-declarations \
    -arch arm64 -arch x86_64 -mmacosx-version-min=12.0 \
    -I"$source_dir/include" -I"$assimp_build/include" "$native_dir/model_import.cpp" \
    "$assimp_build/lib/libassimp.a" "$assimp_build/lib/libdraco.a" -lz -o "$build_dir/Model Import"

notices="$bundle/Contents/Resources/Third-Party Notices"
mkdir -p "$notices"
cp "$source_dir/LICENSE" "$notices/Assimp.txt"
cp "$source_dir/contrib/draco/LICENSE" "$notices/Draco.txt"
cp "$source_dir/contrib/earcut-hpp/LICENSE" "$notices/earcut.hpp.txt"
cp "$source_dir/contrib/rapidjson/license.txt" "$notices/RapidJSON.txt"
cp "$source_dir/contrib/unzip/MiniZip64_info.txt" "$notices/Minizip.txt"
cp "$source_dir/contrib/unzip/crypt.h" "$notices/Minizip crypt notice.txt"
cp "$source_dir/contrib/pugixml/LICENSE.md" "$notices/pugixml.md"
cp "$source_dir/contrib/poly2tri/LICENSE" "$notices/poly2tri.txt"
cp "$source_dir/contrib/clipper/License.txt" "$notices/Clipper.txt"
cp "$source_dir/contrib/openddlparser/LICENSE" "$notices/OpenDDL-Parser.txt"
cp "$source_dir/contrib/utf8cpp/doc/LICENSE" "$notices/UTF8-CPP.txt"

for helper in "File Preview" "Model Import"; do
    install -m 755 "$build_dir/$helper" "$bundle/Contents/MacOS/$helper"
    /usr/bin/codesign --force --sign - "$bundle/Contents/MacOS/$helper"
done
/usr/bin/codesign --force --sign - "$bundle"
/usr/bin/codesign --verify --deep --strict "$bundle"
