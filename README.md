# GsyTrace 构建与迁移

## Luckfox SDK

Luckfox Pico SDK 作为 Git 子模块放在 [`third_party/luckfox-sdk`](third_party/luckfox-sdk)，固定到两个分支发布记录共同使用的官方基线 `824b817f8`。在 WSL 的 Linux 文件系统中运行以下命令获取源码。

```sh
git submodule update --init --depth 1 -- third_party/luckfox-sdk
```

从 SDK 源码开始时，先按官方说明准备工具链、媒体库和 Buildroot staging。用于 GsyTrace 的 staging 需包含 Boost.Asio 和 WebSocket++。SDK 构建好后，可运行 `export GSY_SDK_ROOT="$PWD/third_party/luckfox-sdk"` 指向该目录。如果已有可用的 SDK，继续使用原路径即可。

[Luckfox 官方 SDK 和构建说明](https://github.com/LuckfoxTECH/luckfox-pico/tree/824b817f889c2cbff1d48fcdb18ab494a68f69d1)

## WSL 构建

RV1106 的工具链、媒体库、Boost.Asio 和 WebSocket++ 都来自 Luckfox SDK。默认 SDK 路径是 `/home/guan/luckfox-pico`，也可通过 `GSY_SDK_ROOT` 指定。SDK 的 Buildroot staging 目录需要已构建 Boost 和 WebSocket++。

在 GsyTrace 的独立依赖目录准备官方 LVGL 9.2.3：

```sh
deps="${XDG_DATA_HOME:-$HOME/.local/share}/gsytrace"
mkdir -p "$deps"
lvgl_rev=933b2352bfec08b231e289546286aa0ef63d5ef8
git init "$deps/lvgl"
git -C "$deps/lvgl" fetch --depth 1 https://github.com/lvgl/lvgl.git "$lvgl_rev"
git -C "$deps/lvgl" checkout --detach "$lvgl_rev"
```

可通过 `GSY_LVGL_ROOT` 指定已有的官方 LVGL 检出。在干净的 GsyTrace 检出中执行 `m7/build /path/to/empty-output`，得到 RV1106 与 RK3576 应用包、构建记录和 `SHA256SUMS`。LCD 字体由官方 Noto Sans CJK SC `Sans2.004` 生成，字形来源和工具版本记录在 `m2/ui/ui_font.c`，字体许可随 RV1106 包携带。

## RK3576 模型运行时

应用包与模型输入分开，便于离线迁移。模型输入应以平铺目录提供，保留发布方的文件名和锁文件记录的 SHA-256。模型安装时使用板子的本地文件，安装完成后识别与推理均在板上运行。

- ASR 输入以 `m4/asr.lock.json` 为准。模型、词表和 VAD 来自 Sherpa-ONNX 官方发布。Python 3.11 ARM64 的三个 wheel 来自 PyPI。使用 `install-asr-runtime /path/to/asr-bundle` 安装后，从发布目录运行 `m4/run asr <16k-mono.wav>`。清单拉取与复盘分别使用 `m4/run prepare ...` 和 `m4/run review ...`。
- 单帧图注输入以 `m5/rk3576.lock.json` 为准。从 [Rockchip 模型库](https://console.box.lenovo.com/l/l0tXb8) 取得 `1.3.0/RK3576/Qwen3.5-0.8B` 的视觉和语言权重。头文件与 Linux aarch64 运行库来自锁定的 [RKLLM 1.3.1 提交](https://github.com/airockchip/rknn-llm/tree/f7390530443bf84f0394255a449d7cbe81e69d1c)。使用 `install-caption-runtime install --bundle /path/to/vlm-bundle` 在 RK3576 编译 `m5/native/gsy_vlm.cpp` 并安装。编译依赖 G++、pkg-config、OpenCV 4 和 Qt 5 Core 的开发包。用 `python3 -B m5/caption.py control` 检查板端控制图。

用 `install-release VERSION SHA256 package.tar.gz` 安装各自架构的应用包，检查两套板端模型运行时后，通过新版本目录下的 `use-release` 切换服务。迁移时另外保留采集板 SD 卡中的原片与清单，以及 Hub 的 `/var/lib/gsytrace` 数据目录。在新机器上按锁文件安装运行时，再接回原有数据。
