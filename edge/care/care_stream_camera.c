#include "care_stream.h"
#include "care_preview.h"
#include "care_record.h"
#include "video_input.h"
#include "rk_mpi_mb.h"
#include "rk_mpi_sys.h"
#include "rk_mpi_venc.h"

#include <stdbool.h>
#include <stdio.h>

#define CHECK(call) do { int rc = (call); if (rc != RK_SUCCESS) { \
    fprintf(stderr, "%s failed: 0x%08x\n", #call, (unsigned)rc); goto done; } } while (0)

int care_camera(struct care_record *record)
{
    enum { WIDTH = CARE_WIDTH, HEIGHT = CARE_HEIGHT, CAMERA_FPS = 25, STREAM_FPS = CARE_STREAM_FPS };
    struct video_input *input = video_input_open(WIDTH, HEIGHT);
    if (!input)
        return 1;
    struct care_preview_sender preview = care_preview_sender_open();
    bool encoded = false, receiving = false, bound = false;
    int result = 1;
    MPP_CHN_S vi = {RK_ID_VI, 0, 0}, venc = {RK_ID_VENC, 0, 0};
    VENC_CHN_ATTR_S encoder = {0};
    encoder.stVencAttr.enType = RK_VIDEO_ID_MJPEG;
    encoder.stVencAttr.enPixelFormat = RK_FMT_YUV420SP;
    encoder.stVencAttr.u32MaxPicWidth = encoder.stVencAttr.u32PicWidth = encoder.stVencAttr.u32VirWidth = WIDTH;
    encoder.stVencAttr.u32MaxPicHeight = encoder.stVencAttr.u32PicHeight = encoder.stVencAttr.u32VirHeight = HEIGHT;
    encoder.stVencAttr.u32StreamBufCnt = 3;
    encoder.stVencAttr.u32BufSize = WIDTH * HEIGHT * 3 / 2;
    encoder.stRcAttr.enRcMode = VENC_RC_MODE_MJPEGFIXQP;
    encoder.stRcAttr.stMjpegFixQp = (VENC_MJPEG_FIXQP_S){
        .u32SrcFrameRateNum = CAMERA_FPS, .u32SrcFrameRateDen = 1,
        .fr32DstFrameRateNum = STREAM_FPS, .fr32DstFrameRateDen = 1, .u32Qfactor = 78};
    CHECK(RK_MPI_VENC_CreateChn(0, &encoder));
    encoded = true;
    VENC_RECV_PIC_PARAM_S receive = {.s32RecvPicNum = -1};
    CHECK(RK_MPI_VENC_StartRecvFrame(0, &receive));
    receiving = true;
    CHECK(RK_MPI_SYS_Bind(&vi, &venc));
    bound = true;

    uint64_t last_delivery = care_now_us(), native_origin = 0, mono_origin = 0;
    uint64_t next_slot = 0, next_record_slot = 0;
    while (!care_stop) {
        VENC_PACK_S pack = {0};
        VENC_STREAM_S frame = {.pstPack = &pack, .u32PackCount = 1};
        int ret = RK_MPI_VENC_GetStream(0, &frame, 200);
        uint64_t now = care_now_us();
        if (ret != RK_SUCCESS) {
            if (ret == RK_ERR_VENC_BUF_EMPTY && now - last_delivery < 5000000)
                continue;
            fprintf(stderr, "camera stalled: GetStream=0x%08x\n", (unsigned)ret);
            goto done;
        }
        last_delivery = now;
        if (!native_origin && pack.u64PTS) {
            native_origin = pack.u64PTS;
            uint64_t delta = now > native_origin ? now - native_origin : native_origin - now;
            mono_origin = delta < 2000000 ? native_origin : now;
            fprintf(stderr, "CAMERA_CLOCK %s origin_us=%llu\n", mono_origin == native_origin ? "native" : "arrival_anchor",
                    (unsigned long long)mono_origin);
        }
        uint64_t pts = now;
        if (native_origin && pack.u64PTS >= native_origin)
            pts = mono_origin + (pack.u64PTS - native_origin);
        const unsigned char *jpeg = pack.pMbBlk ? RK_MPI_MB_Handle2VirAddr(pack.pMbBlk) : NULL;
        int queued = 0;
        if (!jpeg || frame.u32PackCount != 1 || !pack.u32Len || pack.u32Len > RK_MPI_MB_GetSize(pack.pMbBlk)) {
            queued = -1;
        } else if (pts >= next_slot) {
            queued = care_queue_jpeg(jpeg, pack.u32Len, pts);
            if (queued == 0 && pts >= next_record_slot) {
                care_record_frame(record, jpeg, pack.u32Len, pts);
                care_preview_send(&preview, jpeg, pack.u32Len, pts);
                if (!next_record_slot)
                    next_record_slot = pts;
                const uint64_t interval = 1000000 / CARE_RECORD_FPS;
                next_record_slot += ((pts - next_record_slot) / interval + 1) * interval;
            }
            if (!next_slot)
                next_slot = pts;
            /* Keep the sampling grid when the encoder supplies extra frames. */
            const uint64_t interval = 1000000 / STREAM_FPS;
            next_slot += ((pts - next_slot) / interval + 1) * interval;
        }
        CHECK(RK_MPI_VENC_ReleaseStream(0, &frame));
        if (queued < 0) {
            fprintf(stderr, "invalid encoded JPEG or memory allocation failure\n");
            goto done;
        }
    }
    result = 0;
done:
    care_preview_sender_close(&preview);
    if (bound)
        RK_MPI_SYS_UnBind(&vi, &venc);
    if (receiving)
        RK_MPI_VENC_StopRecvFrame(0);
    if (encoded)
        RK_MPI_VENC_DestroyChn(0);
    video_input_close(input);
    return result;
}
