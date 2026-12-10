# RK3576 本地无人警告复核

先按上一级目录的 `rk3576.lock.json` 安装 Rockchip 的 Qwen3.5-0.8B 模型与 RKLLM 运行库。将语言模型、`librkllmrt.so` 和 `rkllm.h` 放进板上同一个资产目录，然后在 RK3576 的课程发布目录以 root 执行 `./install-care-qwen --assets /绝对路径`。脚本校验这三个文件，编译本地文本工作进程，并发布到 `/opt/gsytrace/care-qwen-runtime`。

Hub 通过 `GSY_CARE_QWEN_RUNTIME` 读取运行目录，默认使用上述安装路径。累计无人时间达到设定值后，Hub 通过私有 Unix socket 把文字记录交给常驻 Qwen，等待模型返回是否满足无人上报条件。每次请求结束后清理该条观察的上下文。模型无输出、输出格式异常或拒绝时，按无法确认处理。
