# RK3576 本地文字判定

先按上一级目录的 `rk3576.lock.json`安装 Rockchip 的 Qwen3.5-0.8B 模型与 RKLLM 运行库。然后在 RK3576 的课程发布目录以 root 执行 `./install-care-qwen`。脚本使用已安装的 `/opt/gsytrace/vlm-runtime`，校验语言模型、RKLLM 库及头文件后原生编译，发布到 `/opt/gsytrace/care-qwen-runtime`。模型与运行库位于同一文件系统时直接复用文件。已有另一份锁定资产目录时可传 `--assets /绝对路径`。

Hub 通过 `GSY_CARE_QWEN_RUNTIME` 读取运行目录，默认使用上述安装路径。语义工作进程只接收本地文字标注，常驻模型通过私有 Unix socket 接收请求并返回标签。姿态判定已经产生候选事件时才调用它。每次请求结束后清理该条观察的上下文，模型无输出、输出格式异常或拒绝候选时按无法确认处理。
