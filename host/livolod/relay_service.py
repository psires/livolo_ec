"""Experimental single-request daemon mode for a dedicated secondary TI.

Only the existing network owner supplies heartbeats and acknowledgements.
The normal daemon never starts this mode or inherits its radio policy.
"""

import argparse
import asyncio
import json
import os
import time
from collections import deque
from contextlib import closing
from dataclasses import dataclass, replace

from .config import identity, integer, load
from .firmware_manager import radio_guard
from .observe import check_idle
from .protocol import decode, rx_envelope, key_values
from .relay_signal import select_first_hop
from .relay_transaction import bounded_output
from .service import Service
from .storage import Store
from .uart import CommandError, Gateway, LinkError


@dataclass(frozen=True)
class Route:
    """Registered first-hop choices and the fixed final relay for one target."""

    target: str
    candidates: tuple
    second: str
    extra_return: str = None

    def validate(self, devices):
        """Require distinct registered route members.

        @param devices Registered peers indexed by wire identity.
        """
        members = (self.target, self.second, *self.candidates)
        if (
            not self.candidates
            or len(set(members)) != len(members)
            or any(identity(p) != p or p not in devices for p in members)
            or (
                self.extra_return is not None
                and self.extra_return not in self.candidates
            )
        ):
            raise ValueError("Invalid relay membership")


class Sender:
    """Bridge the bounded routing policy to the daemon's single UART reader."""

    def __init__(self, gateway, config, route):
        """Bind one transaction to one adapter and network.

        @param gateway Exclusive asynchronous daemon transport.
        @param config Validated daemon configuration.
        @param route Allowed paths for the requested switch.
        """
        self.gateway = gateway
        self.config = config
        self.route = route
        self.loop = asyncio.get_running_loop()
        self.pending = None
        self.submissions = 0
        self.radio_attempts = 0
        self.cancelled = False

    async def packet(self, end):
        """Return the next valid network record through a monotonic cutoff.

        @param end Inclusive time limit in host seconds.
        """
        while True:
            if self.gateway.fault.done():
                raise self.gateway.fault.result()
            if self.pending is not None:
                stamp, line = self.pending
                self.pending = None
            elif not self.gateway.events.empty():
                stamp, line = self.gateway.events.get_nowait()
            else:
                try:
                    stamp, line = await asyncio.wait_for(
                        self.gateway.events.get(), end - time.monotonic()
                    )
                except asyncio.TimeoutError:
                    return None
            if stamp > end:
                self.pending = stamp, line
                return None
            try:
                raw = rx_envelope(line)[3]
                packet = decode(raw)
            except ValueError:
                continue
            if packet.tag != self.config.tag:
                continue
            if (
                packet.source == self.config.gateway
                and packet.family == 0x8C
                and packet.opcode == 2
                and packet.subject == self.route.target
            ):
                raise LinkError("Concurrent gateway command")
            return stamp, line, raw, packet

    async def survey(self, devices, previous, baseline):
        """Select a fresh phase reference and rank recently observed peers.

        @param devices Registered network peers.
        @param previous Previously selected first hop, if any.
        @param baseline Last verified target bits, counter and token.
        """
        records = deque(maxlen=2048)
        start = time.monotonic()
        while True:
            row = await self.packet(start + 24)
            if row is None:
                raise ValueError("No fresh heartbeat and eligible first hop")
            stamp, line, raw, packet = row
            if packet.family == 0x9E:
                if (
                    packet.source == packet.subject == self.route.target
                    and packet.opcode == 5
                    and packet.suffix == devices[self.route.target].suffix
                    and (packet.data[3], packet.data[6], packet.data[7]) != baseline
                ):
                    raise ValueError("Target changed during survey")
                records.append((stamp, line))
                continue
            if (
                stamp - start < 12
                or packet.source != self.config.gateway
                or packet.destination != "ffffffff"
                or raw[11:19] != bytes(8)
                or raw[20:29] != bytes.fromhex("0e8c08000000000000")
            ):
                continue
            first, metrics = select_first_hop(
                records,
                now=stamp,
                candidates=self.route.candidates,
                devices=devices,
                tag=self.config.tag,
                previous=previous,
            )
            if first:
                return first, metrics, stamp - 0.006, (raw[2] + 64) % 256

    def command(self, text):
        """Issue one correlated UART operation without transport retries.

        @param text Adapter command without the correlation identifier.
        """
        future = asyncio.run_coroutine_threadsafe(
            self.issue(text, time.monotonic()), self.loop
        )
        try:
            return future.result()
        except CommandError as error:
            return str(error)

    async def issue(self, text, submitted):
        """Fence new lease or transmit work after cancellation and scheduling delays.

        @param text Single adapter request.
        @param submitted Host submission timestamp before the event-loop handoff.
        """
        if self.cancelled and text.split()[0] in ("ARM", "SEND", "NETWORK"):
            raise LinkError("Relay command cancelled")
        if not self.submissions and text.startswith(("SEND ", "ARM ")):
            while self.pending is not None or not self.gateway.events.empty():
                row = await self.packet(time.monotonic())
                if row is None:
                    break
                packet = row[3]
                if (
                    packet.family == 0x9E
                    and packet.opcode == 5
                    and packet.subject == self.route.target
                ):
                    raise LinkError("Target report during setup")
        if not text.startswith("SEND "):
            return await self.gateway.command(text, retries=0)
        if time.monotonic() - submitted > 0.005:
            raise LinkError("Late UART handoff")
        self.submissions += 1
        try:
            reply = await self.gateway.command(text, retries=0)
        except CommandError as error:
            if str(error) == "ERR TX 2":
                self.radio_attempts += 1
            raise
        if reply == "OK TX 0":
            self.radio_attempts += 1
        return reply

    async def verify_idle(self, start):
        """Check ownership and known radio outcomes before releasing the UART.

        @param start Verified cumulative TX count at takeover.
        """
        status = key_values(await self.gateway.command("STATUS", retries=0))
        expected = dict(
            armed="0",
            peers="0",
            ack="0",
            lease="0",
            ack_tx="0",
            tx=str(start + self.radio_attempts),
        )
        if not expected.items() <= status.items():
            raise LinkError("Adapter handoff not verified")

    async def transact(self, **options):
        """Keep the UART open through cleanup even when the owner is cancelled.

        @param options Validated routing and transaction arguments.
        """
        worker = asyncio.create_task(
            asyncio.to_thread(bounded_output, self.command, self.receive, **options)
        )
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            self.cancelled = True
            cleanup = asyncio.gather(worker, return_exceptions=True)
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            raise

    def receive(self, end):
        """Yield sender-side reports including buffered records before UART OK.

        @param end Monotonic end of this listening interval.
        """
        while True:
            row = asyncio.run_coroutine_threadsafe(self.packet(end), self.loop).result()
            if row is None:
                return
            yield row[0], row[2]


class RelayService(Service):
    """Run one ledger-backed SET without starting a second network owner."""

    def __init__(self, config, store, route, baseline, expected_tx):
        """Restrict the daemon to a dedicated idle adapter and explicit route.

        @param config Isolated configuration with all ordinary control paths off.
        @param store Separate durable relay database.
        @param route Approved candidates for one target.
        @param baseline Previously verified state bits, counter and token.
        @param expected_tx Adapter transmission count at exclusive handoff.
        """
        if (
            config.output_mode != "disabled"
            or config.serial_baudrate != 460800
            or any(
                section.get("enabled")
                for section in (config.api, config.web, config.mqtt)
            )
        ):
            raise ValueError("Relay mode requires isolated configuration")
        super().__init__(replace(config, output_mode="experimental_relay"), store)
        route.validate(self.devices)
        self.route = route
        self.expected_tx = integer(expected_tx, 0, 0xFFFFFFFF, "expected_tx")
        self.baseline = tuple(integer(v, 0, 255, "baseline") for v in baseline)
        if (
            len(self.baseline) != 3
            or self.baseline[0] & ~self.devices[route.target].mask
        ):
            raise ValueError("Invalid prior report")
        self.sender = None

    async def run(self, request):
        """Dispatch a single request through normal validation and deduplication.

        @param request SET fields with an explicit request identifier.
        """
        if not request.get("request_id") or request.get("device") != self.route.target:
            raise ValueError("Expected a named request for the approved target")
        self.ready = True
        try:
            result = self.submit("set", request)
            if result["status"] != "pending":
                return result
            try:
                await self.command_worker(once=True)
            except LinkError as exc:
                # The worker has persisted the uncertain outcome. Never replay it.
                if (
                    self.store.command_result(result["request_id"])["status"]
                    != "unknown"
                ):
                    raise
                if isinstance(exc.__cause__, TimeoutError):
                    return self.result(
                        result["request_id"],
                        "unknown",
                        error="Relay timing deadline missed",
                    )
            return self.store.command_result(result["request_id"])
        finally:
            self.ready = False

    async def set_outputs(self, request_id, device, mask, value):
        """Apply one routed SET and publish only strictly confirmed origin state.

        @param request_id Durable command identifier.
        @param device Selected registered switch.
        @param mask Single requested output bit.
        @param value Desired masked state.
        """
        if mask not in (1, 2) or self.sender is None:
            raise ValueError("A dedicated sender and single output are required")
        if self.store.unresolved_set(device, request_id):
            raise ValueError("Reconcile unresolved command before another SET")
        previous = self.states.get(device, {})
        if (
            previous
            and tuple(previous[k] for k in ("state_bits", "counter", "token"))
            != self.baseline
        ):
            raise ValueError("Baseline disagrees with last confirmed state")
        first, metrics, anchor, sequence = await self.sender.survey(
            self.devices, previous.get("first_hop"), self.baseline
        )
        token = self.store.token(
            device,
            self.baseline[2],
            mask=mask,
            value=value,
            full_mask=self.devices[device].mask,
        )
        extra = self.route.extra_return
        try:
            tx = await self.sender.transact(
                devices=self.devices,
                gateway=self.config.gateway,
                tag=self.config.tag,
                target=device,
                routes=[(first, self.route.second)],
                mask=mask,
                value=value,
                sequence=sequence,
                token=token,
                baseline=self.baseline,
                anchor=anchor,
                fast_busy=True,
                confirmation_seconds=8,
                direct_broadcast=True,
                expected_firmware="0.14",
                return_relay=extra if extra != first else None,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            raise LinkError("Relay transaction interrupted") from exc
        evidence = tx["confirmation"]
        details = dict(
            device=device,
            token=token,
            route=[first, self.route.second],
            signals=metrics,
            submissions=len(tx["attempts"]),
            sequences=[bytes.fromhex(a["request"])[2] for a in tx["attempts"]],
            tx_results=[a["tx_result"] for a in tx["attempts"]],
            elapsed_ms=tx.get("elapsed_ms"),
        )
        if evidence:
            bits = evidence["state_bits"]
            state = dict(
                device=device,
                state_bits=bits,
                mask=mask,
                counter=evidence["counter"],
                token=token,
                last_seen=time.time(),
                first_hop=first,
                outputs={
                    str(i + 1): "ON" if bits & (1 << i) else "OFF"
                    for i in range(self.devices[device].outputs)
                },
            )
            self.store.save_state(device, state)
            self.states[device] = state
            self.seen[device] = self.state_received[device] = time.monotonic()
            self.publish(device + "/state", state, True)
            details.update(
                state=state, confirmation=evidence["kind"], via=evidence["relay"]
            )
        self.result(
            request_id,
            "unknown" if tx["status"] == "uncertain" else tx["status"],
            **details,
        )


async def execute(config, route, baseline, expected_tx, request):
    """Run one isolated transaction with exclusive database and serial ownership.

    @param config Daemon settings for the dedicated secondary radio.
    @param route Approved routing policy.
    @param baseline Last verified target report.
    @param expected_tx Known transmit count before opening the adapter.
    @param request Explicitly identified output request.
    @return The durable daemon result.
    """
    import serial

    network = f"relay:{config.gateway}:{config.tag}"
    with closing(Store(config.database, network)) as store:
        service = RelayService(config, store, route, baseline, expected_tx)
        guard = radio_guard(config.database)
        try:
            with serial.Serial(
                config.serial_port,
                460800,
                exclusive=True,
                timeout=0.05,
                write_timeout=0.2,
            ) as port:
                check_idle(port, expected_tx)
                port.timeout = 0
                gateway = Gateway(port)
                try:
                    service.sender = Sender(gateway, config, route)
                    result = await service.run(request)
                finally:
                    try:
                        await service.sender.verify_idle(expected_tx)
                    finally:
                        await gateway.close()
            return result
        finally:
            os.close(guard)


def main():
    """Accept an explicit isolated relay trial and emit its daemon result as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config")
    parser.add_argument("--target", required=True)
    parser.add_argument("--first", action="append", required=True)
    parser.add_argument("--second", required=True)
    parser.add_argument("--extra-return")
    parser.add_argument("--expected-tx", required=True, type=int)
    parser.add_argument(
        "--baseline",
        required=True,
        nargs=3,
        type=int,
        metavar=("BITS", "COUNTER", "TOKEN"),
    )
    parser.add_argument("--mask", type=int, required=True, choices=(1, 2))
    parser.add_argument("--value", type=int, required=True, choices=(0, 1, 2))
    parser.add_argument("--request-id", required=True)
    args = parser.parse_args()
    route = Route(args.target, tuple(args.first), args.second, args.extra_return)
    request = dict(
        request_id=args.request_id, device=args.target, mask=args.mask, value=args.value
    )
    result = asyncio.run(
        execute(load(args.config), route, args.baseline, args.expected_tx, request)
    )
    print(json.dumps(result))
    return 0 if result["status"] == "confirmed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
