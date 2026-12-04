#pragma once

#include <cstdint>
#include <stdexcept>
#include <string>
#include <vector>

struct CatalogSegment {
    std::string track;
    std::uint32_t seq;
    std::string file;
    std::uint64_t start_us;
    std::uint64_t end_us;
    std::uint64_t bytes;
    std::string sha256;
};

struct Catalog {
    unsigned version;
    std::string session_id;
    std::string boot_id;
    std::string state;
    std::uint64_t started_us;
    std::uint64_t ended_us;
    std::vector<CatalogSegment> segments;
};

class CatalogNotComplete : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

bool is_catalog_uuid(const std::string &id);
Catalog load_catalog(const std::string &session_dir);
