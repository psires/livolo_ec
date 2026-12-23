"""Verify reconnect diagnostic metadata is bounded and excludes secrets."""

import logging
from unittest.mock import MagicMock

import aiodns
import aiohttp
import pytest

from livolo_ec_client import Client, LivoloError, _diagnostic_chain


@pytest.mark.parametrize("phase", ["info", "snapshot"])
async def test_setup_diagnostics_preserve_error_and_hide_secrets(phase, caplog):
    """Setup metadata identifies the endpoint without emitting error text or URL.

    @param phase Setup endpoint under test.
    @param caplog Captured logs.
    """

    class Request:
        """Raise a nested DNS failure from a fake HTTP context."""

        async def __aenter__(self):
            """Raise the same failure a real request would surface."""
            try:
                raise aiodns.error.DNSError(1, "dns-secret")
            except aiodns.error.DNSError as error:
                raise aiohttp.ClientError("network-secret") from error

        async def __aexit__(self, *args):
            """Complete context cleanup.

            @param args Exception tuple.
            """

    session = MagicMock()
    session.request.return_value = Request()
    client = Client(session, "http://example.invalid/private-secret", "token-secret")
    caplog.set_level(logging.DEBUG, logger="livolo_ec_client")
    with pytest.raises(LivoloError) as captured:
        await getattr(client, phase)()
    assert isinstance(captured.value.__cause__, aiohttp.ClientError)
    assert f"phase={phase}" in caplog.text
    assert "('DNSError', 1)" in caplog.text
    for secret in (
        "dns-secret",
        "network-secret",
        "private-secret",
        "token-secret",
        "example.invalid",
    ):
        assert secret not in caplog.text


async def test_stream_diagnostics_preserve_failure_and_hide_secrets(caplog):
    """Stream error logs include only safe error metadata.

    @param caplog Captured logs.
    """

    async def fail(*args, **kwargs):
        """Produce a nested error containing deliberately sensitive strings.

        @param args Positional connection arguments.
        @param kwargs Named connection arguments.
        """
        try:
            raise aiodns.error.DNSError(1, "dns-secret")
        except aiodns.error.DNSError as error:
            raise aiohttp.ClientError("network-secret") from error

    session = MagicMock()
    session.ws_connect = fail
    client = Client(session, "http://example.invalid/private-secret", "token-secret")
    caplog.set_level(logging.DEBUG, logger="livolo_ec_client")
    with pytest.raises(LivoloError):
        await anext(client.events())
    assert "phase=handshake" in caplog.text
    assert "('DNSError', 1)" in caplog.text
    for secret in (
        "dns-secret",
        "network-secret",
        "private-secret",
        "token-secret",
        "example.invalid",
    ):
        assert secret not in caplog.text


def test_exception_chain_is_bounded_and_discards_non_numeric_values():
    """Cyclic causes and nonnumeric DNS arguments never expose error text."""
    error = aiodns.error.DNSError("secret", "other-secret")
    error.__cause__ = error
    assert _diagnostic_chain(error) == [("DNSError", None)]
