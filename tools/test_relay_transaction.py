"""Offline end-to-end trials with the real route builder and UART policy."""

import binascii
import unittest
from unittest.mock import Mock, patch

import test_relay_trial as spare
from livolod.config import Device
from relay_transaction import routed_output


def report():
    """Create a valid single-forward return to the synthetic gateway."""
    data = bytes.fromhex(
        "018843 22222222 33333333 11111111 00000000 b132 9e05 11111111 0002 0100010200006394"
    )
    return data + binascii.crc_hqx(data[21:], 65535).to_bytes(2, "big")


class TransactionTests(unittest.TestCase):
    def setUp(self):
        """Use an idle emulated adapter with a fixed session and explicit route."""
        self.spare = spare.TrialTests()
        self.spare.setUp()
        self.args = dict(
            self.spare.args,
            second_relay="44444444",
            sequence=87,
            token=148,
            devices={
                n: Device(n, n, i, 2)
                for i, n in enumerate(("11111111", "33333333", "44444444"))
            },
            baseline=(2, 98, 116),
            trailer=bytes.fromhex("849900"),
            clock=Mock(side_effect=[10.0, 10.02]),
        )
        self.receive = Mock(return_value=[(10.3, report())])

    def trial(self):
        """Run the sender with synthetic UART responses and monotonic arrivals."""
        self.spare.cmd.side_effect = self.spare.responses
        with patch("relay_trial.secrets.token_hex", return_value="1" * 16):
            return routed_output(self.spare.cmd, self.receive, **self.args)

    def test_confirm(self):
        """Ignore invalid and pre-acceptance copies and stop at the first valid return."""
        self.receive.return_value = [
            (10.01, report()),
            (10.2, report()[:-1]),
            (10.3, report()),
            (10.6, report()),
        ]
        result = self.trial()
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["confirmation"]["relay"], "33333333")
        self.assertAlmostEqual(result["elapsed_ms"], 300)
        self.receive.assert_called_once_with(14.0)
        self.assertEqual(
            self.spare.cmd.call_args_list[9].args[0].split()[-1], result["request"]
        )
        self.assertEqual(self.spare.cmd.call_count, 14)

    def test_timeout(self):
        """Keep pre-acceptance and late evidence out of confirmation."""
        self.receive.return_value = [(10.01, report()), (14.1, report())]
        self.assertEqual(self.trial()["status"], "unconfirmed")

    def test_no_tx(self):
        """Neither an adapter rejection nor a generic OK confirms a command."""
        for code in ("ERR TX 2", "OK"):
            self.spare.responses[9] = code
            self.args["clock"] = Mock(return_value=10.0)
            self.assertIsNone(self.trial()["confirmation"])
        self.receive.assert_not_called()

    def test_unregistered(self):
        """Refuse a route with a missing peer before sending any UART request."""
        del self.args["devices"]["44444444"]
        with self.assertRaises(ValueError):
            self.trial()
        self.spare.cmd.assert_not_called()

    def test_stale(self):
        """Reject a token matching the previous state even if the bits differ."""
        self.args["baseline"] = (3, 99, 148)
        with self.assertRaises(ValueError):
            self.trial()
        self.spare.cmd.assert_not_called()

    def test_cleanup_timeout(self):
        """Surface failed cleanup even if a matching return is queued."""
        self.spare.responses[10] = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.trial()
        self.receive.assert_not_called()
        self.assertEqual(self.spare.cmd.call_count, 11)

    def test_ineligible_route(self):
        """Ignore a different route flag even when the report CRC remains valid."""
        raw = bytearray(report())
        raw[20] = 0x22
        self.receive.return_value = [(10.5, bytes(raw))]
        self.assertEqual(self.trial()["status"], "unconfirmed")

    def test_no_receive_after_busy(self):
        """Return a distinct busy status with no confirmation or retry."""
        self.spare.responses[9] = "ERR TX 2"
        self.assertEqual(self.trial()["status"], "busy")
        self.receive.assert_not_called()
        self.assertEqual(self.spare.cmd.call_count, 14)
