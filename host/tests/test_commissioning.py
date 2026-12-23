"""Offline commissioning policy and real service-loop reconciliation tests."""

import asyncio
import binascii
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from livolod.commissioning import Commissioning
from livolod.config import Device, load
from livolod.native_api import native_snapshot
from livolod.protocol import decode
from livolod.service import Service
from livolod.simulator import Simulator
from livolod.storage import Store
from livolod.uart import CommandError, LinkError
from test_discovery_profiles import announcement


class CommissioningTests(unittest.TestCase):
    def setUp(self):
        """Create a ready owned session with no hardware, sockets or initial peers."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.addCleanup(loop.close)
        self.addCleanup(asyncio.set_event_loop, None)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = replace(
            load(Path(__file__).parents[1] / "config.example.json"),
            devices=(),
            database=self.temp.name + "/state.db",
            mqtt={"enabled": False},
        )
        self.store = Store(self.config.database, "test")
        self.addCleanup(self.store.close)
        self.service = Service(self.config, self.store)
        self.service.ready = True
        self.service.session = "owned"
        self.service.peer_capacity = 256
        self.manager = self.service.commissioning
        self.clock = patch(
            "livolod.commissioning.time.monotonic", return_value=100.0
        ).start()
        self.addCleanup(patch.stopall)
        self.sequence = 0

    def start(self, **values):
        """Submit an explicit bounded window through the normal command ledger.

        @param values Optional request fields overriding the stable test ID.
        """
        return self.service.submit("commission", dict(request_id="start", **values))

    def receive(self, raw=None, received=None, retained=False):
        """Deliver a checksum-valid synthetic UART record through Service.handle_rx.

        @param raw Optional raw frame; defaults to the captured one-gang signature.
        @param received Optional monotonic arrival time.
        @param retained Whether to emulate an old retained query report.
        """
        raw = announcement() if raw is None else raw
        self.sequence += 1
        self.service.handle_rx(
            self.clock.return_value if received is None else received,
            f"RX {self.sequence} 0 -42 99 {len(raw)} {raw.hex()}",
            retained=retained,
        )

    def prepare(self):
        """Select one supported device, then model only the intentional reconciliation."""
        self.start()
        self.receive()
        self.clock.return_value += 1
        self.manager.tick()
        self.assertEqual(self.manager.state["status"], "registering")
        self.manager.radio_ended(expected=True)
        self.service.session = "reconciled"
        self.service.ready = True
        self.service.reconfigure.clear()
        self.manager.restored()

    def state_report(self, **changes):
        """Create a native report addressed to the configured gateway.

        @param changes Explicit packet field overrides for negative evidence tests.
        """
        fields = dict(
            body="0100010100000500", tag="a7", opcode=5, destination="2a992b12"
        )
        fields.update(changes)
        return announcement(**fields)

    def test_explicit_repair_preserves_registry_and_schedules_single_announcement(self):
        """One fresh announcement schedules admission without allocating a peer."""
        device = Device("66780945", "Original", 4, 1, "0001")
        self.store.replace_devices((device,))
        self.service.devices = {device.id: device}
        self.service.peer_capacity = 0
        before = self.store.devices(())
        self.assertEqual(self.start(re_pair_device=device.id)["status"], "listening")
        self.receive(announcement(device="12345678"))
        self.assertEqual(
            self.manager.snapshot()["observations"][0]["reason"], "other_device"
        )
        self.receive()
        self.clock.return_value += 1
        self.manager.tick()
        self.assertEqual(self.manager.state["status"], "pairing")
        self.assertEqual(len(self.service.schedule), 5)
        self.assertEqual(
            self.service.schedule[0][1:], (0xFA, bytes.fromhex("0100010105340104"))
        )
        self.assertEqual(self.store.devices(()), before)
        self.assertFalse(self.service.reconfigure.is_set())
        self.manager.begin_transmit()
        self.manager.report(decode(self.state_report()), self.clock.return_value)
        self.assertEqual(self.manager.state["status"], "pairing")
        self.manager.end_transmit(True)
        self.assertEqual(self.manager.state["status"], "confirmed")
        self.assertEqual(self.store.devices(()), before)

    def test_repair_validation_expiry_and_registered_observation(self):
        """Unknown targets fail closed and existing peers are never auto-admitted."""
        device = Device("66780945", "Original", 1, 1, "0001")
        self.store.replace_devices((device,))
        self.service.devices = {device.id: device}
        for value in (None, "66780945AA", "ABCDEF12", "12345678"):
            self.assertEqual(self.start(re_pair_device=value)["status"], "rejected")
        self.assertEqual(self.start(seconds=10)["status"], "listening")
        self.receive()
        self.assertEqual(
            self.manager.snapshot()["observations"][0]["reason"], "already_registered"
        )
        self.clock.return_value += 10
        self.manager.tick()
        self.assertEqual(self.manager.state["error"], "already_registered")
        self.service.submit(
            "commission",
            {"request_id": "target", "seconds": 10, "re_pair_device": device.id},
        )
        self.clock.return_value += 10
        self.manager.tick()
        self.assertEqual(self.manager.state["error"], "target_timeout")

    def test_repair_mismatch_and_conflicting_target_evidence(self):
        """Incompatible profiles and contradictory target signatures stop pairing."""
        device = Device("66780945", "Original", 1, 1, "0001")
        self.store.replace_devices((device,))
        self.service.devices = {device.id: device}
        self.start(re_pair_device=device.id)
        self.receive(announcement(suffix="0002", body="0002030534004200"))
        self.assertEqual(self.manager.state["error"], "profile_mismatch")
        self.service.submit(
            "commission", {"request_id": "next", "re_pair_device": device.id}
        )
        self.receive()
        self.receive(announcement(body="0001010534000400"))
        self.assertEqual(self.manager.state["error"], "conflicting_pairing_profiles")
        self.assertEqual(self.store.devices(()), (device,))

    def test_repair_single_announcement_with_advancing_clock(self):
        """Admission uses the new pairing start, not an earlier tick timestamp."""
        from itertools import count

        device = Device("66780945", "Original", 1, 1, "0001")
        self.store.replace_devices((device,))
        self.service.devices = {device.id: device}
        self.start(re_pair_device=device.id)
        self.receive()
        clock = count(101.1, 0.01)
        self.clock.side_effect = lambda: next(clock)
        self.manager.tick()
        self.assertEqual(self.manager.state["status"], "pairing")
        self.assertEqual(len(self.service.schedule), 5)
        self.assertEqual(self.service.schedule[0][1], 0xFA)

    def test_repair_persistence_and_unsupported_target(self):
        """A target survives terminal persistence and unsupported evidence times out safely."""
        device = Device("66780945", "Original", 1, 1, "0001")
        self.store.replace_devices((device,))
        self.service.devices = {device.id: device}
        self.start(seconds=10, re_pair_device=device.id)
        self.receive(announcement(body="0001010534000400"))
        self.clock.return_value += 10
        self.manager.tick()
        self.assertEqual(self.manager.state["error"], "unsupported_device_seen")
        restored = Commissioning(self.service)
        self.assertEqual(restored.snapshot()["re_pair_device"], device.id)
        self.assertEqual(restored.snapshot()["error"], "unsupported_device_seen")
        self.assertEqual(self.store.devices(()), (device,))

    def test_repair_target_evidence_survives_observation_limit(self):
        """Other devices cannot evict an unsupported target from the bounded summary."""
        device = Device("66780945", "Original", 1, 1, "0001")
        self.store.replace_devices((device,))
        self.service.devices = {device.id: device}
        self.start(seconds=10, re_pair_device=device.id)
        self.receive(announcement(body="0001010534000400"))
        for value in range(8):
            self.receive(announcement(device=f"{value + 1:08x}"))
        observed = self.manager.snapshot()["observations"]
        self.assertEqual(len(observed), 8)
        self.assertTrue(any(item["device"] == device.id for item in observed))
        self.clock.return_value += 10
        self.manager.tick()
        self.assertEqual(self.manager.state["error"], "unsupported_device_seen")
        self.assertFalse(self.service.schedule)

    def test_transmission_diagnostics_are_bounded_detached_and_durable(self):
        """Record sends and rejected reports without per-packet database writes."""
        device = Device("66780945", "Original", 4, 1, "0001")
        self.store.replace_devices((device,))
        self.service.devices = {device.id: device}
        self.start(re_pair_device=device.id)
        self.receive()
        self.clock.return_value += 1
        self.manager.tick()
        writes = self.store.db.total_changes
        with patch.object(self.store, "save_state"):
            self.receive(self.state_report())
            self.receive(self.state_report(device="12345678"))
            self.manager.begin_transmit()
            self.receive(self.state_report(destination="ffffffff"))
            self.receive(self.state_report(suffix="0002"))
            self.receive(self.state_report())
            self.manager.end_transmit(False)
        self.assertEqual(self.store.db.total_changes, writes)
        data = self.manager.snapshot()["transmission"]
        self.assertEqual(data["admission_scheduled"], 2)
        self.assertEqual(data["target_announcements"], 1)
        self.assertEqual(data["uart_attempts"], 1)
        self.assertEqual(data["channel_busy"], 1)
        self.assertEqual(data["confirmation_pre_tx"], 1)
        self.assertEqual(data["confirmation_foreign"], 1)
        self.assertEqual(data["confirmation_rejected"], 1)
        self.assertEqual(data["confirmation_valid"], 0)
        self.assertEqual(data["confirmation_status"], "pending")
        data["uart_attempts"] = 999
        self.assertEqual(self.manager.snapshot()["transmission"]["uart_attempts"], 1)
        self.manager.begin_transmit()
        self.manager.end_transmit(True)
        self.receive(self.state_report())
        self.assertEqual(self.manager.state["status"], "confirmed")
        self.assertEqual(
            self.manager.state["transmission"]["confirmation_status"], "confirmed"
        )
        self.assertEqual(
            self.service.command_result("start")["transmission"],
            self.manager.state["transmission"],
        )

    def test_transmission_uncertain_and_terminal_summary(self):
        """Uncertain attempts and missing confirmations survive terminal persistence."""
        self.prepare()
        self.manager.begin_transmit()
        self.manager.transmission_failure(LinkError("timeout"))
        self.manager.finish("unknown", "radio_session_ended")
        result = self.service.command_result("start")["transmission"]
        self.assertEqual(result["uart_attempts"], 1)
        self.assertEqual(result["uncertain_failures"], 1)
        self.assertEqual(result["confirmation_status"], "missing")
        restored = Commissioning(self.service)
        self.assertEqual(restored.snapshot()["transmission"], result)

    def test_confirmation_timestamp_uses_arrival_of_successful_attempt(self):
        """Discard a busy attempt's buffered report and use actual later arrival."""
        self.prepare()
        self.clock.return_value = 102
        self.manager.begin_transmit()
        self.clock.return_value = 102.049
        self.manager.report(decode(self.state_report()), 102.010)
        self.manager.end_transmit(False)
        self.clock.return_value = 103
        self.manager.begin_transmit()
        self.manager.end_transmit(True)
        self.clock.return_value = 104
        self.manager.report(decode(self.state_report()), 103.020)
        data = self.manager.state["transmission"]
        self.assertEqual(data["confirmation_valid"], 1)
        self.assertEqual(data["confirmation_ms"], 3020)
        self.assertEqual(data["confirmation_status"], "confirmed")

    def test_definite_and_uncertain_admission_failures(self):
        """Known pre-radio errors stay distinct from uncertain transport failures."""
        self.prepare()
        for error in (
            "ERR SESSION",
            "ERR DISARMED",
            "ERR FRAME_POLICY",
            "ERR NOT_CONFIGURED",
            "ERR HEX",
            "ERR TX -1",
        ):
            self.manager.begin_transmit()
            self.manager.transmission_failure(CommandError(error))
        self.manager.begin_transmit()
        self.manager.transmission_failure(LinkError("timeout"))
        data = self.manager.snapshot()["transmission"]
        self.assertEqual(data["definite_rejections"], 6)
        self.assertEqual(data["uncertain_failures"], 1)
        self.assertEqual(data["unresolved_attempts"], 0)

    def test_candidate_at_deadline_reports_collection_timeout(self):
        """A supported candidate too late for collection is not called unsupported."""
        self.start(seconds=10)
        self.clock.return_value += 9.5
        self.receive()
        self.clock.return_value += 0.5
        self.manager.tick()
        self.assertEqual(self.manager.state["error"], "collection_timeout")
        self.assertFalse(self.service.devices)

    def test_explicit_fresh_window_and_duplicate_request(self):
        """Cached and retained announcements cannot enroll; duplicate starts cannot extend."""
        self.receive()
        self.assertEqual(self.start()["status"], "listening")
        self.receive(received=99)
        self.receive(retained=True)
        self.manager.tick()
        self.assertIsNone(self.manager.candidate)
        self.clock.return_value += 5
        self.assertEqual(self.start()["status"], "listening")
        self.assertEqual(self.manager.deadline, 220)
        self.assertEqual(self.manager.snapshot()["seconds_remaining"], 115)

    def test_strict_request_validation_and_busy(self):
        """Reject unknown fields, malformed durations, offline radio and overlapping work."""
        for seconds in (True, 9, 121, "120", 12.5):
            self.assertEqual(self.start(seconds=seconds)["status"], "rejected")
        self.assertEqual(self.start(device="66780945")["status"], "rejected")
        self.service.ready = False
        self.assertEqual(self.start()["status"], "rejected")
        self.service.ready = True
        self.assertEqual(
            self.service.submit("commission", {"request_id": "new"})["status"],
            "listening",
        )
        self.assertEqual(
            self.service.submit("commission", {"request_id": "busy"})["status"],
            "rejected",
        )
        self.assertEqual(
            self.service.submit(
                "add", dict(request_id="add", device="12345678", name="x", outputs=1)
            )["error"],
            "commissioning_active",
        )

    def test_unsupported_then_known_same_device_is_conflict(self):
        """Unknown signatures within this window poison later contradictory known evidence."""
        self.start()
        self.receive(announcement(body="0001010534000400"))
        self.assertEqual(
            self.manager.snapshot()["observations"][0]["reason"],
            "unknown_pairing_payload",
        )
        self.receive()
        self.assertEqual(self.manager.state["status"], "conflict")
        self.assertFalse(self.service.devices)

    def test_pre_window_unknown_does_not_poison_new_evidence(self):
        """A previous window's unsupported evidence never leaks into a new session."""
        self.receive(announcement(body="0001010534000400"))
        self.start()
        self.receive()
        self.clock.return_value += 1
        self.manager.tick()
        self.assertEqual(self.manager.state["status"], "registering")

    def test_unknown_evidence_survives_expiry_and_reopened_database(self):
        """Exact unknown bytes survive terminal persistence without becoming a profile."""
        self.start(seconds=10)
        payload = "0002030534027f00"
        self.receive(announcement(suffix="0002", body=payload))
        observation = self.manager.snapshot()["observations"][0]
        self.assertEqual(
            observation["pairing_evidence"],
            [{"suffix": "0002", "payload": payload}],
        )
        self.assertFalse(observation["pairing_evidence_truncated"])
        self.assertIsNone(observation["outputs"])
        self.assertIsNone(self.manager.candidate)
        self.clock.return_value += 10
        self.manager.tick()
        self.store.close()
        reopened = Store(self.config.database, "test")
        self.addCleanup(reopened.close)
        restored = Service(self.config, reopened).commissioning
        self.assertEqual(restored.snapshot()["observations"], [observation])
        self.assertEqual(restored.state["status"], "expired")
        self.assertFalse(restored.active)
        self.assertIsNone(restored.candidate)
        self.assertFalse(restored.signatures)
        self.assertFalse(self.service.devices)

    def test_conflicting_evidence_keeps_first_and_second_payload(self):
        """Both known/unknown arrival orders retain the bytes that caused rejection."""
        known = "0001010534010400"
        unknown = "0001010534000400"
        for index, payloads in enumerate(((known, unknown), (unknown, known))):
            self.service.submit("commission", {"request_id": f"conflict-{index}"})
            for payload in payloads:
                self.receive(announcement(body=payload))
            observation = self.manager.snapshot()["observations"][0]
            self.assertEqual(
                observation["pairing_evidence"],
                [{"suffix": "0001", "payload": value} for value in payloads],
            )
            self.assertEqual(self.manager.state["status"], "conflict")
            self.assertFalse(self.service.devices)
            restored = Commissioning(self.service)
            self.assertEqual(restored.snapshot()["observations"], [observation])
            self.assertEqual(restored.state["status"], "conflict")
            self.assertIsNone(restored.candidate)

    def test_active_unknown_evidence_is_history_after_restart(self):
        """Restored evidence explains interruption but cannot qualify a new window."""
        self.start()
        self.receive(announcement(body="0001010534010401"))
        observations = self.manager.snapshot()["observations"]
        service = Service(self.config, self.store)
        restored = service.commissioning
        self.assertEqual(restored.state["status"], "unknown")
        self.assertEqual(restored.state["error"], "daemon_restarted")
        self.assertEqual(restored.snapshot()["observations"], observations)
        self.assertIsNone(restored.candidate)
        self.assertFalse(service.devices)
        service.ready = True
        service.session = "new-owned-session"
        service.submit("commission", {"request_id": "new-window"})
        self.assertEqual(restored.snapshot()["observations"], [])
        self.assertIsNone(restored.candidate)
        self.assertFalse(restored.signatures)

    def test_evidence_bounds_and_counter_repeats_do_not_write(self):
        """Two signatures and eight devices bound evidence; repeats do not amplify writes."""
        self.start()
        first = "0001010534000400"
        self.receive(announcement(body=first))
        with patch.object(self.manager, "save", wraps=self.manager.save) as save:
            self.receive(announcement(body="000101053400ff00"))
            save.assert_not_called()
        self.receive(announcement(suffix="0003", body=first))
        self.receive(announcement(suffix="0004", body=first))
        observation = self.manager.snapshot()["observations"][0]
        self.assertEqual(
            observation["pairing_evidence"],
            [dict(suffix=suffix, payload=first) for suffix in ("0001", "0003")],
        )
        self.assertTrue(observation["pairing_evidence_truncated"])
        with patch.object(self.manager, "save", wraps=self.manager.save) as save:
            self.receive(announcement(suffix="0004", body=first))
            save.assert_not_called()
        for index in range(12):
            self.receive(announcement(device=f"123456{index:02x}", body=first))
        observations = self.manager.snapshot()["observations"]
        self.assertEqual(len(observations), 8)
        for item in observations:
            self.assertLessEqual(len(item["pairing_evidence"]), 2)
            for evidence in item["pairing_evidence"]:
                self.assertRegex(evidence["suffix"], r"^[0-9a-f]{4}$")
                self.assertRegex(evidence["payload"], r"^[0-9a-f]{16}$")
        self.assertIsNone(self.manager.candidate)

    def test_evidence_snapshot_is_detached_and_legacy_session_loads(self):
        """Nested evidence cannot mutate policy state; old stored summaries stay readable."""
        self.start()
        self.receive()
        snapshot = self.manager.snapshot()
        snapshot["observations"][0]["pairing_evidence"][0]["payload"] = "bad"
        snapshot["observations"][0]["pairing_evidence"].clear()
        self.assertEqual(
            self.manager.snapshot()["observations"][0]["pairing_evidence"],
            [dict(suffix="0001", payload="0001010534010400")],
        )
        self.manager.finish("cancelled")
        legacy = self.manager.snapshot()
        for item in legacy["observations"]:
            del item["pairing_evidence"]
            del item["pairing_evidence_truncated"]
        with self.store.db:
            self.store.db.execute(
                "UPDATE meta SET value=? WHERE key='commissioning_session'",
                (json.dumps(legacy),),
            )
        restored = Commissioning(self.service)
        self.assertEqual(restored.snapshot()["observations"], legacy["observations"])
        self.assertFalse(restored.active)

    def test_ineligible_packets_never_create_diagnostic_evidence(self):
        """CRC, envelope, explicit-window and retained/session guards also bound diagnostics."""
        self.receive()
        self.start(seconds=10)
        self.receive(received=99)
        self.receive(retained=True)
        self.receive(announcement(tag="a7"))
        self.receive(announcement(destination="12345678"))
        self.receive(announcement(opcode=5))
        corrupt = bytearray(announcement())
        corrupt[29] ^= 1
        self.receive(bytes(corrupt))
        self.receive(announcement()[:-1])
        self.receive(announcement() + b"\x00")
        relayed = bytearray(announcement())
        relayed[23:27] = bytes.fromhex("12345678")
        relayed[37:] = binascii.crc_hqx(relayed[21:37], 0xFFFF).to_bytes(2, "big")
        self.receive(bytes(relayed))
        self.service.session = "another-session"
        self.receive()
        self.service.session = "owned"
        self.clock.return_value += 10
        self.receive()
        self.assertEqual(self.manager.snapshot()["observations"], [])
        self.assertIsNone(self.manager.candidate)

    def test_known_then_unknown_conflicts_and_multiple_devices_conflict(self):
        """Conflicting signatures and simultaneous eligible IDs cannot be auto-selected."""
        self.start()
        self.receive()
        self.receive(announcement(body="0001010534000400"))
        self.assertEqual(self.manager.state["error"], "conflicting_pairing_profiles")
        self.service.submit("commission", {"request_id": "second"})
        self.receive()
        self.receive(announcement(device="12345678"))
        self.assertEqual(self.manager.state["error"], "multiple_devices")
        self.assertEqual(len(self.manager.state["observations"]), 2)
        self.assertFalse(self.service.devices)

    def test_one_output_variants_conflict_in_both_arrival_orders(self):
        """Distinct one-output signatures conflict regardless of arrival order."""
        for index, bodies in enumerate(
            (
                ("0001010434001a00", "0001010534010400"),
                ("0001010534010400", "0001010434001a00"),
            )
        ):
            self.service.submit("commission", {"request_id": f"one-variant-{index}"})
            for body in bodies:
                self.receive(announcement(suffix="0001", body=body))
            self.assertEqual(self.manager.state["status"], "conflict")
            self.assertEqual(
                self.manager.state["error"], "conflicting_pairing_profiles"
            )
            self.assertFalse(self.service.devices)

    def test_two_output_variants_conflict_in_both_arrival_orders(self):
        """Two individually recognized layouts cannot silently replace one another."""
        from itertools import permutations

        bodies = ("0002030534010400", "000203042e003000", "0002030534004200")
        for index, order in enumerate(permutations(bodies, 2)):
            self.service.submit("commission", {"request_id": f"variants-{index}"})
            for body in order:
                self.receive(announcement(suffix="0002", body=body))
            self.assertEqual(self.manager.state["status"], "conflict")
            self.assertEqual(
                self.manager.state["error"], "conflicting_pairing_profiles"
            )
            self.assertFalse(self.service.devices)
            self.assertEqual(
                [
                    item["payload"]
                    for item in self.manager.snapshot()["observations"][0][
                        "pairing_evidence"
                    ]
                ],
                list(order),
            )

    def test_empirical_variant_requires_fresh_crc_valid_session_and_restart_does_not_admit(
        self,
    ):
        """Synthetic envelopes around the retained payload obey all existing freshness fences."""
        raw = announcement(suffix="0002", body="000203042e003000")
        self.receive(raw)
        self.start()
        self.receive(raw, received=99)
        self.receive(raw, retained=True)
        invalid = bytearray(raw)
        invalid[-1] ^= 1
        self.receive(bytes(invalid))
        self.service.session = "other"
        self.receive(raw)
        self.assertIsNone(self.manager.candidate)
        self.assertEqual(self.manager.snapshot()["observations"], [])
        self.service.session = "owned"
        self.receive(raw)
        self.assertEqual(self.manager.state["outputs"], 2)
        restored = Service(self.config, self.store).commissioning
        self.assertEqual(restored.state["status"], "unknown")
        self.assertIsNone(restored.candidate)
        self.assertFalse(restored.service.devices)

    def test_duplicate_announcements_do_not_extend_deadline(self):
        """Repeated requests with varying retransmit counters remain one candidate."""
        self.start()
        self.receive()
        self.clock.return_value += 0.5
        self.receive(announcement(body="0001010534012e00"))
        self.assertEqual(self.manager.deadline, 220)
        self.assertEqual(self.manager.candidate["collected"], 100)
        self.clock.return_value = 101
        self.manager.tick()
        self.assertEqual(len(self.service.devices), 1)

    def test_registry_full_preserves_profile_and_does_not_add(self):
        """Radio-reported capacity constrains slots before any durable registration."""
        self.service.peer_capacity = 0
        self.start()
        self.receive()
        self.clock.return_value += 1
        self.manager.tick()
        self.assertEqual(self.manager.state["error"], "registry_full")
        self.assertEqual(self.manager.state["outputs"], 1)
        self.assertFalse(self.manager.state["registered"])

    def test_registration_never_confirms_and_expected_restore_continues(self):
        """Only the deliberate peer reconciliation can resume this exact bounded attempt."""
        self.prepare()
        self.assertEqual(self.manager.state["status"], "pairing")
        self.assertTrue(self.manager.state["registered"])
        self.receive(self.state_report())
        self.assertEqual(self.manager.state["status"], "pairing")
        self.manager.radio_ended()
        self.assertEqual(self.manager.state["status"], "unknown")
        self.assertIn("66780945", self.service.devices)

    def test_strict_native_confirmation_and_no_retained_completion(self):
        """Wrong address/profile/body/tag, old timestamps and retained reports cannot pair."""
        self.prepare()
        self.manager.begin_transmit()
        self.manager.end_transmit(True)
        for changes in (
            dict(destination="ffffffff"),
            dict(destination="9bf4ea38"),
            dict(tag="b7"),
            dict(opcode=0xFA),
            dict(body="0000010100000500"),
            dict(body="0100030100000500"),
            dict(body="0100010200000500"),
            dict(suffix="0002"),
            dict(device="12345678"),
        ):
            self.receive(self.state_report(**changes))
            self.assertEqual(self.manager.state["status"], "pairing", changes)
        self.receive(self.state_report(), received=100)
        self.receive(self.state_report(), retained=True)
        self.assertEqual(self.manager.state["status"], "pairing")
        self.receive(self.state_report())
        self.assertEqual(self.manager.state["status"], "confirmed")
        self.assertIsNone(self.service.pairing)
        self.assertEqual(self.service.schedule, [])

    def test_report_during_uart_reply_requires_actual_success(self):
        """A buffered post-send report may confirm only the positively completed attempt."""
        self.prepare()
        self.manager.begin_transmit()
        self.receive(self.state_report())
        self.assertEqual(self.manager.state["status"], "pairing")
        self.manager.end_transmit(False)
        self.assertFalse(self.manager.buffered_report)
        self.clock.return_value += 0.1
        self.receive(self.state_report())
        self.manager.begin_transmit()
        self.manager.end_transmit(True)
        self.assertEqual(self.manager.state["status"], "pairing")
        self.receive(self.state_report())
        self.assertEqual(self.manager.state["status"], "confirmed")

    def test_cancel_fences_delayed_start_without_closing_other_session(self):
        """Cancellation is scoped, idempotent and blocks acceptance of a delayed POST."""
        self.start()
        result = self.service.submit(
            "commission_cancel", dict(request_id="cancel", session_id="lost")
        )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.manager.state["status"], "listening")
        self.assertEqual(
            self.service.submit("commission", {"request_id": "lost"})["status"],
            "rejected",
        )
        result = self.service.submit(
            "commission_cancel", dict(request_id="cancel-start", session_id="start")
        )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.start()["status"], "cancelled")

    def test_cancel_during_registration_preserves_device_and_cannot_resume(self):
        """Cancellation stops admission while retaining an already committed device."""
        self.start()
        self.receive()
        self.clock.return_value += 1
        self.manager.tick()
        self.service.submit(
            "commission_cancel", dict(request_id="cancel", session_id="start")
        )
        self.manager.radio_ended(expected=True)
        self.manager.restored()
        self.assertEqual(self.manager.state["status"], "cancelled")
        self.assertTrue(self.manager.state["registered"])
        self.assertIsNone(self.service.pairing)

    def test_restart_keeps_registration_and_marks_unknown_without_replay(self):
        """A new daemon restores outcome and identity but never restarts an interrupted window."""
        self.prepare()
        service = Service(self.config, self.store)
        self.assertEqual(service.commissioning.state["status"], "unknown")
        self.assertTrue(service.commissioning.state["registered"])
        self.assertIsNone(service.pairing)
        self.assertEqual(service.command_result("start")["status"], "unknown")
        self.assertEqual(
            service.submit("commission", {"request_id": "start"})["status"], "unknown"
        )

    def test_summary_and_result_transition_are_atomic(self):
        """An interrupted ledger write rolls back the corresponding summary update."""
        self.start()
        with patch.object(
            self.store, "finish", side_effect=sqlite3.OperationalError("disk")
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.manager.finish("cancelled")
        row = self.store.db.execute(
            "SELECT value FROM meta WHERE key='commissioning_session'"
        ).fetchone()
        self.assertEqual(json.loads(row[0])["status"], "listening")
        self.assertEqual(self.service.command_result("start")["status"], "listening")

    def test_expiry_is_total_deadline_and_unsupported_reason_is_visible(self):
        """No evidence extends the window and unsupported discoveries explain expiry."""
        self.start(seconds=10)
        self.receive(announcement(suffix="0003"))
        self.clock.return_value += 10
        self.manager.tick()
        self.assertEqual(self.manager.state["status"], "expired")
        self.assertEqual(self.manager.state["error"], "unsupported_device_seen")
        self.assertFalse(self.service.devices)

    def test_firmware_preflight_blocks_active_listener(self):
        """Firmware ownership checks include a listener with no target/pairing object."""
        self.start()
        with patch(
            "livolod.firmware_preflight.build_report", return_value={}
        ) as report:
            self.service.firmware_preflight()
        self.assertEqual(report.call_args.kwargs["blocked"], "radio_busy")
        self.assertTrue(native_snapshot(self.service)["commissioning_supported"])

    def test_existing_peer_slot_and_state_survive_registration(self):
        """Automatic admission allocates a free slot without replacing existing identities."""
        existing = Device("46715621", "Kitchen", 0, 2, "0002")
        self.service.devices = {existing.id: existing}
        self.service.config = replace(self.config, devices=(existing,))
        self.store.replace_devices([existing])
        self.store.save_state(existing.id, {"state_bits": 1})
        self.prepare()
        self.assertEqual(self.service.devices[existing.id], existing)
        self.assertEqual(self.service.devices["66780945"].slot, 1)
        self.assertEqual(self.store.states()[existing.id], {"state_bits": 1})

    def test_cca_backoff_report_cannot_confirm_later_successful_attempt(self):
        """Use actual transmit retries to reject evidence preceding the successful attempt."""
        self.prepare()
        attempts = []

        async def send(text):
            """Return one definite non-send before actual transmission success.

            @param text Generated UART command.
            """
            attempts.append(text)
            if len(attempts) == 1:
                raise CommandError("ERR TX 2")
            return "OK TX 0"

        async def backoff(seconds):
            """Deliver evidence between attempts without wall-clock waiting.

            @param seconds Requested retry delay.
            """
            self.clock.return_value += seconds
            self.receive(self.state_report())

        self.service.gateway = type("Gateway", (), {"command": staticmethod(send)})()
        with patch("livolod.service.asyncio.sleep", backoff):
            sent = asyncio.get_event_loop().run_until_complete(
                self.service._transmit(
                    bytes(39),
                    before_send=self.manager.begin_transmit,
                    after_send=self.manager.end_transmit,
                )
            )
        self.assertTrue(sent)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.manager.state["status"], "pairing")
        self.receive(self.state_report())
        self.assertEqual(self.manager.state["status"], "confirmed")

    def test_generic_ok_cannot_confirm_admission(self):
        """Queue acceptance or malformed success strings never mean radio TX completion."""
        self.prepare()
        for reply in ("OK", "OK QUEUED", "OK TX 1"):

            async def send(text):
                """Deliver a plausible report followed by an invalid completion.

                @param text Generated UART command.
                """
                self.receive(self.state_report())
                return reply

            self.service.gateway = type(
                "Gateway", (), {"command": staticmethod(send)}
            )()
            with self.assertRaises(LinkError):
                asyncio.get_event_loop().run_until_complete(
                    self.service._transmit(
                        bytes(39),
                        before_send=self.manager.begin_transmit,
                        after_send=self.manager.end_transmit,
                    )
                )
            self.assertEqual(self.manager.state["status"], "pairing")

    def test_cancel_clears_future_pairing_transmissions(self):
        """A cancellation cannot undo sent RF but removes every remaining scheduled frame."""
        self.prepare()
        self.receive()
        self.assertEqual(len(self.service.schedule), 5)
        self.service.submit(
            "commission_cancel", {"request_id": "cancel", "session_id": "start"}
        )
        self.receive()
        self.assertEqual(self.service.schedule, [])
        self.assertIsNone(self.service.pairing)

    def test_registry_write_failure_closes_window_without_losing_existing_data(self):
        """A failed registry commit is reported and cannot leave an endless listener."""
        self.start()
        self.receive()
        self.clock.return_value += 1

        async def stop(seconds):
            """End the watcher after its first handled failure.

            @param seconds Requested watch interval.
            """
            self.service.stop.set()

        with (
            patch.object(
                self.store,
                "replace_devices",
                side_effect=sqlite3.OperationalError("disk"),
            ),
            patch("livolod.commissioning.asyncio.sleep", stop),
        ):
            asyncio.get_event_loop().run_until_complete(self.manager.watch())
        self.assertEqual(self.manager.state["status"], "failed")
        self.assertEqual(self.manager.state["error"], "registry_error")
        self.assertFalse(self.manager.state["registered"])
        self.assertFalse(self.store.devices(()))
        self.assertTrue(self.service.ready)

    def test_cancel_during_actual_send_prevents_remaining_transmissions(self):
        """An in-flight send may finish, but cancellation cannot become confirmation."""
        self.prepare()

        async def send(text):
            """Cancel the selected session while UART completion is outstanding.

            @param text Generated admission command.
            """
            self.service.submit(
                "commission_cancel", {"request_id": "close", "session_id": "start"}
            )
            self.receive(self.state_report())
            return "OK TX 0"

        self.service.gateway = type("Gateway", (), {"command": staticmethod(send)})()
        asyncio.get_event_loop().run_until_complete(
            self.service._transmit(
                bytes(39),
                before_send=self.manager.begin_transmit,
                after_send=self.manager.end_transmit,
            )
        )
        self.assertEqual(self.manager.state["status"], "cancelled")
        self.assertEqual(self.service.schedule, [])


class StrictPairingSimulator(Simulator):
    def __init__(self):
        """Enforce the real disarmed peer-table boundary and record admission frames."""
        super().__init__()
        self.admission = asyncio.Event()
        self.suffix = "0002"

    def current_state(self, device):
        """Emit the selected fixture's native state without treating ARM as pairing.

        @param device Simulated switch identity.
        """
        self.report(device, suffix=self.suffix, mask=1, bits=0)

    async def command(self, text, retries=1):
        """Reject hot peer mutation and emit confirmation during the admission reply.

        @param text UART command issued by the real Service orchestration.
        @param retries UART compatibility argument.
        """
        if text.startswith("PEER SET") and self.armed:
            raise CommandError("ERR ARMED")
        result = await super().command(text, retries)
        if text.startswith("SEND "):
            packet = decode(bytes.fromhex(text.split()[2]))
            if packet.opcode == 0xFA:
                self.admission.set()
                self.current_state(packet.subject)
                await asyncio.sleep(0)
        return result


class CommissioningIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_journal_failure_during_radio_loss_still_closes_adapter(self):
        """An unwritable outcome journal cannot bypass the radio's shutdown path."""
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                load(Path(__file__).parents[1] / "config.example.json"),
                database=directory + "/state.db",
                mqtt={"enabled": False},
            )
            store = Store(config.database, "test")
            radio = StrictPairingSimulator()
            service = Service(config, store, gateway_factory=lambda: radio)
            task = asyncio.create_task(service.run())
            try:

                async def ready():
                    """Wait for the isolated radio owner to accept commands."""
                    while not service.ready:
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(ready(), 3)
                service.submit("commission", {"request_id": "disk-failure"})
                with patch.object(
                    store, "finish", side_effect=sqlite3.OperationalError("disk")
                ):
                    radio.fault.set_result(LinkError("simulated unplug"))
                    await asyncio.wait_for(task, 3)
                self.assertFalse(radio.armed)
                self.assertTrue(service.stop.is_set())
            finally:
                service.stop.set()
                await asyncio.gather(task, return_exceptions=True)
                store.close()

    async def test_watcher_failure_is_supervised_and_stops_radio_task(self):
        """Unexpected watcher failure propagates and tears down the parallel radio owner."""
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                load(Path(__file__).parents[1] / "config.example.json"),
                database=directory + "/state.db",
            )
            store = Store(config.database, "test")
            service = Service(config, store)
            stopped = asyncio.Event()

            async def radio():
                """Stand in for the long-lived radio task and prove cancellation."""
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

            async def broken():
                """Model an unexpected watcher exception after both tasks start."""
                await asyncio.sleep(0)
                raise RuntimeError("watcher failure")

            try:
                with (
                    patch.object(service, "_run_radio", radio),
                    patch.object(service.commissioning, "watch", broken),
                ):
                    with self.assertRaisesRegex(RuntimeError, "watcher failure"):
                        await service.run()
                self.assertTrue(stopped.is_set())
                self.assertTrue(service.stop.is_set())
            finally:
                store.close()

    async def test_real_service_reconciles_and_confirms_without_output_actuation(self):
        """Run complete offline lifecycle through actual RX/maintenance/restore tasks."""
        await self.lifecycle("0002", "0002030534010400")

    async def test_real_service_one_gang_lifecycle(self):
        """The one-gang captured profile completes the same real service lifecycle."""
        await self.lifecycle("0001", "0001010534010400")

    async def test_new_one_output_variant_synthetic_lifecycle(self):
        """The synthetic signature completes admission and fresh confirmation."""
        await self.lifecycle("0001", "0001010434001a00")

    async def test_empirical_two_output_variant_synthetic_lifecycle(self):
        """Synthetic envelope/report proves software lifecycle only, not live device qualification."""
        await self.lifecycle("0002", "000203042e003000")

    async def test_new_two_output_variant_synthetic_lifecycle(self):
        """The exact new profile completes admission, acknowledgment and confirmation."""
        await self.lifecycle("0002", "0002030534004200")

    async def test_repair_single_announcement_real_service(self):
        """Existing slot receives admission and fresh confirmation without reconnect."""
        await self.lifecycle("0002", "0002030534004200", repair=True)

    async def lifecycle(self, suffix, body, repair=False):
        """Exercise one exact profile from discovery through disarmed peer setup and RX.

        @param suffix Captured device profile suffix.
        @param body Observed payload in a synthetic native pairing envelope.
        @param repair Exercise the existing-peer path without registry reconciliation.
        """
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                load(Path(__file__).parents[1] / "config.example.json"),
                database=directory + "/state.db",
                devices=(
                    (Device("66780945", "Original", 4, 2, suffix),) if repair else ()
                ),
                mqtt={"enabled": False},
            )
            store = Store(config.database, "test")
            radios = []

            def factory():
                """Provide a fresh strict adapter after the planned disconnect."""
                radio = StrictPairingSimulator()
                radio.suffix = suffix
                radios.append(radio)
                return radio

            service = Service(config, store, gateway_factory=factory, simulated=True)
            task = asyncio.create_task(service.run())

            async def until(predicate):
                """Bound test polling independently of the commissioning deadline.

                @param predicate State condition expected within the test timeout.
                """

                async def poll():
                    """Yield until the expected owner-loop transition is visible."""
                    while not predicate():
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(poll(), 5)

            try:
                await until(lambda: service.ready)
                self.assertEqual(
                    service.submit(
                        "commission",
                        dict(
                            request_id="whole",
                            **({"re_pair_device": "66780945"} if repair else {}),
                        ),
                    )["status"],
                    "listening",
                )
                raw = announcement(suffix=suffix, body=body)
                radios[-1].events.put_nowait(
                    (time.monotonic(), f"RX 1 0 -42 99 {len(raw)} {raw.hex()}")
                )
                await until(lambda: service.commissioning.state["status"] == "pairing")
                self.assertEqual(service.commissioning.state["status"], "pairing")
                # ARM emits a same-tag report, which must not confirm before FA.
                await asyncio.sleep(0.1)
                self.assertEqual(service.commissioning.state["status"], "pairing")
                if not repair:
                    radios[-1].events.put_nowait(
                        (time.monotonic(), f"RX 2 0 -42 99 {len(raw)} {raw.hex()}")
                    )
                await until(
                    lambda: service.commissioning.state["status"] == "confirmed"
                )
                self.assertTrue(radios[-1].admission.is_set())
                if repair:
                    self.assertEqual(len(radios), 1)
                    self.assertEqual(store.devices(())[0].slot, 4)
                    self.assertEqual(store.devices(())[0].name, "Original")
                self.assertEqual(len(store.devices(())), 1)
                self.assertEqual(
                    store.devices(())[0].outputs, 2 if suffix == "0002" else 1
                )
                admissions = []
                for radio in radios:
                    for text in radio.commands:
                        if text.startswith("SEND "):
                            packet = decode(bytes.fromhex(text.split()[2]))
                            self.assertNotEqual(packet.opcode, 2)
                            if packet.opcode == 0xFA:
                                admissions.append(packet)
                self.assertTrue(admissions)
                for packet in admissions:
                    self.assertEqual(packet.data, b"\x01" + bytes.fromhex(body)[:7])
                    self.assertEqual(packet.suffix, suffix)
            finally:
                service.stop.set()
                await asyncio.wait_for(task, 3)
                store.close()
