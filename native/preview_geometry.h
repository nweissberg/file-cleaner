#pragma once

#include <stdint.h>

// Private little-endian wire format. Both supported macOS architectures are little-endian.
#define FC_GEOMETRY_MAGIC 0x314d4346
#define FC_MAX_MESHES 12000
#define FC_MAX_VERTICES 1500000
#define FC_MAX_INDICES 3000000

typedef struct {
    uint32_t magic, meshCount;
} FCGeometryHeader;

typedef struct {
    uint32_t corners, vertexCount, indexCount;
    float red, green, blue;
} FCMeshHeader;

typedef struct {
    float position[3], normal[3];
} FCVertex;

enum {
    FC_MODEL_UNREADABLE = 20,
    FC_MODEL_TOO_LARGE,
    FC_MODEL_INVALID,
    FC_MODEL_ISOLATION_FAILED
};
