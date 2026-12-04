#pragma once

#include "rknn_api.h"
#include <cstdint>
#include <iosfwd>

namespace pose {

constexpr int side = 640;
struct Letterbox {
    int width, height, left, top;
    Letterbox(int source_width, int source_height);
};

class Model {
public:
    Model() = default;
    Model(const Model&) = delete;
    Model& operator=(const Model&) = delete;
    ~Model();
    void load(const char *path);
    void infer(uint8_t *rgb, const Letterbox &box, std::ostream &people);
private:
    rknn_context context{};
};

}
