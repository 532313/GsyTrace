// Read local MP4 video in presentation order and sample using the original frame PTS.
#include "model.h"
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libswscale/swscale.h>
}
#include <algorithm>
#include <chrono>
#include <filesystem>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {
void check(int result, const char *operation)
{
    if (result < 0) {
        char message[AV_ERROR_MAX_STRING_SIZE]{};
        av_strerror(result,message,sizeof(message));
        throw std::runtime_error(std::string(operation) + ": " + message);
    }
}
struct Decoder {
    AVFormatContext *container{};
    AVCodecContext *codec{};
    AVPacket *packet = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    SwsContext *scale{};
    int stream = -1;
    ~Decoder() {
        sws_freeContext(scale);
        av_frame_free(&frame);
        av_packet_free(&packet);
        avcodec_free_context(&codec);
        avformat_close_input(&container);
    }
    void open(const char *path) {
        if (!packet || !frame) throw std::bad_alloc();
        if (!std::filesystem::is_regular_file(path))
            throw std::runtime_error("expected a regular video file");
        AVDictionary *options = nullptr;
        av_dict_set(&options,"protocol_whitelist","file",0);
        int rc = avformat_open_input(&container,path,av_find_input_format("mov"),&options);
        av_dict_free(&options);
        check(rc,"open MP4");
        check(avformat_find_stream_info(container,nullptr),"read streams");
        const AVCodec *decoder = nullptr;
        stream = av_find_best_stream(container,AVMEDIA_TYPE_VIDEO,-1,-1,&decoder,0);
        check(stream,"find video");
        codec = avcodec_alloc_context3(decoder);
        if (!codec) throw std::bad_alloc();
        check(avcodec_parameters_to_context(codec,container->streams[stream]->codecpar),"read video parameters");
        codec->thread_count=2;
        check(avcodec_open2(codec,decoder,nullptr),"open decoder");
    }
    void rgb(const pose::Letterbox &box, std::vector<uint8_t> &buffer) {
        scale=sws_getCachedContext(scale,frame->width,frame->height,static_cast<AVPixelFormat>(frame->format),
                                  box.width,box.height,AV_PIX_FMT_RGB24,SWS_AREA,nullptr,nullptr,nullptr);
        if (!scale) throw std::runtime_error("cannot scale video frame");
        std::fill(buffer.begin(),buffer.end(),56);
        uint8_t *dest[] = {buffer.data()+(box.top*pose::side+box.left)*3,nullptr,nullptr,nullptr};
        int stride[] = {pose::side*3,0,0,0};
        if (sws_scale(scale,frame->data,frame->linesize,0,frame->height,dest,stride)!=box.height)
            throw std::runtime_error("incomplete rescaled frame");
    }
};

void run(const char *model_path,const char *video_path,int fps)
{
    Decoder video;
    video.open(video_path);
    pose::Model model;
    model.load(model_path);
    std::vector<uint8_t> rgb(pose::side*pose::side*3);
    int64_t first=AV_NOPTS_VALUE, previous=-1, next_ms=0;
    size_t count=0;
    const auto start=std::chrono::steady_clock::now();
    auto drain = [&]() {
        for (;;) {
            int rc=avcodec_receive_frame(video.codec,video.frame);
            if (rc==AVERROR_EOF || rc==AVERROR(EAGAIN)) return;
            check(rc,"decode frame");
            auto &f=*video.frame;
            if (f.best_effort_timestamp==AV_NOPTS_VALUE || f.width<1 || f.height<1)
                throw std::runtime_error("missing video presentation timestamp or dimensions");
            if (first==AV_NOPTS_VALUE) first=f.best_effort_timestamp;
            int64_t ms=av_rescale_q(f.best_effort_timestamp-first,video.container->streams[video.stream]->time_base,{1,1000});
            if (ms<previous) throw std::runtime_error("nonmonotonic video presentation timestamps");
            previous=ms;
            if (ms<next_ms) continue;
            pose::Letterbox box(f.width,f.height);
            video.rgb(box,rgb);
            std::ostringstream row;
            row << std::fixed << std::setprecision(5)
                << "{\"t_ms\":" << ms << ",\"width\":" << f.width << ",\"height\":" << f.height << ",\"people\":";
            model.infer(rgb.data(),box,row);
            std::cout << row.str() << "}\n";
            if (!std::cout) throw std::runtime_error("cannot write pose results");
            ++count;
            // Skip missed slots of variable-rate input; never duplicate a frame.
            next_ms=((ms*fps/1000+1)*1000+fps-1)/fps;
        }
    };
    int read;
    while ((read=av_read_frame(video.container,video.packet))>=0) {
        if (video.packet->stream_index==video.stream) {
            check(avcodec_send_packet(video.codec,video.packet),"submit video packet");
            drain();
        }
        av_packet_unref(video.packet);
    }
    if (read!=AVERROR_EOF) check(read,"read video packet");
    if (video.container->pb && video.container->pb->error)
        check(video.container->pb->error,"video I/O");
    check(avcodec_send_packet(video.codec,nullptr),"flush decoder");
    drain();
    if (!count) throw std::runtime_error("no decodable video frames");
    std::cerr << "sampled=" << count << " runtime_s="
              << std::chrono::duration<double>(std::chrono::steady_clock::now()-start).count() << '\n';
}

} // namespace

int main(int argc,char **argv)
{
    try {
        std::string model,video;
        int fps=8;
        for (int i=1;i<argc;i+=2) {
            std::string opt=argv[i];
            if (i+1==argc) throw std::runtime_error("missing option value");
            if (opt=="--model") model=argv[i+1];
            else if (opt=="--video") video=argv[i+1];
            else if (opt=="--fps") {
                std::string value=argv[i+1];
                size_t consumed=0;
                fps=std::stoi(value,&consumed);
                if (consumed!=value.size()) throw std::runtime_error("invalid fps");
            } else throw std::runtime_error("unknown option: "+opt);
        }
        if (model.empty() || video.empty() || fps<1 || fps>30)
            throw std::runtime_error("usage: gsy-pose --model MODEL.rknn --video CLIP.mp4 [--fps 1..30]");
        run(model.c_str(),video.c_str(),fps);
    } catch (const std::exception &error) {
        std::cerr << "gsy-pose: " << error.what() << '\n';
        return 1;
    }
}
