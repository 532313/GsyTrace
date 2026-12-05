# EdgeFallKit provenance

The original detector and fitted RK3576 temporal profile are pinned to
[suharvest/edgefallkit at f6b572e](https://github.com/suharvest/edgefallkit/tree/f6b572ec09a377b76e87ec53ae675233ecf9cd39).
The upstream license and copyright notice are in [LICENSE](LICENSE).

| File | Upstream path | SHA-256 |
| --- | --- | --- |
| `fall_core.py` | `platforms/rknn/fall_core.py` | `ee46a6c98779d2b81b539ff01ada9b7e2a3fe0d60e6ca9ee7bab7c0705bf7aa2` |
| `temporal-rk3576.npz` | `platforms/rk3576/models/temporal-rk3576.npz` | `dadcb916135e7dec284fe51a49432573e5451ba9c921325df119fbd2e33ebd82` |

The adapter converts GsyTrace's COCO-17 detections to the upstream 640×640
letterbox coordinate space. The profile was fitted to RK3576 YOLO11n-Pose
traces. The GsyTrace stream and pose frontend determine the observations
available to that profile. See the upstream
[training notes](https://github.com/suharvest/edgefallkit/blob/f6b572ec09a377b76e87ec53ae675233ecf9cd39/platforms/rknn/TEMPORAL_TRAINING.md)
and [third-party notices](https://github.com/suharvest/edgefallkit/blob/f6b572ec09a377b76e87ec53ae675233ecf9cd39/THIRD_PARTY_NOTICES.md).

The adapter requires at least three real, confident lying observations
spanning at least 400 ms for a track. Each observation needs confidence of
0.50 for the person and 0.45 for one shoulder and one hip. Lying posture
uses the upstream torso angle and bounding box aspect cues. A missing,
uncertain or upright observation resets dwell; a source gap over 550 ms
starts a new dwell even if the track still exists. The dwell clock uses only
the original observation timestamps.
