"""Offline signal selection on synthetic registered relays."""

import unittest
from livolod.config import Device
from relay_signal import select_first_hop
from test_relay_transaction import report


class Signals(unittest.TestCase):
    def setUp(self):
        """Use two eligible peers and a separate report origin."""
        self.a, self.b = "33333333", "55555555"
        self.devices = {
            d: Device(d, d, i, 2) for i, d in enumerate([self.a, self.b, "11111111"])
        }

    def rows(self, peer, levels):
        """Create distinct forwarded observations from peer at given dBm levels.

        @param peer Immediate transmitter ID.
        @param levels Synthetic RSSI readings.
        """
        raw = bytearray(report())
        raw[7:11] = bytes.fromhex(peer)
        rows = []
        for i, level in enumerate(levels):
            raw[2] = i
            rows.append((90, f"RX {i} 3 {level} 120 39 {raw.hex()}"))
        return rows

    def choose(self, rows, previous=None):
        """Evaluate the chosen relay with a fixed clock.

        @param rows Timestamped synthetic records.
        @param previous Previously selected peer.
        """
        return select_first_hop(
            rows,
            now=100,
            candidates=[self.a, self.b],
            devices=self.devices,
            tag="b1",
            previous=previous,
        )[0]

    def test_switch(self):
        """Prefer the stronger median, tolerating one outlier and minor fading."""
        a = self.rows(self.a, [-80, -81, -30])
        self.assertEqual(self.choose(a + self.rows(self.b, [-76, -76]), self.a), self.b)
        self.assertEqual(self.choose(a + self.rows(self.b, [-77, -77]), self.a), self.a)
        self.assertEqual(self.choose(a + self.rows(self.b, [-90, -90]), self.b), self.a)

    def test_invalid(self):
        """Ignore duplicates, stale or future evidence, corruption and foreign tags."""
        row = self.rows(self.a, [-61])[0]
        line = self.rows(self.a, [-61, -62])[1][1]
        bad = [
            (55, line),
            (101, line),
            (90, line.replace("b132", "a732")),
            (90, line[:-2] + "00"),
            (90, "bad"),
        ]
        self.assertIsNone(self.choose([row, row] + bad, self.a))
        self.assertEqual(
            self.choose([row] + self.rows(self.b, [-90, -89]), self.a), self.b
        )
