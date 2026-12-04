#include "edge_peer.h"

#include <json-c/json.h>
#include <websocketpp/client.hpp>
#include <websocketpp/config/asio_no_tls_client.hpp>

#include <cstdint>
#include <iostream>
#include <memory>

namespace {
using Client = websocketpp::client<websocketpp::config::asio_client>;
using Json = std::unique_ptr<json_object, decltype(&json_object_put)>;

bool valid_device(const std::string &device)
{
    if (device.empty() || device.size() > 32 || device.front() == '-')
        return false;
    for (char c : device) {
        if (!(c >= 'a' && c <= 'z') && !(c >= '0' && c <= '9') && c != '-')
            return false;
    }
    return true;
}

bool same_string(json_object *root, const char *key, const std::string &expected)
{
    json_object *value = nullptr;
    return json_object_object_get_ex(root, key, &value)
        && json_object_is_type(value, json_type_string)
        && std::string(json_object_get_string(value), json_object_get_string_len(value)) == expected;
}

bool same_number(json_object *root, const char *key, std::uint64_t expected)
{
    json_object *value = nullptr;
    return json_object_object_get_ex(root, key, &value)
        && json_object_is_type(value, json_type_int)
        && json_object_get_int64(value) >= 0
        && json_object_get_uint64(value) == expected;
}

bool matches_reply(const std::string &text, const std::string &device,
                   const ManifestUpload *upload, std::string &result)
{
    std::unique_ptr<json_tokener, decltype(&json_tokener_free)>
        parser(json_tokener_new(), json_tokener_free);
    if (!parser)
        return false;

    json_tokener_set_flags(parser.get(), JSON_TOKENER_STRICT);
    Json root(json_tokener_parse_ex(parser.get(), text.c_str(),
                                    static_cast<int>(text.size()) + 1),
              json_object_put);
    auto *obj = root.get();
    if (json_tokener_get_error(parser.get()) != json_tokener_success || json_tokener_get_parse_end(parser.get()) != text.size() || !json_object_is_type(obj, json_type_object) || !same_number(obj, "v", 1) || !same_string(obj, "device_id", device))
        return false;

    if (!upload)
        return same_string(obj, "type", "hello_ack");

    if (!same_string(obj, "type", "manifest.ack") || !same_string(obj, "session_id", upload->session_id) || !same_number(obj, "segment_count", upload->segment_count))
        return false;

    if (same_string(obj, "result", "stored"))
        result = "stored";
    else if (same_string(obj, "result", "already_present"))
        result = "already_present";
    else
        return false;

    return true;
}
}

int run_edge(const std::string &url, const std::string &device,
             const ManifestUpload *upload)
{
    if (!valid_device(device)) {
        std::cerr << "invalid device_id\n";
        return edge_usage;
    }

    const std::string hello = "{\"v\":1,\"type\":\"hello\",\"device_id\":\"" + device + "\"}";
    Client client;
    client.clear_access_channels(websocketpp::log::alevel::all);
    client.init_asio();
    client.set_max_message_size(4096);
    client.set_close_handshake_timeout(2000);

    enum class Phase { hello, receipt, closing };
    Phase phase = Phase::hello;
    int outcome = edge_retry;

    auto send_text = [&](websocketpp::connection_hdl handle, const std::string &text) {
        websocketpp::lib::error_code error;
        client.send(handle, text, websocketpp::frame::opcode::text, error);
        if (error) {
            std::cerr << "send failed: " << error.message() << '\n';
            client.stop();
        }
    };

    client.set_open_handler([&](websocketpp::connection_hdl handle) {
        send_text(handle, hello);
    });
    client.set_message_handler([&](websocketpp::connection_hdl handle, Client::message_ptr message) {
        if (phase == Phase::closing)
            return;

        const bool first = phase == Phase::hello;
        std::string result;
        const bool valid = message->get_opcode() == websocketpp::frame::opcode::text && matches_reply(message->get_payload(), device, first ? nullptr : upload, result);

        if (valid && first) {
            std::cout << "HELLO_ACK device_id=" << device << '\n';
            if (upload) {
                phase = Phase::receipt;
                send_text(handle, upload->payload);
                return;
            }
        }
        else if (valid)
        {
            std::cout << "MANIFEST_ACK session_id=" << upload->session_id
                      << " segments=" << upload->segment_count
                      << " result=" << result << '\n';
        }
        else
        {
            std::cerr << (first ? "invalid hello_ack\n" : "invalid manifest ack\n");
        }

        if (valid)
            outcome = edge_ok;
        phase = Phase::closing;
        websocketpp::lib::error_code error;
        client.close(handle, websocketpp::close::status::normal, "", error);
        if (error)
            client.stop();
    });
    client.set_fail_handler([&](websocketpp::connection_hdl handle) {
        std::cerr << "connect failed: " << client.get_con_from_hdl(handle)->get_ec().message() << '\n';
        client.stop();
    });
    client.set_close_handler([&](websocketpp::connection_hdl handle) {
        if (phase != Phase::closing) {
            const auto connection = client.get_con_from_hdl(handle);
            const auto code = connection->get_remote_close_code();
            const auto &reason = connection->get_remote_close_reason();
            if (phase == Phase::receipt && code == websocketpp::close::status::policy_violation &&
                reason == "manifest conflict")
                outcome = edge_conflict;
            std::cerr << "connection closed before expected reply code=" << code
                      << " reason=" << reason << '\n';
        }
        client.stop();
    });

    websocketpp::lib::error_code error;
    auto connection = client.get_connection(url, error);
    if (error) {
        std::cerr << "bad URL: " << error.message() << '\n';
        return edge_retry;
    }
    client.set_timer(8000, [&](const websocketpp::lib::error_code &timer_error) {
        if (!timer_error && phase != Phase::closing) {
            std::cerr << "timed out waiting for reply\n";
            client.stop();
        }
    });
    client.connect(connection);
    client.run();
    return outcome;
}
