# GsyTrace 双板居家看护系统

RV1106 采集并推送摄像头画面，在小屏显示实时预览与检测状态。RK3576 运行 EdgeFallKit 姿态推理、多人跟踪和跌倒状态机，提供只读家属提醒和带现场原声的事件回放。系统也支持白天连续无人警告，以及按需录像、原片同步和回放。

当前课程版本为 **1.1.0-rc16**。小屏在疑似跌倒时播放英语提示；老人点一次 **I'm okay** 即停止播报，确认取消后自动回到预览。点 **I need help** 或 20 秒内无回应即上报。家属页在对应事件卡片里播放录像，列表刷新时保持播放位置，新一轮检测无需家属操作。

参阅[rc16 技术更新与验收](docs/rc16-care.md)。如需复现旧版实验，可以从 [rc10 固定标签](https://github.com/532313/GsyTrace/tree/v1.1.0-rc10) 获取对应源码。

## 项目结构

| 目录 | 内容 |
| --- | --- |
| `edge/` | RV1106 的音视频采集、录制、看护推流、LVGL 小屏、原片同步和本地回放 |
| `hub/gsytrace/` | RK3576 的同步、回放、看护、录制复盘及模型运行时 |
| `deploy/` | 双板启动配置、版本切换和板端模型安装 |
| `scripts/` | 从干净检出构建和安装双板发布包 |
| `tests/` | 设备端和 Hub 单元测试、双板集成验收 |
| `cmake/`、`third_party/` | RV1106 工具链和第三方 C 依赖 |
| [`third_party/luckfox-sdk`](third_party/luckfox-sdk) | RV1106 的 Luckfox Pico SDK |

## Luckfox SDK

Luckfox Pico SDK 作为 Git 子模块放在 [`third_party/luckfox-sdk`](third_party/luckfox-sdk)，固定到两个分支发布记录共同使用的官方基线 `824b817f8`。在 WSL 的 Linux 文件系统中运行以下命令获取源码。

```sh
git submodule update --init --depth 1 -- third_party/luckfox-sdk
```

从 SDK 源码开始时，先按官方说明准备工具链、媒体库和 Buildroot staging。用于 GsyTrace 的 staging 需包含 Boost.Asio 和 WebSocket++。SDK 构建好后，可运行 `export GSY_SDK_ROOT="$PWD/third_party/luckfox-sdk"` 指向该目录。如果已有可用的 SDK，继续使用原路径即可。

[Luckfox 官方 SDK 和构建说明](https://github.com/LuckfoxTECH/luckfox-pico/tree/824b817f889c2cbff1d48fcdb18ab494a68f69d1)

## 构建双板发布包

在 WSL 的 Linux 文件系统中准备 Luckfox SDK 和 LVGL 9.2.3。SDK 默认路径为 `/home/guan/luckfox-pico`，其 Buildroot staging 需要已有 Boost.Asio、WebSocket++ 及媒体库。可用 `GSY_SDK_ROOT` 指定已有 SDK，用 `GSY_LVGL_ROOT` 指定已有 LVGL 检出。LVGL 默认从 GsyTrace 的独立依赖目录读取。

```sh
deps="${XDG_DATA_HOME:-$HOME/.local/share}/gsytrace"
mkdir -p "$deps"
lvgl_rev=933b2352bfec08b231e289546286aa0ef63d5ef8
git init "$deps/lvgl"
git -C "$deps/lvgl" fetch --depth 1 https://github.com/lvgl/lvgl.git "$lvgl_rev"
git -C "$deps/lvgl" checkout --detach "$lvgl_rev"
```

从已提交、干净的检出中运行以下命令。输出目录应为空，且位于仓库外。

```sh
./scripts/build-release /path/to/output
cd /path/to/output
sha256sum -c SHA256SUMS
```

输出包含 RV1106 和 RK3576 的独立安装包。LCD 使用 LVGL 自带的 Montserrat 字体，字体许可随 RV1106 包携带。

## 安装和切换版本

将 `scripts/install-release`、对应板子的压缩包及 `SHA256SUMS` 复制到板上。以 root 身份用 `install-release VERSION SHA256 package.tar.gz` 安装。安装完成后，在新版本目录运行 `./use-release`。版本切换失败时会恢复之前的服务。已有录像和清单继续从 RV1106 的 `/mnt/sdcard/gsytrace-m2` 读取，Hub 数据仍由 `/var/lib/gsytrace` 管理。

RK3576 的应用包与模型输入分开。模型依赖应保留锁文件指定的文件名和 SHA-256。以下命令从安装后的 RK3576 发布目录运行。

| 用途 | 锁定来源 | 安装命令 |
| --- | --- | --- |
| SenseVoice 转录和 Silero VAD | [ASR 锁文件](hub/gsytrace/models/asr.lock.json) | `./install-asr-runtime /path/to/asr-bundle` |
| Qwen3.5-0.8B 视觉图注 | [RK3576 锁文件](hub/gsytrace/models/rk3576.lock.json) | `./install-caption-runtime install --bundle /path/to/vlm-bundle` |
| EdgeFallKit YOLO11n-Pose FP16 姿态推理 | [权重生成与校验](hub/gsytrace/models/pose/README.md) | `./install-care-pose /path/to/yolo11n_pose_rawhead_fp16.rk3576.rknn EXPECTED_SHA256` |
| 本地 Qwen 无人语义复核 | [Qwen 运行说明](hub/gsytrace/models/qwen/README.md) | `./install-care-qwen` |

Qwen 复核复用锁定的图注语言模型和 RKLLM 运行库。运行图注的权重来自 [Rockchip 模型库](https://console.box.lenovo.com/l/l0tXb8) 中的 `1.3.0/RK3576/Qwen3.5-0.8B`。C++ 工作者使用 [锁定的 RKLLM 1.3.1 头文件及 aarch64 运行库](https://github.com/airockchip/rknn-llm/tree/f7390530443bf84f0394255a449d7cbe81e69d1c)，板上编译还需要 G++、pkg-config、OpenCV 4 和 Qt 5 Core 开发包。用 `PYTHONPATH=hub python3 -B -m gsytrace.models.caption control` 检查板端控制图。录制复盘入口为 `./session-tools asr|prepare|review`，各子命令支持 `--help`。

## 验证

在源码根目录运行设备端的本机 C 测试和 Hub 的 Python 测试。Hub 依赖记录在 `hub/requirements.txt`。

```sh
cmake -S . -B build/host -DGSY_BUILD_EDGE=OFF -DBUILD_TESTING=ON
cmake --build build/host
ctest --test-dir build/host --output-on-failure

PYTHONPATH=hub python3 -B -m unittest discover -s tests/hub
```

双板参数、家属配对、跌倒及无人警告场景见 [看护验收说明](tests/integration/care/README.md)。
