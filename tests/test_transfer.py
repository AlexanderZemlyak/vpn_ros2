"""Offline checks for real image persistence, ACK integrity, and WG route enforcement."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from configure_dds import check_route, interface_ipv4, make_config
from detections import (build_detection_message, decode_detections, encode_detections,
                        format_detection_summary)
from metrics import StreamSession, stream_stats
from protocol import digest, transfer_id, validate_ack
from storage import save_image, save_text
from streaming import decode_control, encode_control, frame_id, parse_frame_id

IDENTIFIER = "a" * 32 + "-000001"
SOURCE = ROOT / "resources/Canon80D_8_8_12800_printer_14_real.jpg"


class TransferTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name)

    def test_requested_image_survives_png_save_with_identical_pixels(self):
        image = cv2.imread(str(SOURCE), cv2.IMREAD_COLOR)
        self.assertIsNotNone(image)
        ack = save_image(self.output, IDENTIFIER, image)
        saved = cv2.imread(str(self.output / ack["file"]), cv2.IMREAD_COLOR)
        np.testing.assert_array_equal(saved, image)
        validate_ack(ack, {"id": IDENTIFIER, "kind": "image", "sha256": digest(image.tobytes()),
                           "shape": list(image.shape), "bytes": image.nbytes})
        self.assertEqual(json.loads((self.output / f"{IDENTIFIER}.json").read_text()), ack)

    def test_unicode_text_and_retries(self):
        text = "Привет ROS! 🤖\nClient2 → Client1"
        first = save_text(self.output, IDENTIFIER, text)
        self.assertEqual(first, save_text(self.output, IDENTIFIER, text))
        self.assertEqual((self.output / f"{IDENTIFIER}.txt").read_text(), text)
        validate_ack(first, {"id": IDENTIFIER, "kind": "text", "sha256": digest(text.encode())})
        self.assertEqual(len(list(self.output.iterdir())), 1)

    def test_path_traversal_rejected_before_writing(self):
        for value in ("../escape", "/tmp/escape", "", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                save_text(self.output, value, "payload")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_bad_image_encoding_rejected(self):
        for image in (np.zeros((2, 2), np.uint8), np.zeros((2, 2, 3), np.float32)):
            with self.assertRaises(ValueError):
                save_image(self.output, IDENTIFIER, image)

    def test_disk_write_failure_does_not_produce_success(self):
        with patch("storage.cv2.imwrite", return_value=False), self.assertRaises(OSError):
            save_image(self.output, IDENTIFIER, np.zeros((2, 2, 3), np.uint8))
        self.assertFalse((self.output / f"{IDENTIFIER}.json").exists())

    def test_corrupt_saved_pixels_do_not_produce_success(self):
        with patch("storage.cv2.imread", return_value=np.ones((2, 2, 3), np.uint8)), self.assertRaises(OSError):
            save_image(self.output, IDENTIFIER, np.zeros((2, 2, 3), np.uint8))
        self.assertFalse((self.output / f"{IDENTIFIER}.json").exists())

    def test_bad_ack_rejected(self):
        expected = {"id": IDENTIFIER, "sha256": "expected"}
        for ack in ({"ok": False, "error": "disk full"},
                    {"ok": True, "id": IDENTIFIER, "sha256": "corrupted"},
                    {"ok": True, "id": "another-transfer", "sha256": "expected"}):
            with self.subTest(ack=ack), self.assertRaises(ValueError):
                validate_ack(ack, expected)

    def test_large_sequence_identifier(self):
        self.assertEqual(transfer_id("b" * 32 + "-1000000"), "b" * 32 + "-1000000")


class NetworkTest(unittest.TestCase):
    def test_local_address_comes_from_selected_tunnel(self):
        interfaces = [
            {"ifname": "eth0", "addr_info": [{"family": "inet", "local": "172.18.0.2"}]},
            {"ifname": "wg0", "addr_info": [
                {"family": "inet6", "local": "fd00::7"},
                {"family": "inet", "local": "10.20.30.7"},
            ]},
        ]
        self.assertEqual(interface_ipv4(interfaces), "10.20.30.7")

    def test_missing_tunnel_ipv4_rejected(self):
        for interfaces in ([],
                           [{"ifname": "eth0", "addr_info": [{"family": "inet", "local": "172.18.0.2"}]}],
                           [{"ifname": "wg0", "addr_info": [{"family": "inet6", "local": "fd00::7"}]}]):
            with self.subTest(interfaces=interfaces), self.assertRaises(RuntimeError):
                interface_ipv4(interfaces)

    def test_multiple_tunnel_addresses_require_explicit_choice(self):
        with self.assertRaises(RuntimeError):
            interface_ipv4([{"ifname": "wg0", "addr_info": [
                {"family": "inet", "local": "10.10.0.4"},
                {"family": "inet", "local": "10.20.30.7"},
            ]}])

    def test_route_must_use_wireguard_with_expected_source(self):
        check_route([{"dev": "wg0", "prefsrc": "10.10.0.4"}], "10.10.0.4")
        for routes in ([], [{"dev": "eth0", "prefsrc": "10.10.0.4"}],
                       [{"dev": "wg0", "prefsrc": "10.10.0.3"}]):
            with self.subTest(routes=routes), self.assertRaises(RuntimeError):
                check_route(routes, "10.10.0.4")

    def test_config_pins_interface_and_unicast_peer(self):
        root = ET.fromstring(make_config("10.10.0.4", "10.10.0.3"))
        ns = {"c": "https://cdds.io/config"}
        interface = root.find(".//c:NetworkInterface", ns)
        self.assertEqual(interface.attrib["name"], "wg0")
        self.assertEqual(interface.attrib["address"], "10.10.0.4")
        self.assertEqual(root.find(".//c:AllowMulticast", ns).text, "false")
        self.assertEqual(root.find(".//c:Peer", ns).attrib["Address"], "10.10.0.3")

    def test_invalid_peer_rejected(self):
        for peer in ("10.10.0.4", "127.0.0.1", "239.1.2.3", "0.0.0.0", "not-an-ip"):
            with self.subTest(peer=peer), self.assertRaises(ValueError):
                make_config("10.10.0.4", peer)


class VideoProtocolTest(unittest.TestCase):
    def test_throughput_metrics(self):
        stats = stream_stats(100, 78_643_200, 10.0)
        self.assertEqual(stats["frames"], 100)
        self.assertEqual(stats["bytes"], 78_643_200)
        self.assertEqual(stats["fps"], 10.0)
        self.assertAlmostEqual(stats["mbps"], 62.915, places=2)
        empty = stream_stats(0, 0, 0)
        self.assertEqual(empty["fps"], 0.0)
        self.assertEqual(empty["mbps"], 0.0)

    def test_stream_session_tracks_missing_and_detections(self):
        session = StreamSession("a" * 32)
        session.add_frame(1, 1000, 100.0)
        session.add_frame(2, 2000, 101.0)
        session.add_frame(2, 2000, 101.5)
        session.add_frame(4, 3000, 102.0)
        session.add_detection(25.0, 2)
        session.add_detection(15.0, 0)
        session.expect_frames(5)
        report = session.report(final=True)
        self.assertTrue(report["final"])
        self.assertEqual(report["unique_frames"], 3)
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(report["missing"], 2)
        self.assertEqual(report["bytes"], 8000)
        self.assertEqual(report["elapsed_s"], 2.0)
        self.assertEqual(report["fps"], 1.5)
        self.assertEqual(report["detected_frames"], 2)
        self.assertEqual(report["frames_with_objects"], 1)
        self.assertEqual(report["detections"], 2)
        self.assertEqual(report["inference_ms_avg"], 20.0)

    def test_frame_ids_roundtrip_and_reject_bad_values(self):
        session = "b" * 32
        identifier = frame_id(session, 7)
        self.assertEqual(identifier, session + "-000007")
        self.assertEqual(parse_frame_id(identifier), (session, 7))
        for value in ("../x", session, session + "-abc", "", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_frame_id(value)

    def test_control_roundtrip_and_validation(self):
        text = encode_control("end", "c" * 32, frames=12)
        self.assertEqual(decode_control(text), {"type": "end", "session": "c" * 32, "frames": 12})
        for bad in ("not-json", "{}", '{"type":"stop","session":"x"}', '{"type":"end"}'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decode_control(bad)
        with self.assertRaises(ValueError):
            encode_control("stop", "x")

    def test_detection_payload_roundtrip(self):
        identifier = "d" * 32 + "-000001"
        message = build_detection_message(identifier, 640, 480, [
            {"class_id": 0, "class_name": "person", "confidence": 0.91234,
             "bbox": [10.123, 20.0, 110.5, 220.75]},
        ], 41.236)
        decoded = decode_detections(encode_detections(message))
        self.assertEqual(decoded["frame_id"], identifier)
        self.assertEqual(decoded["width"], 640)
        self.assertEqual(decoded["height"], 480)
        self.assertEqual(decoded["inference_ms"], 41.24)
        self.assertEqual(decoded["detections"][0]["class_name"], "person")
        self.assertEqual(decoded["detections"][0]["confidence"], 0.9123)
        self.assertEqual(decoded["detections"][0]["bbox"], [10.12, 20.0, 110.5, 220.75])
        summary = format_detection_summary(decoded)
        self.assertIn("person#0 0.91", summary)
        self.assertIn("[10,20,110,221]", summary)

    def test_detection_payload_validation(self):
        identifier = "e" * 32 + "-000001"
        empty = decode_detections(
            '{"frame_id":"%s","width":10,"height":10,"inference_ms":1.0,"detections":[]}' % identifier)
        self.assertIn("0 objects", format_detection_summary(empty))
        with self.assertRaises(ValueError):
            build_detection_message(identifier, 10, 10, [
                {"class_id": 0, "class_name": "x", "confidence": 1.5, "bbox": [0, 0, 1, 1]}], 1.0)
        with self.assertRaises(ValueError):
            build_detection_message(identifier, 10, 10, [
                {"class_id": 0, "class_name": "x", "confidence": 0.5, "bbox": [0, 0, 1]}], 1.0)
        for bad in ("not-json", "[]", '{"frame_id":"../x"}',
                    '{"frame_id":"%s","detections":[{"bbox":[0,0,1,1],"confidence":2}]}' % identifier):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decode_detections(bad)


if __name__ == "__main__":
    unittest.main()
