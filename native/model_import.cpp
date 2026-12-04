// Decode selected model bytes in a process without filesystem or network access.
#include "preview_geometry.h"
#include <assimp/Importer.hpp>
#include <assimp/config.h>
#include <assimp/postprocess.h>
#include <assimp/scene.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <limits>
#include <vector>

#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#else
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>
#ifdef __APPLE__
#include <sandbox.h>
#endif
#endif

namespace {
constexpr uint64_t maxInput = 256ULL * 1024 * 1024;

struct Mesh {
    const aiMesh *mesh;
    FCMeshHeader header;
};

bool isolate() {
#ifdef _WIN32
    return true;
#else
    const rlimit cpu{18, 20};
    const rlimit core{0, 0};
    if (setrlimit(RLIMIT_CPU, &cpu) || setrlimit(RLIMIT_CORE, &core)) {
        perror("Model importer resource limits");
        return false;
    }
#ifdef __APPLE__
    // The selected file is already mapped. The worker only needs its inherited output pipe.
    char *error = nullptr;
    if (sandbox_init("(version 1) (deny default)", 0, &error) == 0) {
        return true;
    }
    if (error) {
        fprintf(stderr, "Model importer sandbox: %s\n", error);
        sandbox_free_error(error);
    }
    return false;
#else
    return true;
#endif
#endif
}

float channel(float value, float fallback) {
    return std::isfinite(value) ? std::clamp(value, 0.0f, 1.0f) : fallback;
}

int writeGeometry(const aiScene &scene) {
    if (scene.mNumMeshes > FC_MAX_MESHES) {
        return FC_MODEL_TOO_LARGE;
    }
    std::vector<Mesh> meshes;
    uint64_t vertices = 0, indices = 0;
    std::array<double, 3> low, high;
    low.fill(std::numeric_limits<double>::infinity());
    high.fill(-std::numeric_limits<double>::infinity());

    for (unsigned int i = 0; i < scene.mNumMeshes; ++i) {
        const aiMesh *mesh = scene.mMeshes[i];
        if (!mesh->HasPositions() || !mesh->HasFaces()) {
            continue;
        }
        // Sorting by primitive type ensures that all faces in a mesh have the same size.
        uint32_t corners = mesh->mFaces[0].mNumIndices;
        if (corners < 1 || corners > 3) {
            return FC_MODEL_INVALID;
        }
        uint64_t indexCount = static_cast<uint64_t>(corners) * mesh->mNumFaces;
        vertices += mesh->mNumVertices;
        indices += indexCount;
        if (vertices > FC_MAX_VERTICES || indices > FC_MAX_INDICES) {
            return FC_MODEL_TOO_LARGE;
        }
        for (unsigned int v = 0; v < mesh->mNumVertices; ++v) {
            const aiVector3D &point = mesh->mVertices[v];
            for (unsigned int axis = 0; axis < 3; ++axis) {
                double value = point[axis];
                if (!std::isfinite(value)) {
                    return FC_MODEL_INVALID;
                }
                low[axis] = std::min(low[axis], value);
                high[axis] = std::max(high[axis], value);
            }
        }
        aiColor4D color(0.64f, 0.73f, 0.88f, 1.0f);
        if (mesh->mMaterialIndex < scene.mNumMaterials) {
            const aiMaterial *material = scene.mMaterials[mesh->mMaterialIndex];
            if (material->Get(AI_MATKEY_BASE_COLOR, color) != AI_SUCCESS) {
                material->Get(AI_MATKEY_COLOR_DIFFUSE, color);
            }
        }
        meshes.push_back({mesh, {corners, mesh->mNumVertices, static_cast<uint32_t>(indexCount),
                                channel(color.r, 0.64f), channel(color.g, 0.73f), channel(color.b, 0.88f)}});
    }

    if (meshes.empty()) {
        return FC_MODEL_INVALID;
    }
    std::array<double, 3> center;
    double extent = 0;
    for (unsigned int axis = 0; axis < 3; ++axis) {
        center[axis] = (low[axis] + high[axis]) / 2;
        extent = std::max(extent, high[axis] - low[axis]);
    }
    double scale = extent > 0 ? 2 / extent : 1;

    FCGeometryHeader header{FC_GEOMETRY_MAGIC, static_cast<uint32_t>(meshes.size())};
    if (fwrite(&header, sizeof(header), 1, stdout) != 1) {
        return FC_MODEL_INVALID;
    }
    for (const auto &entry : meshes) {
        const aiMesh &mesh = *entry.mesh;
        std::vector<FCVertex> points(mesh.mNumVertices);
        std::vector<uint32_t> order;
        order.reserve(entry.header.indexCount);
        for (unsigned int f = 0; f < mesh.mNumFaces; ++f) {
            const aiFace &face = mesh.mFaces[f];
            if (face.mNumIndices != entry.header.corners) {
                return FC_MODEL_INVALID;
            }
            for (unsigned int j = 0; j < face.mNumIndices; ++j) {
                uint32_t index = face.mIndices[j];
                if (index >= mesh.mNumVertices) {
                    return FC_MODEL_INVALID;
                }
                order.push_back(index);
            }
        }
        for (unsigned int v = 0; v < mesh.mNumVertices; ++v) {
            for (unsigned int axis = 0; axis < 3; ++axis) {
                points[v].position[axis] = static_cast<float>((mesh.mVertices[v][axis] - center[axis]) * scale);
                float normal = mesh.HasNormals() ? mesh.mNormals[v][axis] : 0;
                points[v].normal[axis] = std::isfinite(normal) ? std::clamp(normal, -1.0f, 1.0f) : 0;
            }
        }
        if (fwrite(&entry.header, sizeof(entry.header), 1, stdout) != 1 ||
            fwrite(points.data(), sizeof(FCVertex), points.size(), stdout) != points.size() ||
            fwrite(order.data(), sizeof(uint32_t), order.size(), stdout) != order.size()) {
            return FC_MODEL_INVALID;
        }
    }
    return fflush(stdout) == 0 ? 0 : FC_MODEL_INVALID;
}
} // namespace

int main(int argc, char *argv[]) {
    if (argc != 3 || (strcmp(argv[2], "glb") && strcmp(argv[2], "obj") && strcmp(argv[2], "fbx"))) {
        return FC_MODEL_INVALID;
    }
#ifdef _WIN32
    _setmode(_fileno(stdout), _O_BINARY);
    std::ifstream input(argv[1], std::ios::binary | std::ios::ate);
    if (!input) {
        return FC_MODEL_UNREADABLE;
    }
    auto endPos = input.tellg();
    if (endPos <= 0) {
        return FC_MODEL_UNREADABLE;
    }
    uint64_t fileSize = static_cast<uint64_t>(endPos);
    if (fileSize > maxInput) {
        return FC_MODEL_TOO_LARGE;
    }
    std::vector<char> buffer(static_cast<size_t>(fileSize));
    input.seekg(0, std::ios::beg);
    if (!input.read(buffer.data(), static_cast<std::streamsize>(buffer.size()))) {
        return FC_MODEL_UNREADABLE;
    }
    const void *content = buffer.data();
    size_t length = buffer.size();
#else
    alarm(25);
    int fd = open(argv[1], O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        return FC_MODEL_UNREADABLE;
    }
    struct stat status {};
    if (fstat(fd, &status) || !S_ISREG(status.st_mode) || status.st_size <= 0) {
        return FC_MODEL_UNREADABLE;
    }
    if (static_cast<uint64_t>(status.st_size) > maxInput) {
        return FC_MODEL_TOO_LARGE;
    }
    size_t length = static_cast<size_t>(status.st_size);
    void *content = mmap(nullptr, length, PROT_READ, MAP_PRIVATE, fd, 0);
    close(fd);
    if (content == MAP_FAILED) {
        return FC_MODEL_UNREADABLE;
    }
#endif
    if (!isolate()) {
        return FC_MODEL_ISOLATION_FAILED;
    }

    try {
        Assimp::Importer importer;
        importer.SetPropertyBool(AI_CONFIG_IMPORT_FBX_READ_TEXTURES, false);
        importer.SetPropertyBool(AI_CONFIG_IMPORT_FBX_READ_CAMERAS, false);
        importer.SetPropertyBool(AI_CONFIG_IMPORT_FBX_READ_LIGHTS, false);
        importer.SetPropertyBool(AI_CONFIG_IMPORT_FBX_READ_ANIMATIONS, false);
        importer.SetPropertyBool(AI_CONFIG_IMPORT_FBX_READ_WEIGHTS, false);
        unsigned int flags = aiProcess_ValidateDataStructure | aiProcess_Triangulate | aiProcess_SortByPType |
                             aiProcess_GenSmoothNormals | aiProcess_PreTransformVertices;
        const aiScene *scene = importer.ReadFileFromMemory(content, length, flags, argv[2]);
        return scene ? writeGeometry(*scene) : FC_MODEL_INVALID;
    } catch (const std::bad_alloc &) {
        return FC_MODEL_TOO_LARGE;
    } catch (const std::exception &) {
        return FC_MODEL_INVALID;
    }
}
