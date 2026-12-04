#include <cstddef>
#include <cerrno>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <stdexcept>
#include <string>

#include <arpa/inet.h>
#include <sys/socket.h>

#include "rkllm.h"

namespace {

constexpr size_t max_request = 4096;
constexpr size_t max_reply = 128;

bool read_exact(int fd, void *data, size_t size)
{
    auto *bytes = static_cast<char *>(data);
    size_t received = 0;
    while (received < size) {
        const auto count = recv(fd, bytes + received, size - received, 0);
        if (count < 0 && errno == EINTR)
            continue;
        if (count == 0 && received == 0)
            return false;
        if (count <= 0)
            throw std::runtime_error("incomplete request");
        received += count;
    }
    return true;
}

bool read_text(int fd, std::string &text)
{
    uint32_t size;
    if (!read_exact(fd, &size, sizeof(size)))
        return false;
    size = ntohl(size);
    if (size == 0 || size > max_request)
        throw std::runtime_error("invalid request size");
    text.resize(size);
    if (!read_exact(fd, text.data(), size) || text.find('\0') != std::string::npos)
        throw std::runtime_error("invalid request text");
    return true;
}

void write_all(int fd, const void *data, size_t size)
{
    const auto *bytes = static_cast<const char *>(data);
    while (size) {
        const auto sent = send(fd, bytes, size, MSG_NOSIGNAL);
        if (sent < 0 && errno == EINTR)
            continue;
        if (sent <= 0)
            throw std::runtime_error("failed to send reply");
        bytes += sent;
        size -= sent;
    }
}

void write_text(int fd, const std::string &text)
{
    const uint32_t size = htonl(static_cast<uint32_t>(text.size()));
    write_all(fd, &size, sizeof(size));
    write_all(fd, text.data(), text.size());
}

void check(int status)
{
    if (status)
        throw std::runtime_error("RKLLM operation failed");
}

struct Language {
    LLMHandle handle{};
    ~Language() { if (handle) rkllm_destroy(handle); }
};

struct Reply {
    std::string text;
    bool failed = false;
};

int collect(RKLLMResult *result, void *data, LLMCallState state)
{
    auto &reply = *static_cast<Reply *>(data);
    if (state == RKLLM_RUN_ERROR)
        reply.failed = true;
    if (state == RKLLM_RUN_NORMAL && result && result->text) {
        const size_t bytes = strnlen(result->text, max_reply + 1);
        if (bytes > max_reply - reply.text.size())
            reply.failed = true;
        else if (!reply.failed)
            reply.text.append(result->text, bytes);
    }
    return 0;
}

void serve(int fd, const char *model)
{
    auto params = rkllm_createDefaultParam();
    params.model_path = model;
    params.max_context_len = 2048;
    params.max_new_tokens = 12;
    params.top_k = 1;
    params.skip_special_token = true;
    params.extend_param.base_domain_id = 1;
    RKLLMCallback callbacks{};
    callbacks.result_callback = collect;
    Language language;
    check(rkllm_init(&language.handle, &params, &callbacks));
    write_text(fd, "ready");

    std::string system, prompt, previous_system;
    while (read_text(fd, system)) {
        if (!read_text(fd, prompt))
            throw std::runtime_error("missing observation");
        if (system != previous_system) {
            if (!previous_system.empty())
                check(rkllm_clear_kv_cache(language.handle, 0, nullptr, nullptr));
            const auto prefix = "<|im_start|>system\n" + system + "<|im_end|>\n";
            check(rkllm_set_chat_template(language.handle, prefix.c_str(), "<|im_start|>user\n",
                                         "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"));
            previous_system = system;
        }

        RKLLMInput input{};
        input.role = "user";
        input.input_type = RKLLM_INPUT_PROMPT;
        input.prompt_input = prompt.c_str();
        RKLLMInferParam mode{};
        mode.mode = RKLLM_INFER_GENERATE;
        Reply reply;
        check(rkllm_run(language.handle, &input, &mode, &reply));
        // Retain only the static system prefix. One caption must not bias the next.
        check(rkllm_clear_kv_cache(language.handle, 1, nullptr, nullptr));
        if (reply.failed)
            throw std::runtime_error("inference did not produce a bounded response");
        write_text(fd, reply.text);
    }
}

} // namespace

int main(int argc, char **argv)
{
    if (argc != 3)
        return 2;
    char *end = nullptr;
    const auto socket = std::strtol(argv[2], &end, 10);
    if (!*argv[2] || *end || socket < 3 || socket > INT32_MAX)
        return 2;
    try {
        serve(static_cast<int>(socket), argv[1]);
    } catch (const std::exception &) {
        return 1;
    }
    return 0;
}
