# IEMS5727 居家看护演示

在受信任的同一局域网内使用两块板。RV1106 摄像头固定在同时看得见全身和地面的位置。RV1106 的 MJPEG 编码器按 25 fps 配置，采集程序按时间戳取约 8 帧每秒。同一帧同时用于小屏预览、内存录像缓冲和发往 RK3576 的 640×360 JPEG。网络慢时上传队列优先保留最新帧。RK3576 持续运行 EdgeFallKit 跟踪、时序模型和跌倒状态机，本地 Qwen 核对无人警告。

## 在这套设备上演示

1. 给设备上电。RV1106 首页默认显示本机摄像头的实时画面，上方 320×180 的画面保留完整视野，底部显示连接、人体和当前检测阶段。将相机调到能同时拍到肩、髋、脚和地面的位置。`持续检测中` 表示 Hub 最近完成了新画面的推理。停流后预览清空，画面重新到达时自动恢复。「暂停检测」会释放摄像头，清空画面和检测提示；主动暂停会跨重启保留。
2. 家属手机打开已配置的公网只读入口并保持网页在前台。若直接访问局域网维护页 `http://<Hub 局域网地址>:18878/care`，则需输入家属配对码。
3. 跌倒检测为每个人建立独立轨迹。EdgeFallKit 先根据髋部下坠与躯干姿态建立疑似状态，再用固定的 RK3576 时序权重确认。采集时间轴上至少需要三帧可信近地观测，首尾相隔至少 400 毫秒。确认后 RV1106 弹出「需要帮助吗？」。点「我没事」会同时取消提醒和录像留存，点「需要帮助」立即通知。20 秒未回应也会上报。上报后小板恢复预览并继续检测；家属页按时间列出已上报事件，录像就绪后可播放。
4. Hub 的 `gsytrace@playback.service` 会记录 `CARE_FALL_CANDIDATE` 和 `CARE_LIVE_EVENT`，分别记录 EdgeFallKit 判定和事件落库。授权的板端接口 `GET /api/care/stream` 提供候选计数和时刻。长时间断流会重置跟踪。遮挡和未观察到完整动作仍可能漏检。
5. 已上报的跌倒以原始姿态判定帧为中心取前后各 10 秒，保存到 RV1106 的 `/mnt/sdcard/care-events`。文件是MJPEG 视频与 16 kHz 单声道 PCM 现场原声交织的 AVI，上传后在 RK3576 转成 H.264 + AAC MP4。家属页从 **Preparing video…** 自动更新为 **Play recording**，点开后直接在原卡片播放。片段不全时页面会显示提示，采集画面继续推流。
6. 无人警告只累计 UTC+8 的 08:00–22:00。夜间暂停累计，画面不可判断时中断。再次检测到任何人后结束这一轮。累计 5 小时且 Qwen 确认后，直接在家属页显示「长时间未检测到人」。计时范围是摄像头视野。

小屏和连续推流共用 RV1106 的摄像头。预览通过本机套接字取当前 JPEG 帧，不经 Hub 或 SD 卡。检测提示来自 Hub 的已处理画面，略晚于本地预览。出现跌倒确认时，弹窗覆盖预览。点 **I'm okay** 后停声，Hub 确认取消后自动回到预览；主动求助或超时上报后也自动恢复监测。

在 Hub 上可单独注入标注为测试的事件，复验取消、主动求助和超时上报。测试事件用于检查界面与状态流转，真实录像回放需用带采集画面的跌倒事件验证。

```sh
PYTHONPATH=/opt/gsytrace/current/hub python3 -B -m gsytrace.care.events \
  --db /var/lib/gsytrace/care.db test --timeout 20
journalctl -u gsytrace@playback.service -n 20 --no-pager
```

## 安装与复测

从仓库根目录用 `scripts/build-release` 构建课程发布包，再用 `scripts/install-release` 和各板的 `use-release` 安装并激活。Hub 的 `care.db` 保存事件和操作时间，已授权的回放存在同目录下的 `care-clips`。RV1106 实拍推流在首帧、约每五秒以及传输失败后的下一帧携带开机 ID 和发送时钟，小屏轮询也保留独立的时钟样本。Hub 从最近一分钟的心跳估算时钟偏移，避免某次 Wi-Fi 延迟让新画面被误拒。`/api/care/stream` 可查看帧拒收原因和本地语义服务的就绪状态。

- RK3576 的 `/etc/gsytrace/care-hub.env` 需要设置 `GSY_CARE_DB=/var/lib/gsytrace/care.db` 和互不相同的 `GSY_CARE_BOARD_TOKEN`、`GSY_CARE_FAMILY_TOKEN`。每个码分别生成至少 16 个随机 URL 安全字符，配置文件权限设为 0600。
- RV1106 的 `/etc/gsytrace/care-board.env` 设置 `GSY_CARE_HUB_URL=http://<Hub>:18878` 和 `GSY_CARE_BOARD_TOKEN_FILE=/etc/gsytrace/care-board.token`。将板端配对码单独写入权限 0600 的文件。
- 在 RK3576 安装课程包后，按姿态工具说明准备 YOLO11n-Pose FP16 权重，运行发布目录的 `./install-care-pose /path/to/yolo11n_pose_rawhead_fp16.rk3576.rknn EXPECTED_SHA256`。它校验权重并编译。模型装好后激活发布。连续推理由 Hub 的 playback 服务管理。[姿态工具及模型来源](../../../hub/gsytrace/models/pose/README.md)
- 在 RK3576 的发布目录运行 `./install-care-qwen --assets /path/to/qwen-bundle`，使用已校验的 Qwen3.5-0.8B 语言权重、RKLLM 运行库及头文件。安装后在 `/etc/gsytrace/care-detector.env` 设置 `GSY_CARE_SEMANTICS=1` 并启动该发布。事件回放需要 Hub 提供 `ffprobe` 和支持 AAC 编码和 `libx264` 的 FFmpeg。
- 单个视频可先在板上回放验证。默认只打印结果。样片可用 GMDCSA-24 的模拟跌倒与日常活动片段。[数据集与署名](https://doi.org/10.5281/zenodo.11216408)
- 在仓库根目录运行 `PYTHONPATH=hub python3 -B -m unittest discover -s tests/hub`。装有 Playwright 和 Chromium 的电脑可运行 `node tests/integration/care/family_browser.cjs`。测试会创建临时数据库，验证取消、超时上报、主动求助、自动恢复监测及家属页重连。

```sh
PYTHONPATH=/opt/gsytrace/current/hub \
  python3 -B -m gsytrace.care.detect --video clip.mp4
```

用带有 C 编译器、libcurl 和 json-c 开发文件的主机运行 `python3 -B tests/integration/care/test_care_client.py`，会用真实小屏网络线程和本地临时服务验证轮询失败时的取消、求助和事件切换。

批量回放时，`replay_fall_detector.py` 读取清单中的 MP4、带时间戳的 JPEG 或姿态 JSONL。加 `--verify-care` 可以在临时数据库验证录像锚点、取消和上报后下一次检测。

```sh
PYTHONPATH=hub python3 -B tests/integration/care/replay_fall_detector.py manifest.json \
  --pose /opt/gsytrace/edgefall-pose-runtime/gsy-pose \
  --model /opt/gsytrace/edgefall-pose-runtime/model.rknn --verify-care
```
