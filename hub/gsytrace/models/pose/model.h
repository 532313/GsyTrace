#pragma once

#include "decoder.h"
#include "rknn_api.h"
#include <cstdint>
#include <iosfwd>

namespace pose {

class Model {
public:
    Model() = default;
    Model(const Model&) = delete;
    Model& operator=(const Model&) = delete;
    ~Model();
    void load(const char *path);
    void infer(uint8_t *rgb, const Letterbox &box, std::ostream &people);
    bool raw_heads() const { return output_count == 9; }
private:
    struct HeadIndices { int boxes = -1, scores = -1, keypoints = -1; };
    rknn_context context{};
    unsigned output_count{};
    std::array<HeadIndices, grids.size()> head_indices{};
    std::array<bool, 9> output_channel_last{};
};

}
