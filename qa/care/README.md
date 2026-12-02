# IEMS5727 居家疑似跌倒演示

在同一受信任局域网内固定 RV1106 摄像头，让画面同时覆盖人体全身和地面。RK3576 在本地分析已结束的录像，家属使用保持打开的网页。仅开始一段录制会采集影像和声音，跌倒检测只取视频轨。

## 在这套设备上演示

1. 在家属手机打开 `http://<Hub 局域网地址>:18878/care`，输入独立的家属配对码。
2. 演示提醒链路时，在运行课程版的 Hub 执行下面的命令。RV1106 会显示标记为测试的事件。点「我没事」会取消，家属页面不会收到该事件。再次执行并等待超时，家属点「我来处理」后，RV1106 显示「家属已接手」。
3. 演示自动检测时，在 RV1106 上点「返回」关闭上次回执，点「开始」录制 12 秒。M3 同步清单并按需回传视频。RK3576 每秒抽取 8 帧，依据同一个人的站立姿态、髋部快速下降与持续低位决定是否提示。默认留给本人 20 秒回应。可在软垫上分步模拟或用获授权的录制样例演示。
4. 在 Hub 查看本次分析日志，区分 `fall`、`clear` 和 `unknown`。镜头遮挡、缺少站立参照、光线不足和多人入镜可能使系统无法判断。跨独立录制会话的动作可能遗漏。

```sh
python3 /opt/gsytrace/current/m6/care_events.py --db /var/lib/gsytrace/care.db test --timeout 20
journalctl -u gsytrace@care-detector.service -n 15 --no-pager
```

## 安装与复测

用项目原有 `m7/build`、`install-release` 和各板的 `use-release` 构建并激活课程发布包。原片、索引与告警分别保存在原 SD 目录、Hub 的 `hub.db` 与单独的 `care.db`。检测首次启动时记下已有清单的位置，处理此后完成的会话。板端每五秒发送本次开机 ID 和单调时钟，Hub 用它识别断线后补传的过期事件。

- RK3576 的 `/etc/gsytrace/care-hub.env` 需要设置 `GSY_CARE_DB=/var/lib/gsytrace/care.db` 和互不相同的 `GSY_CARE_BOARD_TOKEN`、`GSY_CARE_FAMILY_TOKEN`。每个码分别生成至少 16 个随机 URL 安全字符，配置文件权限设为 0600。
- RV1106 的 `/etc/gsytrace/care-board.env` 设置 `GSY_CARE_HUB_URL=http://<Hub>:18878` 和 `GSY_CARE_BOARD_TOKEN_FILE=/etc/gsytrace/care-board.token`。将板端配对码单独写入权限 0600 的文件。
- 在 RK3576 安装课程包后，按姿态工具说明取得匹配的权重，运行该发布目录的 `./install-care-pose /path/to/yolov8n_pose.rknn`。它校验权重并本地编译。将 `GSY_CARE_POSE=/opt/gsytrace/pose-runtime/gsy-pose`、`GSY_CARE_MODEL=/opt/gsytrace/pose-runtime/model.rknn` 分行写入 `/etc/gsytrace/care-detector.env`，再激活该版本。检测服务跟随回放服务启动、停止。[姿态工具及模型来源](../../m6/pose/README.md)
- 单个视频可先在板上运行 `python3 /opt/gsytrace/current/m6/care_detect.py --video clip.mp4 --pose /opt/gsytrace/pose-runtime/gsy-pose --model /opt/gsytrace/pose-runtime/model.rknn` 查看判定。默认只打印结果。检测用例可使用 GMDCSA-24 的授权模拟跌倒与日常活动片段。[数据集与署名](https://doi.org/10.5281/zenodo.11216408)
- 源码回归运行 `python3 -B -m unittest discover -s m6/tests`。装有 Playwright 和 Chromium 的电脑可运行 `node qa/care/family_browser.cjs`。测试会创建临时数据库，验证取消、网页接手、离线重试及同一事件的板端回执。
