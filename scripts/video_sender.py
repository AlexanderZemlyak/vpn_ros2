"""Talker: publish a video as a sequence of ROS 2 frames, collect YOLO detections.

Frames come from VIDEO_PATH (any file OpenCV can decode) or, when VIDEO_PATH is
empty, from IMAGE_PATH repeated as a static video source. Raw bgr8 frames go to
/wg_test/video/frame; JPEG-compressed frames go to /wg_test/video/compressed.
The listener answers with throughput stats and YOLO detections on ROS topics,
so everything travels through the WireGuard tunnel.
"""

import json
import os
import time
import uuid
from pathlib import Path

import cv2
from cv_bridge import CvBridge
import rclpy
from rclpy.node import Node
from sensor_msgs.msg import CompressedImage, Image
from std_msgs.msg import String

from detections import decode_detections, format_detection_summary
from metrics import env_flag, env_float, env_int, stream_stats
from protocol import (DETECTIONS_TOPIC, VIDEO_COMPRESSED_TOPIC, VIDEO_CONTROL_TOPIC,
                      VIDEO_RAW_TOPIC, VIDEO_STATS_TOPIC)
from ros_common import reliable_qos, video_qos
from streaming import encode_control, frame_id, parse_frame_id


class FrameSource:
    IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp")

    def __init__(self):
        self.video_path = os.environ.get("VIDEO_PATH", "").strip()
        if self.video_path and not os.path.exists(self.video_path):
            candidate = os.path.join("/data/resources", self.video_path)
            if os.path.exists(candidate):
                self.video_path = candidate
        self.image_path = os.environ.get(
            "IMAGE_PATH", "/data/resources/Canon80D_8_8_12800_printer_14_real.jpg")
        if self.video_path and self.video_path.lower().endswith(self.IMAGE_SUFFIXES):
            # OpenCV would treat a single picture as a one-frame video.
            self.image_path = self.video_path
            self.video_path = ""
        self.loop = env_flag("VIDEO_LOOP", True)
        self.width = env_int("VIDEO_WIDTH", 0)
        self.height = env_int("VIDEO_HEIGHT", 0)
        if bool(self.width) != bool(self.height):
            raise ValueError("VIDEO_WIDTH and VIDEO_HEIGHT must be set together")
        self.capture = None
        self.image = None
        if self.video_path:
            self._open_capture()
            self.name = self.video_path
        else:
            image = cv2.imread(self.image_path, cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError(f"Cannot read image: {self.image_path}")
            self.image = self._resize(image)
            self.name = f"{self.image_path} (looped still image)"
        self.pending = None

    def _open_capture(self):
        if self.capture is not None:
            self.capture.release()
        self.capture = cv2.VideoCapture(self.video_path)
        if not self.capture.isOpened():
            raise ValueError(f"Cannot open video: {self.video_path}")

    def _resize(self, frame):
        if self.width and (frame.shape[1] != self.width or frame.shape[0] != self.height):
            return cv2.resize(frame, (self.width, self.height), interpolation=cv2.INTER_AREA)
        return frame

    def read(self):
        if self.pending is not None:
            frame, self.pending = self.pending, None
            return frame
        if self.capture is None:
            return self.image
        ok, frame = self.capture.read()
        if not ok:
            if not self.loop:
                return None
            self._open_capture()
            ok, frame = self.capture.read()
            if not ok:
                return None
        return self._resize(frame)

    def peek(self):
        if self.pending is None:
            self.pending = self.read()
        return self.pending


class VideoSender(Node):
    def __init__(self):
        super().__init__("wg_video_talker")
        self.encoding = os.environ.get("VIDEO_ENCODING", "raw").strip().lower()
        if self.encoding not in ("raw", "jpeg"):
            raise ValueError("VIDEO_ENCODING must be 'raw' or 'jpeg'")
        self.reliable = env_flag("VIDEO_RELIABLE", True)
        self.jpeg_quality = min(max(env_int("JPEG_QUALITY", 80, minimum=1), 1), 100)
        self.fps_limit = env_float("VIDEO_FPS", 0.0)
        self.max_frames = env_int("FRAME_COUNT", 100)
        self.duration = env_float("DURATION_SECONDS", 0.0)
        self.ack_timeout = env_float("DISCOVERY_TIMEOUT", 60.0, minimum=0.1)
        self.final_timeout = env_float("FINAL_STATS_TIMEOUT", 30.0, minimum=0.1)
        self.bridge = CvBridge()
        self.session = os.environ.get("STREAM_SESSION", "").strip() or uuid.uuid4().hex
        self.detections_file = os.environ.get("DETECTIONS_FILE", "").strip()
        if self.detections_file:
            Path(self.detections_file).parent.mkdir(parents=True, exist_ok=True)

        qos = video_qos(self.reliable)
        if self.encoding == "raw":
            self.topic = os.environ.get("VIDEO_TOPIC", VIDEO_RAW_TOPIC)
            self.publisher = self.create_publisher(Image, self.topic, qos)
            self.get_logger().info(
                f"Talker topic {self.topic} (sensor_msgs/Image, bgr8, qos={'reliable' if self.reliable else 'best_effort'})")
        else:
            self.topic = os.environ.get("VIDEO_TOPIC", VIDEO_COMPRESSED_TOPIC)
            self.publisher = self.create_publisher(CompressedImage, self.topic, qos)
            self.get_logger().info(
                f"Talker topic {self.topic} (sensor_msgs/CompressedImage, jpeg q={self.jpeg_quality}, "
                f"qos={'reliable' if self.reliable else 'best_effort'})")

        self.control_pub = self.create_publisher(String, VIDEO_CONTROL_TOPIC, reliable_qos())
        self.create_subscription(String, VIDEO_STATS_TOPIC, self.on_stats, reliable_qos())
        self.create_subscription(String, DETECTIONS_TOPIC, self.on_detections, reliable_qos())
        self.receiver_stats = None
        self.final_stats = None
        self.detection_messages = 0
        self.detection_total = 0
        self.detections_logged = 0

    def on_stats(self, message):
        try:
            stats = json.loads(message.data)
        except (TypeError, ValueError):
            self.get_logger().warning("Ignoring malformed receiver stats")
            return
        if not isinstance(stats, dict) or stats.get("session") != self.session:
            return
        self.receiver_stats = stats
        if stats.get("final") is True:
            self.final_stats = stats

    def on_detections(self, message):
        try:
            detections = decode_detections(message.data)
            session, _ = parse_frame_id(detections["frame_id"])
        except ValueError as exc:
            self.get_logger().warning(f"Ignoring malformed detections: {exc}")
            return
        if session != self.session:
            return
        self.detection_messages += 1
        self.detection_total += len(detections["detections"])
        if os.environ.get("LOG_DETECTIONS", "1").strip().lower() not in ("0", "false", "no", "off"):
            self.get_logger().info("DETECTION " + format_detection_summary(detections))
            self.detections_logged += 1
        if self.detections_file:
            with open(self.detections_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(detections, ensure_ascii=False) + "\n")

    def wait_until(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while rclpy.ok():
            if predicate():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            rclpy.spin_once(self, timeout_sec=min(0.05, remaining))
        return False

    def make_message(self, frame, identifier):
        stamp = self.get_clock().now().to_msg()
        if self.encoding == "raw":
            message = self.bridge.cv2_to_imgmsg(frame, encoding="bgr8")
            message.header.stamp = stamp
            message.header.frame_id = identifier
            return message, frame.nbytes
        ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality])
        if not ok:
            raise RuntimeError("JPEG encoding failed")
        message = CompressedImage()
        message.header.stamp = stamp
        message.header.frame_id = identifier
        message.format = "jpeg"
        message.data = encoded.tobytes()
        return message, len(message.data)

    def run(self):
        source = FrameSource()
        probe = source.peek()
        if probe is None:
            raise ValueError("Video source returned no frames")
        height, width = probe.shape[:2]
        self.get_logger().info(
            f"Video source: {source.name}, {width}x{height}, session={self.session}, "
            f"frames={self.max_frames or 'unlimited'}, duration={self.duration or 'unlimited'}s, "
            f"fps_limit={self.fps_limit or 'max'}")
        del probe

        ready = lambda: (self.publisher.get_subscription_count() > 0
                         and self.count_publishers(VIDEO_STATS_TOPIC) > 0
                         and self.count_publishers(DETECTIONS_TOPIC) > 0)
        self.get_logger().info("Waiting for listener (video_receiver.py)...")
        if not self.wait_until(ready, self.ack_timeout):
            raise TimeoutError(
                "Listener not discovered. Check WG handshake, server forwarding, matching ROS_DOMAIN_ID, "
                "and VIDEO_ENCODING on both sides.")

        self.control_pub.publish(String(data=encode_control(
            "start", self.session, encoding=self.encoding, topic=self.topic,
            width=int(width), height=int(height),
            total_frames=int(self.max_frames) if self.max_frames else 0,
            fps_limit=self.fps_limit)))

        start = time.monotonic()
        first_wall = None
        last_wall = None
        sent = 0
        sent_bytes = 0
        while rclpy.ok():
            now = time.monotonic()
            if self.duration > 0 and now - start >= self.duration:
                break
            if self.max_frames > 0 and sent >= self.max_frames:
                break
            frame = source.read()
            if frame is None:
                break
            index = sent + 1
            identifier = frame_id(self.session, index)
            message, payload_bytes = self.make_message(frame, identifier)
            if self.fps_limit > 0:
                target = start + (index - 1) / self.fps_limit
                self.wait_until(lambda: time.monotonic() >= target, max(target - time.monotonic(), 0.0) + 0.1)
            stamp_wall = time.monotonic()
            if first_wall is None:
                first_wall = stamp_wall
            last_wall = stamp_wall
            self.publisher.publish(message)
            sent += 1
            sent_bytes += payload_bytes
            rclpy.spin_once(self, timeout_sec=0.0)
        if sent == 0:
            raise RuntimeError("No video frames were published")

        self.control_pub.publish(String(data=encode_control(
            "end", self.session, frames=sent)))
        self.get_logger().info(
            f"Sent {sent} frames, waiting up to {self.final_timeout:.0f}s for final listener stats...")
        self.wait_until(lambda: self.final_stats is not None, self.final_timeout)

        own_elapsed = (last_wall - first_wall) if first_wall is not None and last_wall else 0.0
        own = stream_stats(sent, sent_bytes, own_elapsed)
        self.get_logger().info(
            f"VIDEO SENT session={self.session}: frames={own['frames']} payload_bytes={own['bytes']} "
            f"elapsed={own['elapsed_s']}s fps={own['fps']} mbps={own['mbps']}")

        if self.receiver_stats is not None:
            stats = self.receiver_stats
            self.get_logger().info(
                f"VIDEO RECEIVED session={stats.get('session')}: frames={stats.get('frames')} "
                f"missing={stats.get('missing')} bytes={stats.get('bytes')} "
                f"elapsed={stats.get('elapsed_s')}s fps={stats.get('fps')} mbps={stats.get('mbps')} "
                f"final={stats.get('final')}")
            self.get_logger().info(
                f"YOLO DETECTIONS at talker: frames_with_objects={stats.get('frames_with_objects')} "
                f"objects={stats.get('detections')} inference_avg={stats.get('inference_ms_avg')}ms "
                f"detection_messages_received={self.detection_messages} "
                f"talker_objects={self.detection_total}")
        else:
            self.get_logger().warning(
                "No final stats from listener (detection may still be running; increase FINAL_STATS_TIMEOUT).")

        if self.final_stats is None:
            return 1
        return 0


def main():
    rclpy.init()
    node = None
    status = 0
    try:
        node = VideoSender()
        status = node.run()
    except (KeyboardInterrupt, rclpy.executors.ExternalShutdownException):
        status = 130
    except Exception as exc:
        if node is not None:
            node.get_logger().error(str(exc))
        else:
            print(str(exc), flush=True)
        status = 1
    finally:
        if node is not None:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    return status


if __name__ == "__main__":
    raise SystemExit(main())
