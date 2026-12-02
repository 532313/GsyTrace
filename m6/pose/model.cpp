#include "model.h"

#include <algorithm>
#include <array>
#include <cmath>
#include <initializer_list>
#include <ostream>
#include <stdexcept>
#include <string>
#include <vector>

namespace pose {
namespace {
constexpr int joints = 17, anchors = 8400;
constexpr int grids[] = {80, 40, 20};
struct Candidate {
    int anchor;
    float score, x1, y1, x2, y2;
};

void check(int result, const char *operation)
{
    if (result != RKNN_SUCC)
        throw std::runtime_error(std::string(operation) + " failed: " + std::to_string(result));
}

void shape(rknn_context ctx, rknn_query_cmd cmd, unsigned index,
           rknn_tensor_format format, std::initializer_list<unsigned> dims)
{
    rknn_tensor_attr attr{};
    attr.index = index;
    check(rknn_query(ctx, cmd, &attr, sizeof(attr)), "rknn_query tensor");
    if (attr.fmt != format || attr.n_dims != dims.size() ||
        !std::equal(dims.begin(), dims.end(), attr.dims))
        throw std::runtime_error("unexpected RKNN tensor shape: " + std::string(attr.name));
}

struct Outputs {
    rknn_context ctx;
    std::array<rknn_output,4> tensors{};
    explicit Outputs(rknn_context context) : ctx(context) {
        for (unsigned i = 0; i < tensors.size(); ++i) {
            tensors[i].index = i;
            tensors[i].want_float = 1;
        }
        check(rknn_outputs_get(ctx, tensors.size(), tensors.data(), nullptr), "rknn_outputs_get");
    }
    ~Outputs() { rknn_outputs_release(ctx, tensors.size(), tensors.data()); }
    const float *get(int i) const { return static_cast<const float *>(tensors[i].buf); }
};

// Each side is encoded as a 16-bin distribution, in channel-major order.
float distance(const float *logits, int plane)
{
    float peak = logits[0];
    for (int i = 1; i < 16; ++i)
        peak = std::max(peak, logits[i*plane]);
    float sum = 0, weighted = 0;
    for (int i = 0; i < 16; ++i) {
        float p = std::exp(logits[i*plane] - peak);
        sum += p;
        weighted += i*p;
    }
    return weighted / sum;
}

float iou(const Candidate &a, const Candidate &b)
{
    float w = std::max(0.f, std::min(a.x2,b.x2) - std::max(a.x1,b.x1));
    float h = std::max(0.f, std::min(a.y2,b.y2) - std::max(a.y1,b.y1));
    float area = (a.x2-a.x1)*(a.y2-a.y1) + (b.x2-b.x1)*(b.y2-b.y1);
    return w*h / (area-w*h);
}

std::vector<Candidate> people(const Outputs &out)
{
    std::vector<Candidate> candidates;
    int offset = 0;
    for (int head = 0; head < 3; ++head) {
        int grid = grids[head], plane = grid*grid, stride = side/grid;
        auto logits = out.get(head);
        for (int i = 0; i < plane; ++i) {
            float score = 1.f / (1.f + std::exp(-logits[64*plane+i]));
            if (score < 0.25f)
                continue;
            float x = i%grid + 0.5f, y = i/grid + 0.5f;
            const float *anchor = logits+i;
            candidates.push_back({offset+i, score,
                (x-distance(anchor,plane))*stride, (y-distance(anchor+16*plane,plane))*stride,
                (x+distance(anchor+32*plane,plane))*stride, (y+distance(anchor+48*plane,plane))*stride});
        }
        offset += plane;
    }
    std::stable_sort(candidates.begin(), candidates.end(),
                     [](const Candidate &a,const Candidate &b) { return a.score>b.score; });
    std::vector<Candidate> kept;
    for (const auto &c : candidates) {
        if (std::none_of(kept.begin(), kept.end(),
                         [&](const Candidate &k) { return iou(c,k)>0.45f; }))
            kept.push_back(c);
    }
    return kept;
}
}

Letterbox::Letterbox(int w, int h)
{
    double ratio = double(side) / std::max(w,h);
    width = std::clamp(int(w*ratio), 1, side);
    height = std::clamp(int(h*ratio), 1, side);
    left = (side-width)/2;
    top = (side-height)/2;
}

Model::~Model() { if (context) rknn_destroy(context); }

void Model::load(const char *path)
{
    check(rknn_init(&context, const_cast<char *>(path), 0, 0, nullptr), "rknn_init");
    rknn_input_output_num io{};
    check(rknn_query(context, RKNN_QUERY_IN_OUT_NUM, &io, sizeof(io)), "rknn_query I/O");
    if (io.n_input != 1 || io.n_output != 4)
        throw std::runtime_error("expected one image and four YOLOv8 pose outputs");
    shape(context, RKNN_QUERY_INPUT_ATTR, 0, RKNN_TENSOR_NHWC, {1,side,side,3});
    for (unsigned head=0; head<3; ++head) {
        unsigned size = grids[head];
        shape(context, RKNN_QUERY_OUTPUT_ATTR, head, RKNN_TENSOR_NCHW, {1,65,size,size});
    }
    shape(context, RKNN_QUERY_OUTPUT_ATTR, 3, RKNN_TENSOR_NCHW, {1,17,3,anchors});
}

void Model::infer(uint8_t *rgb, const Letterbox &box, std::ostream &stream)
{
    rknn_input input{};
    input.buf = rgb;
    input.type = RKNN_TENSOR_UINT8;
    input.fmt = RKNN_TENSOR_NHWC;
    input.size = side*side*3;
    check(rknn_inputs_set(context,1,&input), "rknn_inputs_set");
    check(rknn_run(context,nullptr), "rknn_run");
    Outputs out(context);
    const float *points = out.get(3);
    auto detections = people(out);
    stream << '[';
    for (size_t n = 0; n < detections.size(); ++n) {
        const Candidate &c = detections[n];
        if (n) stream << ',';
        stream << "{\"score\":" << c.score << ",\"keypoints\":[";
        for (int k = 0; k < joints; ++k) {
            const float *p = points + (3*k)*anchors + c.anchor;
            float x = (p[0] - box.left)/box.width;
            float y = (p[anchors] - box.top)/box.height;
            float confidence = p[2*anchors];
            if (!std::isfinite(x) || !std::isfinite(y) || !std::isfinite(confidence))
                throw std::runtime_error("nonfinite pose output");
            if (k) stream << ',';
            stream << '[' << std::clamp(x,0.f,1.f) << ',' << std::clamp(y,0.f,1.f)
                   << ',' << std::clamp(confidence,0.f,1.f) << ']';
        }
        stream << "]}";
    }
    stream << ']';
}
}
