"""Listener: receive a ROS 2 video stream, measure throughput, run YOLO, publish detections.

Subscribes to /wg_test/video/frame (sensor_msgs/Image, bgr8) or
/wg_test/video/compressed (sensor_msgs/CompressedImage, jpeg), publishes
throughput stats on /wg_test/video/stats, and when DETECT=1 runs a pretrained
Ultralytics YOLO model on every received frame and sends bounding boxes,
confidences and classes back to the talker on /wg_test/detections.
"""

import json
import os
import time
from pathlib import Path

import cv2
from cv_bridge import CvBridge
import numpy as np
import rclpy
from rclpy.node import Node
from sensor_msgs.msg import CompressedImage, Image
from std_msgs.msg import String

from detections import build_detection_message, encode_detections, format_detection_summary
from metrics import StreamSession, env_flag, env_float, env_int
from protocol import (DETECTIONS_TOPIC, VIDEO_COMPRESSED_TOPIC, VIDEO_CONTROL_TOPIC,
                      VIDEO_RAW_TOPIC, VIDEO_STATS_TOPIC)
from ros_common import reliable_qos, video_qos
from streaming import decode_control, parse_frame_id


class YoloDetector:
    def __init__(self):
        from ultralytics import YOLO
        model_path = os.environ.get("YOLO_MODEL", "/app/models/yolov8n.pt")
        self.model = YOLO(model_path)
        self.conf = env_float("YOLO_CONF", 0.25)
        self.iou = env_float("YOLO_IOU", 0.45)
        self.imgsz = env_int("YOLO_IMGSZ", 640, minimum=32)
        self.model_name = model_path

    def detect(self, frame):
        started = time.perf_counter()
        results = self.model.predict(frame, conf=self.conf, iou=self.iou,
                                     imgsz=self.imgsz, verbose=False)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        result = results[0]
        names = result.names
        detections = []
        if result.boxes is not None:
            for box in result.boxes:
                x1, y1, x2, y2 = (float(value) for value in box.xyxy[0].tolist())
                confidence = float(box.conf[0])
                class_id = int(box.cls[0])
                detections.append({
                    "class_id": class_id,
                    "class_name": str(names.get(class_id, class_id)),
                    "confidence": confidence,
                    "bbox": [x1, y1, x2, y2],
                })
        return detections, elapsed_ms


class VideoReceiver(Node):
    def __init__(self):
        super().__init__("wg_video_listener")
        self.encoding = os.environ.get("VIDEO_ENCODING", "raw").strip().lower()
        if self.encoding not in ("raw", "jpeg"):
            raise ValueError("VIDEO_ENCODING must be 'raw' or 'jpeg'")
        self.reliable = env_flag("VIDEO_RELIABLE", True)
        self.output = Path(os.environ.get("OUTPUT_DIR", "received"))
        self.save_every = env_int("SAVE_EVERY", 0)
        if self.save_every:
            (self.output / "video").mkdir(parents=True, exist_ok=True)
        self.stats_interval = env_float("STATS_INTERVAL", 5.0)
        self.final_drain_timeout = env_float("FINAL_DRAIN_TIMEOUT", 15.0)
        self.log_detections = env_flag("LOG_DETECTIONS", True)
        self.bridge = CvBridge()
        self.session = None
        self.session_finalized = False
        self.pending_end = None
        self.saved_frames = 0

        self.detector = None
        if env_flag("DETECT", False):
            self.detect_every = env_int("DETECT_EVERY", 1, minimum=1)
            self.detector = YoloDetector()
            self.get_logger().info(
                f"YOLO enabled: model={self.detector.model_name}, conf={self.detector.conf}, "
                f"iou={self.detector.iou}, every={self.detect_every} frame(s)")
        else:
            self.detect_every = 1

        qos = video_qos(self.reliable)
        if self.encoding == "raw":
            self.topic = os.environ.get("VIDEO_TOPIC", VIDEO_RAW_TOPIC)
            self.create_subscription(Image, self.topic, self.on_frame, qos)
            kind = "sensor_msgs/Image, bgr8"
        else:
            self.topic = os.environ.get("VIDEO_TOPIC", VIDEO_COMPRESSED_TOPIC)
            self.create_subscription(CompressedImage, self.topic, self.on_frame, qos)
            kind = "sensor_msgs/CompressedImage, jpeg"
        self.stats_pub = self.create_publisher(String, VIDEO_STATS_TOPIC, reliable_qos())
        self.detections_pub = self.create_publisher(String, DETECTIONS_TOPIC, reliable_qos())
        self.create_subscription(String, VIDEO_CONTROL_TOPIC, self.on_control, reliable_qos())
        self._last_stats_log = 0.0
        self.create_timer(0.2, self.on_tick)
        self.get_logger().info(
            f"READY: listening on {self.topic} ({kind}, "
            f"qos={'reliable' if self.reliable else 'best_effort'}); "
            f"detect={'on' if self.detector else 'off'}, save_every={self.save_every}")

    def start_session(self, session_name):
        if self.session is not None and not self.session_finalized and self.session.seen:
            self.publish_stats(self.session, False)
        self.session = StreamSession(session_name)
        self.session_finalized = False
        self.pending_end = None
        self._last_stats_log = 0.0
        self.get_logger().info(f"STREAM START session={session_name}")

    def on_control(self, message):
        try:
            control = decode_control(message.data)
        except ValueError as exc:
            self.get_logger().warning(f"Ignoring malformed control message: {exc}")
            return
        session_name = control["session"]
        if control["type"] == "start":
            if self.session is None or self.session.session != session_name or self.session_finalized:
                self.start_session(session_name)
            return
        if self.session is None or self.session.session != session_name:
            self.start_session(session_name)
        assert self.session is not None
        expected = control.get("frames")
        if isinstance(expected, int) and expected > 0:
            self.session.expect_frames(expected)
        if expected and len(self.session.seen) >= expected:
            self.finalize()
        elif self.pending_end is None:
            self.pending_end = (session_name, time.monotonic() + self.final_drain_timeout)

    def on_tick(self):
        if self.pending_end is not None and self.session is not None:
            session_name, deadline = self.pending_end
            expected = self.session.expected_frames
            received = len(self.session.seen)
            if session_name != self.session.session:
                self.pending_end = None
            elif (expected is not None and received >= expected) or time.monotonic() >= deadline:
                self.finalize()
        if (self.session is not None and not self.session_finalized and self.session.seen
                and self.stats_interval > 0):
            now = self._last_stats_log
            if now == 0.0:
                self._last_stats_log = time.monotonic()
            elif time.monotonic() - now >= self.stats_interval:
                self._last_stats_log = time.monotonic()
                self.publish_stats(self.session, False)

    def finalize(self):
        if self.session is None or self.session_finalized:
            self.pending_end = None
            return
        self.publish_stats(self.session, True)
        self.session_finalized = True
        self.pending_end = None

    def publish_stats(self, session, final):
        stats = session.report(final)
        self.stats_pub.publish(String(data=json.dumps(stats, ensure_ascii=False)))
        self.get_logger().info(
            f"VIDEO STATS session={stats['session']} final={stats['final']} "
            f"frames={stats['frames']} missing={stats['missing']} duplicates={stats['duplicates']} "
            f"bytes={stats['bytes']} elapsed={stats['elapsed_s']}s fps={stats['fps']} "
            f"mbps={stats['mbps']} detected_frames={stats['detected_frames']} "
            f"frames_with_objects={stats['frames_with_objects']} objects={stats['detections']} "
            f"inference_avg={stats['inference_ms_avg']}ms")

    def decode_frame(self, message):
        if self.encoding == "raw":
            if message.encoding != "bgr8":
                raise ValueError(f"Expected bgr8, got {message.encoding}")
            frame = self.bridge.imgmsg_to_cv2(message, desired_encoding="bgr8")
            return frame, len(message.data)
        buffer = np.frombuffer(message.data, dtype=np.uint8)
        frame = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError("Cannot decode JPEG frame")
        return frame, len(message.data)

    def on_frame(self, message):
        try:
            session_name, index = parse_frame_id(message.header.frame_id)
            frame, payload_bytes = self.decode_frame(message)
        except Exception as exc:
            self.get_logger().error(f"Bad video frame {message.header.frame_id!r}: {exc}")
            return
        if self.session is None or self.session.session != session_name:
            self.start_session(session_name)
        assert self.session is not None
        self.session.add_frame(index, payload_bytes, time.monotonic())
        identifier = message.header.frame_id

        if self.save_every and index % self.save_every == 0:
            path = self.output / "video" / f"{identifier}.jpg"
            if cv2.imwrite(str(path), frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90]):
                self.saved_frames += 1
            else:
                self.get_logger().error(f"Cannot save frame {path}")

        if self.detector is not None and \
                (self.detect_every <= 1 or index % self.detect_every == 0):
            height, width = frame.shape[:2]
            detections, inference_ms = self.detector.detect(frame)
            payload = build_detection_message(identifier, width, height, detections, inference_ms)
            self.detections_pub.publish(String(data=encode_detections(payload)))
            self.session.add_detection(inference_ms, len(detections))
            if self.log_detections:
                self.get_logger().info("DETECT " + format_detection_summary(payload))


def main():
    rclpy.init()
    node = None
    try:
        node = VideoReceiver()
        rclpy.spin(node)
    except (KeyboardInterrupt, rclpy.executors.ExternalShutdownException):
        pass
    finally:
        if node is not None:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
