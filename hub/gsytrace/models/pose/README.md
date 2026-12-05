# RK3576 姿态模型

5727 版本使用 EdgeFallKit 的 RK3576 YOLO11n-Pose FP16 九输出模型。运行包提供姿态程序源码和由 EdgeFallKit 发布的 RK3576 时序权重。YOLO 权重依照上游许可单独准备。[EdgeFallKit 模型说明](https://github.com/suharvest/edgefallkit/blob/f6b572ec09a377b76e87ec53ae675233ecf9cd39/platforms/rknn/README.md) · [上游第三方许可](https://github.com/suharvest/edgefallkit/blob/f6b572ec09a377b76e87ec53ae675233ecf9cd39/THIRD_PARTY_NOTICES.md)

## 生成姿态权重

在 x86_64 Linux 或 WSL 的 Python 3.10 环境准备转换工具。从仓库根目录运行以下命令。

```sh
python3 -m venv /tmp/gsytrace-pose-venv
. /tmp/gsytrace-pose-venv/bin/activate
python -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.4.0 torchvision==0.19.0
python -m pip install rknn-toolkit2==2.3.2 ultralytics==8.3.207 onnx==1.16.1 'numpy<2' 'setuptools<81'
./scripts/build-edgefall-pose /path/to/model-output
```

脚本校验 Ultralytics 原始权重及 EdgeFallKit 固定提交的导出脚本，生成 `.rknn`、转换记录和本次构建的 `SHA256SUMS`。可以在命令末尾传入已下载的官方 `yolo11n-pose.pt`。如果已持有 EdgeFallKit 公布校验值的 RK3576 FP16 权重，可以直接安装。

将生成的 `.rknn` 和 `SHA256SUMS` 复制到 RK3576。从已安装的 RK3576 应用发布目录，以 root 运行安装命令。板端 Python 需要 `python3-numpy`，编译姿态程序需要随板安装的 RKNN runtime 及 FFmpeg 开发库。

```sh
./install-care-pose /path/to/yolo11n_pose_rawhead_fp16.rk3576.rknn EXPECTED_SHA256
```

用 `SHA256SUMS` 里的值替换 `EXPECTED_SHA256`。省略第二个参数时，安装脚本校验上游公布的原始 RK3576 权重。模型安装路径为 `/opt/gsytrace/edgefall-pose-runtime`，可用 `GSY_EDGEFALL_POSE` 和 `GSY_EDGEFALL_MODEL` 配置自定义位置。

## 姿态输出与验证

MP4 模式按源时间戳采样，JPEG 流模式由 Hub 将 RV1106 的采集时间关联到姿态。每个检测包含 `score`、归一化原图边框 `bbox=[x1,y1,x2,y2]` 和 17 个 COCO 关键点。九个输出分为三尺度的框距离、人体得分和姿态关键点。姿态解码采用 EdgeFallKit 修正后的坐标偏移。

```sh
PYTHONPATH=/opt/gsytrace/current/hub:/opt/gsytrace/current/vendor \
  python3 -B -m gsytrace.care.detect --video session.mp4
```

也可以在宿主机上运行纯 C++ 的姿态解码单元测试。

```sh
c++ -std=c++17 -Wall -Wextra -Werror -I hub/gsytrace/models/pose \
  hub/gsytrace/models/pose/decoder.cpp tests/integration/models/check_pose_decoder.cpp \
  -o /tmp/gsytrace-pose-check
/tmp/gsytrace-pose-check
```
