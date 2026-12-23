"""Synthetic two-relay return evidence and exclusion tests."""

import unittest
from livolod.config import Device
from livolod.relay import match_relay_confirmation
from relay_return import return_candidate
import test_relay_transaction as one


class ReturnTests(unittest.TestCase):
    def setUp(self):
        """Generate a legitimate command and an independently named return path."""
        trial = one.TransactionTests()
        trial.setUp()
        extra = "55555555"
        devices = trial.args["devices"]
        devices[extra] = Device(extra, "extra", 3, 2)
        self.args = dict(
            request=bytes.fromhex(trial.trial()["request"]),
            path=(extra, "33333333"),
            gateway="22222222",
            tag="b1",
            devices=devices,
            baseline=trial.args["baseline"],
            sent_at=10.0,
            received_at=13.0,
            tx_ok=True,
        )
        raw = one.report()
        self.raw = raw[:11] + bytes.fromhex(extra) + raw[11:15] + raw[19:]

    def test_isolated(self):
        """Only the diagnostic can recognize the explicitly selected return."""
        evidence = return_candidate(self.raw, **self.args)
        self.assertEqual(evidence["path"], self.args["path"])
        args = dict(self.args)
        del args["path"]
        self.assertIsNone(match_relay_confirmation(self.raw, **args))

    def test_rejections(self):
        """Reject wrong routes, incorrect fields, stale reports and bad CRCs."""
        for offset in (3, 7, 11, 15, 19, 20, 23, 27, 31, 32, 36, 37):
            raw = bytearray(self.raw)
            raw[offset] ^= 1
            self.assertIsNone(return_candidate(bytes(raw), **self.args))
        for change in (
            dict(path=self.args["path"][::-1]),
            dict(tx_ok=False),
            dict(devices={}),
            dict(baseline=None),
            dict(received_at=14.0),
        ):
            self.assertIsNone(return_candidate(self.raw, **dict(self.args, **change)))

    def test_return_hops(self):
        """Correlate an exact return across clock wrap and reject timing ambiguity."""
        from relay_return import return_hops

        prefix = bytes.fromhex("018843ffffffff")
        tail = bytes.fromhex("b133") + self.raw[21:]
        rows = [
            ("x", 1, 2**32 - 5, prefix + bytes.fromhex("11111111") + bytes(8) + tail),
            ("x", 2, 1, prefix + bytes.fromhex("555555551111111100000000") + tail),
            ("x", 3, 8, self.raw),
        ]
        result = return_hops(self.raw, rows, ticks_hz=1000)
        self.assertTrue(result["complete"])
        self.assertEqual((result["first_us"], result["second_us"]), (6000, 7000))
        slower = return_hops(self.raw, rows, ticks_hz=500)
        self.assertTrue(slower["complete"])
        self.assertEqual(slower["span_us"], 26000)
        for i in range(3):
            missing = rows[:i] + rows[i + 1 :]
            self.assertFalse(return_hops(self.raw, missing, ticks_hz=1000)["complete"])
        self.assertFalse(
            return_hops(self.raw, rows, ticks_hz=1000, hop_us=6999)["complete"]
        )
        for bad in [
            ("y", 4, 9, self.raw),
            ("x", 4, 9, self.raw),
            ("x", 4, 0, self.raw),
        ]:
            with self.assertRaises(ValueError):
                return_hops(self.raw, rows + [bad], ticks_hz=1000)

    def test_strict_freshness(self):
        """Reject ambiguous time, reused tokens and invalid intermediate identities."""
        for change in (
            dict(sent_at=13.0),
            dict(received_at=float("nan")),
            dict(tx_ok=1),
            dict(baseline=(0, 2, self.raw[36])),
            dict(path=("55555555", "44444444")),
        ):
            self.assertIsNone(return_candidate(self.raw, **dict(self.args, **change)))
        for peer in ("55555555", "33333333", "11111111", "44444444"):
            devices = self.args["devices"].copy()
            del devices[peer]
            self.assertIsNone(
                return_candidate(self.raw, **dict(self.args, devices=devices))
            )

    def test_body_changes_with_correct_crc(self):
        """A valid application CRC does not excuse a mismatched report."""
        import binascii

        for offset in (21, 22, 23, 27, 29, 30, 31, 32, 36):
            raw = bytearray(self.raw)
            raw[offset] ^= 1
            raw[37:] = binascii.crc_hqx(raw[21:37], 65535).to_bytes(2, "big")
            self.assertIsNone(return_candidate(bytes(raw), **self.args))
