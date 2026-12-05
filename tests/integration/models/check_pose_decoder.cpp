#include "decoder.h"

#include <cmath>
#include <iostream>
#include <stdexcept>

namespace {

void expect(bool passed, const char *message)
{
    if (!passed) throw std::runtime_error(message);
}

bool near(float actual, float expected)
{
    return std::abs(actual - expected) < 1e-5f;
}

struct Tensor {
    std::vector<float> values;
    int grid, channels;
    bool last;

    Tensor(int spatial, int count, bool channel_last, float fill)
        : values(spatial * spatial * count, fill), grid(spatial), channels(count), last(channel_last) {}

    float &at(int c, int i) { return values[last ? i * channels + c : c * grid * grid + i]; }
    pose::TensorView view() const { return {values.data(), grid, channels, last}; }
};

struct Head {
    Tensor boxes, scores, keypoints;

    Head(int grid, bool channel_last, float background)
        : boxes(grid, 64, channel_last, -100.f), scores(grid, 1, channel_last, background),
          keypoints(grid, 51, channel_last, 0.25f) {}

    void candidate(int cell, float score)
    {
        scores.at(0, cell) = score;
        for (int side = 0; side < 4; ++side) boxes.at(side * 16 + 2, cell) = 0.f;
        for (int k = 0; k < pose::joints; ++k) keypoints.at(3 * k + 2, cell) = 0.f;
    }

    pose::Head view() const { return {boxes.view(), scores.view(), keypoints.view()}; }
};

void test_raw_heads(bool channel_last)
{
    Head fine(80, channel_last, 0.f), medium(40, !channel_last, -20.f), coarse(20, channel_last, 0.f);
    const int fine_cell = 30 * 80 + 32;
    fine.candidate(fine_cell, 0.9f);
    fine.candidate(fine_cell + 1, 0.7f);
    fine.candidate(5, 0.99f);  // outside the source image, entirely in the padding
    medium.candidate(24 * 40 + 36, 1.f);
    coarse.candidate(10 * 20 + 2, 0.34f);
    const pose::Letterbox box(640, 360, true);
    const auto people = pose::decode({fine.view(), medium.view(), coarse.view()}, nullptr, box);
    expect(people.size() == 2, "probability threshold, padding discard, and NMS");
    const auto &first = people[0];
    expect(near(first.score, 0.9f), "class probability must not receive sigmoid twice");
    expect(near(first.bbox[0], 244.f / 640) && near(first.bbox[2], 276.f / 640)
           && near(first.bbox[1], 88.f / 360) && near(first.bbox[3], 120.f / 360),
           "DFL corners must be mapped back to unpadded source axes");
    const auto &point = first.keypoints[0];
    expect(near(point[0], 260.f / 640) && near(point[1], 104.f / 360) && near(point[2], 0.5f),
           "raw offset 0.25 must land at the anchor centre (EdgeFallKit PR #3)");
    expect(near(people[1].score, 1.f / (1.f + std::exp(-1.f))), "class logits are converted to probability");
    expect(near(people[1].keypoints[0][0], 584.f / 640), "stride 16 point decoding");
}

void test_legacy_combined_heads()
{
    Head fine(80, false, -20.f), medium(40, false, -20.f), coarse(20, false, -20.f);
    const int cell = 10 * 20 + 10, offset = 80 * 80 + 40 * 40 + cell;
    coarse.candidate(cell, 0.f);
    std::vector<float> points(pose::joints * 3 * pose::anchors);
    points[offset] = 200.f;
    points[pose::anchors + offset] = 250.f;
    points[2 * pose::anchors + offset] = 0.75f;
    const auto people = pose::decode({fine.view(), medium.view(), coarse.view()}, points.data(),
                                     pose::Letterbox(640, 360));
    expect(people.size() == 1 && near(people[0].score, 0.5f), "legacy class activation and anchor order");
    const auto &point = people[0].keypoints[0];
    expect(near(point[0], 200.f / 640) && near(point[1], 110.f / 360) && near(point[2], 0.75f),
           "legacy decoded keypoints keep their position and confidence");
}

}

int main()
{
    test_raw_heads(false);
    test_raw_heads(true);
    test_legacy_combined_heads();
    expect(pose::Letterbox(641, 320, true).height == 320 && pose::Letterbox(641, 320).height == 319,
           "raw heads round letterbox dimensions without changing legacy preprocessing");
    std::cout << "PASS YOLO11n raw pose decoder and legacy keypoints\n";
}
