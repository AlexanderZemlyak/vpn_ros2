"""Frame identifiers and stream control messages shared by video nodes."""

import json
import re

from protocol import transfer_id

FRAME_PATTERN = re.compile(r"([a-f0-9]{32})-([0-9]{6,})")


def frame_id(session: str, index: int) -> str:
    identifier = f"{session}-{int(index):06d}"
    transfer_id(identifier)
    return identifier


def parse_frame_id(value: str) -> tuple:
    if not isinstance(value, str):
        raise ValueError("Frame id must be a string")
    transfer_id(value)
    match = FRAME_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError("Invalid frame id")
    return match.group(1), int(match.group(2))


def encode_control(kind: str, session: str, **fields) -> str:
    if kind not in ("start", "end"):
        raise ValueError(f"Unknown control kind: {kind!r}")
    payload = {"type": kind, "session": session}
    payload.update(fields)
    return json.dumps(payload, ensure_ascii=False)


def decode_control(text: str) -> dict:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("Malformed control message") from exc
    if not isinstance(payload, dict) or payload.get("type") not in ("start", "end"):
        raise ValueError("Control message needs type 'start' or 'end'")
    if not isinstance(payload.get("session"), str):
        raise ValueError("Control message needs a session string")
    return payload
