"""Detection payload format shared by the YOLO listener and the talker."""

import json
import math

from protocol import transfer_id

MAX_DETECTIONS = 1000


def build_detection_message(frame: str, width: int, height: int, detections: list,
                            inference_ms: float) -> dict:
    transfer_id(frame)
    width = int(width)
    height = int(height)
    if width <= 0 or height <= 0:
        raise ValueError("Frame dimensions must be positive")
    if not isinstance(detections, list) or len(detections) > MAX_DETECTIONS:
        raise ValueError("detections must be a bounded list")
    if not math.isfinite(inference_ms) or inference_ms < 0:
        raise ValueError("inference_ms must be a non-negative number")
    cleaned = []
    for item in detections:
        if not isinstance(item, dict):
            raise ValueError("Each detection must be an object")
        bbox = [float(value) for value in item["bbox"]]
        if len(bbox) != 4 or not all(math.isfinite(value) for value in bbox):
            raise ValueError("bbox must contain four finite numbers")
        confidence = float(item["confidence"])
        if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        class_id = int(item["class_id"])
        class_name = str(item.get("class_name", class_id))
        cleaned.append({
            "class_id": class_id,
            "class_name": class_name,
            "confidence": round(confidence, 4),
            "bbox": [round(value, 2) for value in bbox],
        })
    return {
        "frame_id": frame,
        "width": width,
        "height": height,
        "inference_ms": round(float(inference_ms), 2),
        "detections": cleaned,
    }


def encode_detections(message: dict) -> str:
    return json.dumps(message, ensure_ascii=False)


def decode_detections(text: str) -> dict:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("Malformed detection message") from exc
    if not isinstance(payload, dict):
        raise ValueError("Detection message must be an object")
    raw_frame = payload.get("frame_id")
    if not isinstance(raw_frame, str):
        raise ValueError("Detection message needs a frame_id string")
    transfer_id(raw_frame)
    detections = payload.get("detections")
    if not isinstance(detections, list) or len(detections) > MAX_DETECTIONS:
        raise ValueError("Detection message needs a bounded detections list")
    for item in detections:
        if not isinstance(item, dict):
            raise ValueError("Each detection must be an object")
        bbox = item.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4 or \
                not all(isinstance(value, (int, float)) and math.isfinite(value) for value in bbox):
            raise ValueError("bbox must contain four finite numbers")
        if not isinstance(item.get("confidence"), (int, float)) or \
                not math.isfinite(item["confidence"]) or not 0.0 <= item["confidence"] <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        if not isinstance(item.get("class_id"), int):
            raise ValueError("class_id must be an integer")
        if not isinstance(item.get("class_name"), str):
            raise ValueError("class_name must be a string")
    return payload


def format_detection_summary(message: dict, max_items: int = 8) -> str:
    detections = message.get("detections", [])
    if not detections:
        return f"{message['frame_id']}: 0 objects ({message.get('inference_ms', 0)} ms)"
    parts = []
    for item in detections[:max_items]:
        x1, y1, x2, y2 = item["bbox"]
        parts.append(f"{item['class_name']}#{item['class_id']} {item['confidence']:.2f} "
                     f"[{x1:.0f},{y1:.0f},{x2:.0f},{y2:.0f}]")
    suffix = f" ... (+{len(detections) - max_items} more)" if len(detections) > max_items else ""
    return (f"{message['frame_id']}: {len(detections)} objects ({message.get('inference_ms', 0)} ms): "
            + "; ".join(parts) + suffix)
