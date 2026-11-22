#pragma once
#include <cstddef>
#include <string>

struct ManifestUpload {
    std::string payload;
    std::string session_id;
    std::size_t segment_count;
};

enum EdgeResult {
    edge_ok = 0,
    edge_retry = 1,
    edge_usage = 2,
    edge_conflict = 3,
};

int run_edge(const std::string &url, const std::string &device,
             const ManifestUpload *upload = nullptr);
