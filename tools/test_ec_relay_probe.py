"""One- and two-relay output projections from synthetic wire identities."""

import binascii
import unittest
from ec_relay_probe import (
    expected_forward,
    expected_two_forwards,
    matches_forward,
    relay_request,
    two_relay_request,
    verify_two_relay_chain,
)


def checked(prefix):
    """Append the EC application sum and a template trailer.

    @param prefix Hexadecimal first 37 MAC bytes.
    """
    raw = bytes.fromhex(prefix)
    return raw + bytes([sum(raw[21:37]) & 255]) + bytes.fromhex("849906")


DIRECT = checked(
    "018868 11111111 22222222 00000000 11111111 b11e 8c02 11111111 0001 0100010000000004"
)
VIA = "33333333"


class RelayTemplates(unittest.TestCase):
    def test_two_relay_wire_pattern(self):
        """Check each address transition and the preserved application body."""
        request = two_relay_request(DIRECT, VIA, "44444444")
        self.assertEqual(
            request,
            checked(
                "018868 33333333 22222222 44444444 11111111 b13e 8c02 11111111 0001 0100010000000004"
            ),
        )
        self.assertEqual(
            expected_two_forwards(request),
            (
                checked(
                    "018868 44444444 33333333 11111111 00000000 b130 8c02 11111111 0001 0100010000000004"
                ),
                checked(
                    "018868 11111111 44444444 00000000 00000000 b131 8c02 11111111 0001 0100010000000004"
                ),
            ),
        )
        with self.assertRaises(ValueError):
            expected_forward(request)

    def test_two_relay_rejections(self):
        """Reject loops, malformed slots and invalid first-hop envelopes."""
        request = two_relay_request(DIRECT, VIA, "44444444")
        for second in ("00000000", "ffffffff", "11111111", "22222222", VIA):
            with self.assertRaises(ValueError):
                two_relay_request(DIRECT, VIA, second)
            with self.assertRaises(ValueError):
                expected_two_forwards(
                    request[:11] + bytes.fromhex(second) + request[15:]
                )
        with self.assertRaises(ValueError):
            two_relay_request(DIRECT, "ABCDEF12", "abcdef12")
        with self.assertRaises(ValueError):
            two_relay_request(DIRECT, VIA, "invalid")
        for bad in (
            DIRECT,
            relay_request(DIRECT, VIA),
            request[:-1],
            request[:3] + request[23:27] + request[7:],
            request[:15] + bytes(4) + request[19:],
            request[:20] + b"\x2e" + request[21:],
            request[:37] + bytes([request[37] ^ 1]) + request[38:],
            *expected_two_forwards(request),
        ):
            with self.assertRaises(ValueError):
                expected_two_forwards(bad)

    def test_wire_patterns(self):
        """Check each full projection against independently specified headers."""
        for flags, sent, forwarded in [(0x2E, "2e", "20"), (0x4E, "4e", "40")]:
            request = relay_request(DIRECT, VIA, flags=flags)
            self.assertEqual(
                request,
                checked(
                    f"018868 33333333 22222222 11111111 11111111 b1{sent} 8c02 11111111 0001 0100010000000004"
                ),
            )
            expected = checked(
                f"018868 11111111 33333333 11111111 00000000 b1{forwarded} 8c02 11111111 0001 0100010000000004"
            )
            self.assertEqual(expected_forward(request), expected)
            stamped = expected[:38] + bytes.fromhex("213006")
            self.assertEqual(expected_forward(request, trailer=stamped[38:]), stamped)
            self.assertTrue(matches_forward(request, stamped))
            for i in range(38):
                changed = bytearray(stamped)
                changed[i] ^= 1
                self.assertFalse(matches_forward(request, bytes(changed)), i)
            for wrong in (stamped[:-1], stamped + b"\x00", DIRECT, request):
                self.assertFalse(matches_forward(request, wrong))

    def test_two_outputs_preserved(self):
        """Retain a two-output body, including a nonzero state and transaction token."""
        raw = checked(
            "0188ff 11111111 22222222 00000000 11111111 a71e 8c02 11111111 0002 0100020200000010"
        )
        routed = relay_request(raw, "ABCDEF12")
        self.assertEqual(routed[3:7], bytes.fromhex("abcdef12"))
        self.assertEqual(expected_forward(routed)[21:], raw[21:])

    def test_invalid_inputs(self):
        """Reject invalid identities, nested routes and unsupported wire layouts."""
        for via in (
            "00000000",
            "ffffffff",
            "11111111",
            "22222222",
            "abc",
            "xx111111",
            " 1234567",
        ):
            with self.assertRaises(ValueError):
                relay_request(DIRECT, via)
        for flags in (0x1E, 0x3E, 0x20, 0x40):
            with self.assertRaises(ValueError):
                relay_request(DIRECT, VIA, flags=flags)
        routed = relay_request(DIRECT, VIA)
        for raw in (DIRECT[:-1], DIRECT + b"\x00", routed, expected_forward(routed)):
            with self.assertRaises(ValueError):
                relay_request(raw, VIA)
        for i, value in (
            (0, 0),
            (3, 0),
            (11, 1),
            (15, 0),
            (19, 255),
            (20, 0x2E),
            (22, 5),
            (28, 3),
            (31, 2),
            (32, 2),
            (35, 1),
            (36, 0),
            (37, 0),
        ):
            changed = bytearray(DIRECT)
            changed[i] = value
            if i != 37:
                changed[37] = sum(changed[21:37]) & 255
            with self.assertRaises(ValueError, msg=str(i)):
                relay_request(bytes(changed), VIA)
        for malformed in (
            DIRECT,
            routed[:11] + bytes(4) + routed[15:],
            routed[:20] + b"\x3e" + routed[21:],
        ):
            with self.assertRaises(ValueError):
                expected_forward(malformed)
        with self.assertRaises(ValueError):
            expected_forward(routed, trailer=b"\0")


class ChainEvidence(unittest.TestCase):
    def setUp(self):
        """Create a single-clock trace with different trailers and a matching return."""
        self.request = two_relay_request(DIRECT, VIA, "44444444")
        middle, final = expected_two_forwards(self.request)
        native = bytes.fromhex(
            "018842 ffffffff 11111111 00000000 00000000 b133 9e05 11111111 0001 0100010000006304"
        )
        native += binascii.crc_hqx(native[21:], 65535).to_bytes(2, "big")
        reply = (
            bytes.fromhex("018842 22222222 44444444 11111111 00000000 b132")
            + native[21:]
        )
        self.rows = [
            ("mg", 1, 100, self.request),
            ("mg", 3, 2618, middle[:38] + bytes.fromhex("1b2f00")),
            ("mg", 4, 5214, final[:38] + bytes.fromhex("982e01")),
            ("mg", 9, 211073, native),
            ("mg", 10, 216686, reply),
        ]

    def verify(self, rows):
        """Apply the default matching limits at one megahertz.

        @param rows Synthetic adapter records in arrival order.
        """
        return verify_two_relay_chain(self.request, rows, ticks_hz=1000000)

    def test_chain_and_wrap(self):
        """Recover the same timings through wrapping adapter and record counters."""
        for shift in (0, 0xFFFFFFFF):
            rows = [
                (a, (n + shift - 3) % 2**32, (t + shift - 1000) % 2**32, b)
                for a, n, t, b in self.rows
            ]
            result = self.verify(rows)
            self.assertTrue(result["return_verified"])
            self.assertEqual([f["hop_us"] for f in result["forwards"]], [2518, 2596])
            self.assertEqual(result["response"]["elapsed_us"], 210973)
            self.assertEqual(result["return_hop"]["hop_us"], 5613)
            self.assertEqual(result["return_hop"]["relay"], "44444444")

    def test_reject_false_hops(self):
        """A missing request, wrong bytes, late second hop or tied ticks cannot prove a path."""
        self.assertFalse(self.verify(self.rows[1:])["chain_verified"])
        for index in (0, 1, 2):
            original = self.rows[index]
            for byte in range(41 if index == 0 else 38):
                raw = bytearray(original[3])
                raw[byte] ^= 1
                rows = self.rows.copy()
                rows[index] = (*original[:3], bytes(raw))
                self.assertFalse(self.verify(rows)["chain_verified"], (index, byte))
        for ticks in (2618, 22619):
            rows = self.rows.copy()
            rows[2] = ("mg", 4, ticks, rows[2][3])
            self.assertFalse(self.verify(rows)["chain_verified"])

    def test_clock_and_identity(self):
        """Reject mixed clocks, reversed records and ambiguous repeated requests."""
        for last in (
            ("other", 11, 217000),
            ("mg", 8, 217000),
            ("mg", 11, 215000),
        ):
            with self.assertRaises(ValueError):
                self.verify(self.rows + [(*last, self.rows[-1][3])])
        with self.assertRaises(ValueError):
            self.verify(self.rows + [("mg", 11, 217000, self.request)])

    def test_return_from_retransmission(self):
        """Match a later native copy only with its own sequence and unchanged report."""
        native, forwarded = (bytearray(row[3]) for row in self.rows[-2:])
        native[2] = forwarded[2] = 67
        rows = self.rows[:4] + [
            ("mg", 11, 420000, bytes(native)),
            ("mg", 12, 425000, bytes(forwarded)),
        ]
        result = self.verify(rows)
        self.assertEqual(result["response"]["rx_id"], 9)
        self.assertEqual(result["return_origin"]["rx_id"], 11)
        self.assertEqual(result["return_hop"]["rx_id"], 12)
        self.assertFalse(self.verify(rows[:4] + rows[5:])["return_verified"])
        rows[-1] = ("mg", 12, 440001, bytes(forwarded))
        self.assertFalse(self.verify(rows)["return_verified"])

    def test_return_requires_native_and_exact_copy(self):
        """Do not combine a valid return with another report or wrong route."""
        for index, positions in (
            (3, (3, 7, 11, 19, 20, 23, 28, 31, 32, 36, 37)),
            (4, (2, 3, 7, 11, 15, 19, 20, 35, 38)),
        ):
            for pos in positions:
                rows = self.rows.copy()
                raw = bytearray(rows[index][3])
                raw[pos] ^= 1
                if 21 <= pos < 37:
                    raw[37:] = binascii.crc_hqx(raw[21:37], 65535).to_bytes(2, "big")
                rows[index] = (*rows[index][:3], bytes(raw))
                result = self.verify(rows)
                self.assertTrue(result["chain_verified"])
                self.assertEqual(result["response_verified"], index == 4)
                self.assertFalse(result["return_verified"])
        result = verify_two_relay_chain(
            self.request, self.rows, ticks_hz=1000000, response_us=210972
        )
        self.assertFalse(result["response_verified"])
        self.assertFalse(self.verify(self.rows[:3] + self.rows[4:])["return_verified"])


if __name__ == "__main__":
    unittest.main()
