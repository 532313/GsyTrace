#include "decoder.h"

#include <algorithm>
#include <cmath>
#include <stdexcept>

namespace pose {
namespace {

struct Candidate {
    std::array<float, 4> box;
    float score;
    size_t head;
    int cell, anchor;
};

float sigmoid(float value)
{
    return 1.f / (1.f + std::exp(-std::clamp(value, -60.f, 60.f)));
}

float distance(const TensorView &boxes, int first_bin, int cell)
{
    float peak = boxes.at(first_bin, cell);
    for (int i = 1; i < 16; ++i)
        peak = std::max(peak, boxes.at(first_bin + i, cell));
    float sum = 0, weighted = 0;
    for (int i = 0; i < 16; ++i) {
        float weight = std::exp(boxes.at(first_bin + i, cell) - peak);
        sum += weight;
        weighted += i * weight;
    }
    return weighted / sum;
}

float iou(const Candidate &a, const Candidate &b)
{
    const auto &aa = a.box;
    const auto &bb = b.box;
    float width = std::max(0.f, std::min(aa[2], bb[2]) - std::max(aa[0], bb[0]));
    float height = std::max(0.f, std::min(aa[3], bb[3]) - std::max(aa[1], bb[1]));
    float overlap = width * height;
    float area = (aa[2] - aa[0]) * (aa[3] - aa[1]) + (bb[2] - bb[0]) * (bb[3] - bb[1]);
    return overlap / std::max(area - overlap, 1e-9f);
}

float normalized(float value, int pad, int size)
{
    if (!std::isfinite(value))
        throw std::runtime_error("nonfinite pose coordinate");
    return std::clamp((value - pad) / size, 0.f, 1.f);
}

bool scores_are_logits(const TensorView &scores)
{
    for (int cell = 0; cell < scores.grid * scores.grid; ++cell) {
        const float score = scores.at(0, cell);
        if (score < 0.f || score > 1.f)
            return true;
    }
    return false;
}

}

Letterbox::Letterbox(int w, int h, bool raw_heads)
{
    if (w < 1 || h < 1)
        throw std::invalid_argument("invalid image dimensions");
    const double ratio = double(side) / std::max(w, h);
    // Match EdgeFallKit's nearest dimensions and retain the legacy integer fit.
    width = std::clamp(raw_heads ? int(std::nearbyint(w * ratio)) : int(w * ratio), 1, side);
    height = std::clamp(raw_heads ? int(std::nearbyint(h * ratio)) : int(h * ratio), 1, side);
    left = (side - width) / 2;
    top = (side - height) / 2;
}

float TensorView::at(int channel, int cell) const
{
    return channel_last ? data[cell * channels + channel] : data[channel * grid * grid + cell];
}

std::vector<Person> decode(const std::array<Head, grids.size()> &heads,
                           const float *legacy_points, const Letterbox &box)
{
    std::vector<Candidate> candidates;
    const float threshold = legacy_points ? 0.25f : 0.35f;
    int offset = 0;
    for (size_t level = 0; level < heads.size(); ++level) {
        const auto &head = heads[level];
        const int grid = grids[level], count = grid * grid, stride = side / grid;
        const bool logits = legacy_points || scores_are_logits(head.scores);
        for (int cell = 0; cell < count; ++cell) {
            const float value = head.scores.at(0, cell);
            if (!std::isfinite(value))
                throw std::runtime_error("nonfinite pose score");
            const float score = logits ? sigmoid(value) : value;
            if (score < threshold)
                continue;
            const float x = cell % grid + 0.5f, y = cell / grid + 0.5f;
            Candidate candidate{{(x - distance(head.boxes, 0, cell)) * stride,
                                 (y - distance(head.boxes, 16, cell)) * stride,
                                 (x + distance(head.boxes, 32, cell)) * stride,
                                 (y + distance(head.boxes, 48, cell)) * stride},
                                score, level, cell, offset + cell};
            if (!std::all_of(candidate.box.begin(), candidate.box.end(),
                             [](float coordinate) { return std::isfinite(coordinate); }))
                throw std::runtime_error("nonfinite pose box");
            candidates.push_back(candidate);
        }
        offset += count;
    }

    std::stable_sort(candidates.begin(), candidates.end(),
                     [](const Candidate &a, const Candidate &b) { return a.score > b.score; });
    std::vector<Candidate> kept;
    std::vector<Person> people;
    for (const auto &c : candidates) {
        if (std::any_of(kept.begin(), kept.end(), [&](const Candidate &k) { return iou(c, k) > 0.45f; }))
            continue;
        const std::array<float, 4> bbox{normalized(c.box[0], box.left, box.width),
                                        normalized(c.box[1], box.top, box.height),
                                        normalized(c.box[2], box.left, box.width),
                                        normalized(c.box[3], box.top, box.height)};
        // Padding has no corresponding position in the source image.
        if (!legacy_points && (bbox[0] >= bbox[2] || bbox[1] >= bbox[3]))
            continue;
        kept.push_back(c);
        Person person{bbox, c.score, {}};
        for (int k = 0; k < joints; ++k) {
            float x, y, confidence;
            if (legacy_points) {
                const float *values = legacy_points + (3 * k) * anchors + c.anchor;
                x = values[0];
                y = values[anchors];
                confidence = values[2 * anchors];
            } else {
                const int grid = grids[c.head], stride = side / grid;
                const auto &points = heads[c.head].keypoints;
                // EdgeFallKit PR #3 uses the grid index with no half-cell shift.
                x = (points.at(3 * k, c.cell) * 2.f + c.cell % grid) * stride;
                y = (points.at(3 * k + 1, c.cell) * 2.f + c.cell / grid) * stride;
                confidence = points.at(3 * k + 2, c.cell);
            }
            if (!std::isfinite(confidence))
                throw std::runtime_error("nonfinite keypoint confidence");
            person.keypoints[k] = {normalized(x, box.left, box.width),
                                   normalized(y, box.top, box.height),
                                   legacy_points ? std::clamp(confidence, 0.f, 1.f) : sigmoid(confidence)};
        }
        people.push_back(person);
    }
    return people;
}

}
