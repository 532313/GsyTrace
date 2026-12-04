# RK3576 posture extraction

Build on the RK3576 using the RKNN runtime already installed for GsyTrace and the
FFmpeg development packages for libavformat, libavcodec, libswscale and libavutil.
The program reads a local MP4 and writes one JSON object per sampled frame to
standard output. Diagnostics and processing time go to standard error.

```sh
hub/gsytrace/models/pose/build ./gsy-pose
curl -fL https://raw.githubusercontent.com/Seeed-Projects/reComputer-RK-CV/559b92c9852b73bfdbcc22be1b0f7de3c4adecfc/src/rk3576_yolov8_pose/model/yolov8n_pose.rknn -o pose.rknn
echo '10e7ea6c8a15d3edd57c1ee01363e29d608970c0b3e1cdbd041f38b37a68bcb4  pose.rknn' | sha256sum -c -
./gsy-pose --model pose.rknn --video session.mp4 --fps 8 > session.poses.jsonl
```

Set `GSY_RKNN_RUNTIME` to override `/opt/gsytrace/vlm-runtime` during compilation.
Download and verify the model once before running the demonstration offline.

Each row has `t_ms`, `width`, `height` and `people`. Time is relative to the first
decoded video frame. Sampling uses source presentation timestamps, so a 25 fps
recording sampled at 8 fps has an observation on the first decoded frame at
or after each 125 ms boundary. Each person includes a detection score and 17
COCO keypoints in the model's original order. Each keypoint gives x divided by
the source width, y divided by the source height and its model confidence.
An empty `people` array records a frame with no detection.

RGB input is letterboxed to 640 by 640 with a fill value of 56. The three
detection heads use sigmoid person scores and 16-bin bounding-box distances.
Greedy intersection-over-union suppression uses 0.45 and a person score
threshold of 0.25. The fourth output carries the coordinates and confidence for
all 17 keypoints. [Seeed RK3576 pose reference](https://github.com/Seeed-Projects/reComputer-RK-CV/tree/main/src/rk3576_yolov8_pose)

Run the model acceptance check with a public test image and locally generated
black frames. It checks timestamp sampling, empty frames, multiple people and
one visible hip's coordinates in the original portrait image.

```sh
curl -fL https://raw.githubusercontent.com/ultralytics/assets/main/im/bus.jpg -o bus.jpg
python3 tests/integration/models/check_pose.py --pose ./gsy-pose --model pose.rknn --bus bus.jpg
```
