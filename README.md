# GsyTrace 双板居家看护系统

RV1106 采集并推送摄像头画面，在小屏显示实时预览与检测状态。RK3576 运行 EdgeFallKit 姿态推理、多人跟踪和跌倒状态机，提供只读家属提醒和带现场原声的事件回放。系统也支持白天连续无人警告。

当前源码版本为 **1.1.0-rc18**。小屏在疑似跌倒时播放英语提示；老人点一次 **I'm okay** 即停止播报，确认取消后自动回到预览。点 **I need help** 或 20 秒内无回应即上报。家属页在对应事件卡片里播放录像，列表刷新时保持播放位置，新一轮检测无需家属操作。

回放的传输过程和首帧计时见[网页怎样边收边播](docs/care.md#网页怎样边收边播)和[回放首帧实测](docs/care.md#回放首帧实测)。

## 一帧画面如何变成一次提醒

```mermaid
flowchart TD
    C["RV1106 摄像头 · 取样约 8 fps"] --> P["小屏预览"]
    C --> R["小板内存里的近期音视频"]
    M["RV1106 麦克风"] --> R
    C -->|"JPEG + 采集时刻，定期附发送时钟"| I["RK3576 接帧 · 只留最新待处理帧"]
    I --> Y["YOLO11n-Pose"]
    Y -->|"多人关键点"| D["EdgeFallKit 跟踪与时序判断"]
    D -->|"确认跌倒"| W["独立写入告警"]
    Y -->|"有人、无人或未知"| A["白天累计无人时间 → 本地 Qwen 核验"]
    W --> E["SQLite · 事件与录像任务"]
    A -->|"满 5 小时且通过核验"| E
    E -->|"倒计时中的跌倒"| U["RV1106 弹窗与英语问句"]
    U -->|"取消或求助"| E
    E -->|"仅已上报的跌倒，按判定帧取片"| R
    R -->|"前后各 10 秒"| S["小板 SD 卡 AVI → 大板 MP4"]
    E -->|"已上报的提醒"| F["只读家属网页"]
    S -->|"按需读取"| F
```

推理线程只处理画面和跟踪状态。告警写入、无人核验分别由独立线程处理。写入短时受阻时，推理线程仍能处理新画面。详见[线程分工、时钟和故障处理](docs/care.md#实时处理与告警写入)。

## 项目结构

| 目录 | 内容 |
| --- | --- |
| `edge/` | RV1106 的音视频采集、8 fps 看护推流、事件录像和 LVGL 小屏 |
| `hub/gsytrace/` | RK3576 的姿态推理、看护状态、家属网页和事件回放 |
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

从 SDK 源码开始时，先按官方说明准备工具链、媒体库和 Buildroot staging。staging 提供 ALSA、libcurl 和 json-c 的交叉编译依赖。SDK 构建好后，可运行 `export GSY_SDK_ROOT="$PWD/third_party/luckfox-sdk"` 指向该目录。如果已有可用的 SDK，继续使用原路径即可。

[Luckfox 官方 SDK 和构建说明](https://github.com/LuckfoxTECH/luckfox-pico/tree/824b817f889c2cbff1d48fcdb18ab494a68f69d1)

## 构建双板发布包

在 WSL 的 Linux 文件系统中准备 Luckfox SDK 和 LVGL 9.2.3。SDK 默认路径为 `/home/guan/luckfox-pico`，其 Buildroot staging 需要 ALSA、libcurl 和 json-c。可用 `GSY_SDK_ROOT` 指定已有 SDK，用 `GSY_LVGL_ROOT` 指定已有 LVGL 检出。LVGL 默认从 GsyTrace 的独立依赖目录读取。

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

将 `scripts/install-release`、对应板子的压缩包及 `SHA256SUMS` 复制到板上。以 root 身份用 `install-release VERSION SHA256 package.tar.gz` 安装。安装完成后，在新版本目录运行 `./use-release`。版本切换失败时会恢复之前的服务。事件录像保存在 RV1106 的 `/mnt/sdcard/care-events`。Hub 在 `/var/lib/gsytrace` 保存事件状态和转码后的 MP4。

RK3576 的应用包与模型输入分开。模型依赖应保留锁文件指定的文件名和 SHA-256。以下命令从安装后的 RK3576 发布目录运行。

| 用途 | 锁定来源 | 安装命令 |
| --- | --- | --- |
| EdgeFallKit YOLO11n-Pose FP16 姿态推理 | [权重生成与校验](hub/gsytrace/models/pose/README.md) | `./install-care-pose /path/to/yolo11n_pose_rawhead_fp16.rk3576.rknn EXPECTED_SHA256` |
| 本地 Qwen 无人语义复核 | [Qwen 运行说明](hub/gsytrace/models/qwen/README.md) | `./install-care-qwen --assets /path/to/qwen-bundle` |

初次安装姿态推理时，准备 `librknnrt.so` 和 `rknn_api.h`，通过 `GSY_RKNN_RUNTIME` 指向板上保存它们的绝对路径。Qwen 无人复核的语言权重来自 [Rockchip 模型库](https://console.box.lenovo.com/l/l0tXb8) 中的 `1.3.0/RK3576/Qwen3.5-0.8B`。准备语言权重、`librkllmrt.so` 和 `rkllm.h`，文件名和摘要见 [RK3576 锁文件](hub/gsytrace/models/rk3576.lock.json)。

## 验证

在源码根目录运行设备端的本机 C 测试和 Hub 的 Python 测试。Hub 依赖记录在 `hub/requirements.txt`。

```sh
cmake -S . -B build/host -DGSY_BUILD_EDGE=OFF -DBUILD_TESTING=ON
cmake --build build/host
ctest --test-dir build/host --output-on-failure

PYTHONPATH=hub python3 -B -m unittest discover -s tests/hub
```

双板参数、两种家属页入口、跌倒及无人警告场景见 [看护验收说明](tests/integration/care/README.md)。
