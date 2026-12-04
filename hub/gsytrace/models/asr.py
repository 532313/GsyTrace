"""Recognize one GsyTrace WAV recording with the RK3576's local SenseVoice model."""

import argparse
import hashlib
import json
import os
import wave
from pathlib import Path


DEFAULT_CONFIG = Path(os.environ.get("GSYTRACE_ASR_RUNTIME", "/opt/gsytrace/asr-runtime")) / "config.json"
SAMPLE_RATE = 16000
WINDOW = 512


def checked_asset(config_dir, section, key):
    path = config_dir / section[key]
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != section["sha256"][key]:
        raise ValueError(f"SHA-256 differs from model configuration: {path}")
    return str(path)


class SenseVoice:
    def __init__(self, config=DEFAULT_CONFIG):
        import numpy as np
        import sherpa_onnx

        config_path = Path(config)
        settings = json.loads(config_path.read_text(encoding="utf-8"))
        asr, vad = settings["asr"], settings["vad"]
        self.revision = asr["revision"]
        self.vad_revision = vad["revision"]
        self.np = np
        detector = sherpa_onnx.VadModelConfig()
        detector.sample_rate = SAMPLE_RATE
        detector.silero_vad.model = checked_asset(config_path.parent, vad, "model")
        detector.silero_vad.window_size = WINDOW
        detector.silero_vad.threshold = 0.5
        detector.silero_vad.min_speech_duration = 0.25
        detector.silero_vad.min_silence_duration = 0.30
        self.vad = sherpa_onnx.VoiceActivityDetector(detector, buffer_size_in_seconds=30)
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=checked_asset(config_path.parent, asr, "model"),
            tokens=checked_asset(config_path.parent, asr, "tokens"),
            num_threads=2, language="zh", use_itn=True, provider="cpu"
        )

    def transcribe_regions(self, path):
        """Return (first_sample, past_last_sample, machine_text) for each speech region."""
        with wave.open(str(path), "rb") as wav:
            fmt = (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(),
                   wav.getcomptype())
            if fmt != (SAMPLE_RATE, 1, 2, "NONE"):
                raise ValueError(f"{path}: expected 16000 Hz mono 16-bit PCM, got {fmt}")
            frames = wav.getnframes()
            if not 0 < frames <= 20 * SAMPLE_RATE:
                raise ValueError(f"{path}: expected a nonempty WAV segment of up to 20 s")
            raw = wav.readframes(frames)
            if len(raw) != frames * 2:
                raise ValueError(f"{path}: PCM payload shorter than WAV header")

        samples = self.np.frombuffer(raw, dtype="<i2").astype(self.np.float32) / 32768
        self.vad.reset()
        # One extra window drains the Silero model's input context at EOF.
        padded = self.np.pad(samples, (0, (-frames) % WINDOW + WINDOW))
        for offset in range(0, len(padded), WINDOW):
            self.vad.accept_waveform(padded[offset:offset + WINDOW])
        self.vad.flush()
        regions = []
        while not self.vad.empty():
            region = self.vad.front
            start = max(0, region.start)
            end = min(frames, region.start + len(region.samples))
            self.vad.pop()
            if start < end:
                stream = self.recognizer.create_stream()
                stream.accept_waveform(SAMPLE_RATE, samples[start:end])
                self.recognizer.decode_stream(stream)
                regions.append((start, end, stream.result.text.strip()))
        return regions

    def transcribe(self, path):
        return " ".join(text for _, _, text in self.transcribe_regions(path) if text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wav")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    args = parser.parse_args()
    model = SenseVoice(args.config)
    print(json.dumps({"revision": model.revision, "vad_revision": model.vad_revision,
                      "text": model.transcribe(args.wav)}, ensure_ascii=False))
