"""Real, signed access tokens for tests of the login itself (the other tests replace it)."""

from __future__ import annotations

import json
import time
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from mate.api.config import get_settings

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = "test-key"


def jwks(kid: str = KID) -> dict[str, Any]:
    public = json.loads(RSAAlgorithm.to_jwk(KEY.public_key()))
    return {"keys": [{**public, "kid": kid, "alg": "RS256", "use": "sig"}]}


def token(sub: str, *, kid: str = KID, roles: tuple[str, ...] = ("user",), **claims: Any) -> str:
    settings = get_settings()
    now = int(time.time())
    payload = {
        "sub": sub,
        "iss": settings.keycloak_issuer,
        "aud": settings.keycloak_audience,
        "iat": now,
        "exp": now + 300,
        "preferred_username": sub[:8],
        "realm_access": {"roles": list(roles)},
        **claims,
    }
    return jwt.encode(payload, KEY, algorithm="RS256", headers={"kid": kid})


def bearer(sub: str, **kwargs: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {token(sub, **kwargs)}"}
