#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>

#include "rk_aiq_user_api2_sysctl.h"
#include "rk_mpi_mb.h"
#include "rk_mpi_sys.h"
#include "rk_mpi_venc.h"
#include "rk_mpi_vi.h"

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

int main(void)
{
    enum
    {
        WIDTH = 1920,
        HEIGHT = 1080,
        FPS = 25,
        PACKS = 125
    };
    bool isp = false, mpi = false, dev = false, vi = false;
    bool venc = false, recv = false, bind = false;
    int result = 1;
    FILE *out = NULL;
    rk_aiq_sys_ctx_t *aiq = NULL;
    MPP_CHN_S source = {RK_ID_VI, 0, 0};
    MPP_CHN_S encoder = {RK_ID_VENC, 0, 0};

    /* 1. 找到摄像头，启动 ISP。 */
    rk_aiq_static_info_t sensor = {0};
    CHECK(setenv("HDR_MODE", "0", 1));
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
    VENC_RECV_PIC_PARAM_S receive = {.s32RecvPicNum = -1};
    CHECK(RK_MPI_VENC_StartRecvFrame(0, &receive));
    recv = true;
    CHECK(RK_MPI_SYS_Bind(&source, &encoder));
    bind = true;

    /* 4. 每次取到编码包，先写文件，再归还给 VENC。 */
    out = fopen("camera.h264.part", "wb");
    if (!out)
    {
        perror("fopen");
        goto done;
    }

    for (int i = 0; i < PACKS; ++i)
    {
        VENC_PACK_S pack = {0};
        VENC_STREAM_S stream = {.pstPack = &pack, .u32PackCount = 1};

        CHECK(RK_MPI_VENC_GetStream(0, &stream, 2000));
        const void *data = pack.pMbBlk
                               ? RK_MPI_MB_Handle2VirAddr(pack.pMbBlk)
                               : NULL;

        bool written = false;
        if (data && stream.u32PackCount == 1  &&
            pack.u32Len > 0 && pack.u32Len <= RK_MPI_MB_GetSize(pack.pMbBlk))
        {
            written = fwrite(data, 1, pack.u32Len, out) == pack.u32Len;
        }

        if (i % 25 == 0 || i + 1 == PACKS || !written)
        {
            printf("pack=%d bytes=%u pts=%llu offset=%u count=%u\n",
                   i + 1, pack.u32Len, (unsigned long long)pack.u64PTS,
                   pack.u32Offset, stream.u32PackCount);
        }

        CHECK(RK_MPI_VENC_ReleaseStream(0, &stream));
        if (!written)
        {
            fprintf(stderr, "Cannot write encoded pack\n");
            goto done;
        }
    }

    int close_status = fclose(out);
    out = NULL;
    if (close_status != 0 || rename("camera.h264.part", "camera.h264") != 0)
    {
        perror("finish camera.h264");
        goto done;
    }
    puts("camera.h264 completed");
    result = 0;

done:
    if (out)
        fclose(out);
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