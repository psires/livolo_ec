"""Own a per-entry HTTP connector and recover its resolver after DNS failures."""

import asyncio
import logging
import socket

import aiohttp
from aiohttp_asyncmdnsresolver.api import AsyncDualMDNSResolver
from homeassistant.components import zeroconf
from homeassistant.const import EVENT_HOMEASSISTANT_CLOSE
from homeassistant.util import ssl as ssl_util

LOGGER = logging.getLogger(__name__)


class EntryResolver(aiohttp.abc.AbstractResolver):
    """Keep DNS state isolated from HA and replace only this resolver on failure."""

    def __init__(self, hass):
        """Keep HA context and create owned resolvers on demand.

        @param hass Home Assistant instance; its zeroconf is never closed here.
        """
        self._hass = hass
        self._resolver = None
        self._lock = asyncio.Lock()
        self._closed = False

    async def resolve(self, host, port=0, family=socket.AF_INET):
        """Resolve once; invalidate owned resolver on failure without replaying.

        @param host Requested hostname.
        @param port Requested service port.
        @param family Requested address family.
        @return Address records from the owned resolver.
        """
        async with self._lock:
            if self._closed:
                raise RuntimeError("Resolver is closed")
            if self._resolver is None:
                # Explicit None retains system nameservers while avoiding the
                # process-wide default aiodns manager in aiohttp 3.14.
                self._resolver = AsyncDualMDNSResolver(
                    async_zeroconf=zeroconf.async_get_async_zeroconf(self._hass),
                    nameservers=None,
                )
            try:
                return await self._resolver.resolve(host, port, family)
            except OSError:
                failed, self._resolver = self._resolver, None
                try:
                    cleanup = asyncio.create_task(failed.close())
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        await cleanup
                        raise
                except Exception:
                    LOGGER.debug("Livolo owned resolver cleanup failed")
                raise

    async def close(self):
        """Close only the resolver owned by this entry."""
        async with self._lock:
            self._closed = True
            if self._resolver is not None:
                resolver, self._resolver = self._resolver, None
                await resolver.close()


async def _reject_redirects(session, trace_context, params):
    """Reject HTTP redirects before credentials can follow a new location.

    @param session Original aiohttp session.
    @param trace_context Per-request tracing context.
    @param params Redirect trace parameters; contents are not logged.
    """
    raise aiohttp.ClientError("Redirects are not supported")


class EntryTransport:
    """Own an isolated session without closing HA-wide networking resources."""

    @classmethod
    async def create(cls, hass):
        """Create an entry-local connector with HA TLS and borrowed zeroconf.

        @param hass Home Assistant instance.
        @return Entry-owned transport registered for HA shutdown.
        """
        self = cls()
        self.resolver = EntryResolver(hass)
        connector = aiohttp.TCPConnector(
            resolver=self.resolver,
            ssl=ssl_util.client_context(alpn_protocols=ssl_util.SSL_ALPN_HTTP11),
        )
        try:
            trace = aiohttp.TraceConfig()
            trace.on_request_redirect.append(_reject_redirects)
            self.session = aiohttp.ClientSession(
                connector=connector, trace_configs=[trace]
            )
        except BaseException:
            await connector.close()
            await self.resolver.close()
            raise
        self._close_task = None

        async def shutdown(event):
            """Close owned resources on HA shutdown.

            @param event HA shutdown event.
            """
            await self.close()

        try:
            self._unsubscribe = hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_CLOSE, shutdown
            )
        except BaseException:
            try:
                await self.session.close()
            finally:
                await self.resolver.close()
            raise
        return self

    async def _close_resources(self):
        """Release the session and its owned resolver exactly once."""
        self._unsubscribe()
        try:
            await self.session.close()
        finally:
            await self.resolver.close()

    async def close(self):
        """Close owned resources even if the caller is cancelled."""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_resources())
        await asyncio.shield(self._close_task)
