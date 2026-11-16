"""OIDC subject (``sub``) identifiers.

``sub`` is the only durable handle a relying party has on a person, so an RP
keys its account rows on it. That makes its *shape* a correctness concern the
moment more than one issuer is involved:

    txwtf shipped ``sub = str(user.id)``, a local autoincrement integer. It is
    unique within one deployment and meaningless across two. An RP that trusts
    two instances and keys on ``sub`` alone merges unrelated people the first
    time both instances have a user #42.

This module makes the format configurable, with a per-client override, so a
deployment can move onto globally unique subjects without breaking the account
links of relying parties already onboarded against the integer form:

``legacy``
    ``str(user.id)``. The default; what shipped first.
``uuid``
    ``User.subject_uuid`` — opaque, stable, never reassigned, collision-free.
``federated``
    ``<subject_uuid>@<home_domain>`` — globally unique *and* self-describing,
    so provenance survives even an RP that ignores ``iss``.

Brokered (remote) identities always take the domain-qualified form regardless
of configuration: a shadow user's local row id carries no meaning to a relying
party, and provenance must not be silently discardable.

See docs/roadmap/FEDERATED_AUTH.md.
"""

import uuid as uuidlib
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.defaults import OIDC_SUBJECT_FORMAT
from txwtf.core.federation import _fed_get, _fed_set, get_local_domain
from txwtf.core.model import OIDCClient, User

_VAR_SUBJECT_FORMAT = "oidc.subject_format"

SUBJECT_FORMATS = ("legacy", "uuid", "federated")


async def get_subject_format(session: AsyncSession) -> str:
    """Return the deployment-wide subject format."""
    val = (await _fed_get(session, _VAR_SUBJECT_FORMAT) or "").strip().lower()
    if val in SUBJECT_FORMATS:
        return val
    return OIDC_SUBJECT_FORMAT


async def set_subject_format(
    session: AsyncSession, fmt: str, do_commit: bool = True
) -> str:
    """Set the deployment-wide subject format.

    Changing this changes the ``sub`` every relying party without an explicit
    override sees, which unlinks their existing accounts. It is deliberately a
    settings write rather than a casual toggle.
    """
    fmt = (fmt or "").strip().lower()
    if fmt not in SUBJECT_FORMATS:
        raise ValueError(
            f"Invalid subject format {fmt!r}; expected one of {SUBJECT_FORMATS}"
        )
    await _fed_set(session, _VAR_SUBJECT_FORMAT, fmt, do_commit=do_commit)
    return fmt


async def ensure_subject_uuid(
    session: AsyncSession, user: User, do_commit: bool = True
) -> str:
    """Return ``user.subject_uuid``, assigning one on first use.

    Assigned lazily rather than backfilled so an existing deployment can switch
    formats with no migration step beyond the column itself. Once assigned it is
    never changed -- that is the whole point of the identifier.
    """
    if user.subject_uuid:
        return user.subject_uuid
    user.subject_uuid = str(uuidlib.uuid4())
    session.add(user)
    if do_commit:
        await session.commit()
        await session.refresh(user)
    else:
        await session.flush()
    return user.subject_uuid


async def user_subject(
    session: AsyncSession,
    user: User,
    client: Optional[OIDCClient] = None,
    do_commit: bool = True,
) -> str:
    """Build the ``sub`` claim for ``user`` as seen by ``client``.

    The client's ``subject_format`` wins when set, otherwise the deployment
    setting applies. A user with a ``home_domain`` (a shadow account standing in
    for someone on a peer instance) is always domain-qualified.
    """
    fmt = None
    if client is not None:
        fmt = (client.subject_format or "").strip().lower() or None
        if fmt not in SUBJECT_FORMATS:
            fmt = None
    if fmt is None:
        fmt = await get_subject_format(session)

    # A brokered identity is never representable as a bare local row id.
    if user.home_domain:
        fmt = "federated"

    if fmt == "legacy":
        return str(user.id)

    subject_uuid = await ensure_subject_uuid(session, user, do_commit=do_commit)
    if fmt == "uuid":
        return subject_uuid
    domain = user.home_domain or await get_local_domain(session)
    return f"{subject_uuid}@{domain}"
