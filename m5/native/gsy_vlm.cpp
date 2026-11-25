// GsyTrace single-frame caption entry point for the Rockchip C APIs.
#include <opencv2/imgcodecs.hpp>
#include <opencv2/imgproc.hpp>
#include <QJsonDocument>
#include <QJsonObject>

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>

#include "rkllm.h"
#include "rknn_api.h"

namespace {
constexpr int image_size = 448;

void check(int result, const char *operation)
{
    if (result != 0)
        throw std::runtime_error(std::string(operation) + ": " + std::to_string(result));
}

struct Encoder {
    rknn_context handle{};
    ~Encoder() { if (handle) rknn_destroy(handle); }
};

struct Output {
    rknn_context handle;
    std::vector<rknn_output> tensors;
    bool ready = false;
    ~Output()
    {
        if (ready)
            rknn_outputs_release(handle, tensors.size(), tensors.data());
    }
};

struct EncodedImage {
    uint32_t tokens;
    std::vector<float> values;
};

EncodedImage encode(const char *model, const char *image)
{
    const auto source = cv::imread(image, cv::IMREAD_COLOR);
    if (source.empty() || source.rows > 4096 || source.cols > 4096)
        throw std::runtime_error("expected a decodable image up to 4096 by 4096");
    const int side = std::max(source.cols, source.rows);
    cv::Mat square(side, side, CV_8UC3, cv::Scalar(128, 128, 128));
    source.copyTo(square(cv::Rect((side - source.cols) / 2, (side - source.rows) / 2,
                                 source.cols, source.rows)));
    cv::Mat resized, rgb;
    cv::resize(square, resized, {image_size, image_size});
    cv::cvtColor(resized, rgb, cv::COLOR_BGR2RGB);

    Encoder encoder;
    check(rknn_init(&encoder.handle, const_cast<char *>(model), 0, 0, nullptr), "rknn_init");
    check(rknn_set_core_mask(encoder.handle, RKNN_NPU_CORE_AUTO), "rknn_set_core_mask");
    rknn_input_output_num io{};
    rknn_tensor_attr input{}, output{};
    check(rknn_query(encoder.handle, RKNN_QUERY_IN_OUT_NUM, &io, sizeof(io)), "query I/O");
    if (io.n_input != 1 || io.n_output == 0 || io.n_output > 8)
        throw std::runtime_error("unexpected image encoder I/O");
    check(rknn_query(encoder.handle, RKNN_QUERY_INPUT_ATTR, &input, sizeof(input)), "query input");
    check(rknn_query(encoder.handle, RKNN_QUERY_OUTPUT_ATTR, &output, sizeof(output)), "query output");
    if (input.n_dims != 4 || input.n_elems != image_size * image_size * 3 ||
        output.n_dims < 2 || output.n_elems == 0 || output.n_elems > 2 * 1024 * 1024)
        throw std::runtime_error("unexpected tensor sizes");
    const auto channels = output.dims[output.n_dims - 1];
    if (channels == 0 || output.n_elems % channels != 0)
        throw std::runtime_error("invalid embedding width");
    const auto tokens = output.n_elems / channels;

    rknn_input image_input{};
    image_input.buf = rgb.data;
    image_input.size = image_size * image_size * 3;
    image_input.type = RKNN_TENSOR_UINT8;
    image_input.fmt = RKNN_TENSOR_NHWC;
    check(rknn_inputs_set(encoder.handle, 1, &image_input), "rknn_inputs_set");
    check(rknn_run(encoder.handle, nullptr), "rknn_run");

    Output result{encoder.handle, std::vector<rknn_output>(io.n_output)};
    for (uint32_t i = 0; i < io.n_output; ++i) {
        result.tensors[i].index = i;
        result.tensors[i].want_float = 1;
    }
    check(rknn_outputs_get(encoder.handle, io.n_output, result.tensors.data(), nullptr), "rknn_outputs_get");
    result.ready = true;
    EncodedImage encoded{tokens, std::vector<float>(size_t(output.n_elems) * io.n_output)};
    for (uint32_t layer = 0; layer < io.n_output; ++layer) {
        const auto &tensor = result.tensors[layer];
        if (!tensor.buf || tensor.size != output.n_elems * sizeof(float))
            throw std::runtime_error("unexpected embedding tensor size");
        const auto *values = static_cast<const float *>(tensor.buf);
        // Keep the same token-major layout expected by Rockchip's multimodal interface.
        for (uint32_t i = 0; i < tokens; ++i)
            std::copy_n(values + size_t(i) * channels, channels,
                        encoded.values.data() + (size_t(i) * io.n_output + layer) * channels);
    }
    return encoded;
}

struct Language {
    LLMHandle handle{};
    ~Language() { if (handle) rkllm_destroy(handle); }
};

struct Reply {
    std::string text;
    bool failed = false;
};

int collect(RKLLMResult *result, void *userdata, LLMCallState state)
{
    auto &reply = *static_cast<Reply *>(userdata);
    if (state == RKLLM_RUN_ERROR)
        reply.failed = true;
    if (state == RKLLM_RUN_NORMAL && result && result->text)
        reply.text += result->text;
    return 0;
}

std::string describe(const char *model, EncodedImage &encoded, const std::string &question)
{
    auto params = rkllm_createDefaultParam();
    params.model_path = model;
    params.max_context_len = 2048;
    params.max_new_tokens = 64;
    params.top_k = 1;
    params.skip_special_token = true;
    params.extend_param.base_domain_id = 1;
    RKLLMCallback callbacks{};
    callbacks.result_callback = collect;
    Language language;
    check(rkllm_init(&language.handle, &params, &callbacks), "rkllm_init");
    check(rkllm_set_chat_template(language.handle,
                                  "<|im_start|>system\nDescribe visible details concisely.<|im_end|>\n",
                                  "<|im_start|>user\n",
                                  "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"),
          "rkllm_set_chat_template");
    std::string prompt = "<image>" + question;
    RKLLMInput input{};
    input.role = "user";
    input.input_type = RKLLM_INPUT_MULTIMODAL;
    auto &multimodal = input.multimodal_input;
    multimodal.prompt = prompt.data();
    auto &image = multimodal.image;
    image.image_embed = encoded.values.data();
    image.n_image_tokens = encoded.tokens;
    image.n_image = 1;
    image.image_start = "<|vision_start|>";
    image.image_end = "<|vision_end|>";
    image.image_content = "<|image_pad|>";
    image.image_height = image_size;
    image.image_width = image_size;
    RKLLMInferParam inference{};
    inference.mode = RKLLM_INFER_GENERATE;
    Reply reply;
    check(rkllm_run(language.handle, &input, &inference, &reply), "rkllm_run");
    if (reply.failed || reply.text.empty())
        throw std::runtime_error("language model returned no caption");
    return reply.text;
}
} // namespace

int main(int argc, char **argv)
{
    if (argc != 4) {
        std::cerr << "Usage: gsytrace-vlm VISION LANGUAGE PNG (prompt on stdin)\n";
        return 2;
    }
    try {
        std::string prompt;
        if (!std::getline(std::cin, prompt) || prompt.empty() || prompt.size() > 4000)
            throw std::runtime_error("expected one short prompt on stdin");
        auto encoded = encode(argv[1], argv[3]);
        const auto text = QString::fromStdString(describe(argv[2], encoded, prompt));
        const QJsonDocument reply(QJsonObject{{"text", text}});
        std::cout << reply.toJson(QJsonDocument::Compact).constData() << '\n';
    } catch (const std::exception &error) {
        std::cerr << "gsytrace-vlm: " << error.what() << '\n';
        return 1;
    }
}
