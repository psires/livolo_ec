"""Offline checks for a disarmed spare radio and a single routed command."""

import unittest
from unittest.mock import Mock, patch

from ec_relay_probe import relay_request, two_relay_request
from relay_trial import transmit_once
from test_ec_relay_probe import DIRECT, VIA


class TrialTests(unittest.TestCase):
    def setUp(self):
        """Script the successful UART exchange including post-trial readback."""
        self.args = dict(
            gateway="22222222",
            tag="b1",
            relay=VIA,
            target="11111111",
            mask=1,
            value=0,
            wait=Mock(),
        )
        self.frame = relay_request(DIRECT, VIA)
        idle = "OK channel=11 armed=0 ack=0 legacy=0 "
        own = idle + "configured=1 session=1111111111111111 gateway=22222222 tag=b1 "
        self.responses = [
            "OK board=codm-cc2652p fw_version=0.12 proto=3",
            "OK receiving=0 trial=0",
            idle + "configured=0 peers=0",
            "OK NETWORK DISARMED",
            own + "peers=0",
            "OK PEER_SET",
            "OK PEER slot=0 used=1 device=33333333 ack_mask=00",
            "OK ARMED 1",
            own.replace("armed=0", "armed=1") + "peers=1",
            "OK TX 0",
            "OK DISARMED",
            own + "peers=1",
            "OK PEERS_CLEARED",
            own + "peers=0",
        ]
        self.cmd = Mock()

    def trial(self):
        """Use a deterministic session to verify the response identity."""
        self.cmd.side_effect = self.responses
        with patch("relay_trial.secrets.token_hex", return_value="1" * 16):
            return transmit_once(self.cmd, self.frame, **self.args)

    def test_one_send(self):
        """Send only the specified frame and verify cleanup."""
        self.assertEqual(self.trial(), "OK TX 0")
        calls = [c.args[0] for c in self.cmd.call_args_list]
        self.assertEqual(
            calls[7:11],
            [
                "ARM 1111111111111111 1",
                "STATUS",
                "SEND 1111111111111111 " + self.frame.hex(),
                "DISARM",
            ],
        )
        self.assertEqual(calls[-2:], ["PEER CLEAR", "STATUS"])
        self.args["wait"].assert_called_once()

    def test_selected_central_version(self):
        """Only use the central board with the selected application and bootstrap."""
        self.args["expected_firmware"] = "0.14"
        with self.assertRaises(ValueError):
            self.trial()
        self.responses[0] = "OK board=codm-cc2652p fw_version=0.14 proto=3"
        with self.assertRaises(ValueError):
            self.trial()
        self.responses[0] += " boot_version=0.2"
        self.assertEqual(self.trial(), "OK TX 0")

    def test_default_refuses_central(self):
        """Keep the original spare pinned to its own firmware by default."""
        self.responses[0] = (
            "OK board=codm-cc2652p fw_version=0.14 proto=3 boot_version=0.2"
        )
        with self.assertRaises(ValueError):
            self.trial()
        self.cmd.assert_called_once_with("VERSION")

    def test_two_relays_still_use_one_peer_and_one_send(self):
        """The selected second relay is validated without changing radio setup."""
        self.args["second_relay"] = "44444444"
        self.frame = two_relay_request(DIRECT, VIA, self.args["second_relay"])
        self.assertEqual(self.trial(), "OK TX 0")
        calls = [c.args[0] for c in self.cmd.call_args_list]
        self.assertEqual(
            [x for x in calls if x.startswith("PEER SET")], ["PEER SET 0 33333333 00"]
        )
        self.assertEqual(
            [x for x in calls if x.startswith("SEND ")],
            ["SEND 1111111111111111 " + self.frame.hex()],
        )
        self.assertEqual(calls[-2:], ["PEER CLEAR", "STATUS"])

    def test_two_relay_selection_and_format_fail_before_uart(self):
        """Mismatched or malformed two-hop selections never touch the radio."""
        self.frame = two_relay_request(DIRECT, VIA, "44444444")
        for value in ("55555555", "44444444\n", VIA, "11111111"):
            self.args["second_relay"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.trial()
            self.cmd.assert_not_called()
        self.args["second_relay"] = "44444444"
        for index in (11, 15, 20):
            broken = bytearray(self.frame)
            broken[index] ^= 1
            with self.subTest(index=index), self.assertRaises(ValueError):
                transmit_once(self.cmd, bytes(broken), **self.args)
            self.cmd.assert_not_called()

    def test_two_relay_uncertain_send_does_not_retry(self):
        """An uncertain two-hop send still runs cleanup and is never repeated."""
        self.args["second_relay"] = "44444444"
        self.frame = two_relay_request(DIRECT, VIA, self.args["second_relay"])
        self.responses[9] = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.trial()
        self.assertEqual(
            sum(c.args[0].startswith("SEND ") for c in self.cmd.call_args_list), 1
        )
        self.assertEqual(self.cmd.call_args_list[-2].args, ("PEER CLEAR",))

    def test_uncertain(self):
        """Never retry an unanswered SEND, even with no positive radio result."""
        self.responses[9] = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.trial()
        self.assertEqual(self.cmd.call_count, 14)

    def test_wrong_output(self):
        """Reject a different physical state before contacting the UART."""
        self.args["value"] = 1
        with self.assertRaises(ValueError):
            self.trial()
        self.cmd.assert_not_called()

    def test_active(self):
        """Refuse a radio with an existing peer."""
        self.responses[2] = self.responses[2].replace("peers=0", "peers=1")
        with self.assertRaises(ValueError):
            self.trial()
        self.assertEqual(self.cmd.call_count, 3)

    def test_late(self):
        """Drop a missed slot without transmitting."""
        self.args["wait"].side_effect = TimeoutError()
        del self.responses[9]
        with self.assertRaises(TimeoutError):
            self.trial()
        self.assertEqual(self.cmd.call_args_list[9].args, ("DISARM",))

    def test_bad_route_selection(self):
        """Refuse ambiguous identifiers or a different relay before opening a session."""
        for relay in ("3333", "33333333\n", "22222222"):
            self.args["relay"] = relay
            with self.assertRaises(ValueError):
                self.trial()
            self.cmd.assert_not_called()

    def test_wrong_session(self):
        """Reject conflicting post-arm status and disarm without a SEND."""
        self.responses[8] = self.responses[8].replace("ack=0", "ack=1")
        del self.responses[9]
        with self.assertRaisesRegex(ValueError, "Lease mismatch"):
            self.trial()
        self.assertEqual(self.cmd.call_args_list[9].args, ("DISARM",))
        self.args["wait"].assert_not_called()

    def test_cleanup_required(self):
        """Report a cleanup mismatch even when the adapter returned success."""
        self.responses[-1] = self.responses[-1].replace("peers=0", "peers=1")
        with self.assertRaisesRegex(ValueError, "Cleanup unverified"):
            self.trial()
        self.assertEqual(self.cmd.call_count, 14)
