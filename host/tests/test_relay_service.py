"""Integration checks for isolated routed daemon operation without hardware."""

import asyncio
import binascii
from dataclasses import replace
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from livolod.config import Config, Device
from livolod.protocol import heartbeat, frame
from livolod.relay_service import RelayService, Route, Sender
from livolod.storage import Store
from livolod.uart import LinkError


def report(source, sequence, token=5, native=False):
    """Build a network report from a chosen synthetic sender.

    @param source Immediate transmitter.
    @param sequence Frame sequence.
    @param token Output transaction token.
    @param native Select a target broadcast instead of a directed return.
    """
    header = (
        "ffffffff111111110000000000000000b133"
        if native
        else "22222222" + source + "1111111100000000b132"
    )
    data = (
        bytes.fromhex("0188")
        + bytes([sequence])
        + bytes.fromhex(header + "9e0511111111000201000102000063")
        + bytes([token])
    )
    return data + binascii.crc_hqx(data[21:], 65535).to_bytes(2, "big")


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        """Create a dedicated database and a scripted idle gateway."""
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        peers = ("11111111", "33333333", "44444444", "55555555")
        self.config = Config(
            "22222222",
            "b1",
            tuple(Device(p, p, i, 2) for i, p in enumerate(peers)),
            "/unused",
            root.name + "/db",
            {"enabled": False},
            serial_baudrate=460800,
        )
        self.store = Store(self.config.database, "test")
        self.addCleanup(self.store.close)
        self.route = Route(peers[0], (peers[1], peers[3]), peers[2], peers[3])
        self.service = RelayService(
            self.config, self.store, self.route, (3, 98, 116), 0
        )
        self.request = dict(request_id="unique", device=peers[0], mask=1, value=0)
        self.gateway = AsyncMock()
        self.gateway.fault = asyncio.get_running_loop().create_future()
        self.gateway.events = asyncio.Queue()
        self.sender = Sender(self.gateway, self.config, self.route)
        self.service.sender = self.sender

    def feed(self, stamp, raw, rssi=-65):
        """Queue a valid adapter record.

        @param stamp Monotonic time.
        @param raw Complete frame.
        @param rssi Signal level in dBm.
        """
        self.gateway.events.put_nowait(
            (stamp, f"RX 1 1 {rssi} 80 {len(raw)} {raw.hex()}")
        )

    async def test_survey(self):
        """Prefer the stronger registered transmitter and honor hysteresis."""
        for previous, expected in [(None, "55555555"), ("33333333", "33333333")]:
            for seq in (1, 2):
                self.feed(101, report("33333333", seq), -66)
                self.feed(102, report("55555555", seq), -63)
            self.feed(115, heartbeat("22222222", "b1", 3, 1, 1))
            with patch("livolod.relay_service.time", monotonic=lambda: 100):
                first, _, _, _ = await self.sender.survey(
                    self.service.devices, previous, self.service.baseline
                )
            self.assertEqual(first, expected)

    async def exercise(self, source, native):
        """Drive an actual bounded transaction with a buffered reply.

        @param source Immediate report transmitter.
        @param native Whether to send a direct broadcast.
        """

        async def survey(*args):
            """Provide a selected route.

            @param args Survey inputs.
            """
            return "33333333", {}, time.monotonic() - 0.2, 23

        self.sender.survey = survey
        idle = "OK channel=11 armed=0 ack=0 legacy=0 "
        own = idle + "configured=1 session=1111111111111111 gateway=22222222 tag=b1 "
        answers = iter(
            [
                "OK board=codm-cc2652p fw_version=0.14 boot_version=0.2 proto=3",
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
        )

        async def command(text, retries):
            """Answer one scripted UART request.

            @param text Adapter operation.
            @param retries Serial retransmission budget.
            """
            self.assertEqual(retries, 0)
            if text.startswith("SEND "):
                raw = bytes.fromhex(text.split()[-1])
                self.feed(time.monotonic(), report(source, 2, raw[36], native))
            return next(answers)

        self.gateway.command.side_effect = command
        with patch("livolod.relay_trial.secrets.token_hex", return_value="1" * 16):
            result = await self.service.run(self.request)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["via"], None if native else source)
        self.assertEqual(self.store.states()["11111111"]["state_bits"], 2)
        self.assertEqual(await self.service.run(self.request), result)
        self.assertEqual(self.sender.submissions, 1)

    async def test_direct(self):
        """Persist a directly confirmed report once."""
        await self.exercise("11111111", True)

    async def test_asymmetric(self):
        """Accept only the explicitly enabled asymmetric route."""
        await self.exercise("55555555", False)

    async def test_forwarded(self):
        """Record a matching first-relay return against the target."""
        await self.exercise("33333333", False)

    async def test_cancelled(self):
        """Block a SEND submitted after cancellation."""
        self.sender.cancelled = True
        with self.assertRaises(LinkError):
            await self.sender.issue("SEND sample", time.monotonic())
        self.gateway.command.assert_not_called()

    async def test_guard(self):
        """Refuse ordinary network configurations and ambiguous masks."""
        with self.assertRaises(ValueError):
            RelayService(
                replace(self.config, output_mode="experimental_phase"),
                self.store,
                self.route,
                (3, 98, 116),
                0,
            )
        result = await self.service.run(dict(self.request, mask=3))
        self.assertEqual(result["status"], "rejected")
        self.gateway.command.assert_not_called()

    async def test_pre_send_conflict(self):
        """Do not transmit over a concurrent command or new switch report."""
        for raw in (
            frame("22222222", "b1", "11111111", "0002", 3, 2, bytes(8)),
            report("11111111", 4, native=True),
        ):
            self.feed(time.monotonic(), raw)
            with self.assertRaises(LinkError):
                await self.sender.issue("SEND sample", time.monotonic())
        self.gateway.command.assert_not_called()

    async def test_disarmed(self):
        """An explicit lease rejection contributes no radio transmission."""
        from livolod.uart import CommandError

        self.gateway.command.side_effect = [
            CommandError("ERR DISARMED"),
            "OK armed=0 peers=0 ack=0 lease=0 ack_tx=0 tx=15",
        ]
        with self.assertRaises(CommandError):
            await self.sender.issue("SEND sample", time.monotonic())
        await self.sender.verify_idle(15)
        self.assertEqual(self.sender.radio_attempts, 0)

    async def test_unresolved_beyond_recent_history(self):
        """Do not hide an unknown outcome behind later rejected commands."""
        for n in range(55):
            key = str(n)
            self.store.begin(key, dict(device=self.route.target, action="set"))
            self.store.finish(
                key, dict(request_id=key, status="unknown" if not n else "rejected")
            )
        result = await self.service.run(self.request)
        self.assertIn("unresolved", result["error"])
        self.gateway.command.assert_not_called()

    async def test_cancellation_drains_thread(self):
        """Keep ownership through a second cancellation while a SEND is in flight."""
        started = asyncio.Event()
        release = asyncio.Event()

        async def submit(text, retries):
            """Model an outstanding SEND.

            @param text Adapter command.
            @param retries Serial retransmission count.
            """
            started.set()
            await release.wait()
            return "OK TX 0"

        self.gateway.command.side_effect = submit

        def worker(command, receive):
            """Retain the worker through final disarm.

            @param command Synchronous request callback.
            @param receive Unused packet callback.
            """
            command("SEND example")
            command("DISARM")

        with patch("livolod.relay_service.bounded_output", worker):
            task = asyncio.create_task(self.sender.transact())
            await asyncio.wait_for(started.wait(), 1)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.gateway.command.assert_called_with("DISARM", retries=0)
