"""Architect's HTTP gateway (aiohttp): authentication and pairing, the JSON API,
the ``/v1`` OpenAI-compatible proxy, the classic Llama Chat proxy and the
static web app. See docs/API.md and docs/ARCHITECTURE.md ("Security model")."""

from __future__ import annotations

from architect.gateway.auth import Auth, AuthResult, DeviceStore, PairingCodes, RateLimiter
from architect.gateway.proxy import create_classic_app
from architect.gateway.server import Gateway, create_app, get_auth, make_pair_code

__all__ = [
    "Auth", "AuthResult", "DeviceStore", "Gateway", "PairingCodes", "RateLimiter", "create_app",
    "create_classic_app", "get_auth", "make_pair_code",
]
