#include "catalog.h"

#include <json-c/json.h>

#include <fstream>
#include <limits>
#include <memory>
#include <set>
#include <stdexcept>
#include <utility>

namespace {
constexpr int record_limit = 1024;
using Json = std::unique_ptr<json_object, decltype(&json_object_put)>;

Json parse_object(const std::string &text)
{
    if (text.find('\0') != std::string::npos)
        throw std::runtime_error("NUL byte in JSON");

    std::unique_ptr<json_tokener, decltype(&json_tokener_free)>
        parser(json_tokener_new(), json_tokener_free);
    if (!parser)
        throw std::runtime_error("cannot create JSON parser");

    json_tokener_set_flags(parser.get(), JSON_TOKENER_STRICT);
    Json root(json_tokener_parse_ex(parser.get(), text.c_str(),
                                    static_cast<int>(text.size()) + 1),
              json_object_put);
    if (json_tokener_get_error(parser.get()) != json_tokener_success ||
        json_tokener_get_parse_end(parser.get()) != text.size() ||
        !json_object_is_type(root.get(), json_type_object))
        throw std::runtime_error("expected one JSON object");
    return root;
}

json_object *field(json_object *root, const char *key, json_type type)
{
    json_object *value = nullptr;
    if (!json_object_object_get_ex(root, key, &value) ||
        !json_object_is_type(value, type))
        throw std::runtime_error(std::string("missing field or wrong type: ") + key);
    return value;
}

std::string string_field(json_object *root, const char *key)
{
    auto *value = field(root, key, json_type_string);
    return std::string(json_object_get_string(value),
                       json_object_get_string_len(value));
}

std::uint64_t number_field(json_object *root, const char *key)
{
    auto *value = field(root, key, json_type_int);
    const auto number = json_object_get_uint64(value);
    if (json_object_get_int64(value) < 0 ||
        number > static_cast<std::uint64_t>(std::numeric_limits<std::int64_t>::max()))
        throw std::runtime_error(std::string("integer out of range: ") + key);
    return number;
}

bool is_hex(char c)
{
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
}

void read_session(const std::string &path, const std::string &directory_name,
                  Catalog &catalog)
{
    std::ifstream input(path, std::ios::binary);
    if (!input)
        throw std::runtime_error("cannot open file");

    char buffer[record_limit + 1];
    input.read(buffer, sizeof(buffer));
    if (input.bad() || input.gcount() > record_limit)
        throw std::runtime_error("file is unreadable or larger than 1024 bytes");

    auto root = parse_object(std::string(buffer, input.gcount()));
    if (number_field(root.get(), "version") != 1)
        throw std::runtime_error("unsupported version");
    catalog.version = 1;
    catalog.session_id = string_field(root.get(), "session_id");
    catalog.boot_id = string_field(root.get(), "boot_id");
    catalog.state = string_field(root.get(), "state");
    if (!is_catalog_uuid(catalog.session_id) || catalog.session_id != directory_name)
        throw std::runtime_error("session_id does not match directory name");
    if (!is_catalog_uuid(catalog.boot_id))
        throw std::runtime_error("invalid boot_id");
    if (catalog.state != "complete")
        throw CatalogNotComplete(path + ": session state is not complete: " + catalog.state);

    catalog.started_us = number_field(root.get(), "started_us");
    catalog.ended_us = number_field(root.get(), "ended_us");
    if (catalog.started_us == 0 || catalog.started_us > catalog.ended_us)
        throw std::runtime_error("invalid session time range");
}

CatalogSegment read_segment(const std::string &text)
{
    auto root = parse_object(text);
    CatalogSegment segment{};
    segment.track = string_field(root.get(), "track");
    if (segment.track != "audio" && segment.track != "video")
        throw std::runtime_error("track must be audio or video");

    const auto seq = number_field(root.get(), "seq");
    if (seq > std::numeric_limits<std::uint32_t>::max())
        throw std::runtime_error("seq out of range");
    segment.seq = static_cast<std::uint32_t>(seq);

    segment.file = string_field(root.get(), "file");
    std::string digits = std::to_string(segment.seq);
    if (digits.size() < 6)
        digits.insert(0, 6 - digits.size(), '0');
    const std::string expected =
        segment.track + "-" + digits + (segment.track == "video" ? ".mp4" : ".wav");
    if (segment.file != expected)
        throw std::runtime_error("file does not match track and seq");

    segment.start_us = number_field(root.get(), "start_us");
    segment.end_us = number_field(root.get(), "end_us");
    segment.bytes = number_field(root.get(), "bytes");
    if (segment.start_us >= segment.end_us || segment.bytes == 0)
        throw std::runtime_error("invalid segment time range or byte count");

    segment.sha256 = string_field(root.get(), "sha256");
    if (segment.sha256.size() != 64 ||
        segment.sha256.find_first_not_of("0123456789abcdef") != std::string::npos)
        throw std::runtime_error("invalid sha256");
    return segment;
}
}

bool is_catalog_uuid(const std::string &id)
{
    if (id.size() != 36)
        return false;
    for (std::size_t i = 0; i < id.size(); ++i) {
        const bool separator = i == 8 || i == 13 || i == 18 || i == 23;
        if (separator ? id[i] != '-' : !is_hex(id[i]))
            return false;
    }
    return true;
}

Catalog load_catalog(const std::string &session_dir)
{
    std::string dir = session_dir;
    while (!dir.empty() && dir.back() == '/')
        dir.pop_back();
    if (dir.empty())
        throw std::runtime_error("pass a session UUID directory");

    const auto slash = dir.rfind('/');
    const std::string directory_name =
        slash == std::string::npos ? dir : dir.substr(slash + 1);

    Catalog catalog{};
    const std::string metadata = dir + "/session.json";
    try {
        read_session(metadata, directory_name, catalog);
    } catch (const CatalogNotComplete &) {
        throw;
    } catch (const std::runtime_error &error) {
        throw std::runtime_error(metadata + ": " + error.what());
    }

    const std::string manifest = dir + "/segments.jsonl";
    std::ifstream input(manifest, std::ios::binary);
    if (!input)
        throw std::runtime_error(manifest + ": cannot open file");

    std::set<std::pair<std::string, std::uint32_t>> seen;
    char buffer[record_limit];
    for (std::size_t line = 1; ; ++line) {
        input.getline(buffer, sizeof(buffer));
        if (!input.bad() && input.eof() && input.gcount() == 0)
            break;

        const std::string where = manifest + ":" + std::to_string(line);
        if (input.bad())
            throw std::runtime_error(where + ": read error");
        if (input.fail())
            throw std::runtime_error(where + ": line too long");
        if (input.eof())
            throw std::runtime_error(where + ": missing final newline");

        try {
            // gcount() includes the newline consumed by getline.
            auto segment = read_segment(std::string(buffer, input.gcount() - 1));
            if (!seen.emplace(segment.track, segment.seq).second)
                throw std::runtime_error("duplicate track and seq");
            catalog.segments.push_back(std::move(segment));
        } catch (const std::runtime_error &error) {
            throw std::runtime_error(where + ": " + error.what());
        }
    }

    if (catalog.segments.empty())
        throw std::runtime_error(manifest + ": no segment entries");
    return catalog;
}
