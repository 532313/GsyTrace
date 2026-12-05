#include "model.h"

#include <algorithm>
#include <initializer_list>
#include <ostream>
#include <stdexcept>
#include <string>
#include <utility>

namespace pose {
namespace {

void check(int result, const char *operation)
{
    if (result != RKNN_SUCC)
        throw std::runtime_error(std::string(operation) + " failed: " + std::to_string(result));
}

rknn_tensor_attr attributes(rknn_context ctx, rknn_query_cmd query, unsigned index)
{
    rknn_tensor_attr attr{};
    attr.index = index;
    check(rknn_query(ctx, query, &attr, sizeof(attr)), "rknn_query tensor");
    return attr;
}

bool shape(const rknn_tensor_attr &attr, std::initializer_list<unsigned> dims)
{
    return attr.n_dims == dims.size() && std::equal(dims.begin(), dims.end(), attr.dims);
}

struct Outputs {
    rknn_context ctx;
    std::array<rknn_output, output_count> tensors{};

    explicit Outputs(rknn_context context) : ctx(context)
    {
        for (unsigned i = 0; i < output_count; ++i) {
            tensors[i].index = i;
            tensors[i].want_float = 1;
        }
        check(rknn_outputs_get(ctx, output_count, tensors.data(), nullptr), "rknn_outputs_get");
    }

    ~Outputs() { rknn_outputs_release(ctx, output_count, tensors.data()); }

    const float *get(int index, size_t elements) const
    {
        const auto &tensor = tensors[index];
        if (!tensor.buf || tensor.size < elements * sizeof(float))
            throw std::runtime_error("truncated RKNN pose output");
        return static_cast<const float *>(tensor.buf);
    }
};

}

Model::~Model() { if (context) rknn_destroy(context); }

void Model::load(const char *path)
{
    check(rknn_init(&context, const_cast<char *>(path), 0, 0, nullptr), "rknn_init");
    rknn_input_output_num io{};
    check(rknn_query(context, RKNN_QUERY_IN_OUT_NUM, &io, sizeof(io)), "rknn_query I/O");
    if (io.n_input != 1 || io.n_output != output_count)
        throw std::runtime_error("expected one image and nine raw YOLO11n-Pose outputs");
    const auto input = attributes(context, RKNN_QUERY_INPUT_ATTR, 0);
    if (!shape(input, {1, side, side, 3}) && !shape(input, {1, 3, side, side}))
        throw std::runtime_error("unexpected RKNN pose input dimensions");

    for (unsigned i = 0; i < output_count; ++i) {
        const auto attr = attributes(context, RKNN_QUERY_OUTPUT_ATTR, i);
        for (unsigned level = 0; level < grids.size(); ++level) {
            const unsigned grid = grids[level];
            auto &head = head_indices[level];
            for (auto [channels, slot] : {std::pair{64U, &head.boxes}, std::pair{1U, &head.scores},
                                          std::pair{51U, &head.keypoints}}) {
                const bool channel_last = shape(attr, {1, grid, grid, channels});
                if (!channel_last && !shape(attr, {1, channels, grid, grid}))
                    continue;
                if (*slot >= 0)
                    throw std::runtime_error("duplicate RKNN pose output dimensions");
                *slot = i;
                output_channel_last[i] = channel_last;
            }
        }
    }
    if (std::any_of(head_indices.begin(), head_indices.end(), [](const HeadIndices &indices) {
            return indices.boxes < 0 || indices.scores < 0 || indices.keypoints < 0;
        }))
        throw std::runtime_error("expected RKNN raw pose heads with 64/1/51 channels at 80/40/20 grids");
}

void Model::infer(uint8_t *rgb, const Letterbox &box, std::ostream &stream)
{
    rknn_input input{};
    input.buf = rgb;
    input.type = RKNN_TENSOR_UINT8;
    input.fmt = RKNN_TENSOR_NHWC;
    input.size = side * side * 3;
    check(rknn_inputs_set(context, 1, &input), "rknn_inputs_set");
    check(rknn_run(context, nullptr), "rknn_run");
    Outputs out(context);

    std::array<Head, grids.size()> heads{};
    for (unsigned level = 0; level < grids.size(); ++level) {
        const int grid = grids[level], cells = grid * grid;
        const auto &indices = head_indices[level];
        const auto view = [&](int index, int channels) -> TensorView {
            return {out.get(index, cells * channels), grid, channels, output_channel_last[index]};
        };
        heads[level] = {view(indices.boxes, 64), view(indices.scores, 1), view(indices.keypoints, 51)};
    }
    const auto people = decode(heads, box);
    stream << '[';
    for (size_t n = 0; n < people.size(); ++n) {
        const auto &person = people[n];
        if (n) stream << ',';
        stream << "{\"score\":" << person.score << ",\"bbox\":["
               << person.bbox[0] << ',' << person.bbox[1] << ',' << person.bbox[2] << ',' << person.bbox[3]
               << "],\"keypoints\":[";
        for (int k = 0; k < joints; ++k) {
            if (k) stream << ',';
            const auto &point = person.keypoints[k];
            stream << '[' << point[0] << ',' << point[1] << ',' << point[2] << ']';
        }
        stream << "]}";
    }
    stream << ']';
}

}
