"""Test per-entry DNS isolation, recovery and resource ownership."""

import asyncio
import socket
from unittest.mock import patch

import aiohttp
from aiohttp import web
import pytest

from custom_components.livolo_ec.transport import EntryResolver, EntryTransport

pytestmark = pytest.mark.usefixtures("socket_enabled")


async def test_dns_failure_recreates_only_own_resolver_without_post_replay(
    hass, aiohttp_server
):
    """A failed POST is not repeated; a later explicit GET can use fresh DNS.

    @param hass Home Assistant instance.
    @param aiohttp_server Local HTTP server factory.
    """
    calls = []

    async def handler(request):
        """Record the HTTP method received by the disposable server.

        @param request Incoming HTTP request.
        """
        calls.append(request.method)
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_route("*", "/", handler)
    server = await aiohttp_server(app)
    port = server.port
    created = []

    class Resolver:
        """Simulate a poisoned first resolver and fresh later resolver."""

        def __init__(self, **kwargs):
            """Track ownership and verify the dedicated-resolver option.

            @param kwargs Resolver construction options.
            """
            assert kwargs["nameservers"] is None
            self.bad = not created
            self.closed = False
            created.append(self)

        async def resolve(self, host, port, family):
            """Fail the first DNS lookup, then return the loopback server.

            @param host Requested hostname.
            @param port Requested port.
            @param family Requested address family.
            """
            if self.bad:
                raise OSError("secret resolution detail")
            return [
                {
                    "hostname": host,
                    "host": "127.0.0.1",
                    "port": port,
                    "family": socket.AF_INET,
                    "proto": 0,
                    "flags": 0,
                }
            ]

        async def close(self):
            """Record closure of this owned resolver."""
            self.closed = True

    with (
        patch(
            "custom_components.livolo_ec.transport.zeroconf.async_get_async_zeroconf",
            return_value=object(),
        ),
        patch("custom_components.livolo_ec.transport.AsyncDualMDNSResolver", Resolver),
    ):
        first = await EntryTransport.create(hass)
        second = await EntryTransport.create(hass)
        try:
            with pytest.raises(aiohttp.ClientConnectorError):
                await first.session.post(
                    f"http://livolo.test:{port}/", json={"secret": "value"}
                )
            assert calls == []
            assert created[0].closed
            async with first.session.get(f"http://livolo.test:{port}/") as response:
                assert await response.text() == "ok"
            async with second.session.get(f"http://other.test:{port}/") as response:
                assert response.status == 200
            assert calls == ["GET", "GET"]
            assert len(created) == 3
            await first.close()
            assert created[1].closed and not created[2].closed
            async with second.session.get(f"http://other.test:{port}/") as response:
                assert response.status == 200
        finally:
            await first.close()
            await second.close()
        assert created[2].closed


async def test_cancelled_dns_and_concurrent_close_leave_no_resolver(hass):
    """Cancellation releases the DNS lock so entry cleanup closes its resolver.

    @param hass Home Assistant instance.
    """
    started = asyncio.Event()
    closed = asyncio.Event()

    class Resolver:
        """Block resolution until the caller cancels it."""

        def __init__(self, **kwargs):
            """Accept resolver options.

            @param kwargs Resolver construction options.
            """

        async def resolve(self, host, port, family):
            """Wait for cancellation while holding the resolver lock.

            @param host Requested hostname.
            @param port Requested port.
            @param family Requested address family.
            """
            started.set()
            await asyncio.Event().wait()

        async def close(self):
            """Mark closure of the owned resolver."""
            closed.set()

    with (
        patch(
            "custom_components.livolo_ec.transport.zeroconf.async_get_async_zeroconf",
            return_value=object(),
        ),
        patch("custom_components.livolo_ec.transport.AsyncDualMDNSResolver", Resolver),
    ):
        resolver = EntryResolver(hass)
        task = asyncio.create_task(resolver.resolve("livolo.test", 8090))
        await started.wait()
        close_task = asyncio.create_task(resolver.close())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(close_task, 1)
        assert closed.is_set()


async def test_real_ares_failure_then_fresh_owned_resolver(hass):
    """A real aiodns negative result is followed by a fresh resolver in-process.

    @param hass Home Assistant instance.
    """
    import struct
    from aiohttp_asyncmdnsresolver.api import AsyncDualMDNSResolver

    class DNS(asyncio.DatagramProtocol):
        """Answer a disposable DNS query with NXDOMAIN or a loopback A record."""

        good = False
        queries = 0

        def connection_made(self, transport):
            """Save the local datagram transport.

            @param transport Local UDP transport.
            """
            self.transport = transport

        def datagram_received(self, data, addr):
            """Respond to one DNS question without exposing external traffic.

            @param data DNS query bytes.
            @param addr Loopback sender address.
            """
            self.queries += 1
            i = 12
            while data[i]:
                i += data[i] + 1
            end = i + 5
            qtype = struct.unpack("!H", data[i + 1 : i + 3])[0]
            answer = self.good and qtype == 1
            flags = 0x8180 if self.good else 0x8183
            header = data[:2] + struct.pack("!HHHHH", flags, 1, int(answer), 0, 0)
            record = (
                b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + b"\x7f\x00\x00\x01"
                if answer
                else b""
            )
            self.transport.sendto(header + data[12:end] + record, addr)

    loop = asyncio.get_running_loop()
    udp, dns = await loop.create_datagram_endpoint(DNS, local_addr=("127.0.0.1", 0))
    port = udp.get_extra_info("sockname")[1]
    created = []
    borrowed_zeroconf = object()

    def factory(**kwargs):
        """Create a real dedicated resolver pointed at the disposable DNS server.

        @param kwargs Production resolver arguments.
        """
        assert kwargs["nameservers"] is None
        r = AsyncDualMDNSResolver(
            async_zeroconf=borrowed_zeroconf,
            nameservers=["127.0.0.1"],
            udp_port=port,
            tries=1,
            timeout=1,
        )
        created.append(r)
        return r

    try:
        with (
            patch(
                "custom_components.livolo_ec.transport.zeroconf.async_get_async_zeroconf",
                return_value=borrowed_zeroconf,
            ),
            patch(
                "custom_components.livolo_ec.transport.AsyncDualMDNSResolver",
                side_effect=factory,
            ),
        ):
            old = factory(nameservers=None)
            try:
                with pytest.raises(OSError):
                    await old.resolve("probe.test", 8090, socket.AF_INET)
                queries_before = dns.queries
                dns.good = True
                try:
                    result_old = await old.resolve("probe.test", 8090, socket.AF_INET)
                    old_result = "success" if result_old else "empty"
                except OSError:
                    old_result = "error"
                print(
                    "same resolver NXDOMAIN-to-A:",
                    old_result,
                    "additional DNS queries:",
                    dns.queries - queries_before,
                )
            finally:
                await old.close()
            created.clear()
            dns.good = False
            resolver = EntryResolver(hass)
            try:
                with pytest.raises(OSError):
                    await resolver.resolve("livolo.test", 8090, socket.AF_INET)
                dns.good = True
                result = await resolver.resolve("livolo.test", 8090, socket.AF_INET)
                assert result[0]["host"] == "127.0.0.1"
                assert len(created) == 2 and created[0] is not created[1]
            finally:
                await resolver.close()
    finally:
        udp.close()


@pytest.mark.parametrize("failure", ["info", "snapshot", "cancel"])
async def test_setup_failure_closes_owned_transport(hass, failure):
    """Setup errors and cancellation release the entry-owned transport.

    @param hass Home Assistant instance.
    @param failure Failure stage.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from custom_components.livolo_ec import async_setup_entry
    from custom_components.livolo_ec._client import LivoloError
    from homeassistant.exceptions import ConfigEntryNotReady

    transport = SimpleNamespace(session=object(), close=AsyncMock())
    client = SimpleNamespace(info=AsyncMock(), snapshot=AsyncMock())
    coordinator = SimpleNamespace(
        commissioning=SimpleNamespace(restore=AsyncMock()),
        accept=MagicMock(),
        close=AsyncMock(),
    )
    if failure == "cancel":
        client.info.side_effect = asyncio.CancelledError()
    else:
        getattr(client, failure).side_effect = LivoloError("test")
    entry = SimpleNamespace(data={"url": "http://example.test", "token": "secret"})
    with (
        patch(
            "custom_components.livolo_ec.EntryTransport.create",
            new=AsyncMock(return_value=transport),
        ),
        patch("custom_components.livolo_ec.Client", return_value=client),
        patch(
            "custom_components.livolo_ec.LivoloCoordinator", return_value=coordinator
        ),
    ):
        with pytest.raises(
            asyncio.CancelledError if failure == "cancel" else ConfigEntryNotReady
        ):
            await async_setup_entry(hass, entry)
    transport.close.assert_awaited_once()


async def test_same_process_default_and_owned_resolver_isolation():
    """Aiohttp defaults share an aiodns manager; explicit owned resolvers do not."""
    from aiohttp_asyncmdnsresolver.api import AsyncDualMDNSResolver

    borrowed = object()
    shared1 = AsyncDualMDNSResolver(async_zeroconf=borrowed)
    shared2 = AsyncDualMDNSResolver(async_zeroconf=borrowed)
    owned1 = AsyncDualMDNSResolver(async_zeroconf=borrowed, nameservers=None)
    owned2 = AsyncDualMDNSResolver(async_zeroconf=borrowed, nameservers=None)
    try:
        assert shared1._resolver is shared2._resolver
        assert owned1._resolver is not owned2._resolver
        assert owned1._resolver is not shared1._resolver
    finally:
        for resolver in (shared1, shared2, owned1, owned2):
            await resolver.close()


@pytest.mark.parametrize("unload_ok", [True, False])
async def test_unload_closes_transport_only_after_platforms_unload(hass, unload_ok):
    """Successful unload closes the transport; failure preserves it for restart.

    @param hass Home Assistant instance.
    @param unload_ok Whether platform unloading succeeds.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from custom_components.livolo_ec import async_unload_entry

    transport = SimpleNamespace(close=AsyncMock())
    coordinator = SimpleNamespace(
        close=AsyncMock(), start=MagicMock(), transport=transport
    )
    entry = SimpleNamespace(runtime_data=coordinator)
    with patch.object(
        hass.config_entries,
        "async_unload_platforms",
        new=AsyncMock(return_value=unload_ok),
    ):
        assert await async_unload_entry(hass, entry) is unload_ok
    if unload_ok:
        transport.close.assert_awaited_once()
        coordinator.start.assert_not_called()
    else:
        transport.close.assert_not_awaited()
        coordinator.start.assert_called_once()


async def test_cancelled_close_finishes_owned_cleanup(hass):
    """Cancelling one close waiter does not cancel the owned cleanup task.

    @param hass Home Assistant instance.
    """
    from unittest.mock import AsyncMock
    from types import SimpleNamespace

    started = asyncio.Event()
    release = asyncio.Event()

    async def session_close():
        """Hold session close until the test releases it."""
        started.set()
        await release.wait()

    transport = EntryTransport()
    transport._unsubscribe = lambda: None
    transport._close_task = None
    transport.session = SimpleNamespace(close=AsyncMock(side_effect=session_close))
    transport.resolver = SimpleNamespace(close=AsyncMock())
    task = asyncio.create_task(transport.close())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.wait_for(transport.close(), 1)
    transport.session.close.assert_awaited_once()
    transport.resolver.close.assert_awaited_once()


async def test_cleanup_failure_keeps_original_dns_error(hass):
    """A resolver-close failure cannot mask the DNS error that triggered it.

    @param hass Home Assistant instance.
    """

    class Resolver:
        """Fail resolution and then fail cleanup."""

        def __init__(self, **kwargs):
            """Accept resolver creation options.

            @param kwargs Resolver creation options.
            """

        async def resolve(self, host, port, family):
            """Raise a recognizable DNS error.

            @param host DNS name.
            @param port Service port.
            @param family Address family.
            """
            raise OSError("original")

        async def close(self):
            """Simulate a cleanup failure."""
            raise RuntimeError("cleanup")

    with (
        patch(
            "custom_components.livolo_ec.transport.zeroconf.async_get_async_zeroconf",
            return_value=object(),
        ),
        patch("custom_components.livolo_ec.transport.AsyncDualMDNSResolver", Resolver),
    ):
        resolver = EntryResolver(hass)
        with pytest.raises(OSError, match="original"):
            await resolver.resolve("livolo.test", 8090)
        await resolver.close()


@pytest.mark.parametrize("failure_stage", ["session", "listener"])
async def test_transport_creation_failure_closes_owned_resources(hass, failure_stage):
    """A partially created transport releases its own connector or session.

    @param hass Home Assistant instance.
    @param failure_stage Failing construction stage.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    connector = SimpleNamespace(close=AsyncMock())
    session = SimpleNamespace(close=AsyncMock())
    create_session = MagicMock(
        side_effect=RuntimeError("test") if failure_stage == "session" else None,
        return_value=session,
    )
    with (
        patch(
            "custom_components.livolo_ec.transport.aiohttp.TCPConnector",
            return_value=connector,
        ),
        patch(
            "custom_components.livolo_ec.transport.aiohttp.ClientSession",
            create_session,
        ),
    ):
        fake_hass = SimpleNamespace(
            bus=SimpleNamespace(
                async_listen_once=MagicMock(side_effect=RuntimeError("test"))
            )
        )
        with pytest.raises(RuntimeError, match="test"):
            await EntryTransport.create(fake_hass)
    if failure_stage == "session":
        connector.close.assert_awaited_once()
    else:
        session.close.assert_awaited_once()


async def test_ha_shutdown_closes_owned_transport(hass):
    """HA shutdown closes the entry session even without explicit unload.

    @param hass Home Assistant instance.
    """
    from types import SimpleNamespace

    callbacks = []
    fake_hass = SimpleNamespace(
        bus=SimpleNamespace(
            async_listen_once=lambda event, cb: (callbacks.append(cb) or (lambda: None))
        )
    )
    transport = await EntryTransport.create(fake_hass)
    await callbacks[0](None)
    assert transport.session.closed
    await transport.close()


async def test_platform_setup_failure_closes_coordinator_and_transport(hass):
    """A failed platform setup still closes coordinator and owned transport.

    @param hass Home Assistant instance.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from custom_components.livolo_ec import async_setup_entry

    transport = SimpleNamespace(session=object(), close=AsyncMock())
    client = SimpleNamespace(info=AsyncMock(), snapshot=AsyncMock())
    coordinator = SimpleNamespace(
        commissioning=SimpleNamespace(restore=AsyncMock()),
        accept=MagicMock(),
        close=AsyncMock(),
    )
    entry = SimpleNamespace(
        data={"url": "http://example.test", "token": "secret"},
        entry_id="id",
        unique_id="net",
    )
    registry = SimpleNamespace(
        async_get_or_create=MagicMock(return_value=SimpleNamespace(id="device"))
    )
    with (
        patch(
            "custom_components.livolo_ec.EntryTransport.create",
            new=AsyncMock(return_value=transport),
        ),
        patch("custom_components.livolo_ec.Client", return_value=client),
        patch(
            "custom_components.livolo_ec.LivoloCoordinator", return_value=coordinator
        ),
        patch("custom_components.livolo_ec.dr.async_get", return_value=registry),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new=AsyncMock(side_effect=RuntimeError("test")),
        ),
    ):
        with pytest.raises(RuntimeError, match="test"):
            await async_setup_entry(hass, entry)
    coordinator.close.assert_awaited_once()
    transport.close.assert_awaited_once()


@pytest.mark.parametrize("closed", [False, True])
async def test_options_flow_never_uses_closed_entry_session(hass, closed):
    """Options reuse a live entry client and fall back if its session is closed.

    @param hass Home Assistant instance.
    @param closed Whether the entry-owned session has been closed.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from custom_components.livolo_ec.config_flow import LivoloOptionsFlow

    entry = MockConfigEntry(
        domain="livolo_ec", data={"url": "http://example.test", "token": "secret"}
    )
    entry.add_to_hass(hass)
    owned = object()
    fallback = object()
    entry.runtime_data = SimpleNamespace(
        client=owned, transport=SimpleNamespace(session=SimpleNamespace(closed=closed))
    )
    flow = LivoloOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    with (
        patch(
            "custom_components.livolo_ec.config_flow.Client",
            MagicMock(return_value=fallback),
        ),
        patch(
            "custom_components.livolo_ec.config_flow.async_get_clientsession",
            return_value=object(),
        ),
    ):
        assert flow._client() is (fallback if closed else owned)


@pytest.mark.parametrize("closed", [False, True])
async def test_bootstrap_existing_entry_never_uses_closed_session(hass, closed):
    """Existing setup uses the owned client only while its transport is open.

    @param hass Home Assistant instance.
    @param closed Whether the entry-owned session has been closed.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from custom_components.livolo_ec.bootstrap_flow import BootstrapFlowMixin

    owned = object()
    fallback = object()
    entry = SimpleNamespace(
        data={"url": "http://example.test", "token": "secret"},
        entry_id="entry",
        runtime_data=SimpleNamespace(
            client=owned,
            transport=SimpleNamespace(session=SimpleNamespace(closed=closed)),
        ),
    )
    flow = BootstrapFlowMixin()
    flow.hass = hass
    with (
        patch.object(flow, "_radio_entry", return_value=entry),
        patch(
            "custom_components.livolo_ec.bootstrap_flow.Client",
            MagicMock(return_value=fallback),
        ),
        patch(
            "custom_components.livolo_ec.bootstrap_flow.async_get_clientsession",
            return_value=object(),
        ),
        patch(
            "custom_components.livolo_ec.bootstrap_flow.observer_for",
            return_value=object(),
        ),
    ):
        native, _, _ = flow._radio_clients()
    assert native is (fallback if closed else owned)


@pytest.mark.parametrize("websocket", [False, True])
async def test_redirects_do_not_forward_credentials(hass, aiohttp_server, websocket):
    """Reject redirects before either HTTP or WebSocket credentials can be sent on.

    @param hass Home Assistant instance.
    @param aiohttp_server Local server factory.
    @param websocket Whether to test WebSocket upgrade.
    """
    target_calls = []

    async def target(request):
        """Record any unexpected redirected request.

        @param request Incoming redirected request.
        """
        target_calls.append(request.headers.get("Authorization"))
        return web.Response()

    target_app = web.Application()
    target_app.router.add_get("/", target)
    target_server = await aiohttp_server(target_app)

    async def redirect(request):
        """Direct the test client to a second server.

        @param request Original request.
        """
        raise web.HTTPFound(location=str(target_server.make_url("/")))

    app = web.Application()
    app.router.add_get("/", redirect)
    server = await aiohttp_server(app)
    transport = await EntryTransport.create(hass)
    try:
        with pytest.raises(aiohttp.ClientError):
            if websocket:
                await transport.session.ws_connect(
                    str(server.make_url("/")),
                    headers={"Authorization": "Bearer secret"},
                )
            else:
                await transport.session.get(
                    str(server.make_url("/")),
                    headers={"Authorization": "Bearer secret"},
                )
        assert not target_calls
    finally:
        await transport.close()


async def test_inflight_dns_and_close_are_serialized(hass):
    """An active DNS lookup completes before the owned resolver is closed.

    @param hass Home Assistant instance.
    """
    started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Resolver:
        """Hold a lookup until the test permits completion."""

        def __init__(self, **kwargs):
            """Accept resolver options.

            @param kwargs Resolver creation options.
            """

        async def resolve(self, host, port, family):
            """Hold the lookup and assert it was not closed while in flight.

            @param host DNS name.
            @param port Service port.
            @param family Address family.
            """
            started.set()
            await release.wait()
            assert not closed.is_set()
            return []

        async def close(self):
            """Record that the lookup has completed before close."""
            closed.set()

    with (
        patch(
            "custom_components.livolo_ec.transport.zeroconf.async_get_async_zeroconf",
            return_value=object(),
        ),
        patch("custom_components.livolo_ec.transport.AsyncDualMDNSResolver", Resolver),
    ):
        resolver = EntryResolver(hass)
        lookup = asyncio.create_task(resolver.resolve("livolo.local", 8090))
        await started.wait()
        close = asyncio.create_task(resolver.close())
        await asyncio.sleep(0)
        assert not closed.is_set()
        release.set()
        assert await lookup == []
        await close
        assert closed.is_set()
        with pytest.raises(RuntimeError):
            await resolver.resolve("livolo.local", 8090)
