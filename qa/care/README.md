# IEMS5727 居家疑似跌倒演示

在受信任的同一局域网内使用两块板。RV1106 摄像头固定在同时看得见全身和地面的位置。课程版启动后以 640×360、目标每秒 8 帧采集，只传视频画面，不采集麦克风或写入 SD 卡。RK3576 在内存中使用同一个姿态模型持续分析。网络慢时丢弃来不及分析的旧帧。

## 在这套设备上演示

1. 给设备上电并等 RV1106 首页显示「持续检测中」。该状态表示 Hub 最近实际完成了新画面的推理。屏幕上的「暂停检测」会释放摄像头，「恢复检测」继续采集。主动暂停会跨重启保留。
2. 家属手机打开 `http://<Hub 局域网地址>:18878/care`，输入家属配对码，并保持网页在前台。
3. 模型观察到同一人从站立快速下降并持续低位时，RV1106 弹出「需要帮助吗？」。点「我没事」会取消这条事件；点「需要帮助」立即通知。默认 20 秒未回应，家属页面显示「我来处理」。家属点接手后，板端显示「家属已接手」。
4. 查看 Hub 的 `gsytrace@playback.service` 日志可以找到 `CARE_LIVE_EVENT` 和事件 ID。授权的板端接口 `GET /api/care/stream` 提供计数和时刻，适合测量，不包含摄像头画面。长时间断流会重置跟踪，需要重新观察到站立。遮挡、多人和未观察到完整动作均可能造成漏检。

在 Hub 上可单独注入标注为测试的事件，复验提醒和回执。

```sh
python3 /opt/gsytrace/current/m6/care_events.py --db /var/lib/gsytrace/care.db test --timeout 20
journalctl -u gsytrace@playback.service -n 20 --no-pager
```

## 安装与复测

用项目原有 `m7/build`、`install-release` 和各板的 `use-release` 构建并激活课程发布包。连续模式只在内存中保留供推理的 JPEG，在 Hub 的 `care.db` 保存事件及操作时间。RV1106 每五秒向 Hub 发送开机 ID 和单调时钟。Hub 从最近一分钟的心跳估算时钟偏移，避免某次 Wi-Fi 延迟让新画面被误拒。`/api/care/stream` 可查看因缺少有效校时、时间超前、过期或顺序错误而被拒的帧数。

- RK3576 的 `/etc/gsytrace/care-hub.env` 需要设置 `GSY_CARE_DB=/var/lib/gsytrace/care.db` 和互不相同的 `GSY_CARE_BOARD_TOKEN`、`GSY_CARE_FAMILY_TOKEN`。每个码分别生成至少 16 个随机 URL 安全字符，配置文件权限设为 0600。
- RV1106 的 `/etc/gsytrace/care-board.env` 设置 `GSY_CARE_HUB_URL=http://<Hub>:18878` 和 `GSY_CARE_BOARD_TOKEN_FILE=/etc/gsytrace/care-board.token`。将板端配对码单独写入权限 0600 的文件。在同一个 env 文件中设置 `GSY_CARE_CONTINUOUS=1`。
- 在 RK3576 安装课程包后，按姿态工具说明取得匹配的权重，运行该发布目录的 `./install-care-pose /path/to/yolov8n_pose.rknn`。它校验权重并本地编译。将 `GSY_CARE_POSE=/opt/gsytrace/pose-runtime/gsy-pose`、`GSY_CARE_MODEL=/opt/gsytrace/pose-runtime/model.rknn`、`GSY_CARE_CONTINUOUS=1` 分行写入 `/etc/gsytrace/care-detector.env`，再激活该版本。连续推理工作进程由 Hub 的 playback 服务管理，旧的录后任务在此模式下退出。[姿态工具及模型来源](../../m6/pose/README.md)
- 单个视频可先在板上运行 `python3 /opt/gsytrace/current/m6/care_detect.py --video clip.mp4 --pose /opt/gsytrace/pose-runtime/gsy-pose --model /opt/gsytrace/pose-runtime/model.rknn` 查看判定。默认只打印结果。检测用例可使用 GMDCSA-24 的授权模拟跌倒与日常活动片段。[数据集与署名](https://doi.org/10.5281/zenodo.11216408)
- 源码回归运行 `python3 -B -m unittest discover -s m6/tests`。装有 Playwright 和 Chromium 的电脑可运行 `node qa/care/family_browser.cjs`。测试会创建临时数据库，验证取消、网页接手、离线重试及同一事件的板端回执。
