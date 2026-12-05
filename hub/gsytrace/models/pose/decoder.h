#pragma once

#include <array>
#include <vector>

namespace pose {

constexpr int side = 640;
constexpr int joints = 17;
constexpr std::array<int, 3> grids{80, 40, 20};
constexpr int anchors = 8400;

struct Letterbox {
    int width, height, left, top;
    Letterbox(int source_width, int source_height, bool raw_heads = false);
};

struct TensorView {
    const float *data;
    int grid, channels;
    bool channel_last;
    float at(int channel, int cell) const;
};

struct Head {
    TensorView boxes, scores, keypoints;
};

struct Person {
    std::array<float, 4> bbox;
    float score;
    std::array<std::array<float, 3>, joints> keypoints;
};

std::vector<Person> decode(const std::array<Head, grids.size()> &heads,
                           const float *legacy_points, const Letterbox &box);

}
