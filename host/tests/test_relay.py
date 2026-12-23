"""Read-only recognition of a single observed route shape."""

import binascii
from dataclasses import replace
import json
from pathlib import Path
import unittest

from livolod.config import Device
from livolod.protocol import decode, rx_envelope
from livolod.relay import classify_forwarded_report, match_relay_confirmation

GATEWAY = "12345678"
ORIGIN = "11223344"
RELAY = "55667788"
DEVICES = {
    ORIGIN: Device(ORIGIN, "Origin", 0, 2, "0002"),
    RELAY: Device(RELAY, "Relay", 1, 1, "0001"),
}


def fixture():
    """Create a synthetic valid report without real device identities."""
    raw = bytearray.fromhex(
        "018801"
        + GATEWAY
        + RELAY
        + ORIGIN
        + "00000000a7109e05"
        + ORIGIN
        + "0002"
        + "0100030000000c59"
        + "0000"
    )
    raw[37:39] = binascii.crc_hqx(raw[21:37], 0xFFFF).to_bytes(2, "big")
    return bytes(raw)


class RelayTests(unittest.TestCase):
    def classify(self, raw, devices=DEVICES, gateway=GATEWAY, tag="a7"):
        """Apply the classifier with synthetic network defaults.

        @param raw Candidate frame bytes.
        @param devices Explicit registered peer mapping.
        @param gateway Explicit gateway identity.
        @param tag Explicit network tag.
        """
        return classify_forwarded_report(raw, gateway=gateway, tag=tag, devices=devices)

    def test_valid_read_only_evidence(self):
        """Recognize only the exact route with both registered peers."""
        result = self.classify(fixture())
        self.assertEqual(
            (result["relay"], result["origin"], result["state_bits"]),
            (RELAY, ORIGIN, 0),
        )
        self.assertEqual(result["kind"], "forwarded_state_candidate")
        value = bytearray(fixture())
        for flag in (0x10, 0x20, 0x22, 0x32, 0x42):
            value[20] = flag
            self.assertEqual(self.classify(bytes(value))["origin"], ORIGIN)
        for flag in (0x00, 0x11, 0x21, 0x23, 0x30, 0x31, 0x33, 0x40, 0x43, 0xFF):
            value[20] = flag
            self.assertIsNone(self.classify(bytes(value)))
        self.assertIsNone(self.classify(fixture(), devices={ORIGIN: DEVICES[ORIGIN]}))
        self.assertIsNone(self.classify(fixture(), devices={RELAY: DEVICES[RELAY]}))
        self.assertIsNone(
            self.classify(
                fixture(),
                devices=dict(
                    DEVICES, **{ORIGIN: replace(DEVICES[ORIGIN], suffix="0001")}
                ),
            )
        )

    def test_local_relay_observations_when_available(self):
        """Verify each exact added flag against private retained receive logs."""
        root = Path(__file__).resolve().parents[2] / ".local/relay"
        for filename, flag in (("mg02.log", 0x42), ("mg03.log", 0x22)):
            path = root / filename
            if not path.exists():
                self.skipTest("Private local relay logs not available")
            matches = 0
            for line in path.read_text().splitlines():
                try:
                    _, record = line.split(" ", 1)
                    _, _, _, raw = rx_envelope(record)
                    packet = decode(raw)
                except (ValueError, TypeError):
                    continue
                if (
                    len(raw) != 39
                    or packet.opcode != 5
                    or raw[20] != flag
                    or packet.source == packet.subject
                ):
                    continue
                if raw[11:15].hex() != packet.subject or raw[15:19] != bytes(4):
                    continue
                peers = {
                    packet.subject: Device(
                        packet.subject, "Origin", 0, 2, packet.suffix
                    ),
                    packet.source: Device(packet.source, "Relay", 1, 2, "0002"),
                }
                result = classify_forwarded_report(
                    raw, gateway=packet.destination, tag=packet.tag, devices=peers
                )
                if result is not None:
                    matches += 1
                    self.assertEqual(result["origin"], packet.subject)
                    self.assertEqual(result["relay"], packet.source)
            with self.subTest(capture=filename):
                self.assertGreater(matches, 0)

    def test_wrong_routes_and_corruption_are_rejected(self):
        """Reject incorrect route, network, body, length and checksum."""
        raw = fixture()
        for offset in (
            0,
            1,
            3,
            7,
            11,
            15,
            19,
            20,
            21,
            22,
            23,
            27,
            29,
            30,
            31,
            32,
            37,
            38,
        ):
            value = bytearray(raw)
            value[offset] ^= 0x80
            with self.subTest(offset=offset):
                self.assertIsNone(self.classify(bytes(value)))
        self.assertIsNone(self.classify(raw[:-1]))
        self.assertIsNone(self.classify(raw + b"\x00\x00"))
        self.assertIsNone(self.classify(raw, gateway="abcdef12"))
        self.assertIsNone(self.classify(raw, tag="a8"))
        for index in (31, 32):
            value = bytearray(raw)
            value[index] = 4
            value[37:] = binascii.crc_hqx(value[21:37], 0xFFFF).to_bytes(2, "big")
            self.assertIsNone(self.classify(bytes(value)))
        for offset in (21, 22, 23, 27, 29, 30):
            value = bytearray(raw)
            value[offset] ^= 1
            value[37:] = binascii.crc_hqx(value[21:37], 0xFFFF).to_bytes(2, "big")
            with self.subTest(valid_crc_offset=offset):
                self.assertIsNone(self.classify(bytes(value)))

    def test_retained_historical_observation_when_available(self):
        """Verify the capture without embedding its identities in the fixture."""
        path = (
            Path(__file__).resolve().parents[2]
            / "analysis/development/original-ec-live-20261025.json"
        )
        if not path.exists():
            self.skipTest("Historical capture not available")

        def records(value):
            """Yield the matching record from the nested capture.

            @param value Parsed capture value or nested structure.
            """
            if isinstance(value, dict):
                if value.get("frame") == 1701 and "raw_hex" in value:
                    yield value
                for item in value.values():
                    yield from records(item)
            elif isinstance(value, list):
                for item in value:
                    yield from records(item)

        row = next(records(json.loads(path.read_text())))
        peers = {
            row["subject_wire"]: Device(
                row["subject_wire"], "Origin", 0, 2, row["subject_suffix"]
            ),
            row["source_wire"]: Device(row["source_wire"], "Relay", 1, 2, "0002"),
        }
        result = classify_forwarded_report(
            bytes.fromhex(row["raw_hex"]),
            gateway=row["destination_wire"],
            tag=row["network_tag"],
            devices=peers,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["origin"], row["subject_wire"])
        self.assertEqual(result["relay"], row["source_wire"])


class RelayConfirmationTests(unittest.TestCase):
    def setUp(self):
        """Prepare two synthetic relays and a registered output target."""
        self.second = "99aabbcc"
        self.devices = dict(
            DEVICES, **{self.second: Device(self.second, "Second", 2, 1, "0001")}
        )
        self.request = bytearray.fromhex(
            "018801"
            + RELAY
            + GATEWAY
            + self.second
            + ORIGIN
            + "a73e8c02"
            + ORIGIN
            + "0002"
            + "0100010000000059"
            + "00000000"
        )
        self.request[37] = sum(self.request[21:37]) & 255
        self.report = bytearray(fixture())
        self.report[20] = 0x32
        self.report[31] = 1
        self.report[37:] = binascii.crc_hqx(self.report[21:37], 0xFFFF).to_bytes(
            2, "big"
        )
        self.args = dict(
            request=bytes(self.request),
            gateway=GATEWAY,
            tag="a7",
            devices=self.devices,
            baseline=(2, 9, 3),
            tx_ok=True,
            sent_at=100.0,
            received_at=100.4,
        )

    def test_extended_window(self):
        """Require a fresh token and positive send for late experimental returns."""
        args = dict(self.args, received_at=107.99, confirmation_seconds=8)
        self.assertIsNotNone(match_relay_confirmation(bytes(self.report), **args))
        for change in (
            dict(confirmation_seconds=4),
            dict(confirmation_seconds=9),
            dict(baseline=None),
            dict(baseline=(2, 9, 89)),
            dict(received_at=108),
            dict(tx_ok=False),
        ):
            self.assertIsNone(
                match_relay_confirmation(bytes(self.report), **dict(args, **change))
            )

    def test_direct_broadcast_opt_in(self):
        """Accept only fresh, exact native broadcasts when opted in."""
        report = bytearray(self.report)
        report[3:7] = bytes.fromhex("ffffffff")
        report[7:11] = bytes.fromhex(ORIGIN)
        report[11:19] = bytes(8)
        report[20] = 0x33
        self.assertIsNone(match_relay_confirmation(bytes(report), **self.args))
        args = dict(self.args, direct_broadcast=True)
        result = match_relay_confirmation(bytes(report), **args)
        self.assertEqual((result["kind"], result["relay"]), ("direct_broadcast", None))
        for change in (
            dict(direct_broadcast=1),
            dict(baseline=None),
            dict(baseline=(2, result["counter"], 3)),
            dict(baseline=(2, 9, 89)),
            dict(tx_ok=False),
            dict(received_at=100.0),
            dict(received_at=104.0),
        ):
            self.assertIsNone(
                match_relay_confirmation(bytes(report), **dict(args, **change))
            )
        for offset in (3, 7, 11, 15, 19, 20, 21, 22, 23, 27, 31, 32, 33, 34, 36, 37):
            value = bytearray(report)
            value[offset] ^= 1
            if 21 <= offset <= 36:
                value[37:] = binascii.crc_hqx(value[21:37], 0xFFFF).to_bytes(2, "big")
            self.assertIsNone(match_relay_confirmation(bytes(value), **args), offset)

    def test_explicit_additional_return_relay(self):
        """Require explicit registration, fresh token and changed counter."""
        extra = "aabbccdd"
        self.devices[extra] = Device(extra, "Extra", 3, 1, "0001")
        report = bytearray(self.report)
        report[7:11] = bytes.fromhex(extra)
        self.assertIsNone(match_relay_confirmation(bytes(report), **self.args))
        args = dict(self.args, return_relay=extra)
        evidence = match_relay_confirmation(bytes(report), **args)
        self.assertEqual(evidence["relay"], extra)
        for change in (
            dict(return_relay=RELAY),
            dict(return_relay=ORIGIN),
            dict(return_relay="ffffffff"),
            dict(return_relay="12345678"),
            dict(baseline=None),
            dict(baseline=(2, evidence["counter"], 3)),
            dict(baseline=(2, 9, 89)),
            dict(tx_ok=False),
            dict(received_at=100.0),
        ):
            self.assertIsNone(
                match_relay_confirmation(bytes(report), **dict(args, **change))
            )
        for offset in (3, 11, 15, 19, 20, 23, 27, 31, 32, 36, 37):
            corrupted = bytearray(report)
            corrupted[offset] ^= 1
            self.assertIsNone(match_relay_confirmation(bytes(corrupted), **args))

    def test_matching_report_and_both_registered_return_relays(self):
        """Only a successful bounded matching return becomes evidence."""
        self.assertIsNotNone(match_relay_confirmation(bytes(self.report), **self.args))
        value = bytearray(self.report)
        value[7:11] = bytes.fromhex(self.second)
        self.assertIsNotNone(match_relay_confirmation(bytes(value), **self.args))
        self.assertIsNotNone(
            match_relay_confirmation(
                bytes(self.report), **dict(self.args, baseline=None)
            )
        )

    def test_reject_invalid_bounds_and_transaction_fields(self):
        """Reject absent TX, stale reports, wrong state/token and unchanged baseline."""
        for change in (
            dict(tx_ok=False),
            dict(tx_ok=1),
            dict(received_at=99.9),
            dict(received_at=104),
            dict(received_at=float("nan")),
            dict(sent_at=True),
            dict(baseline=(0, 12, 89)),
            dict(baseline=[0, 12, 89]),
            dict(tag="a8"),
        ):
            with self.subTest(change=change):
                self.assertIsNone(
                    match_relay_confirmation(
                        bytes(self.report), **dict(self.args, **change)
                    )
                )
        for offset in (3, 7, 11, 15, 19, 20, 23, 27, 29, 30, 31, 32, 36, 37):
            value = self.report.copy()
            value[offset] ^= 1
            if 21 <= offset < 37:
                value[37:] = binascii.crc_hqx(value[21:37], 0xFFFF).to_bytes(2, "big")
            with self.subTest(offset=offset):
                self.assertIsNone(match_relay_confirmation(bytes(value), **self.args))

    def test_reject_unregistered_and_unrelated_paths(self):
        """Both outbound relays and origin must be registered and match the path."""
        for device in (ORIGIN, RELAY, self.second):
            peers = dict(self.devices)
            del peers[device]
            self.assertIsNone(
                match_relay_confirmation(
                    bytes(self.report), **dict(self.args, devices=peers)
                )
            )
        for offset in (3, 7, 11, 15, 19, 20, 22, 23, 27, 31, 32, 36, 37):
            value = self.request.copy()
            value[offset] ^= 1
            if 21 <= offset < 37:
                value[37] = sum(value[21:37]) & 255
            with self.subTest(offset=offset):
                self.assertIsNone(
                    match_relay_confirmation(
                        bytes(self.report), **dict(self.args, request=bytes(value))
                    )
                )

    def test_private_trial09_when_available(self):
        """Replay the saved outbound and returned frame without recording identities."""
        path = Path(__file__).resolve().parents[2] / ".local/relay/trial09.txt"
        if not path.exists():
            self.skipTest("Private local trial unavailable")
        lines = path.read_text().splitlines()
        request = bytes.fromhex(
            next(line.split()[-1] for line in lines if line.startswith("planned "))
        )
        raw = bytes.fromhex(
            next(
                line.split()[-1]
                for line in lines
                if line.startswith("observer ") and len(line.split()[-1]) == 78
            )
        )
        packet = decode(raw)
        first, second = request[3:7].hex(), request[11:15].hex()
        peers = {
            packet.subject: Device(packet.subject, "Target", 0, 2, packet.suffix),
            first: Device(first, "First", 1, 2, "0002"),
            second: Device(second, "Second", 2, 2, "0002"),
        }
        self.assertIsNotNone(
            match_relay_confirmation(
                raw,
                request=request,
                gateway=request[7:11].hex(),
                tag=packet.tag,
                devices=peers,
                baseline=None,
                tx_ok=True,
                sent_at=100,
                received_at=100.5,
            )
        )

    def test_second_historical_route_flag_when_available(self):
        """Decode the independent retained capture and verify its one-gang route."""
        from tools.decode_ec import analyze

        path = (
            Path(__file__).resolve().parents[2]
            / "captured/development/original-ec-75710834-control-01-nrf52840.pcapng"
        )
        if not path.exists():
            self.skipTest("Historical capture not available")
        rows, _ = analyze(path, skip_unknown=True)
        row = next(item for item in rows if item["frame"] == 472)
        self.assertEqual(row["route_flags"], "20")
        peers = {
            row["subject_wire"]: Device(
                row["subject_wire"], "Origin", 0, 1, row["subject_suffix"]
            ),
            row["source_wire"]: Device(row["source_wire"], "Relay", 1, 2, "0002"),
        }
        result = classify_forwarded_report(
            bytes.fromhex(row["raw_hex"]),
            gateway=row["destination_wire"],
            tag=row["network_tag"],
            devices=peers,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["origin"], row["subject_wire"])
        self.assertEqual(result["relay"], row["source_wire"])
