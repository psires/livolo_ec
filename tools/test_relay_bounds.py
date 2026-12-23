"""Simulate bounded output with real validation and a virtual UART clock."""

import unittest
from unittest.mock import patch
import test_relay_transaction as one
from livolod.config import Device
from relay_transaction import bounded_output


def native_report():
    """Provide a native target broadcast with the synthetic command token."""
    raw = bytearray(one.report())
    raw[3:7] = b"\xff" * 4
    raw[7:11] = raw[23:27]
    raw[11:19] = bytes(8)
    raw[20] = 0x33
    return bytes(raw)


class Bounds(unittest.TestCase):
    def setUp(self):
        """Provide two synthetic paths and an idle spare."""
        case = one.TransactionTests()
        case.setUp()
        self.spare = case.spare
        self.now = 10.0
        self.args = case.args
        for key in ("relay", "second_relay", "wait", "trailer"):
            del self.args[key]
        self.args["devices"]["55555555"] = Device("55555555", "alt", 4, 2)
        self.args.update(
            routes=[("33333333", "44444444"), ("55555555", "44444444")],
            anchor=self.now,
            clock=lambda: self.now,
            sleep=self.sleep,
        )
        self.events = []
        self.arm_times = []

    def sleep(self, delay):
        """Advance the clock by delay seconds.

        @param delay Simulated seconds.
        """
        self.now += delay

    def receive(self, end):
        """Consume simulated events through end in arrival order.

        @param end Simulated cutoff.
        """
        while self.events and self.events[0][0] <= end:
            row = self.events.pop(0)
            self.now = max(self.now, row[0])
            yield row
        self.now = max(self.now, end)

    def run_plan(self, codes=("OK TX 0",) * 3):
        """Run the real UART guards with specified adapter result codes.

        @param codes Adapter responses.
        """
        script = []
        for i, code in enumerate(codes):
            rows = list(self.spare.responses)
            if i == 1 and len(self.args["routes"]) == 2:
                rows[6] = rows[6].replace("33333333", "55555555")
            rows[9] = code
            script.extend(rows)

        def reply(text):
            """Model cleanup even if a pending send was cancelled.

            @param text UART command.
            """
            if text == "DISARM" and script[0] == "OK ARMED 1":
                del script[:3]
            if text == "DISARM" and script[0] == "OK TX 0":
                script.pop(0)
            if text.startswith("ARM "):
                self.arm_times.append(self.now)
            if text.startswith("SEND "):
                self.sleep(0.02)
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        self.spare.cmd.side_effect = reply
        with patch("relay_trial.secrets.token_hex", return_value="1" * 16):
            return bounded_output(self.spare.cmd, self.receive, **self.args)

    def test_deadlines(self):
        """Keep all retries inside one half-open listening window."""
        for seconds in (4, 5, 6, 8):
            for delta in (-0.001, 0, 0.001):
                with self.subTest(seconds=seconds, delta=delta):
                    self.setUp()
                    if seconds != 4:
                        self.args["confirmation_seconds"] = seconds
                    self.events = [(10.6 + seconds + delta, one.report())]
                    r = self.run_plan()
                    self.assertEqual(
                        r["status"], "confirmed" if delta < 0 else "unconfirmed"
                    )
                    self.assertEqual(
                        [a["sent_at"] for a in r["attempts"]], [10.6, 11.8, 13.0]
                    )
                    self.assertEqual(len(self.arm_times), 3)

    def test_invalid_window(self):
        """Reject unsupported listening windows before opening a radio session."""
        for value in (True, None, 4.0, 3, 7, 9, float("inf"), "8"):
            self.args["confirmation_seconds"] = value
            with self.assertRaises(ValueError):
                self.run_plan()
            self.spare.cmd.assert_not_called()

    def test_busy_window(self):
        """Count initial busy time toward the deadline even on a faster retry."""
        self.args.update(confirmation_seconds=8, fast_busy=True)
        self.events = [(18.61, one.report())]
        r = self.run_plan(("ERR TX 2", "OK TX 0", "OK TX 0"))
        self.assertEqual(r["status"], "unconfirmed")
        self.assertAlmostEqual(self.now, 18.6)

    def test_buffered(self):
        """Keep a report timestamped between SEND and its positive UART response."""
        self.events = [(10.61, one.report())]
        result = self.run_plan()
        self.assertEqual(len(result["attempts"]), 1)
        self.assertAlmostEqual(result["elapsed_ms"], 10)
        self.assertGreater(result["attempts"][0]["accepted_at"], 10.61)

    def test_native_opt_in(self):
        """Ignore broadcasts by default even if the body matches perfectly."""
        self.events = [(10.8, native_report())]
        self.assertEqual(self.run_plan()["status"], "unconfirmed")

    def test_native_buffered(self):
        """A buffered native reply can stop retries once TX succeeds."""
        self.args.update(direct_broadcast=True, confirmation_seconds=8)
        self.events = [(10.61, native_report()), (10.8, one.report())]
        result = self.run_plan()
        self.assertEqual(result["confirmation"]["kind"], "direct_broadcast")
        self.assertIsNone(result["confirmation"]["relay"])
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(self.spare.cmd.call_args.args, ("STATUS",))

    def test_central_retry(self):
        """Check the central TI identity again before a successful second send."""
        self.spare.responses[0] = (
            "OK board=codm-cc2652p fw_version=0.14 proto=3 boot_version=0.2"
        )
        self.args.update(expected_firmware="0.14", direct_broadcast=True)
        self.events = [(12.1, native_report())]
        result = self.run_plan()
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(
            sum(c.args[0] == "VERSION" for c in self.spare.cmd.call_args_list), 2
        )

    def test_native_busy(self):
        """Never reuse a report from a busy slot after a later success."""
        self.args.update(direct_broadcast=True, fast_busy=True)
        self.events = [(10.61, native_report()), (11.0, native_report())]
        result = self.run_plan(("ERR TX 2", "OK TX 0", "OK TX 0"))
        self.assertEqual(result["status"], "unconfirmed")

    def test_native_cutoff(self):
        """Reject reports at the global cutoff even after a later successful send."""
        self.args.update(direct_broadcast=True, confirmation_seconds=8)
        self.events = [(18.6, native_report())]
        self.assertEqual(self.run_plan()["status"], "unconfirmed")

    def test_native_invalid_option(self):
        """Reject truthy strings before the UART is opened."""
        self.args.update(direct_broadcast="false")
        with self.assertRaises(ValueError):
            self.run_plan()
        self.spare.cmd.assert_not_called()

    def test_asymmetric(self):
        """Stop on a valid late reply from an independent return relay."""
        self.args.update(
            routes=self.args["routes"][:1],
            return_relay="55555555",
            confirmation_seconds=8,
        )
        raw = bytearray(one.report())
        raw[7:11] = bytes.fromhex("55555555")
        self.events = [(15.1, bytes(raw))]
        result = self.run_plan()
        self.assertEqual(result["confirmation"]["relay"], "55555555")
        self.assertAlmostEqual(result["elapsed_ms"], 4500)

    def test_bad_asymmetric_route(self):
        """Reject overlap or unknown return peers before any adapter setup."""
        for peer in ("11111111", "55555555", "99999999"):
            self.args["return_relay"] = peer
            with self.assertRaises(ValueError):
                self.run_plan()
            self.spare.cmd.assert_not_called()

    def test_staggered_slot(self):
        """Change only the last interval and stamp its new heartbeat phase."""
        self.args.update(stagger_last=True, confirmation_seconds=8)
        attempts = self.run_plan()["attempts"]
        self.assertEqual([a["sent_at"] for a in attempts], [10.6, 11.8, 13.4])
        self.assertEqual(attempts[-1]["request"][-6:], "586603")
        self.assertAlmostEqual(self.now, 18.6)

    def test_staggered_cancel(self):
        """Suppress the last submission on a reply in the extra wait time."""
        self.args.update(stagger_last=True)
        self.events = [(13.15, one.report())]
        result = self.run_plan()
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(len(result["attempts"]), 2)

    def test_staggered_busy(self):
        """Preserve the faster initial busy recovery and normal remaining gap."""
        self.args.update(stagger_last=True, fast_busy=True)
        attempts = self.run_plan(("ERR TX 2", "OK TX 0", "OK TX 0"))["attempts"]
        self.assertEqual([a["sent_at"] for a in attempts], [10.6, 11.0, 12.2])

    def test_staggered_conflict(self):
        """Reject ambiguous retry policy before contacting the adapter."""
        self.args.update(stagger_last=True, adaptive=True)
        with self.assertRaises(ValueError):
            self.run_plan()
        self.spare.cmd.assert_not_called()

    def test_busy_second_slot(self):
        """Keep the original slot and accept late evidence from the first send."""
        self.args.update(stagger_last=True, fast_busy=True)
        self.events = [(13.1, one.report())]
        result = self.run_plan(("OK TX 0", "ERR TX 2", "ERR TX 2"))
        self.assertAlmostEqual(result["attempts"][2]["sent_at"], 13.0)
        self.assertEqual(result["status"], "confirmed")

    def test_staggered_overrun(self):
        """Disarm without a late third submission when setup misses its slot."""
        self.args.update(stagger_last=True)

        def delayed_sleep(delay):
            """Model a scheduler stall during the final arm wait.

            @param delay Requested seconds of sleep.
            """
            self.sleep(delay + (0.25 if self.now > 13 else 0))

        self.args["sleep"] = delayed_sleep
        with self.assertRaises(TimeoutError):
            self.run_plan()
        calls = [c.args[0] for c in self.spare.cmd.call_args_list]
        self.assertEqual(sum(cmd.startswith("SEND ") for cmd in calls), 2)
        self.assertEqual(calls[-1], "STATUS")

    def test_limit(self):
        """Bound silence and preserve the application body across fallback."""
        r = self.run_plan()
        self.assertEqual(r["status"], "unconfirmed")
        a = r["attempts"]
        frames = [bytes.fromhex(t["request"]) for t in a]
        self.assertEqual([x[2] for x in frames], [87, 88, 89])
        self.assertEqual([x[3] for x in frames], [51, 85, 51])
        self.assertEqual(len({x[21:38] for x in frames}), 1)
        self.assertEqual([x[-3:].hex() for x in frames], ["849900", "b0cc01", "000003"])
        self.assertEqual([x["sent_at"] for x in a], [10.6, 11.8, 13.0])
        self.assertEqual(self.now, 14.6)

    def test_stop(self):
        """Accept late primary evidence during fallback waits and after fallback."""
        for t, n in [(10.8, 1), (11.72, 1), (12.2, 2), (14.59, 3)]:
            with self.subTest(t=t):
                self.now = 10.0
                self.events = [(t, one.report())]
                r = self.run_plan()
                self.assertEqual(r["status"], "confirmed")
                self.assertEqual(len(r["attempts"]), n)
                self.assertEqual(self.spare.cmd.call_args.args, ("STATUS",))

    def test_busy(self):
        """Exclude responses through a route whose only send was busy."""
        self.events = [
            (12.0, one.report()),
            (
                12.1,
                one.report().replace(
                    bytes.fromhex("33333333"), bytes.fromhex("55555555")
                ),
            ),
        ]
        r = self.run_plan(("ERR TX 2", "OK TX 0"))
        self.assertEqual(r["confirmation"]["relay"], "55555555")

    def test_cutoff(self):
        """Exclude reports at the deadline and before submission."""
        self.events = [(10.5, one.report()), (14.6, one.report())]
        self.assertEqual(self.run_plan()["status"], "unconfirmed")

    def test_uncertain(self):
        """Never repeat an uncertain submission."""
        self.assertEqual(self.run_plan(("OK",))["status"], "uncertain")
        self.assertEqual(self.spare.cmd.call_count, 14)

    def test_cleanup(self):
        """Stop on unverified cleanup."""
        self.spare.responses[10] = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.run_plan()
        self.assertEqual(self.spare.cmd.call_count, 11)

    def test_late(self):
        """Refuse a missed slot and still clear the spare."""
        self.args["sleep"] = lambda delay: self.sleep(delay + 0.1)
        with self.assertRaises(TimeoutError):
            self.run_plan()
        self.assertFalse(
            any(c.args[0].startswith("SEND ") for c in self.spare.cmd.call_args_list)
        )

    def test_invalid(self):
        """Reject an invalid fallback before any UART calls."""
        self.args["routes"][1] = ("55555555", "11111111")
        with self.assertRaises(ValueError):
            self.run_plan()
        self.spare.cmd.assert_not_called()

    def test_shifted_deadline(self):
        """Keep the full four seconds after a slightly delayed first submission."""
        self.args["sleep"] = lambda delay: self.sleep(delay + 0.004)
        self.events = [(14.602, one.report())]
        result = self.run_plan()
        self.assertAlmostEqual(result["elapsed_ms"], 3998)

    def test_all_busy(self):
        """Do not promote a matching return if every slot was busy."""
        self.events = [(10.72, one.report())]
        result = self.run_plan(("ERR TX 2",) * 3)
        self.assertEqual(result["status"], "busy")
        self.assertIsNone(result["confirmation"])

    def test_intermediate_boundary(self):
        """Keep a queued return just beyond the retry setup cutoff."""
        self.events = [(11.552, one.report())]
        result = self.run_plan()
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(result["status"], "confirmed")
        self.assertFalse(self.events)

    def test_receive_overrun(self):
        """Reject a retry when a blocking read overshoots its slot."""

        def slow_read(end):
            """Model a UART reader finishing twenty milliseconds after end.

            @param end Scheduled receive cutoff.
            """
            self.now = end + 0.020
            return ()

        self.receive = slow_read
        with self.assertRaises(TimeoutError):
            self.run_plan()
        calls = [c.args[0] for c in self.spare.cmd.call_args_list]
        self.assertEqual(sum(cmd.startswith("SEND ") for cmd in calls), 1)
        self.assertEqual(calls[-2:], ["PEER CLEAR", "STATUS"])

    def test_primary_only(self):
        """Keep late primary replies eligible without an early duplicate."""
        self.args.update(routes=self.args["routes"][:1], fast_busy=True)
        self.events = [(11.63, one.report())]
        result = self.run_plan()
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(result["status"], "confirmed")

    def test_early_busy_slots(self):
        """Advance after two busy slots and verify phase at the second boundary."""
        self.args.update(routes=self.args["routes"][:1], fast_busy=True)
        self.events = [(11.65, one.report())]
        result = self.run_plan(("ERR TX 2", "ERR TX 2", "OK TX 0"))
        attempts = result["attempts"]
        self.assertEqual([a["sent_at"] for a in attempts], [10.6, 11.0, 11.4])
        for a, end in zip(attempts, ("849900", "000001", "586601")):
            self.assertTrue(a["request"].endswith(end))
            self.assertEqual(a["request"][6:14], "33333333")
        self.assertEqual(result["status"], "confirmed")

    def test_busy_after_success(self):
        """Leave time for a delayed reply when a later attempt is busy."""
        self.args["fast_busy"] = True
        self.events = [(12.95, one.report())]
        result = self.run_plan(("OK TX 0", "ERR TX 2", "OK TX 0"))
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(result["status"], "confirmed")

    def test_busy_deadline(self):
        """Keep the original deadline and spacing after a non-busy retry."""
        self.args["fast_busy"] = True
        result = self.run_plan(("ERR TX 2", "OK TX 0", "OK TX 0"))
        self.assertEqual([a["sent_at"] for a in result["attempts"]], [10.6, 11, 12.2])
        self.assertEqual(self.now, 14.6)

    def test_slow_setup(self):
        """Keep initial setup delays outside the lease without moving the slot."""
        self.events = [(10.9, one.report())]
        self.args["anchor"] = 9.765
        result = self.run_plan()
        self.assertAlmostEqual(self.arm_times[0], 10.165)
        self.assertAlmostEqual(result["attempts"][0]["sent_at"], 10.365)

    def test_cancel_before_arm(self):
        """Do not arm a retry if the first response arrived during setup."""
        self.events = [(11.52, one.report())]
        result = self.run_plan()
        self.assertEqual(len(self.arm_times), 1)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.spare.cmd.call_args.args, ("STATUS",))

    def test_silent_route(self):
        """Accelerate only unobserved routes and keep the original deadline."""
        self.args.update(adaptive=True, fast_busy=True)
        result = self.run_plan()
        attempts = result["attempts"]
        self.assertEqual([a["sent_at"] for a in attempts], [10.6, 11.2, 11.8])
        self.assertEqual(
            [a["request"][-6:] for a in attempts], ["849900", "2c3301", "b0cc01"]
        )
        self.assertEqual(self.now, 14.6)
        self.assertEqual(result["status"], "unconfirmed")

    def test_forward_is_only_timing_evidence(self):
        """Either exact hop preserves normal spacing while a stale hop does not."""
        from ec_relay_probe import expected_two_forwards
        from relay_transaction import _request

        args = dict(self.args)
        for k in ("clock", "anchor", "sleep", "routes"):
            del args[k]
        request = _request(
            **args,
            relay="33333333",
            second_relay="44444444",
            trailer=bytes.fromhex("849900"),
        )
        self.args["adaptive"] = True
        for hop in expected_two_forwards(request):
            self.now = 10.0
            self.events = [(10.63, hop[:38] + bytes(3))]
            result = self.run_plan()
            self.assertEqual(result["status"], "unconfirmed")
            self.assertAlmostEqual(result["forward_ms"], 30)
            self.assertEqual(
                [a["sent_at"] for a in result["attempts"]], [10.6, 11.8, 13.0]
            )
            self.now = 10.0
            self.events = [(10.63, hop[:2] + bytes(1) + hop[3:])]
            self.assertEqual(self.run_plan()["attempts"][1]["sent_at"], 11.2)

    def test_adaptive_busy(self):
        """Recover from initial busy then compensate for a missing forward."""
        self.args.update(adaptive=True, fast_busy=True)
        result = self.run_plan(("ERR TX 2", "OK TX 0", "OK TX 0"))
        self.assertEqual([a["sent_at"] for a in result["attempts"]], [10.6, 11.0, 11.6])

    def test_adaptive_cancel(self):
        """A qualifying report before a fast retry still suppresses it."""
        self.args["adaptive"] = True
        self.events = [(11.17, one.report())]
        result = self.run_plan()
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(result["status"], "confirmed")

    def test_late_forward_defers_prepared_retry(self):
        """Restore the normal slot if evidence arrives while already armed."""
        from ec_relay_probe import expected_two_forwards
        from relay_transaction import _request

        args = dict(self.args)
        for k in ("clock", "anchor", "sleep", "routes"):
            del args[k]
        request = _request(
            **args,
            relay="33333333",
            second_relay="44444444",
            trailer=bytes.fromhex("849900"),
        )
        self.args.update(adaptive=True, routes=self.args["routes"][:1])
        self.events = [(11.1, expected_two_forwards(request)[0]), (11.52, one.report())]
        result = self.run_plan()
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.spare.cmd.call_args.args, ("STATUS",))
