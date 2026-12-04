#include "catalog.h"

#include <json-c/json.h>
#include <websocketpp/client.hpp>
#include <websocketpp/config/asio_no_tls_client.hpp>

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <iostream>
#include <limits>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>

namespace {
using Client = websocketpp::client<websocketpp::config::asio_client>;
using Handle = websocketpp::connection_hdl;
using Error = websocketpp::lib::error_code;
using Json = std::unique_ptr<json_object, decltype(&json_object_put)>;

constexpr std::size_t offset_size = 8;
constexpr std::size_t chunk_size = 64 * 1024;
constexpr long reply_timeout_ms = 20000;

class File {
public:
    explicit File(int fd = -1) : fd_(fd) {}
    ~File()
    {
        if (fd_ != -1)
            close(fd_);
    }

    File(const File &) = delete;
    File &operator=(const File &) = delete;

    int get() const { return fd_; }

private:
    int fd_;
};

bool valid_device(const std::string &device)
{
    return !device.empty() && device.size() <= 32 && device.front() != '-'
        && device.find_first_not_of("abcdefghijklmnopqrstuvwxyz0123456789-")
               == std::string::npos;
}

Json parse_message(const std::string &text)
{
    std::unique_ptr<json_tokener, decltype(&json_tokener_free)>
        parser(json_tokener_new(), json_tokener_free);
    if (!parser)
        throw std::runtime_error("cannot allocate JSON parser");

    json_tokener_set_flags(parser.get(), JSON_TOKENER_STRICT);
    Json message(json_tokener_parse_ex(parser.get(), text.c_str(),
                                       static_cast<int>(text.size()) + 1),
                 json_object_put);
    if (json_tokener_get_error(parser.get()) != json_tokener_success
        || json_tokener_get_parse_end(parser.get()) != text.size()
        || !json_object_is_type(message.get(), json_type_object))
        throw std::runtime_error("invalid control JSON");
    return message;
}

std::string read_string(json_object *object, const char *key)
{
    json_object *value = nullptr;
    if (!json_object_object_get_ex(object, key, &value)
        || !json_object_is_type(value, json_type_string))
        throw std::runtime_error(std::string("invalid ") + key);

    return std::string(json_object_get_string(value), json_object_get_string_len(value));
}

std::uint64_t read_number(json_object *object, const char *key)
{
    json_object *value = nullptr;
    if (!json_object_object_get_ex(object, key, &value)
        || !json_object_is_type(value, json_type_int)
        || json_object_get_int64(value) < 0)
        throw std::runtime_error(std::string("invalid ") + key);

    return json_object_get_uint64(value);
}

void add(json_object *object, const char *key, json_object *value)
{
    Json field(value, json_object_put);
    if (!field || json_object_object_add(object, key, field.get()) != 0)
        throw std::runtime_error("cannot build JSON field");
    field.release();
}

struct Request {
    std::string id;
    std::string session_id;
    std::string track;
    std::uint64_t seq;
    std::uint64_t offset;
    std::uint64_t size;
    std::string sha256;
};

Request parse_request(json_object *object)
{
    Request request{
        read_string(object, "id"),
        read_string(object, "session_id"),
        read_string(object, "track"),
        read_number(object, "seq"),
        read_number(object, "offset"),
        read_number(object, "bytes"),
        read_string(object, "sha256")
    };
    if (!is_catalog_uuid(request.session_id)
        || (request.track != "video" && request.track != "audio")
        || request.seq > std::numeric_limits<std::uint32_t>::max()
        || request.size == 0
        || request.size > static_cast<std::uint64_t>(std::numeric_limits<off_t>::max())
        || request.offset > request.size
        || request.sha256.size() != 64
        || request.sha256.find_first_not_of("0123456789abcdef") != std::string::npos
        || request.id != request.session_id + ":" + request.track + ":"
                         + std::to_string(request.seq))
        throw std::runtime_error("invalid original request");
    return request;
}

class OriginalSender {
public:
    OriginalSender(const std::string &device, const std::string &root)
        : device_(device), root_(root)
    {
        client_.clear_access_channels(websocketpp::log::alevel::all);
        client_.init_asio();
        client_.set_max_message_size(4096);
        client_.set_open_handshake_timeout(8000);
        client_.set_close_handshake_timeout(2000);

        client_.set_open_handler([this](Handle handle) {
            try {
                send_text(handle, "{\"v\":1,\"type\":\"hello\",\"device_id\":\""
                                  + device_ + "\"}");
            } catch (const std::exception &error) {
                fail(error.what());
            }
        });
        client_.set_message_handler([this](Handle handle, Client::message_ptr message) {
            if (phase_ == Phase::closing)
                return;
            try {
                on_message(handle, message);
            } catch (const std::exception &error) {
                fail(error.what());
            }
        });
        client_.set_close_handler([this](Handle) {
            if (phase_ != Phase::closing)
                std::cerr << "ORIGINAL_RETRY connection closed id=" << id_ << '\n';
            client_.stop();
        });
        client_.set_fail_handler([this](Handle handle) {
            fail(client_.get_con_from_hdl(handle)->get_ec().message());
        });
    }

    bool run(const std::string &url)
    {
        Error error;
        auto connection = client_.get_connection(url, error);
        if (error) {
            fail(error.message());
            return false;
        }
        client_.connect(connection);
        arm_timeout();
        client_.run();
        return completed_;
    }

private:
    enum class Phase { hello, request, chunk_ack, final_ack, closing };

    void fail(const std::string &reason)
    {
        std::cerr << "ORIGINAL_RETRY id=" << id_ << " reason=" << reason << '\n';
        client_.stop();
    }

    void arm_timeout()
    {
        if (timer_)
            timer_->cancel();
        timer_ = client_.set_timer(reply_timeout_ms, [this](const Error &error) {
            if (!error && phase_ != Phase::closing)
                fail("reply timeout");
        });
    }

    void close_connection(Handle handle)
    {
        phase_ = Phase::closing;
        if (timer_)
            timer_->cancel();
        Error error;
        client_.close(handle, websocketpp::close::status::normal, "", error);
        if (error)
            fail(error.message());
    }

    void send_frame(Handle handle, const void *data, std::size_t size,
                    websocketpp::frame::opcode::value opcode)
    {
        Error error;
        client_.send(handle, data, size, opcode, error);
        if (error)
            throw std::runtime_error(error.message());
    }

    void send_text(Handle handle, const std::string &text)
    {
        send_frame(handle, text.data(), text.size(), websocketpp::frame::opcode::text);
    }

    void send_control(Handle handle, const char *type, const char *reason = nullptr)
    {
        Json message(json_object_new_object(), json_object_put);
        if (!message)
            throw std::runtime_error("cannot allocate control JSON");
        add(message.get(), "v", json_object_new_int(1));
        add(message.get(), "type", json_object_new_string(type));
        add(message.get(), "id", json_object_new_string(id_.c_str()));
        if (reason)
            add(message.get(), "reason", json_object_new_string(reason));
        else
            add(message.get(), "offset", json_object_new_uint64(offset_));
        send_text(handle, json_object_to_json_string_ext(message.get(), JSON_C_TO_STRING_PLAIN));
    }

    void source_error(Handle handle, const char *reason)
    {
        std::cerr << "ORIGINAL_SOURCE_ERROR id=" << id_ << " reason=" << reason << '\n';
        send_control(handle, "original.error", reason);
        close_connection(handle);
    }

    void open_request(const Request &request)
    {
        const std::string directory = root_ + "/" + request.session_id;
        File session(open(directory.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW));
        if (session.get() == -1)
            throw std::runtime_error("cannot open session directory");

        const auto catalog = load_catalog(directory);
        const auto segment = std::find_if(catalog.segments.begin(), catalog.segments.end(),
            [&](const CatalogSegment &part) {
                return part.track == request.track && part.seq == request.seq;
            });
        if (segment == catalog.segments.end()
            || segment->bytes != request.size || segment->sha256 != request.sha256)
            throw std::runtime_error("requested segment differs from local catalog");

        auto source = std::make_unique<File>(
            openat(session.get(), segment->file.c_str(), O_RDONLY | O_NONBLOCK | O_NOFOLLOW));
        struct stat info{};
        if (source->get() == -1 || fstat(source->get(), &info) != 0
            || !S_ISREG(info.st_mode) || info.st_size < 0
            || static_cast<std::uint64_t>(info.st_size) != request.size)
            throw std::runtime_error("cannot open original with catalog byte count");

        source_ = std::move(source);
        size_ = request.size;
        offset_ = request.offset;
    }

    void send_next(Handle handle)
    {
        if (offset_ == size_) {
            phase_ = Phase::final_ack;
            send_control(handle, "original.end");
            arm_timeout();
            return;
        }

        const auto count = static_cast<std::size_t>(
            std::min<std::uint64_t>(chunk_size, size_ - offset_));
        for (std::size_t i = 0; i < offset_size; ++i)
            frame_[i] = static_cast<unsigned char>(offset_ >> ((offset_size - 1 - i) * 8));

        // Send only one frame at a time. The Hub ACKs the next allowed offset.
        std::size_t filled = 0;
        while (filled < count) {
            const auto amount = pread(source_->get(), frame_.data() + offset_size + filled,
                                      count - filled, static_cast<off_t>(offset_ + filled));
            if (amount < 0 && errno == EINTR)
                continue;
            if (amount <= 0) {
                source_error(handle, "cannot read original");
                return;
            }
            filled += static_cast<std::size_t>(amount);
        }

        next_offset_ = offset_ + count;
        phase_ = Phase::chunk_ack;
        send_frame(handle, frame_.data(), offset_size + count, websocketpp::frame::opcode::binary);
        arm_timeout();
    }

    void on_message(Handle handle, const Client::message_ptr &message)
    {
        if (message->get_opcode() != websocketpp::frame::opcode::text)
            throw std::runtime_error("expected a text control message");

        const auto control = parse_message(message->get_payload());
        if (read_number(control.get(), "v") != 1)
            throw std::runtime_error("invalid protocol version");
        const auto type = read_string(control.get(), "type");

        switch (phase_) {
        case Phase::hello:
            if (type != "hello_ack" || read_string(control.get(), "device_id") != device_)
                throw std::runtime_error("unexpected hello_ack");
            phase_ = Phase::request;
            arm_timeout();
            return;

        case Phase::request: {
            if (type == "original.idle") {
                completed_ = true;
                close_connection(handle);
                return;
            }
            if (type != "original.request")
                throw std::runtime_error("expected original.request");
            const auto request = parse_request(control.get());
            id_ = request.id;
            try {
                open_request(request);
            } catch (const std::exception &error) {
                source_error(handle, error.what());
                return;
            }
            std::cout << "ORIGINAL_BEGIN id=" << id_ << " offset=" << offset_
                      << " bytes=" << size_ << std::endl;
            send_control(handle, "original.begin");
            send_next(handle);
            return;
        }

        case Phase::chunk_ack:
            if (type != "original.chunk_ack" || read_string(control.get(), "id") != id_
                || read_number(control.get(), "offset") != next_offset_)
                throw std::runtime_error("unexpected original.chunk_ack");
            offset_ = next_offset_;
            send_next(handle);
            return;

        case Phase::final_ack:
            if (type != "original.ack" || read_string(control.get(), "id") != id_
                || read_number(control.get(), "offset") != size_)
                throw std::runtime_error("unexpected original.ack");
            completed_ = true;
            std::cout << "ORIGINAL_ACK id=" << id_ << " bytes=" << size_ << std::endl;
            close_connection(handle);
            return;

        case Phase::closing:
            return;
        }
    }

    const std::string &device_;
    const std::string &root_;
    Client client_;
    Client::timer_ptr timer_;
    Phase phase_ = Phase::hello;
    bool completed_ = false;
    std::string id_;
    std::unique_ptr<File> source_;
    std::uint64_t size_ = 0;
    std::uint64_t offset_ = 0;
    std::uint64_t next_offset_ = 0;
    std::array<unsigned char, offset_size + chunk_size> frame_{};
};
}

int main(int argc, char **argv)
{
    if (argc != 4 || !valid_device(argv[2]) || argv[3][0] == '\0') {
        std::cerr << "Usage: gsy-originals ws://HOST:PORT/originals DEVICE SESSION_ROOT\n";
        return 2;
    }

    const std::string url = argv[1];
    const std::string device = argv[2];
    const std::string root = argv[3];
    unsigned wait_seconds = 1;
    for (;;) {
        // Destroy the old socket and source file before waiting to reconnect.
        if (OriginalSender(device, root).run(url))
            wait_seconds = 1;

        std::this_thread::sleep_for(std::chrono::seconds(wait_seconds));
        wait_seconds = std::min(wait_seconds * 2, 15u);
    }
}
