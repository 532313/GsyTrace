#include <errno.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "mp4_segmenter.h"
#include "video_queue.h"

#include "rk_aiq_user_api2_sysctl.h"
#include "rk_mpi_mb.h"
#include "rk_mpi_sys.h"
#include "rk_mpi_venc.h"
#include "rk_mpi_vi.h"

#include "recorder.h"

#define CHECK(call)                                                        \
    do                                                                     \
    {                                                                      \
        int code = (call);                                                 \
        if (code != 0)                                                     \
        {                                                                  \
            fprintf(stderr, "%s failed: 0x%08x\n", #call, (unsigned)code); \
            goto done;                                                     \
        }                                                                  \
    } while (0)

struct video_writer
{
    struct recorder *r;
    struct video_queue *queue;
    struct mp4_segmenter *segments;
    unsigned written;
    bool failed;
};

static void *write_video_packets(void *arg)
{
    struct video_writer *w = arg;
    struct video_packet packet;

    while (video_queue_pop(w->queue, &packet))
    {
        int rc = mp4_segmenter_packet(w->segments, packet.data,
                                      packet.bytes, packet.pts);
        int error = errno;
        free(packet.data);

        if (rc != 0)
        {
            fprintf(stderr, "[video] write MP4 packet: %s\n", strerror(error));
            w->failed = true;
            atomic_store(&w->r->stop, true);
            video_queue_close(w->queue);
            return NULL;
        }

        ++w->written;
    }

    if (mp4_segmenter_finish(w->segments) != 0)
    {
        perror("[video] finalize MP4");
        w->failed = true;
        atomic_store(&w->r->stop, true);
    }
    return NULL;
}

int video_capture_run(struct recorder *r)
{
    enum
    {
        WIDTH = 1920,
        HEIGHT = 1080,
        FPS = 25
    };
    bool isp = false, mpi = false, dev = false, vi = false;
    bool venc = false, recv = false, bind = false;
    int result = 1;
    struct video_queue queue;
    struct video_writer writer = {.r = r, .queue = &queue};
    pthread_t writer_tid;
    bool queue_ready = false, writer_started = false;
    unsigned enqueued = 0;
    rk_aiq_sys_ctx_t *aiq = NULL;
    MPP_CHN_S source = {RK_ID_VI, 0, 0};
    MPP_CHN_S encoder = {RK_ID_VENC, 0, 0};

    /* 1. 找到摄像头，启动 ISP。 */
    rk_aiq_static_info_t sensor = {0};
    CHECK(rk_aiq_uapi2_sysctl_enumStaticMetasByPhyId(0, &sensor));
    const char *name = sensor.sensor_info.sensor_name;
    printf("sensor=%s\n", name);
    rk_aiq_uapi2_sysctl_preInit_devBufCnt(name, "rkraw_rx", 2);
    aiq = rk_aiq_uapi2_sysctl_init(name, "/etc/iqfiles", NULL, NULL);
    if (!aiq)
    {
        fprintf(stderr, "ISP init failed\n");
        goto done;
    }
    CHECK(rk_aiq_uapi2_sysctl_prepare(aiq, 0, 0, RK_AIQ_WORKING_MODE_NORMAL));
    CHECK(rk_aiq_uapi2_sysctl_start(aiq));
    isp = true;

    /* 2. 让 VI 在通道 0 提供 NV12 画面。 */
    CHECK(RK_MPI_SYS_Init());
    mpi = true;

    VI_DEV_ATTR_S device = {0};
    int configured = RK_MPI_VI_GetDevAttr(0, &device);
    if (configured == RK_ERR_VI_NOT_CONFIG)
    {
        CHECK(RK_MPI_VI_SetDevAttr(0, &device));
    }
    else if (configured != RK_SUCCESS)
    {
        fprintf(stderr, "GetDevAttr failed: 0x%08x\n", (unsigned)configured);
        goto done;
    }

    CHECK(RK_MPI_VI_EnableDev(0));
    dev = true;
    VI_DEV_BIND_PIPE_S pipe = {.u32Num = 1, .PipeId = {0}};
    CHECK(RK_MPI_VI_SetDevBindPipe(0, &pipe));

    VI_CHN_ATTR_S capture = {0};
    capture.stIspOpt.u32BufCount = 2;
    capture.stIspOpt.enMemoryType = VI_V4L2_MEMORY_TYPE_DMABUF;
    capture.stSize.u32Width = WIDTH;
    capture.stSize.u32Height = HEIGHT;
    capture.enPixelFormat = RK_FMT_YUV420SP;
    capture.enCompressMode = COMPRESS_MODE_NONE;
    capture.stFrameRate.s32SrcFrameRate = -1;
    capture.stFrameRate.s32DstFrameRate = -1;

    CHECK(RK_MPI_VI_SetChnAttr(0, 0, &capture));
    CHECK(RK_MPI_VI_EnableChn(0, 0));
    vi = true;

    /* 3. 创建 H.264 编码通道，绑定 VI → VENC。 */
    VENC_CHN_ATTR_S config = {0};
    config.stVencAttr.enType = RK_VIDEO_ID_AVC;
    config.stVencAttr.enPixelFormat = RK_FMT_YUV420SP;
    config.stVencAttr.u32MaxPicWidth = WIDTH;
    config.stVencAttr.u32MaxPicHeight = HEIGHT;
    config.stVencAttr.u32PicWidth = WIDTH;
    config.stVencAttr.u32PicHeight = HEIGHT;
    config.stVencAttr.u32VirWidth = WIDTH;
    config.stVencAttr.u32VirHeight = HEIGHT;
    config.stVencAttr.u32StreamBufCnt = 2;
    config.stVencAttr.u32BufSize = WIDTH * HEIGHT * 3 / 2;

    config.stRcAttr.enRcMode = VENC_RC_MODE_H264CBR;
    config.stRcAttr.stH264Cbr.u32BitRate = 4096;
    config.stRcAttr.stH264Cbr.u32Gop = FPS;
    config.stRcAttr.stH264Cbr.u32SrcFrameRateNum = FPS;
    config.stRcAttr.stH264Cbr.u32SrcFrameRateDen = 1;
    config.stRcAttr.stH264Cbr.fr32DstFrameRateNum = FPS;
    config.stRcAttr.stH264Cbr.fr32DstFrameRateDen = 1;

    CHECK(RK_MPI_VENC_CreateChn(0, &config));
    venc = true;
    if (mp4_segmenter_create(&writer.segments, r->store, WIDTH, HEIGHT, FPS,
                             10000000) != 0)
    {
        perror("[video] prepare MP4 segmenter");
        goto done;
    }

    int writer_rc = video_queue_init(&queue);
    if (writer_rc != 0)
    {
        fprintf(stderr, "[video] queue init: %s\n", strerror(writer_rc));
        goto done;
    }
    queue_ready = true;

    writer_rc = pthread_create(&writer_tid, NULL, write_video_packets, &writer);
    if (writer_rc != 0)
    {
        fprintf(stderr, "[video] writer create: %s\n", strerror(writer_rc));
        goto done;
    }
    writer_started = true;

    if (!recorder_wait_start(r))
        goto done;

    VENC_RECV_PIC_PARAM_S receive = {.s32RecvPicNum = -1};
    CHECK(RK_MPI_VENC_StartRecvFrame(0, &receive));
    recv = true;
    CHECK(RK_MPI_SYS_Bind(&source, &encoder));
    bind = true;

    uint64_t last_packet_ms = recorder_now_ms();
    unsigned long long first_pts = 0, last_pts = 0;
    uint64_t native_origin = 0, source_origin = 0;

    while (!recorder_should_stop(r))
    {
        VENC_PACK_S pack = {0};
        VENC_STREAM_S stream = {.pstPack = &pack, .u32PackCount = 1};

        int rc = RK_MPI_VENC_GetStream(0, &stream, 200);
        if (rc != RK_SUCCESS)
        {
            if (recorder_should_stop(r))
                break;
            if (rc == RK_ERR_VENC_BUF_EMPTY &&
                recorder_now_ms() - last_packet_ms < 2000)
                continue;

            fprintf(stderr, "[video] GetStream failed: 0x%08x\n", (unsigned)rc);
            goto done;
        }

        const void *data = pack.pMbBlk
                               ? RK_MPI_MB_Handle2VirAddr(pack.pMbBlk)
                               : NULL;
        struct video_packet owned = {0};
        uint64_t received_us = recorder_now_us();
        uint64_t native_pts = pack.u64PTS;

        if (native_pts && !native_origin)
        {
            native_origin = native_pts;
            uint64_t difference = received_us >= native_pts
                ? received_us - native_pts : native_pts - received_us;
            source_origin = difference <= 5000000 ? native_pts : received_us;
            fprintf(stderr, "[video] clock=%s native_pts=%llu source_us=%llu\n",
                    source_origin == native_origin ? "native" : "arrival_anchor",
                    (unsigned long long)native_origin,
                    (unsigned long long)source_origin);
        }
        bool timestamp_ok = !native_pts ||
            (native_pts >= native_origin && native_pts - native_origin <= UINT64_MAX - source_origin);

        if (timestamp_ok && data && stream.u32PackCount == 1 && pack.u32Len > 0 &&
            pack.u32Len <= RK_MPI_MB_GetSize(pack.pMbBlk) &&
            pack.u32Len <= VIDEO_QUEUE_MAX_BYTES)
        {
            owned.bytes = pack.u32Len;
            owned.pts = native_pts ? source_origin + (native_pts - native_origin) : received_us;
            owned.data = malloc(owned.bytes);
            if (owned.data)
                memcpy(owned.data, data, owned.bytes);
        }

        rc = RK_MPI_VENC_ReleaseStream(0, &stream);
        if (rc != RK_SUCCESS)
        {
            free(owned.data);
            fprintf(stderr, "[video] ReleaseStream failed: 0x%08x\n",
                    (unsigned)rc);
            goto done;
        }

        if (!owned.data)
        {
            fprintf(stderr, "[video] invalid pack, timestamp or cannot allocate copy\n");
            goto done;
        }

        uint64_t pts = owned.pts;
        enum video_push_result pushed = video_queue_try_push(&queue, &owned);
        if (pushed != VIDEO_PUSH_OK)
        {
            free(owned.data);
            fprintf(stderr, "[video] queue %s\n",
                    pushed == VIDEO_PUSH_FULL ? "full" : "closed");
            goto done;
        }

        if (enqueued == 0)
            first_pts = pts;
        last_pts = pts;
        ++enqueued;
        last_packet_ms = recorder_now_ms();
    }

    if (enqueued == 0)
    {
        fprintf(stderr, "[video] no complete packets\n");
        goto done;
    }

    printf("[video] first_pts=%llu last_pts=%llu\n", first_pts, last_pts);
    result = 0;

done:
    if (result != 0)
        atomic_store(&r->stop, true);

    if (queue_ready)
        video_queue_close(&queue);

    if (writer_started)
    {
        int join_rc = pthread_join(writer_tid, NULL);
        if (join_rc != 0)
        {
            fprintf(stderr, "[video] writer join: %s\n", strerror(join_rc));
            abort();
        }

        printf("[video] enqueued=%u written=%u\n", enqueued, writer.written);
        if (writer.failed || writer.written != enqueued)
            result = 1;
    }

    if (queue_ready)
        video_queue_destroy(&queue);
    mp4_segmenter_destroy(writer.segments);

    if (bind)
        RK_MPI_SYS_UnBind(&source, &encoder);
    if (recv)
        RK_MPI_VENC_StopRecvFrame(0);
    if (venc)
        RK_MPI_VENC_DestroyChn(0);
    if (vi)
        RK_MPI_VI_DisableChn(0, 0);
    if (dev)
        RK_MPI_VI_DisableDev(0);
    if (mpi)
        RK_MPI_SYS_Exit();
    if (isp)
        rk_aiq_uapi2_sysctl_stop(aiq, false);
    if (aiq)
        rk_aiq_uapi2_sysctl_deinit(aiq);

    return result;
}
