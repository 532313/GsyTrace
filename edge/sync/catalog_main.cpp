#include "catalog.h"

#include <exception>
#include <iostream>

int main(int argc, char **argv)
{
    if (argc != 2) {
        std::cerr << "Usage: gsy-catalog SESSION_UUID_DIRECTORY\n";
        return 2;
    }

    try {
        const Catalog catalog = load_catalog(argv[1]);
        std::cout << "session_id=" << catalog.session_id
                  << " version=" << catalog.version
                  << " state=" << catalog.state
                  << " boot_id=" << catalog.boot_id << '\n';
        std::cout << "started_us=" << catalog.started_us
                  << " ended_us=" << catalog.ended_us << '\n';

        std::size_t audio = 0;
        std::size_t video = 0;
        for (const auto &segment : catalog.segments) {
            std::cout << segment.track << " seq=" << segment.seq
                      << " file=" << segment.file
                      << " bytes=" << segment.bytes
                      << " sha256=" << segment.sha256 << '\n';
            if (segment.track == "audio")
                ++audio;
            else
                ++video;
        }
        std::cout << "OK segments=" << catalog.segments.size()
                  << " audio=" << audio << " video=" << video << '\n';
        return 0;
    } catch (const std::exception &error) {
        std::cerr << "ERROR " << error.what() << '\n';
        return 1;
    }
}
