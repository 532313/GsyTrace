#include "video_input.h"
#include "rk_aiq_user_api2_sysctl.h"
#include "rk_mpi_sys.h"
#include "rk_mpi_vi.h"

#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/file.h>
#include <unistd.h>

struct video_input {
    rk_aiq_sys_ctx_t *aiq;
    int lock_fd;
    bool isp, mpi, dev, vi;
};

#define CHECK(call) do { int code = (call); if (code != RK_SUCCESS) { \
    fprintf(stderr, "%s failed: 0x%08x\n", #call, (unsigned)code); goto done; } } while (0)

void video_input_close(struct video_input *input)
{
    if (!input)
        return;
    if (input->vi)
        RK_MPI_VI_DisableChn(0, 0);
    if (input->dev)
        RK_MPI_VI_DisableDev(0);
    if (input->mpi)
        RK_MPI_SYS_Exit();
    if (input->isp)
        rk_aiq_uapi2_sysctl_stop(input->aiq, false);
    if (input->aiq)
        rk_aiq_uapi2_sysctl_deinit(input->aiq);
    if (input->lock_fd >= 0)
        close(input->lock_fd);
    free(input);
}

struct video_input *video_input_open(unsigned width, unsigned height)
{
    struct video_input *input = calloc(1, sizeof(*input));
    if (!input)
        return NULL;
    input->lock_fd = open("/tmp/gsytrace-camera.lock", O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (input->lock_fd < 0 || flock(input->lock_fd, LOCK_EX | LOCK_NB) != 0) {
        perror("camera ownership");
        goto done;
    }
    /* 1. 找到摄像头，启动 ISP。 */
    rk_aiq_static_info_t sensor = {0};
    CHECK(rk_aiq_uapi2_sysctl_enumStaticMetasByPhyId(0, &sensor));
    const char *name = sensor.sensor_info.sensor_name;
    printf("sensor=%s\n", name);
    rk_aiq_uapi2_sysctl_preInit_devBufCnt(name, "rkraw_rx", 2);
    input->aiq = rk_aiq_uapi2_sysctl_init(name, "/etc/iqfiles", NULL, NULL);
    if (!input->aiq)
    {
        fprintf(stderr, "ISP init failed\n");
        goto done;
    }
    CHECK(rk_aiq_uapi2_sysctl_prepare(input->aiq, 0, 0, RK_AIQ_WORKING_MODE_NORMAL));
    CHECK(rk_aiq_uapi2_sysctl_start(input->aiq));
    input->isp = true;

    /* 2. 让 VI 在通道 0 提供 NV12 画面。 */
    CHECK(RK_MPI_SYS_Init());
    input->mpi = true;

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
    input->dev = true;
    VI_DEV_BIND_PIPE_S pipe = {.u32Num = 1, .PipeId = {0}};
    CHECK(RK_MPI_VI_SetDevBindPipe(0, &pipe));

    VI_CHN_ATTR_S capture = {0};
    capture.stIspOpt.u32BufCount = 2;
    capture.stIspOpt.enMemoryType = VI_V4L2_MEMORY_TYPE_DMABUF;
    capture.stSize.u32Width = width;
    capture.stSize.u32Height = height;
    capture.enPixelFormat = RK_FMT_YUV420SP;
    capture.enCompressMode = COMPRESS_MODE_NONE;
    capture.stFrameRate.s32SrcFrameRate = -1;
    capture.stFrameRate.s32DstFrameRate = -1;

    CHECK(RK_MPI_VI_SetChnAttr(0, 0, &capture));
    CHECK(RK_MPI_VI_EnableChn(0, 0));
    input->vi = true;

    return input;
done:
    video_input_close(input);
    return NULL;
}
