"""HA-independent client for the authenticated Livolo EC native API v1."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import logging
import math
import re
import time
from typing import Any
from urllib.parse import urlencode, urlsplit
import uuid

import aiohttp

LOGGER = logging.getLogger(__name__)
STREAM_HEARTBEAT = 20
STREAM_HANDSHAKE_TIMEOUT = 10
STREAM_FIRST_SNAPSHOT_TIMEOUT = 10

API_VERSION = 1
COMMISSIONING_ACTIVE = ("listening", "registering", "pairing")
COMMISSIONING_TERMINAL = (
    "confirmed",
    "expired",
    "cancelled",
    "conflict",
    "failed",
    "unknown",
)
PREFLIGHT_REQUIRED_CHECKS = frozenset(
    {
        "artifact",
        "expected_board",
        "helper",
        "live_identity",
        "board",
        "protocol",
        "baudrate",
        "version",
    }
)


class LivoloError(Exception):
    """An API request failed without proving a radio operation succeeded."""


class AuthenticationError(LivoloError):
    """The API credential was rejected."""


class IncompatibleError(LivoloError):
    """The endpoint or its response cannot be used by this client."""


def _diagnostic_chain(error):
    """Return bounded, sanitized exception types and numeric OS/DNS codes.

    @param error Exception whose explicit cause chain is being inspected.
    @return Diagnostic tuples without exception messages or connection details.
    """
    allowed = {
        "LivoloError",
        "AuthenticationError",
        "IncompatibleError",
        "TimeoutError",
        "ClientError",
        "ClientConnectorError",
        "ClientConnectorDNSError",
        "ClientOSError",
        "ServerDisconnectedError",
        "WSServerHandshakeError",
        "DNSError",
        "OSError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "ValueError",
        "CancelledError",
        "JSONDecodeError",
    }
    chain = []
    seen = set()
    while error is not None and id(error) not in seen and len(chain) < 8:
        seen.add(id(error))
        cls = type(error)
        name = cls.__name__ if cls.__name__ in allowed else "OtherError"
        code = getattr(error, "errno", None) if isinstance(error, OSError) else None
        if cls.__name__ == "DNSError" and cls.__module__.split(".")[0] in (
            "aiodns",
            "pycares",
        ):
            code = error.args[0] if error.args else None
        if type(code) is not int or not -65536 <= code <= 65536:
            code = None
        chain.append((name, code))
        error = error.__cause__ if error.__cause__ is not None else error.__context__
    return chain


class CommandFailed(LivoloError):
    """A durable command did not finish with confirmed state."""

    def __init__(self, result: dict[str, Any]):
        """Retain the outcome so callers can display uncertainty accurately.

        @param result Final or locally uncertain command outcome.
        """
        self.result = result
        super().__init__(f"Command {result.get('request_id')}: {result.get('status')}")


def normalize_url(url: str) -> str:
    """Validate a credential-free API base URL, preserving optional path prefixes.

    @param url HTTP(S) base URL supplied by the operator.
    @return Normalized base without a trailing slash.
    """
    if not isinstance(url, str) or any(c.isspace() for c in url):
        raise ValueError("API URL must not contain whitespace")
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Use an HTTP(S) URL without credentials, query or fragment")
    _ = parsed.port
    return url.rstrip("/")


def network_id(info: dict[str, Any]) -> str:
    """Validate and return the stable logical EC network identity.

    @param info An info response or snapshot data mapping.
    @return Wire-order gateway and tag separated by a colon.
    """
    gateway, tag = info.get("gateway"), info.get("tag")
    if not isinstance(gateway, str) or not re.fullmatch(r"[0-9a-f]{8}", gateway):
        raise IncompatibleError("Invalid gateway identity")
    if not isinstance(tag, str) or not re.fullmatch(r"[0-9a-f]{2}", tag):
        raise IncompatibleError("Invalid network tag")
    return f"{gateway}:{tag}"


def snapshot_data(envelope: dict[str, Any]) -> dict[str, Any]:
    """Validate a full snapshot envelope before publishing it to consumers.

    @param envelope Decoded API WebSocket or HTTP snapshot response.
    @return The validated data mapping.
    """
    if (
        envelope.get("type") != "snapshot"
        or envelope.get("api_version") != API_VERSION
        or not isinstance(envelope.get("epoch"), str)
        or type(envelope.get("sequence")) is not int
        or envelope["sequence"] < 0
        or not isinstance(envelope.get("data"), dict)
    ):
        raise IncompatibleError("Invalid snapshot envelope")
    data = envelope["data"]
    network_id(data)
    if any(
        type(data.get(key)) is not bool
        for key in ("ready", "controls_enabled", "simulated")
    ):
        raise IncompatibleError("Invalid snapshot readiness fields")
    if not isinstance(data.get("devices"), list):
        raise IncompatibleError("Missing device registry")
    identities = set()
    for device in data["devices"]:
        if (
            not isinstance(device, dict)
            or not isinstance(device.get("id"), str)
            or not re.fullmatch(r"[0-9a-f]{8}", device["id"])
            or type(device.get("outputs")) is not int
            or device["outputs"] not in (1, 2)
            or device["id"] in identities
        ):
            raise IncompatibleError("Unsupported or duplicate device profile")
        identities.add(device["id"])
    return data


def version_data(value):
    """Allowlist optional version identities without inferring capabilities or update offers.

    @param value Native info response or snapshot diagnostics, including older mappings.
    @return Explicit versions and wire revisions; absent or malformed fields remain None.
    """
    source = value if isinstance(value, dict) else {}
    result = {}
    for key, components in (
        ("daemon_version", 3),
        ("firmware_compat_version", 2),
        ("host_version", 2),
    ):
        item = source.get(key)
        valid = (
            isinstance(item, str)
            and len(item) <= 32
            and re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))+", item)
        )
        parts = item.split(".") if valid else []
        result[key] = (
            item
            if len(parts) == components
            and (components == 3 or all(int(part) <= 65535 for part in parts))
            else None
        )
    for key in ("api_version", "uart_protocol"):
        item = source.get(key)
        result[key] = item if type(item) is int and 0 < item <= 65535 else None
    return result


def commissioning_data(value):
    """Validate optional session metadata without treating registration as paired.

    @param value Session summary from a native snapshot, or None before any session.
    @return Bounded public summary, or None; invalid summaries raise IncompatibleError.
    """
    if value is None:
        return None
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("session_id"), str)
        or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value["session_id"])
        or value.get("status") not in COMMISSIONING_ACTIVE + COMMISSIONING_TERMINAL
        or type(value.get("registered")) is not bool
    ):
        raise IncompatibleError("Invalid commissioning session")
    remaining = value.get("seconds_remaining")
    if (
        type(remaining) not in (int, float)
        or not 0 <= remaining <= 120
        or not math.isfinite(remaining)
    ):
        raise IncompatibleError("Invalid commissioning duration")
    result = {
        key: value[key]
        for key in ("session_id", "status", "registered", "seconds_remaining")
    }
    for key, maximum in (
        ("device", 8),
        ("name", 100),
        ("suffix", 4),
        ("profile", 64),
        ("error", 256),
    ):
        item = value.get(key)
        if item is not None and (not isinstance(item, str) or len(item) > maximum):
            raise IncompatibleError("Invalid commissioning metadata")
        result[key] = item
    target = value.get("re_pair_device")
    if target is not None:
        if (
            not isinstance(target, str)
            or not re.fullmatch(r"[0-9a-f]{8}", target)
            or result["device"] not in (None, target)
        ):
            raise IncompatibleError("Invalid re-pair target")
        result["re_pair_device"] = target
    outputs = value.get("outputs")
    if outputs is not None and (type(outputs) is not int or outputs not in (1, 2)):
        raise IncompatibleError("Unsupported commissioning profile")
    result["outputs"] = outputs
    if result["device"] is not None and not re.fullmatch(
        r"[0-9a-f]{8}", result["device"]
    ):
        raise IncompatibleError("Invalid commissioned device identity")
    if outputs is not None and (
        result["suffix"] != f"{outputs:04x}"
        or result["profile"] != f"livolo-ec-suffix-{outputs:04x}"
    ):
        raise IncompatibleError("Inconsistent commissioning profile")
    if result["status"] == "confirmed" and (
        not result["device"] or not outputs or not result["registered"]
    ):
        raise IncompatibleError("Incomplete pairing confirmation")
    observations = value.get("observations", [])
    if not isinstance(observations, list) or len(observations) > 8:
        raise IncompatibleError("Invalid commissioning observations")
    result["observations"] = []
    for observation in observations:
        if (
            not isinstance(observation, dict)
            or not isinstance(observation.get("device"), str)
            or not re.fullmatch(r"[0-9a-f]{8}", observation["device"])
        ):
            raise IncompatibleError("Invalid commissioning observation")
        safe = {"device": observation["device"]}
        for key in ("suffix", "profile", "reason"):
            item = observation.get(key)
            if item is not None and (not isinstance(item, str) or len(item) > 128):
                raise IncompatibleError("Invalid commissioning observation detail")
            safe[key] = item
        count = observation.get("outputs")
        if count is not None and (type(count) is not int or count not in (1, 2)):
            raise IncompatibleError("Invalid observed output count")
        safe["outputs"] = count
        if "pairing_evidence" in observation:
            evidence = observation["pairing_evidence"]
            if not isinstance(evidence, list) or len(evidence) > 2:
                raise IncompatibleError("Invalid pairing evidence list")
            safe["pairing_evidence"] = []
            for item in evidence:
                if not isinstance(item, dict) or any(
                    not isinstance(item.get(key), str)
                    or not re.fullmatch(pattern, item[key])
                    for key, pattern in (
                        ("suffix", r"[0-9a-f]{4}"),
                        ("payload", r"[0-9a-f]{16}"),
                    )
                ):
                    raise IncompatibleError("Invalid pairing evidence fields")
                safe["pairing_evidence"].append(
                    {key: item[key] for key in ("suffix", "payload")}
                )
        if "pairing_evidence_truncated" in observation:
            truncated = observation["pairing_evidence_truncated"]
            if type(truncated) is not bool:
                raise IncompatibleError("Invalid pairing evidence truncation flag")
            safe["pairing_evidence_truncated"] = truncated
        result["observations"].append(safe)
    return result


def preflight_data(value, candidate_id=None):
    """Validate advisory evidence and retain only bounded public report fields.

    @param value Decoded schema-1 firmware preflight response.
    @param candidate_id Explicit requested candidate, or None for automatic selection.
    @return Sanitized report; malformed or contradictory evidence is rejected.
    """
    if (
        not isinstance(value, dict)
        or type(value.get("schema")) is not int
        or value["schema"] != 1
        or value.get("operation") != "update"
        or any(
            type(value.get(key)) is not bool
            for key in ("executable", "requires_manual_action", "rollback_supported")
        )
        or "compatible" not in value
        or (value["compatible"] is not None and type(value["compatible"]) is not bool)
    ):
        raise IncompatibleError("Invalid firmware preflight schema")
    result = {
        key: value[key]
        for key in (
            "schema",
            "operation",
            "compatible",
            "executable",
            "requires_manual_action",
            "rollback_supported",
        )
    }
    for key in (
        "candidate_id",
        "board",
        "installed_version",
        "target_version",
        "identity_source",
        "blocked_reason",
    ):
        field = value.get(key)
        if key not in value or (
            field is not None
            and (
                not isinstance(field, str)
                or not re.fullmatch(r"[A-Za-z0-9_.:+-]{1,256}", field)
            )
        ):
            raise IncompatibleError("Invalid firmware preflight field")
        result[key] = field
    if candidate_id is not None and result["candidate_id"] not in (None, candidate_id):
        raise IncompatibleError("Firmware preflight candidate changed")
    if result["identity_source"] not in ("live_session", "unknown"):
        raise IncompatibleError("Invalid firmware preflight identity source")
    checks = value.get("checks")
    if not isinstance(checks, list) or not 1 <= len(checks) <= 32:
        raise IncompatibleError("Invalid firmware preflight checks")
    result["checks"] = []
    identities = set()
    for check in checks:
        if (
            not isinstance(check, dict)
            or check.get("status") not in ("pass", "fail", "unknown")
            or any(
                not isinstance(check.get(key), str)
                or not re.fullmatch(r"[a-z0-9_]{1,64}", check[key])
                for key in ("id", "code")
            )
            or check["id"] in identities
        ):
            raise IncompatibleError("Invalid firmware preflight check")
        identities.add(check["id"])
        result["checks"].append({key: check[key] for key in ("id", "status", "code")})
    if result["executable"] and (
        result["compatible"] is not True
        or result["identity_source"] != "live_session"
        or not PREFLIGHT_REQUIRED_CHECKS.issubset(identities)
        or not all(
            result[key]
            for key in ("candidate_id", "board", "target_version", "installed_version")
        )
        or result["blocked_reason"] is not None
        or result["requires_manual_action"]
        or any(check["status"] != "pass" for check in result["checks"])
    ):
        raise IncompatibleError("Contradictory firmware preflight result")
    return result


class Client:
    """Use a caller-owned aiohttp session without creating background tasks."""

    def __init__(self, session: aiohttp.ClientSession, url: str, token: str):
        """Configure API access; ownership of the session remains with the caller.

        @param session Existing asynchronous HTTP client session.
        @param url HTTP(S) API base URL.
        @param token Bearer credential; never placed in a URL.
        """
        self.session = session
        self.diagnostic_id = uuid.uuid4().hex
        self.url = normalize_url(url)
        if not token or "\n" in token or "\r" in token:
            raise ValueError("An API token is required")
        self._headers = {"Authorization": "Bearer " + token}

    async def _request(self, method: str, path: str, body=None):
        """Perform one request without redirects or implicit command retries.

        @param method HTTP method.
        @param path API-relative path.
        @param body Optional JSON command envelope.
        @return Decoded JSON mapping, or None for a missing result.
        """
        try:
            async with self.session.request(
                method,
                self.url + path,
                json=body,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=10),
                allow_redirects=False,
            ) as response:
                if response.status in (401, 403):
                    raise AuthenticationError("API authentication failed")
                if response.status == 404 and path.startswith("/api/v1/commands/"):
                    return None
                if response.status == 404 and path == "/api/v1/firmware/install":
                    raise IncompatibleError(
                        "Daemon does not support firmware installation"
                    )
                if response.status != 200:
                    if (
                        response.status == 404
                        and path.split("?", 1)[0] == "/api/v1/firmware/preflight"
                    ):
                        raise IncompatibleError(
                            "Daemon does not support firmware preflight; update the daemon"
                        )
                    raise LivoloError(f"API returned HTTP {response.status}")
                value = await response.json()
                if not isinstance(value, dict):
                    raise IncompatibleError("API did not return an object")
                return value
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            raise LivoloError("API connection or response failed") from error

    async def _setup_read(self, phase):
        """Read and validate one setup endpoint while logging safe failure metadata.

        @param phase Fixed endpoint selector, either info or snapshot.
        @return Validated response mapping.
        """
        started = time.monotonic()
        try:
            if phase == "info":
                result = await self._request("GET", "/api/v1/info")
                if result.get("api_version") != API_VERSION:
                    raise IncompatibleError("Native API v1 is required")
                network_id(result)
            else:
                result = await self._request("GET", "/api/v1/snapshot")
                snapshot_data(result)
            return result
        except Exception as error:
            LOGGER.debug(
                "Livolo setup client=%s phase=%s elapsed=%.3f error_chain=%s",
                self.diagnostic_id,
                phase,
                time.monotonic() - started,
                _diagnostic_chain(error),
            )
            raise

    async def info(self) -> dict[str, Any]:
        """Check API compatibility and logical network identity."""
        return await self._setup_read("info")

    async def snapshot(self) -> dict[str, Any]:
        """Read one validated authoritative full snapshot."""
        return await self._setup_read("snapshot")

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """Yield validated snapshots with bounded startup and unbounded stream life."""
        attempt = uuid.uuid4().hex
        phase = "handshake"
        started = time.monotonic()
        LOGGER.debug(
            "Livolo stream client=%s attempt=%s phase=%s outcome=start",
            self.diagnostic_id,
            attempt,
            phase,
        )
        try:
            socket = await asyncio.wait_for(
                self.session.ws_connect(
                    self.url + "/api/v1/events",
                    headers=self._headers,
                    heartbeat=STREAM_HEARTBEAT,
                    max_msg_size=2**20,
                ),
                timeout=STREAM_HANDSHAKE_TIMEOUT,
            )
            async with socket:
                LOGGER.debug(
                    "Livolo stream client=%s attempt=%s phase=%s elapsed=%.3f outcome=complete",
                    self.diagnostic_id,
                    attempt,
                    phase,
                    time.monotonic() - started,
                )
                phase = "first_snapshot"
                started = time.monotonic()
                LOGGER.debug(
                    "Livolo stream client=%s attempt=%s phase=%s outcome=start",
                    self.diagnostic_id,
                    attempt,
                    phase,
                )
                message = await asyncio.wait_for(
                    socket.receive(), timeout=STREAM_FIRST_SNAPSHOT_TIMEOUT
                )
                if message.type == aiohttp.WSMsgType.ERROR:
                    raise LivoloError("Event connection failed")
                if message.type != aiohttp.WSMsgType.TEXT:
                    raise LivoloError("Event stream closed before first snapshot")
                envelope = message.json()
                if not isinstance(envelope, dict):
                    raise IncompatibleError("Invalid event")
                snapshot_data(envelope)
                LOGGER.debug(
                    "Livolo stream client=%s attempt=%s phase=%s elapsed=%.3f outcome=complete",
                    self.diagnostic_id,
                    attempt,
                    phase,
                    time.monotonic() - started,
                )
                phase = "established_stream"
                started = time.monotonic()
                LOGGER.debug(
                    "Livolo stream client=%s attempt=%s phase=%s outcome=start",
                    self.diagnostic_id,
                    attempt,
                    phase,
                )
                yield envelope
                async for message in socket:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        envelope = message.json()
                        if not isinstance(envelope, dict):
                            raise IncompatibleError("Invalid event")
                        snapshot_data(envelope)
                        yield envelope
                    elif message.type == aiohttp.WSMsgType.ERROR:
                        raise LivoloError("Event connection failed")
        except BaseException as error:
            LOGGER.debug(
                "Livolo stream client=%s attempt=%s phase=%s elapsed=%.3f error_class=%s error_chain=%s",
                self.diagnostic_id,
                attempt,
                phase,
                time.monotonic() - started,
                (
                    type(error).__name__
                    if type(error).__name__
                    in {
                        "CancelledError",
                        "TimeoutError",
                        "LivoloError",
                        "AuthenticationError",
                        "IncompatibleError",
                        "ClientConnectorError",
                        "ClientConnectorDNSError",
                        "WSServerHandshakeError",
                    }
                    else "OtherError"
                ),
                _diagnostic_chain(error),
            )
            if isinstance(error, aiohttp.WSServerHandshakeError):
                if error.status in (401, 403):
                    raise AuthenticationError("API authentication failed") from error
                raise LivoloError("Event handshake failed") from error
            if isinstance(
                error, (aiohttp.ClientError, asyncio.TimeoutError, ValueError)
            ):
                raise LivoloError("Event connection failed") from error
            raise
        else:
            LOGGER.debug(
                "Livolo stream client=%s attempt=%s phase=%s elapsed=%.3f outcome=closed",
                self.diagnostic_id,
                attempt,
                phase,
                time.monotonic() - started,
            )

    async def result(self, request_id: str):
        """Look up a durable outcome without replaying the command.

        @param request_id Previously submitted command ID.
        @return Stored result or None if not found.
        """
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request_id):
            raise ValueError("Invalid request ID")
        return await self._request("GET", "/api/v1/commands/" + request_id)

    async def command(self, action: str, payload: dict[str, Any], timeout=25):
        """Submit exactly once, then resolve the same ID until a bounded deadline.

        @param action Service action such as set, refresh, add or pair.
        @param payload Validated service arguments; optional caller request_id.
        @param timeout Maximum completion wait in seconds including submission.
        @return Confirmed result, or accepted pairing-window result.
        """
        request = dict(payload)
        if action == "commission":
            if "re_pair_device" in request:
                target = request["re_pair_device"]
                if not isinstance(target, str) or not re.fullmatch(
                    r"[0-9a-f]{8}", target
                ):
                    raise ValueError("Invalid re-pair target")
            seconds = request.get("seconds", 120)
            if type(seconds) is not int or not 10 <= seconds <= 120:
                raise ValueError("Commissioning duration must be 10 to 120 seconds")
        request.setdefault("request_id", str(uuid.uuid4()))
        request_id = request["request_id"]
        return await self._submit_and_wait(
            "/api/v1/commands",
            {"action": action, "payload": request},
            request_id,
            timeout,
            (
                COMMISSIONING_ACTIVE + ("confirmed",)
                if action == "commission"
                else ("confirmed", "pairing") if action == "pair" else ("confirmed",)
            ),
        )

    async def firmware_preflight(self, candidate_id=None):
        """Read compatibility evidence without submitting a job or touching the radio.

        @param candidate_id Optional opaque catalog candidate to check explicitly.
        @return Validated advisory report; installation must recheck independently.
        """
        if candidate_id is not None and (
            not isinstance(candidate_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", candidate_id)
        ):
            raise ValueError("Invalid firmware candidate ID")
        path = "/api/v1/firmware/preflight"
        if candidate_id is not None:
            path += "?" + urlencode({"candidate_id": candidate_id})
        return preflight_data(await self._request("GET", path), candidate_id)

    async def install_firmware(self, candidate_id, request_id=None, timeout=600):
        """Request one daemon-owned firmware job and await its verified outcome.

        @param candidate_id Opaque validated candidate identifier advertised by the daemon.
        @param request_id Optional caller-owned durable ID; generated once if omitted.
        @param timeout Maximum seconds to observe the job, including submission.
        @return Confirmed job result; failures/uncertainty raise CommandFailed.
        """
        if not isinstance(candidate_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,256}", candidate_id
        ):
            raise ValueError("Invalid firmware candidate ID")
        request_id = str(uuid.uuid4()) if request_id is None else request_id
        return await self._submit_and_wait(
            "/api/v1/firmware/install",
            {"request_id": request_id, "candidate_id": candidate_id},
            request_id,
            timeout,
            ("confirmed",),
        )

    async def _submit_and_wait(self, path, body, request_id, timeout, accepted):
        """Submit once and observe the same durable ID without replaying work.

        Cancellation or a local deadline only stops observation, never the daemon job.

        @param path Native API submission endpoint.
        @param body Exact JSON submission envelope.
        @param request_id Validated durable identifier to recover after a lost reply.
        @param timeout Total observation deadline in seconds.
        @param accepted Tuple of successful terminal statuses for this operation.
        @return Durable accepted outcome, or raise CommandFailed on failure/uncertainty.
        """
        if not isinstance(request_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,128}", request_id
        ):
            raise ValueError("Invalid request ID")
        if timeout <= 0:
            raise ValueError("Command timeout must be positive")
        deadline = time.monotonic() + timeout
        result = None
        try:
            result = await asyncio.wait_for(
                self._request("POST", path, body),
                timeout,
            )
        except (AuthenticationError, IncompatibleError):
            raise
        except (LivoloError, asyncio.TimeoutError):
            # The server may have committed the submission before the reply was lost.
            pass
        while True:
            if result is not None:
                if result.get("request_id") != request_id:
                    raise IncompatibleError("Command result ID mismatch")
                status = result.get("status")
                if status in accepted:
                    return result
                if status != "pending":
                    raise CommandFailed(result)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CommandFailed({"request_id": request_id, "status": "unknown"})
            await asyncio.sleep(min(0.25, remaining))
            try:
                result = await asyncio.wait_for(
                    self.result(request_id), max(0.01, deadline - time.monotonic())
                )
            except AuthenticationError:
                raise
            except (LivoloError, asyncio.TimeoutError):
                result = None
