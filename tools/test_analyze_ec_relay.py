"""Offline path and response matching using public fixtures and synthetic routes."""

import binascii
import unittest
from unittest.mock import patch

from analyze_ec_relay import analyze
from decode_ec import ROOT, read_pcapng

CAPTURE = ROOT / "captured/ec_set_on_off_on_off.pcapng"
GW, TARGET, A, B = "10101010", "20202020", "30303030", "40404040"


def wire(number, src, dst, seq, route="0000000000000000", flags=0, tag=1, token=None):
    """Adapt a captured direct template for a synthetic path.

    @param number Template frame number (15 command, 16 report, 17 ACK).
    @param src Immediate transmitter.
    @param dst Immediate receiver.
    @param seq Per-path MAC sequence.
    @param route Concatenated routing slots.
    @param flags Routing flags octet.
    @param tag Synthetic network tag.
    @param token Optional replacement token for commands or reports.
    """
    raw = bytearray(next(r for i, _, r, _ in read_pcapng(CAPTURE) if i == number))
    raw[2] = seq
    raw[3:19] = bytes.fromhex(dst + src + route)
    raw[19:21] = bytes((tag, flags))
    raw[23:27] = bytes.fromhex(TARGET)
    if token is not None:
        raw[36] = token
    if number == 16:
        raw[37:] = binascii.crc_hqx(raw[21:37], 65535).to_bytes(2, "big")
    else:
        raw[37] = sum(raw[21:37]) & 255
    return bytes(raw)


def inspect(events, **options):
    """Inject timed packets into the real decoder and correlation logic.

    @param events Sequence of (microseconds, MAC bytes) tuples.
    @param options Overrides for matching windows.
    """
    rows = [
        (n, us / 1e6, raw, dict(channel=11, channel_page=0))
        for n, (us, raw) in enumerate(events, 1)
    ]
    with patch("analyze_ec_relay.read_pcapng", return_value=rows):
        return analyze(None, GW, TARGET, **options)


class RelayAnalysis(unittest.TestCase):
    def test_broadcast_returns(self):
        """Keep valid broadcast copies separate from outbound delivery evidence."""
        for flags in (0x23, 0x43):
            rows = [
                (0, wire(16, TARGET, "ffffffff", 51, flags=flags)),
                (5000, wire(16, A, GW, 51, TARGET + "00000000", flags - 1)),
                (6000, wire(16, A, GW, 52, TARGET + "00000000", flags - 1)),
                (7000, wire(16, A, GW, 51, TARGET + "00000000", flags - 1, tag=2)),
                (8000, wire(16, A, GW, 51, TARGET + "00000000", flags - 1, token=211)),
                (9000, wire(16, A, GW, 51, B + "00000000", flags - 1)),
                (22000, wire(16, A, GW, 51, TARGET + "00000000", flags - 1)),
            ]
            result = inspect(rows)
            self.assertEqual(result["gateway_requests"], 0)
            pairs = result["broadcast_return_candidates"]
            self.assertEqual([(p["copy_frame"], p["relay"]) for p in pairs], [(2, A)])

    def test_public_capture(self):
        """Check original direct commands and ACKs without a private fixture."""
        result = analyze(CAPTURE)
        self.assertEqual(result["gateway_requests"], 7)
        self.assertEqual(result["outcomes"], {"exact_match": 4})
        self.assertEqual(result["forwarded_requests"], 0)
        first = result["groups"][0]["responses"][0]
        self.assertEqual(first["hops"][0]["frame"], 16)
        self.assertEqual(first["ack"][0]["frame"], 17)
        self.assertEqual(analyze(CAPTURE, gateway=GW)["gateway_requests"], 0)
        self.assertEqual(analyze(CAPTURE, target=TARGET)["groups"], [])

    def test_two_relays_and_return_path(self):
        """Keep route changes separate from the preserved body and sequence."""
        events = [
            (0, wire(15, GW, A, 105, B + TARGET, 0x3E)),
            (2665, wire(15, A, B, 105, TARGET + "00000000", 0x30)),
            (5023, wire(15, B, TARGET, 105, flags=0x31)),
            (200000, wire(16, TARGET, A, 224)),
            (202379, wire(16, A, GW, 224, TARGET + "00000000")),
            (204477, wire(17, GW, A, 224, TARGET + "00000000")),
            (206971, wire(17, A, TARGET, 224)),
        ]
        result = inspect(events)
        group = result["groups"][0]
        hops = group["requests"][0]["hops"]
        self.assertEqual([h["flags"] for h in hops], ["3e", "30", "31"])
        self.assertEqual([h.get("hop_us") for h in hops], [None, 2665, 2358])
        self.assertEqual((hops[0]["a"], hops[0]["b"]), (B, TARGET))
        self.assertEqual(result["forwarded_requests"], 1)
        reply = group["responses"][0]
        self.assertEqual([h["src"] for h in reply["hops"]], [TARGET, A])
        self.assertEqual([h["src"] for h in reply["ack"]], [GW, A])
        self.assertEqual(reply["ack"][0]["ack_delay_us"], 2098)
        self.assertEqual(group["outcome"], "exact_match")

    def test_errors_and_incomplete_paths(self):
        """Reject wrong sequence, source, tag, body, checksum and late hops."""
        bad = bytearray(wire(16, TARGET, GW, 2))
        bad[37] ^= 1
        result = inspect(
            [
                (0, wire(15, GW, A, 1)),
                (1, wire(15, A, TARGET, 2)),
                (2, wire(15, B, TARGET, 1)),
                (3, wire(15, A, TARGET, 1, tag=2)),
                (4, wire(15, A, TARGET, 1, token=253)),
                (21000, wire(15, A, TARGET, 1)),
                (22000, bad),
                (23000, wire(16, TARGET, B, 3)),
                (24000, wire(16, TARGET, GW, 4, tag=2)),
                (4000001, wire(16, TARGET, GW, 5)),
            ]
        )
        self.assertEqual(result["forwarded_requests"], 0)
        self.assertEqual(result["routed_requests"], 1)
        self.assertEqual(result["capture"]["bad_checksum"], 1)
        self.assertEqual(result["outcomes"], {"no_observed_reply": 1})
        self.assertFalse(result["groups"][0]["window_truncated"])
        self.assertEqual(len(result["unmatched_reports"]), 3)

    def test_late_token_and_state_only(self):
        """Attribute delayed tokens once and distinguish a state-only observation."""
        result = inspect(
            [
                (0, wire(15, GW, TARGET, 1, token=11)),
                (200000, wire(15, GW, TARGET, 2, token=12)),
                (220000, wire(16, TARGET, GW, 3, token=11)),
                (230000, wire(16, TARGET, GW, 4, token=13)),
                (240000, wire(17, GW, TARGET, 5)),
            ]
        )
        old, new = result["groups"]
        self.assertTrue(old["responses"][0]["superseded"])
        self.assertTrue(old["superseded_in_window"])
        self.assertEqual(
            new["earlier_token_reports"],
            [{"frame": 3, "token": 11, "state_match": True}],
        )
        self.assertEqual(new["outcome"], "state_only")
        self.assertFalse(new["responses"][0]["token_match"])
        self.assertEqual(new["responses"][0]["ack"], [])
        self.assertTrue(new["window_truncated"])

    def test_only_old_reply_and_reused_token(self):
        """Do not conflate an earlier token with silence or a unique token match."""
        events = [
            (0, wire(15, GW, TARGET, 1, token=11)),
            (200000, wire(15, GW, TARGET, 2, token=12)),
            (230000, wire(16, TARGET, GW, 3, token=11)),
        ]
        latest = inspect(events)["groups"][-1]
        self.assertEqual(latest["outcome"], "earlier_token_only")
        self.assertFalse(latest["responses"])
        events.extend(
            [
                (400000, wire(15, GW, TARGET, 4, token=11)),
                (430000, wire(16, TARGET, GW, 5, token=11)),
            ]
        )
        report = inspect(events)["groups"][-1]["responses"][0]
        self.assertEqual(report["token_candidates"], 2)
        self.assertEqual(report["preceding_request_frame"], 4)


if __name__ == "__main__":
    unittest.main()
