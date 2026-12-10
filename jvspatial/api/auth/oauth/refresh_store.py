"""Async persistence for OAuth refresh tokens (opaque, stored SHA-256 hashed)."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, cast

from jvspatial.api.auth.oauth.models import OAuthRefreshToken


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def mint_refresh_token(
    *,
    token: str,
    user_id: str,
    client_id: str,
    scope: str,
    resource: Optional[str],
    expires_at: datetime,
    family_id: str = "",
    predecessor: Optional[OAuthRefreshToken] = None,
) -> str:
    """Persist a refresh token (hashed); return the plaintext for the caller to emit."""
    fields: Dict[str, Any] = {
        "token_hash": _hash(token),
        "user_id": user_id,
        "client_id": client_id,
        "scope": scope or "",
        "resource": resource,
        "expires_at": expires_at,
        "is_active": True,
        "family_id": family_id,
    }
    if predecessor is None:
        await OAuthRefreshToken(**fields).save()
    else:
        winner, created = await OAuthRefreshToken.create_if_absent(
            id=_successor_id(predecessor), **fields
        )
        if not created:
            # The same conditional slot is used for revocation and rotation.
            # A losing exchange cannot publish its access or refresh token.
            await revoke_family(predecessor.family_id, cast(OAuthRefreshToken, winner))
            raise RefreshAlreadyConsumed()
    return token


class RefreshAlreadyConsumed(Exception):
    """The credential already has a successor or a revocation marker."""


def _successor_id(rec: OAuthRefreshToken) -> str:
    # Preserve the persisted discriminator, including for previously issued rows.
    prefix, _, _ = rec.id.rpartition(".")
    return f"{prefix}.{_hash('oauth-refresh-successor/' + rec.id)}"


async def find_active(token: str) -> Optional[OAuthRefreshToken]:
    """Return the active, unexpired record for ``token``, else ``None``."""
    rec = await find_any(token)
    return rec if rec is not None and rec.is_active and not is_expired(rec) else None


def is_expired(rec: OAuthRefreshToken) -> bool:
    """Compare stored RFC 3339 or legacy naive UTC expiries against UTC now."""
    exp = rec.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp <= datetime.now(timezone.utc)


async def find_any(token: str) -> Optional[OAuthRefreshToken]:
    """Return any record for ``token`` regardless of ``is_active`` or expiry.

    Used by reuse detection: a revoked token that is replayed will not appear
    in ``find_active`` but will appear here, revealing the family_id so the
    entire family can be killed.
    """
    rec = cast(
        Optional[OAuthRefreshToken],
        await OAuthRefreshToken.find_one({"context.token_hash": _hash(token)}),
    )
    if rec is None:
        return None
    # If an issuer stopped immediately after committing the successor, the
    # searchable active flag may still be true. The slot is authoritative.
    context = await rec.get_context()
    if rec.is_active and await context.database.find_one(
        rec.get_collection_name(), {"id": _successor_id(rec)}
    ):
        return rec.model_copy(update={"is_active": False})
    return rec


async def _close_slot(rec: OAuthRefreshToken) -> Optional[OAuthRefreshToken]:
    """Seal this credential or return its already committed successor."""
    winner, created = await OAuthRefreshToken.create_if_absent(
        id=_successor_id(rec),
        token_hash="",  # never matches a SHA-256 digest
        user_id=rec.user_id,
        client_id=rec.client_id,
        expires_at=rec.expires_at,
        family_id=rec.family_id,
        is_active=False,
    )
    winner = cast(OAuthRefreshToken, winner)
    if created or not winner.token_hash:
        return None
    return winner


async def mark_inactive(rec: OAuthRefreshToken) -> None:
    """Update the searchable active flag once the successor slot is sealed."""
    if rec.is_active:
        rec.is_active = False
        await rec.save()


async def revoke_family(
    family_id: str, member: Optional[OAuthRefreshToken] = None
) -> int:
    """Seal live lineages, including legacy families with randomly keyed rows."""
    rows = (
        cast(
            List[OAuthRefreshToken],
            await OAuthRefreshToken.find(
                {"context.family_id": family_id, "context.is_active": True}
            ),
        )
        if family_id
        else []
    )
    if member is not None:
        rows.append(member)
    seen = set()
    count = 0
    for start in rows:
        rec: Optional[OAuthRefreshToken] = start
        while rec is not None and rec.token_hash and rec.id not in seen:
            seen.add(rec.id)
            successor = await _close_slot(rec)
            if rec.is_active:
                await mark_inactive(rec)
                count += 1
            rec = successor
    return count


async def revoke(rec: OAuthRefreshToken) -> None:
    """Seal the credential before updating the searchable active flag."""
    await _close_slot(rec)
    await mark_inactive(rec)
