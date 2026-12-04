#include "catalog.h"
#include "edge_peer.h"

#include <json-c/json.h>

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <iostream>
#include <map>
#include <memory>
#include <set>
#include <stdexcept>
#include <string_view>
#include <system_error>
#include <thread>
#include <vector>

namespace {
using Json = std::unique_ptr<json_object, decltype(&json_object_put)>;

void add(json_object *object, const char *key, json_object *value)
{
    Json owned(value, json_object_put);
    if (!owned || json_object_object_add(object, key, owned.get()) != 0)
        throw std::runtime_error("cannot build JSON field");
    owned.release();
}

ManifestUpload make_upload(const Catalog &catalog)
{
    Json root(json_object_new_object(), json_object_put);
    Json session(json_object_new_object(), json_object_put);
    Json segments(json_object_new_array(), json_object_put);
    if (!root || !session || !segments)
        throw std::runtime_error("cannot build manifest");

    add(session.get(), "version", json_object_new_int(catalog.version));
    add(session.get(), "session_id", json_object_new_string(catalog.session_id.c_str()));
    add(session.get(), "boot_id", json_object_new_string(catalog.boot_id.c_str()));
    add(session.get(), "state", json_object_new_string(catalog.state.c_str()));
    add(session.get(), "started_us", json_object_new_uint64(catalog.started_us));
    add(session.get(), "ended_us", json_object_new_uint64(catalog.ended_us));

    for (const auto &part : catalog.segments) {
        Json row(json_object_new_object(), json_object_put);
        if (!row)
            throw std::runtime_error("cannot build segment");
        add(row.get(), "track", json_object_new_string(part.track.c_str()));
        add(row.get(), "seq", json_object_new_uint64(part.seq));
        add(row.get(), "file", json_object_new_string(part.file.c_str()));
        add(row.get(), "start_us", json_object_new_uint64(part.start_us));
        add(row.get(), "end_us", json_object_new_uint64(part.end_us));
        add(row.get(), "bytes", json_object_new_uint64(part.bytes));
        add(row.get(), "sha256", json_object_new_string(part.sha256.c_str()));
        if (json_object_array_add(segments.get(), row.get()) != 0)
            throw std::runtime_error("cannot append segment");
        row.release();
    }

    add(root.get(), "v", json_object_new_int(1));
    add(root.get(), "type", json_object_new_string("manifest.put"));
    add(root.get(), "session", session.release());
    add(root.get(), "segments", segments.release());
    const char *text = json_object_to_json_string_ext(root.get(), JSON_C_TO_STRING_PLAIN);
    if (!text)
        throw std::runtime_error("cannot encode manifest");

    ManifestUpload upload{text, catalog.session_id, catalog.segments.size()};
    if (upload.payload.size() > 64 * 1024)
        throw std::runtime_error("manifest exceeds 64 KiB");
    return upload;
}
volatile std::sig_atomic_t stopping = 0;

void request_stop(int)
{
    stopping = 1;
}

void wait_seconds(int seconds)
{
    using namespace std::chrono;
    const auto deadline = steady_clock::now() + std::chrono::seconds(seconds);
    while (!stopping && steady_clock::now() < deadline)
        std::this_thread::sleep_for(milliseconds(100));
}

std::vector<std::string> session_ids(const std::string &root)
{
    const auto close_dir = [](DIR *dir) { closedir(dir); };
    std::unique_ptr<DIR, decltype(close_dir)> directory(opendir(root.c_str()), close_dir);
    if (!directory)
        throw std::system_error(errno, std::generic_category(), root);

    std::vector<std::string> ids;
    for (;;) {
        errno = 0;
        const auto *entry = readdir(directory.get());
        if (!entry) {
            if (errno != 0)
                throw std::system_error(errno, std::generic_category(), root);
            break;
        }

        const std::string id = entry->d_name;
        if (!is_catalog_uuid(id))
            continue;

        struct stat info {};
        if (fstatat(dirfd(directory.get()), entry->d_name, &info, AT_SYMLINK_NOFOLLOW) != 0) {
            if (errno == ENOENT)
                continue;
            throw std::system_error(errno, std::generic_category(), root + "/" + id);
        }
        if (S_ISDIR(info.st_mode))
            ids.push_back(id);
    }
    std::sort(ids.begin(), ids.end());
    return ids;
}

int watch(const std::string &url, const std::string &device, const std::string &root)
{
    if (std::signal(SIGINT, request_stop) == SIG_ERR ||
        std::signal(SIGTERM, request_stop) == SIG_ERR)
        throw std::runtime_error("cannot install watch signal handlers");

    std::cout << std::unitbuf << "WATCH_STARTED device_id=" << device
              << " root=" << root << " url=" << url << '\n';

    std::set<std::string> acknowledged;
    std::set<std::string> conflicts;
    std::map<std::string, std::string> catalog_errors;
    std::string last_retry;
    int retry_seconds = 1;

    while (!stopping) {
        std::vector<std::string> ids;
        try {
            ids = session_ids(root);
        } catch (const std::system_error &error) {
            std::cerr << "SCAN_RETRY delay_s=" << retry_seconds
                      << " reason=" << error.what() << '\n';
            wait_seconds(retry_seconds);
            retry_seconds = std::min(15, retry_seconds * 2);
            continue;
        }

        // Let other ready sessions try first after a session-specific failure.
        std::rotate(ids.begin(), std::upper_bound(ids.begin(), ids.end(), last_retry), ids.end());
        bool retry = false;
        for (const auto &id : ids) {
            if (stopping)
                break;
            if (acknowledged.count(id) || conflicts.count(id))
                continue;

            ManifestUpload upload;
            try {
                upload = make_upload(load_catalog(root + "/" + id));
                catalog_errors.erase(id);
            } catch (const CatalogNotComplete &) {
                catalog_errors.erase(id);
                continue;
            } catch (const std::runtime_error &error) {
                auto &previous = catalog_errors[id];
                if (previous != error.what()) {
                    previous = error.what();
                    std::cerr << "CATALOG_SKIPPED session_id=" << id
                              << " reason=" << previous << '\n';
                }
                continue;
            }

            const int outcome = run_edge(url, device, &upload);
            if (outcome == edge_usage)
                return outcome;
            if (outcome == edge_ok) {
                acknowledged.insert(id);
                retry_seconds = 1;
                continue;
            }
            if (outcome == edge_conflict) {
                conflicts.insert(id);
                std::cerr << "SESSION_CONFLICT session_id=" << id << '\n';
                continue;
            }

            last_retry = id;
            retry = true;
            if (!stopping)
                std::cerr << "MANIFEST_RETRY session_id=" << id
                          << " delay_s=" << retry_seconds << '\n';
            break;
        }

        if (retry) {
            wait_seconds(retry_seconds);
            retry_seconds = std::min(15, retry_seconds * 2);
        } else {
            retry_seconds = 1;
            wait_seconds(2);
        }
    }

    std::cout << "WATCH_STOPPED\n";
    return edge_ok;
}
}

int main(int argc, char **argv)
{
    const bool watch_mode = argc == 5 && std::string_view(argv[1]) == "--watch";
    if (argc != 4 && !watch_mode) {
        std::cerr << "usage: gsy-sync ws://HOST:PORT/sync DEVICE_ID SESSION_DIRECTORY\n"
                  << "       gsy-sync --watch ws://HOST:PORT/sync DEVICE_ID SESSION_ROOT\n";
        return edge_usage;
    }

    try {
        if (watch_mode)
            return watch(argv[2], argv[3], argv[4]);

        const auto upload = make_upload(load_catalog(argv[3]));
        const int outcome = run_edge(argv[1], argv[2], &upload);
        return outcome == edge_conflict ? edge_retry : outcome;
    } catch (const std::exception &error) {
        std::cerr << "ERROR " << error.what() << '\n';
        return edge_retry;
    }
}
