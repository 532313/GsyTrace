#include "edge_peer.h"

#include <iostream>

int main(int argc, char **argv)
{
    if (argc != 3)
    {
        std::cerr << "usage: m3-hello ws://HOST:PORT/sync DEVICE_ID\n";
        return 2;
    }
    return run_edge(argv[1], argv[2]);
}