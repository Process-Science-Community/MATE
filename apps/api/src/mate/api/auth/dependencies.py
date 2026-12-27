"""FastAPI dependency that resolves the current Keycloak user from a JWT.

Used like the existing ``SessionDep`` pattern in ``db/session.py``:

    @router.get("/things")
    async def list_things(user: CurrentUserDep, session: SessionDep):
        return await session.scalars(
            select(Thing).where(Thing.user_id == user.id)
        )

On the first sighting of a `sub`, the corresponding ``users`` row is created
(or its ``last_seen_at`` bumped). A process-local set caches seen IDs so the
upsert runs at most once per process per user.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api import rate_limit
from mate.api.auth.deleted_accounts import ensure_not_in_progress, signed_in_before_deletion
from mate.api.auth.jwks import KeycloakAwayError, get_signing_key
from mate.api.auth.sandbox_flag import sync_sandbox_flag
from mate.api.config import get_settings
from mate.api.db.models import User
from mate.api.db.session import SessionDep
from mate.api.services.tracking_exemption import sync_role_exemption


@dataclass(frozen=True)
class CurrentUser:
    id: str
    email: str | None
    preferred_username: str | None
    name: str | None
    roles: tuple[str, ...]


_UNAUTH = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Missing or invalid bearer token",
    headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
)

_seen_user_ids: set[str] = set()

# Demo/dev login bypass - see Settings.demo_mode. The web app mints this exact
# sentinel as the session access token for the demo provider; when demo_mode is
# on we accept it verbatim (no JWKS) and resolve the fixed demo user below. The
# string is intentionally not a JWT so it can never collide with a real token.
DEMO_ACCESS_TOKEN = "demo-access-token"
DEMO_USER = CurrentUser(
    id="demo-user",
    email="demo@mate.local",
    preferred_username="demo",
    name="Demo User",
    roles=(),
)


def _extract_bearer(authorization: str | None) -> str:
    if not authorization:
        raise _UNAUTH
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise _UNAUTH
    return parts[1].strip()


def _claim_str(claims: dict[str, object], key: str) -> str | None:
    value = claims.get(key)
    return value if isinstance(value, str) and value else None


def _extract_roles(claims: dict[str, object]) -> tuple[str, ...]:
    realm = claims.get("realm_access")
    if isinstance(realm, dict):
        roles = realm.get("roles")
        if isinstance(roles, list):
            return tuple(r for r in roles if isinstance(r, str))
    return ()


async def _decode_token(token: str) -> dict[str, object]:
    settings = get_settings()
    try:
        unverified = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise _UNAUTH from exc

    kid = unverified.get("kid")
    if not isinstance(kid, str):
        raise _UNAUTH

    try:
        key = await get_signing_key(kid)
    except KeycloakAwayError as exc:
        # Not a 401: the web app would tell people that their session has expired.
        raise HTTPException(
            status_code=503,
            detail="The sign-in service does not answer right now. Please try again in a moment.",
            headers={"Retry-After": "10"},
        ) from exc
    except Exception as exc:
        raise _UNAUTH from exc

    try:
        claims = jwt.decode(
            token,
            key=key,
            algorithms=["RS256"],
            audience=settings.keycloak_audience,
            issuer=settings.keycloak_issuer,
            leeway=10,  # the clocks of Keycloak and this server differ a little
            options={"require": ["exp", "iat", "sub", "aud", "iss"]},
        )
    except jwt.PyJWTError as exc:
        raise _UNAUTH from exc

    if not isinstance(claims, dict):
        raise _UNAUTH
    return claims


async def _jit_sync_user(session: AsyncSession, user: CurrentUser) -> None:
    """Insert or refresh the ``users`` row corresponding to ``user``."""
    if user.id in _seen_user_ids:
        return

    existing = await session.get(User, user.id)
    if existing is None:
        session.add(
            User(
                id=user.id,
                email=user.email,
                preferred_username=user.preferred_username,
                name=user.name,
            )
        )
        try:
            await session.flush()
        except IntegrityError:
            # A parallel first request from the same user inserted the row
            # between our get() and flush(). Recover by rolling back and
            # treating it as an update rather than 500-ing.
            await session.rollback()
            existing = await session.get(User, user.id)

    if existing is not None:
        existing.email = user.email
        existing.preferred_username = user.preferred_username
        existing.name = user.name
        await session.flush()

    # Persist a tracking exemption carried by the token's roles (e.g. `reviewer`)
    # so recorders that only know the user id honour it too.
    await sync_role_exemption(session, user.id, user.roles)
    # Persist the sandboxed state too: a share recipient is known by id only, and
    # a sandboxed account must not read a non-open dataset copy through a share.
    await sync_sandbox_flag(session, user.id, is_sandboxed(user.roles))
    # Commit the sync now, before the id counts as seen: otherwise a first request
    # that fails would roll the exemption flag (and the users row) back while
    # later requests skip the sync, and recorders running in other sessions would
    # not see the flag until the request ended.
    try:
        await session.commit()
    except IntegrityError:
        # A parallel first request committed the same rows first - theirs stand.
        await session.rollback()

    _seen_user_ids.add(user.id)
    # Ensure the on-disk per-user dirs exist before any handler tries to write
    # to data/users/<id>/event_logs/.
    get_settings().ensure_user_dirs(user.id)


async def get_current_user_and_claims(
    token: str, session: AsyncSession
) -> tuple[CurrentUser, dict[str, object]]:
    """Resolve the user AND return the verified JWT claims.

    The MCP OAuth path maps the token's ``scope`` claim onto MCP scopes, so it
    needs the claims alongside the user. The demo bypass returns empty claims.
    """
    settings = get_settings()
    if settings.demo_mode and token == DEMO_ACCESS_TOKEN:
        user = replace(DEMO_USER, roles=("admin",)) if settings.demo_admin else DEMO_USER
        ensure_not_in_progress(user.id)
        await _jit_sync_user(session, user)
        return user, {}
    claims = await _decode_token(token)
    sub = _claim_str(claims, "sub")
    if not sub:
        raise _UNAUTH
    ensure_not_in_progress(sub)
    if sub not in _seen_user_ids and await signed_in_before_deletion(session, sub, claims):
        raise _UNAUTH
    user = CurrentUser(
        id=sub,
        email=_claim_str(claims, "email"),
        preferred_username=_claim_str(claims, "preferred_username"),
        name=_claim_str(claims, "name"),
        roles=_extract_roles(claims),
    )
    await _jit_sync_user(session, user)
    return user, claims


async def get_current_user_from_token(token: str, session: AsyncSession) -> CurrentUser:
    user, _claims = await get_current_user_and_claims(token, session)
    return user


async def verified_user(authorization: str | None) -> tuple[str, tuple[str, ...]]:
    """User id and roles of a valid ``Authorization`` header, 401 otherwise. Touches no database:
    for a check before a large request body is read (``middleware/request_guard.py``)."""
    token = _extract_bearer(authorization)
    if get_settings().demo_mode and token == DEMO_ACCESS_TOKEN:
        return DEMO_USER.id, (ADMIN_ROLE,) if get_settings().demo_admin else ()
    claims = await _decode_token(token)
    sub = _claim_str(claims, "sub")
    if not sub:
        raise _UNAUTH
    return sub, _extract_roles(claims)


async def get_current_user(request: Request, session: SessionDep) -> CurrentUser:
    try:
        token = _extract_bearer(request.headers.get("authorization"))
        user = await get_current_user_from_token(token, session)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            rate_limit.check_anonymous(request)
        raise
    rate_limit.check_user(user.id, request.method, request.url.path)
    # Expose the resolved id on the ASGI scope state so the usage-tracking
    # middleware can attribute a business operation without re-decoding the JWT.
    request.state.user_id = user.id
    return user


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]


# Realm role that gates cross-user/admin operations (e.g. the full-database
# export). Assign it to an account in the Keycloak admin console under
# Realm roles → admin → Users in role.
ADMIN_ROLE = "admin"


async def require_admin(user: CurrentUserDep) -> CurrentUser:
    """Like ``CurrentUserDep`` but additionally requires the ``admin`` realm
    role. Used by endpoints that read across *all* users' data.
    """
    if ADMIN_ROLE not in user.roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required",
        )
    return user


AdminUserDep = Annotated[CurrentUser, Depends(require_admin)]


def is_sandboxed(roles: tuple[str, ...]) -> bool:
    """True if ``roles`` include one of ``SANDBOXED_ROLES`` (default ``reviewer``)."""
    return bool(get_settings().sandboxed_role_set.intersection(roles))


def ensure_not_sandboxed(user: CurrentUser, action: str) -> None:
    """403 for a sandboxed account trying to reach beyond its own data."""
    if is_sandboxed(user.roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{action} is not available for this account.",
        )


def may_watch_custom_path(roles: tuple[str, ...]) -> bool:
    """True if ``roles`` may point a watched folder at a custom path.

    A custom path is read by the API process with its full filesystem / bucket
    access - ``/app/data/users/<someone-else>/...`` included - and every file
    found there is imported into the caller's account. So it is an admin-only
    operator tool, never a sandboxed account; everyone else gets the managed
    per-account folder (see ``ingest.source.default_source_path``).
    """
    return ADMIN_ROLE in roles and not is_sandboxed(roles)


def may_curate_datasets(roles: tuple[str, ...]) -> bool:
    """True if ``roles`` may publish and administer datasets (``mate.api.hub``).

    Publishing exposes data to other accounts, so - like a custom watched-folder
    path - it is an admin-only operator action, never a sandboxed account's.
    """
    return ADMIN_ROLE in roles and not is_sandboxed(roles)


def evict_user_from_jit_cache(user_id: str) -> None:
    """Forget *user_id* from the JIT-sync cache.

    ``_jit_sync_user`` short-circuits on a cached id, so after a user's row is
    deleted their id MUST be evicted - otherwise a re-login with the same
    Keycloak ``sub`` skips re-creating the ``users`` row (and its on-disk dirs),
    leaving a valid-token user with no row that 500s on every insert.
    """
    _seen_user_ids.discard(user_id)


def reset_user_cache_for_tests() -> None:  # pragma: no cover - test helper
    _seen_user_ids.clear()
