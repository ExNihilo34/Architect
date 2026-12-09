"""On Windows CI only: the web tools' certificate checks (truststore, see
``architect.netguard.tls_context``) inside aiohttp's own connections, against a real site.

This is the one test that leaves the PC, so it runs only where CI is set and skips when there is
no internet; a refused certificate is a failure."""

from __future__ import annotations

import asyncio
import os
import sys

import aiohttp
import pytest

from architect.netguard import make_session

pytestmark = pytest.mark.skipif(sys.platform != "win32" or not os.environ.get("CI"),
                                reason="Windows CI only (needs the internet)")


async def test_a_real_https_site_opens_with_windows_certificate_checks() -> None:
    session = make_session(user_agent="Mozilla/5.0 (compatible; ArchitectLocalAI/2.0; +https://example.com/architect)")
    try:
        async with session.get("https://api.github.com/zen") as resp:
            assert resp.status in (200, 403, 429)  # any answer means the certificate was accepted
    except aiohttp.ClientConnectorCertificateError:
        raise
    except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as exc:
        pytest.skip(f"no internet here: {exc!r}")
    finally:
        await session.close()
