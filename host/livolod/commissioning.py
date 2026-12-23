"""Bounded, single-device commissioning using fresh native pairing evidence."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
import sqlite3
import time

from .config import Device
from .device_profile import pairing_profile

ACTIVE = {"listening", "registering", "pairing"}
COLLECTION_SECONDS = 1.0


class Commissioning:
    def __init__(self, service):
        """Restore public outcome without resuming radio work after process restart.

        @param service Owner-loop Service and its durable registry/command ledger.
        """
        self.service = service
        self.state = None
        self.deadline = 0.0
        self.started = 0.0
        self.session = None
        self.candidate = None
        self.signatures = {}
        self.conflicts = set()
        self.expected_reconfigure = False
        self.awaiting_restore = False
        self.tx_started = None
        self.tx_confirmed = False
        self.buffered_report = False
        self.buffered_received = None
        row = service.store.db.execute(
            "SELECT value FROM meta WHERE key='commissioning_session'"
        ).fetchone()
        if row:
            self.state = json.loads(row[0])
            if self.active:
                self.state["registered"] = self.state["device"] in service.devices
                self.finish("unknown", "daemon_restarted")

    @property
    def active(self):
        """Return whether an accepted session still owns commissioning policy."""
        return self.state is not None and self.state["status"] in ACTIVE

    def snapshot(self):
        """Return detached public session data with a monotonic bounded countdown."""
        if self.state is None:
            return None
        return dict(
            self.state,
            observations=deepcopy(self.state.get("observations", [])),
            transmission=deepcopy(self.state.get("transmission")),
            seconds_remaining=(
                max(0, int(self.deadline - time.monotonic())) if self.active else 0
            ),
        )

    def save(self):
        """Persist the public session transition and correlated command outcome."""
        with self.service.store.db:
            self.service.store.db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('commissioning_session', ?)",
                (json.dumps(self.state),),
            )
            # Store.finish commits this same connection's transaction, including
            # the summary above, before Service publishes the result.
            return self.service.result(
                self.state["session_id"],
                self.state["status"],
                session_id=self.state["session_id"],
                device=self.state["device"],
                registered=self.state["registered"],
                error=self.state["error"],
                **(
                    {"transmission": deepcopy(self.state["transmission"])}
                    if self.state.get("transmission")
                    else {}
                ),
            )

    def start(self, request_id, seconds, re_pair_device=None):
        """Open a fresh evidence window; callers have already journaled the request.

        @param request_id Stable command and session identifier.
        @param seconds Validated total duration, including registry reconciliation.
        @param re_pair_device Optional existing device selected for explicit re-pair.
        @return Initial durable listening result or rejected busy/offline result.
        """
        service = self.service
        if not service.ready:
            return service.result(request_id, "rejected", error="radio is offline")
        if (
            self.active
            or service.pairing
            or service.command_inflight
            or not service.commands.empty()
            or service.pending
            or service.reconfigure.is_set()
            or service.radio_lock.locked()
        ):
            return service.result(request_id, "rejected", error="radio_busy")
        self.started = time.monotonic()
        self.deadline = self.started + seconds
        self.session = service.session
        self.candidate = None
        self.signatures = {}
        self.conflicts = set()
        self.tx_started = None
        self.tx_confirmed = self.buffered_report = False
        self.buffered_received = None
        self.expected_reconfigure = self.awaiting_restore = False
        self.state = dict(
            session_id=request_id,
            status="listening",
            device=None,
            name=None,
            outputs=None,
            suffix=None,
            profile=None,
            registered=False,
            error=None,
            observations=[],
            transmission=dict(
                admission_scheduled=0,
                uart_attempts=0,
                tx_ok=0,
                channel_busy=0,
                uncertain_failures=0,
                confirmation_valid=0,
                confirmation_pre_tx=0,
                confirmation_foreign=0,
                confirmation_rejected=0,
                definite_rejections=0,
                unresolved_attempts=0,
                confirmation_status="pending",
                first_attempt_ms=None,
                last_attempt_ms=None,
                first_tx_ok_ms=None,
                confirmation_ms=None,
                target_announcements=0,
                first_announcement_ms=None,
                last_announcement_ms=None,
            ),
        )
        if re_pair_device is not None:
            self.state["re_pair_device"] = re_pair_device
        return self.save()

    def cancel(self, request_id, session_id):
        """Close exactly one session, fencing a possibly delayed unaccepted start.

        @param request_id Identifier of the cancellation command.
        @param session_id Start command identifier, never a wildcard.
        @return Durable cancellation-command result, not a pairing success claim.
        """
        service = self.service
        if self.state and self.state["session_id"] == session_id:
            if self.active:
                self.finish("cancelled")
        else:
            previous = service.command_result(session_id)
            if previous is None:
                # A delayed start with this ID must conflict rather than reopen.
                service.store.begin(
                    session_id, {"action": "commission", "cancelled_before_start": True}
                )
                service.result(
                    session_id, "cancelled", session_id=session_id, registered=False
                )
            elif previous.get("action") != "commission":
                return service.result(request_id, "rejected", error="not_a_session")
        return service.result(request_id, "confirmed", session_id=session_id)

    def finish(self, status, error=None):
        """End the window without deleting an already registered device.

        @param status Terminal session outcome; only native confirmation means success.
        @param error Optional stable reason code for the terminal outcome.
        """
        if not self.active:
            return
        if self.state.get("transmission") and status != "confirmed":
            self.state["transmission"]["confirmation_status"] = "missing"
        self.state.update(status=status, error=error)
        self.expected_reconfigure = self.awaiting_restore = False
        pair = self.service.pairing
        if pair and pair.get("commissioning"):
            self.service.pairing = None
            self.service.schedule.clear()
        self.save()

    def observe(self, packet, received):
        """Collect only post-start pairing evidence in the owned ready session.

        @param packet Checksum-validated, non-retained native packet.
        @param received Monotonic UART arrival timestamp.
        """
        service = self.service
        now = time.monotonic()
        if (
            not self.active
            or not service.ready
            or self.session != service.session
            or not self.started <= received <= now < self.deadline
            or self.state["status"] == "registering"
        ):
            return
        profile = pairing_profile(packet, gateway=service.config.gateway)
        if profile is None or packet.source == service.config.gateway:
            return
        if packet.source == (
            self.state.get("re_pair_device") or self.state.get("device")
        ):
            self.transmission_event(
                "target_announcements",
                "first_announcement_ms",
                "last_announcement_ms",
                event_time=received,
            )
        target = self.state.get("re_pair_device")
        ignored = (target is not None and packet.source != target) or (
            target is None
            and packet.source in service.devices
            and packet.source != self.state["device"]
        )
        if ignored:
            profile = dict(
                profile, reason="other_device" if target else "already_registered"
            )
        if packet.source not in self.signatures and len(self.signatures) >= 256:
            self.finish("conflict", "too_many_devices")
            return
        previous = self.signatures.setdefault(packet.source, profile["signature"])
        if previous != profile["signature"]:
            self.conflicts.add(packet.source)
        observation = {
            key: profile[key] for key in ("outputs", "suffix", "profile", "reason")
        }
        observation["device"] = packet.source
        observations = self.state["observations"]
        old = next(
            (item for item in observations if item["device"] == packet.source), None
        )
        # Diagnostic bytes never participate in selection or restored freshness.
        # Keep the first counter value per signature, avoiding writes on repeats.
        evidence = list(old.get("pairing_evidence", [])) if old else []
        truncated = old.get("pairing_evidence_truncated", False) if old else False
        if not any(
            f"{item['suffix']}:{item['payload'][:12]}:{item['payload'][14:]}"
            == profile["signature"]
            for item in evidence
        ):
            if len(evidence) < 2:
                evidence.append(dict(suffix=packet.suffix, payload=packet.data.hex()))
            else:
                truncated = True
        observation.update(
            pairing_evidence=evidence, pairing_evidence_truncated=truncated
        )
        if old != observation:
            if old is not None:
                observations.remove(old)
            observations.append(observation)
            while len(observations) > 8:
                remove = next(
                    (item for item in observations if item["device"] != target),
                    observations[0],
                )
                observations.remove(remove)
            self.save()
        if ignored:
            return
        if packet.source in self.conflicts and (
            packet.source == self.state["device"] or profile["status"] == "detected"
        ):
            self.finish("conflict", "conflicting_pairing_profiles")
            return
        if self.candidate and packet.source == self.state["device"]:
            if profile["signature"] != self.candidate["profile"]["signature"]:
                self.finish("conflict", "conflicting_pairing_profiles")
            elif target:
                self.candidate["packet"] = packet
            return
        if target:
            device = service.devices[target]
            if profile["suffix"] != device.suffix or (
                profile["status"] == "detected" and profile["outputs"] != device.outputs
            ):
                self.finish("conflict", "profile_mismatch")
                return
        if (packet.source in service.devices and target is None) or profile[
            "status"
        ] != "detected":
            return
        if self.state["status"] != "listening":
            return
        if self.candidate:
            self.finish("conflict", "multiple_devices")
            return
        self.candidate = dict(profile=profile, collected=now, packet=packet)
        if not target:
            self.transmission_event(
                "target_announcements",
                "first_announcement_ms",
                "last_announcement_ms",
                event_time=received,
            )
        self.state.update(
            device=packet.source,
            name=service.devices[target].name if target else "Livolo " + packet.source,
            outputs=profile["outputs"],
            suffix=profile["suffix"],
            profile=profile["profile"],
        )
        self.save()

    def tick(self):
        """Expire the fixed window or atomically select a collected candidate."""
        if not self.active:
            return
        now = time.monotonic()
        if now >= self.deadline:
            target = self.state.get("re_pair_device")
            observations = self.state["observations"]
            if self.state["status"] in ("registering", "pairing"):
                error = "confirmation_timeout"
            elif self.candidate is not None:
                error = "collection_timeout"
            elif target:
                error = (
                    "unsupported_device_seen"
                    if target in self.signatures
                    else "target_timeout"
                )
            elif observations and all(
                o["reason"] == "already_registered" for o in observations
            ):
                error = "already_registered"
            elif self.candidate is None and observations:
                error = "unsupported_device_seen"
            else:
                error = "discovery_timeout"
            self.finish("expired", error)
            return
        if (
            self.state["status"] != "listening"
            or self.candidate is None
            or now - self.candidate["collected"] < COLLECTION_SECONDS
        ):
            return
        service = self.service
        if not service.ready or service.session != self.session:
            self.finish("unknown", "radio_session_ended")
            return
        if self.state.get("re_pair_device"):
            self.state["registered"] = True
            self.begin_pairing()
            if self.active and service.pairing:
                service.handle_pairing(
                    service.pairing["started"],
                    service.devices[self.state["device"]],
                    self.candidate["packet"],
                )
            return
        used = {device.slot for device in service.devices.values()}
        slot = next((n for n in range(service.peer_capacity) if n not in used), None)
        if slot is None:
            self.finish("failed", "registry_full")
            return
        device = Device(
            self.state["device"],
            self.state["name"],
            slot,
            self.state["outputs"],
            self.state["suffix"],
        )
        self.state["status"] = "registering"
        self.save()
        devices = dict(service.devices)
        devices[device.id] = device
        service.store.replace_devices(devices.values())
        service.devices = devices
        service.config = replace(service.config, devices=tuple(devices.values()))
        self.state["registered"] = True
        self.expected_reconfigure = True
        self.save()
        service.registry_revision += 1
        service.ready = False
        service.reconfigure.set()
        service.snapshot()

    def radio_ended(self, expected=False):
        """Permit only the one intentional registry reconciliation to continue.

        @param expected Whether the radio owner ended solely for our reconfigure event.
        """
        if not self.active:
            return
        if expected and self.expected_reconfigure:
            self.expected_reconfigure = False
            self.awaiting_restore = True
        else:
            self.finish("unknown", "radio_session_ended")

    def restored(self):
        """Resume admission after verified peer reconciliation, without extending time."""
        if not self.active or not self.awaiting_restore:
            return
        self.tick()
        if not self.active:
            return
        self.awaiting_restore = False
        self.session = self.service.session
        self.begin_pairing()

    def begin_pairing(self):
        """Start admission with an already reconciled registered peer."""
        now = time.monotonic()
        self.service.pairing = dict(
            device=self.state["device"],
            request_id=self.state["session_id"],
            started=now,
            deadline=self.deadline,
            next_attempt=now,
            commissioning=True,
        )
        self.state["status"] = "pairing"
        self.save()

    def begin_transmit(self):
        """Mark the first potentially successful admission send before awaiting UART."""
        self.transmission_event("uart_attempts", "first_attempt_ms", "last_attempt_ms")
        if not self.tx_confirmed:
            self.tx_started = time.monotonic()
            self.buffered_report = False
            self.buffered_received = None

    def end_transmit(self, sent):
        """Promote buffered evidence only after positive radio transmission completion.

        @param sent True only for successful raw SEND, never queue admission or CCA busy.
        """
        self.transmission_event(
            "tx_ok" if sent else "channel_busy", "first_tx_ok_ms" if sent else None
        )
        if not self.active or time.monotonic() >= self.deadline:
            self.tick()
            return
        if sent:
            self.tx_confirmed = True
            if self.buffered_report:
                self.confirmation_accepted(self.buffered_received)
                self.state["transmission"]["confirmation_status"] = "confirmed"
                self.finish("confirmed")
        elif not self.tx_confirmed:
            self.tx_started = None
            self.buffered_report = False
            self.buffered_received = None

    def transmission_event(self, counter, first=None, last=None, *, event_time=None):
        """Record bounded session evidence in memory without persisting each packet.

        @param counter Fixed counter key for the observed event.
        @param first Optional first-event elapsed-time key.
        @param last Optional last-event elapsed-time key.
        @param event_time Optional monotonic event time, otherwise processing time.
        """
        if not self.active or not self.state.get("transmission"):
            return
        data = self.state["transmission"]
        data[counter] = min(65535, data[counter] + 1)
        data["unresolved_attempts"] = max(
            0,
            data["uart_attempts"]
            - data["tx_ok"]
            - data["channel_busy"]
            - data["definite_rejections"]
            - data["uncertain_failures"],
        )
        elapsed = max(
            0,
            min(
                120000,
                int(
                    (
                        (time.monotonic() if event_time is None else event_time)
                        - self.started
                    )
                    * 1000
                ),
            ),
        )
        if first:
            data[first] = elapsed if data[first] is None else min(data[first], elapsed)
        if last:
            data[last] = elapsed if data[last] is None else max(data[last], elapsed)

    def transmission_failure(self, error):
        """Record a definite pre-send rejection or an uncertain radio outcome.

        @param error Transport or firmware exception from this attempt.
        """
        from .uart import CommandError

        definite = isinstance(error, CommandError) and str(error) in (
            "ERR SESSION",
            "ERR DISARMED",
            "ERR FRAME_POLICY",
            "ERR NOT_CONFIGURED",
            "ERR HEX",
            "ERR TX -1",
        )
        self.transmission_event(
            "definite_rejections" if definite else "uncertain_failures"
        )

    def confirmation_accepted(self, received):
        """Record the accepted report by its UART arrival time.

        @param received Monotonic time when the qualifying report arrived.
        """
        self.transmission_event("confirmation_valid")
        self.state["transmission"]["confirmation_ms"] = max(
            0, min(120000, round((received - self.started) * 1000))
        )

    def filtered_report(self, packet, received):
        """Count target reports excluded by the existing service identity gates.

        @param packet Decoded report rejected by the normal service filter.
        @param received Monotonic receive timestamp.
        """
        if (
            not self.active
            or self.state["status"] != "pairing"
            or packet.opcode != 5
            or packet.source != self.state["device"]
            or self.service.session != self.session
            or not self.started <= received <= time.monotonic() < self.deadline
        ):
            return
        if self.tx_started is None or received < self.tx_started:
            self.transmission_event("confirmation_pre_tx")
        elif packet.destination != self.service.config.gateway:
            self.transmission_event("confirmation_foreign")
        else:
            self.transmission_event("confirmation_rejected")

    def report(self, packet, received):
        """Confirm only a fresh addressed state report following our admission TX.

        @param packet Checksum-validated native packet, not retained query data.
        @param received Monotonic UART arrival timestamp.
        """
        if (
            not self.active
            or self.state["status"] != "pairing"
            or packet.opcode != 5
            or self.service.session != self.session
            or not self.started <= received <= time.monotonic() < self.deadline
        ):
            return
        if packet.source != self.state["device"]:
            return
        if self.tx_started is None or received < self.tx_started:
            self.transmission_event("confirmation_pre_tx")
            return
        if (
            packet.tag != self.service.config.tag
            or packet.destination != self.service.config.gateway
        ):
            self.transmission_event("confirmation_foreign")
            return
        if (
            not self.active
            or self.state["status"] != "pairing"
            or self.tx_started is None
            or self.service.session != self.session
            or not self.tx_started <= received <= time.monotonic() < self.deadline
            or packet.family != 0x9E
            or packet.opcode != 5
            or packet.source != self.state["device"]
            or packet.subject != packet.source
            or packet.suffix != self.state["suffix"]
            or packet.tag != self.service.config.tag
            or packet.destination != self.service.config.gateway
            or len(packet.data) != 8
            or packet.data[:2] != b"\x01\x00"
        ):
            self.transmission_event("confirmation_rejected")
            return
        mask = (1 << self.state["outputs"]) - 1
        if packet.data[2] & ~mask or packet.data[3] & ~mask:
            self.transmission_event("confirmation_rejected")
            return
        if self.tx_confirmed:
            self.confirmation_accepted(received)
            self.state["transmission"]["confirmation_status"] = "confirmed"
            self.finish("confirmed")
        else:
            self.buffered_report = True
            if self.buffered_received is None:
                self.buffered_received = received

    async def watch(self):
        """Keep expiry active even while the radio is offline or reconciling."""
        while not self.service.stop.is_set():
            try:
                self.tick()
            except (OSError, sqlite3.Error, ValueError):
                self.finish("failed", "registry_error")
            await asyncio.sleep(0.05)
