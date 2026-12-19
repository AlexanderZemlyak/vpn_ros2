"""Throughput metrics for the video stream benchmark (no ROS dependency)."""

import math
import os


def stream_stats(frames: int, payload_bytes: int, elapsed_s: float) -> dict:
    elapsed = max(float(elapsed_s), 0.0)
    frame_count = max(int(frames), 0)
    byte_count = max(int(payload_bytes), 0)
    fps = frame_count / elapsed if elapsed > 0 and frame_count else 0.0
    mbps = (byte_count * 8.0 / 1_000_000.0) / elapsed if elapsed > 0 and byte_count else 0.0
    return {
        "frames": frame_count,
        "bytes": byte_count,
        "elapsed_s": round(elapsed, 3),
        "fps": round(fps, 2),
        "mbps": round(mbps, 3),
    }


def env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if not math.isfinite(value) or value < minimum:
        raise ValueError(f"{name} must be a finite value >= {minimum}, got {value}")
    return value


def env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} must be a boolean, got {raw!r}")


class StreamSession:
    """Accumulates one video stream for receiver-side throughput reporting."""

    def __init__(self, session: str):
        self.session = session
        self.seen = set()
        self.duplicates = 0
        self.bytes = 0
        self.first_time = None
        self.last_time = None
        self.last_index = 0
        self.expected_frames = None
        self.detected_frames = 0
        self.frames_with_objects = 0
        self.objects_total = 0
        self.inference_ms_total = 0.0

    def add_frame(self, index: int, payload_bytes: int, timestamp: float) -> None:
        if index <= 0:
            raise ValueError("Frame index must be positive")
        if index in self.seen:
            self.duplicates += 1
        else:
            self.seen.add(index)
        self.bytes += max(int(payload_bytes), 0)
        if self.first_time is None:
            self.first_time = timestamp
        self.last_time = timestamp
        self.last_index = max(self.last_index, index)

    def add_detection(self, inference_ms: float, object_count: int) -> None:
        self.detected_frames += 1
        self.objects_total += max(int(object_count), 0)
        if object_count > 0:
            self.frames_with_objects += 1
        self.inference_ms_total += max(float(inference_ms), 0.0)

    def expect_frames(self, total: int) -> None:
        if total is None:
            return
        total = int(total)
        if total > 0:
            self.expected_frames = total

    def report(self, final: bool) -> dict:
        elapsed = 0.0
        if self.first_time is not None and self.last_time is not None:
            elapsed = max(self.last_time - self.first_time, 0.0)
        stats = stream_stats(len(self.seen), self.bytes, elapsed)
        expected = self.expected_frames if self.expected_frames is not None else self.last_index
        inference_avg = (self.inference_ms_total / self.detected_frames
                         if self.detected_frames else 0.0)
        stats.update({
            "kind": "stats",
            "session": self.session,
            "final": bool(final),
            "unique_frames": len(self.seen),
            "last_index": self.last_index,
            "missing": max(int(expected) - len(self.seen), 0),
            "duplicates": self.duplicates,
            "detected_frames": self.detected_frames,
            "frames_with_objects": self.frames_with_objects,
            "detections": self.objects_total,
            "inference_ms_avg": round(inference_avg, 2),
        })
        return stats
