"""Check that the experimental observer cannot activate the radio network."""

import unittest
from unittest.mock import Mock, patch

from livolod import FIRMWARE_COMPAT_VERSION
from livolod.observe import check_idle, query, sample
from livolod.protocol import frame


class ObserverTests(unittest.TestCase):
    def test_idle_only(self):
        """Require all three read-only checks and fail on an armed adapter."""
        port = Mock()
        port.write.side_effect = len
        replies = [
            f"RSP 10000000 OK board=codm-cc2652p proto=3 fw_version={FIRMWARE_COMPAT_VERSION}\n".encode(),
            b"RSP 10000000 OK receiving=0 trial=0\n",
            b"RSP 10000000 OK armed=0 ack=0 peers=0 lease=0 channel=11 tx=0 ack_tx=0 rx=7\n",
        ]
        with patch("livolod.observe.secrets.randbelow", return_value=0):
            port.readline.side_effect = replies
            self.assertEqual(check_idle(port), 7)
            self.assertEqual(
                [c.args[0].split()[1] for c in port.write.call_args_list],
                [b"VERSION", b"UPDATE_STATUS", b"STATUS"],
            )
            for field in (b"armed", b"ack", b"peers", b"lease", b"tx", b"ack_tx"):
                port.readline.side_effect = replies[:2] + [
                    replies[2].replace(field + b"=0", field + b"=1")
                ]
                with self.assertRaises(RuntimeError):
                    check_idle(port)
            for count in (19, 20, 21):
                port.readline.side_effect = replies[:2] + [
                    replies[2].replace(b" tx=0 ", f" tx={count} ".encode())
                ]
                if count == 20:
                    self.assertEqual(check_idle(port, 20), 7)
                else:
                    with self.assertRaises(RuntimeError):
                        check_idle(port, 20)

    def test_reject_commands(self):
        """Refuse any operation outside the allowlist without a serial write."""
        port = Mock()
        for request in ("ARM", "NETWORK", "ACK", "DISARM", "SEND", "STATUS\nARM"):
            with self.assertRaises(ValueError):
                query(port, request)
        port.write.assert_not_called()

    def test_receive(self):
        """Report median signal of the immediate transmitter on the selected network."""
        port = Mock()
        raw = frame("11223344", "a7", "12345678", "0002", 7, 2, bytes(8))
        port.readline.side_effect = [
            f"RX 1 1 {level} 5 41 {raw.hex()}\n".encode() for level in (-76, -78)
        ]
        with patch("livolod.observe.time.monotonic", side_effect=[0, 1, 2, 3]):
            result = sample(port, "a7", 3)
        self.assertEqual(result["levels"], {"11223344": dict(count=2, median_dbm=-77)})
        port.write.assert_not_called()
