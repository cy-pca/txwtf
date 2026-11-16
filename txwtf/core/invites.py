"""
Invite code module for TX.WTF.

This module provides functionality for managing user invite codes
for registration when invite-only mode is enabled.

Features:
- Create invite codes with optional usage limits
- Validate and consume invite codes during registration
- Track invite code usage and statistics
- Invalidate/deactivate invite codes
- Build invite chains for trust web

Site settings:
- registration.invite_only: bool - whether registration requires invite code
"""

import secrets
from datetime import datetime, timezone
from typing import List, Optional, Tuple, Dict, Any
import logging

from sqlalchemy import or_, update
from sqlmodel import select, col, func
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import InviteCode, InviteCodeUse, User
from txwtf.core.codes import PermissionCode, ErrorCode
from txwtf.core.errors import InviteError, PermissionError

logger = logging.getLogger(__name__)


# =============================================================================
# Constants
# =============================================================================

INVITE_CODE_LENGTH = 16  # Length of generated invite codes
DEFAULT_MAX_USES = None  # Unlimited by default


# =============================================================================
# Site Setting Helpers
# =============================================================================


async def is_invite_only_mode(session: AsyncSession) -> bool:
    """
    Check if registration is in invite-only mode.

    Returns:
        True if invite-only mode is enabled, False otherwise
    """
    from txwtf.core import get_setting

    value = await get_setting(session, "registration", "invite_only", default="false")
    return value.lower() == "true"


async def set_invite_only_mode(
    session: AsyncSession, enabled: bool, do_commit: bool = True
) -> None:
    """
    Set the invite-only registration mode.

    Args:
        session: Database session
        enabled: True to enable invite-only mode
        do_commit: Whether to commit the transaction
    """
    from txwtf.core import authorize_database_session, set_setting

    await authorize_database_session(session, PermissionCode.SiteSettingSet)

    await set_setting(
        session,
        "registration",
        "invite_only",
        "true" if enabled else "false",
        do_commit=do_commit,
    )


# =============================================================================
# Invite Code Generation
# =============================================================================


def generate_invite_code() -> str:
    """Generate a unique, URL-safe invite code."""
    return secrets.token_urlsafe(INVITE_CODE_LENGTH)[:INVITE_CODE_LENGTH]


# =============================================================================
# Core Invite Functions
# =============================================================================


async def create_invite_code(
    session: AsyncSession,
    creator_user_id: int,
    max_uses: Optional[int] = DEFAULT_MAX_USES,
    expires_at: Optional[datetime] = None,
    note: Optional[str] = None,
) -> InviteCode:
    """
    Create a new invite code.

    Args:
        session: Database session
        creator_user_id: ID of the user creating the invite
        max_uses: Maximum number of uses (None = unlimited)
        expires_at: Optional expiration datetime
        note: Optional note about this invite code

    Returns:
        The created InviteCode
    """
    # Generate unique code
    code = generate_invite_code()

    # Ensure uniqueness (very unlikely collision but just in case)
    while True:
        stmt = select(InviteCode).where(InviteCode.code == code)
        result = await session.exec(stmt)
        if result.first() is None:
            break
        code = generate_invite_code()

    invite = InviteCode(
        code=code,
        creator_user_id=creator_user_id,
        max_uses=max_uses,
        expires_at=expires_at,
        note=note,
        created_at=datetime.now(timezone.utc),
    )
    session.add(invite)
    await session.commit()
    await session.refresh(invite)

    logger.info(f"User {creator_user_id} created invite code {code[:8]}...")
    return invite


async def get_invite_code(
    session: AsyncSession,
    code: str,
) -> Optional[InviteCode]:
    """
    Get an invite code by its code string.

    Args:
        session: Database session
        code: The invite code string

    Returns:
        InviteCode if found, None otherwise
    """
    stmt = select(InviteCode).where(InviteCode.code == code)
    result = await session.exec(stmt)
    return result.first()


async def get_invite_code_by_id(
    session: AsyncSession,
    invite_code_id: int,
) -> Optional[InviteCode]:
    """
    Get an invite code by its ID.

    Args:
        session: Database session
        invite_code_id: The invite code ID

    Returns:
        InviteCode if found, None otherwise
    """
    stmt = select(InviteCode).where(InviteCode.id == invite_code_id)
    result = await session.exec(stmt)
    return result.first()


async def validate_invite_code(
    session: AsyncSession,
    code: str,
) -> Tuple[bool, Optional[str]]:
    """
    Validate an invite code for use during registration.

    Args:
        session: Database session
        code: The invite code string

    Returns:
        Tuple of (is_valid, error_message)
    """
    invite = await get_invite_code(session, code)

    if invite is None:
        return False, "Invalid invite code"

    if not invite.is_active:
        return False, "Invite code has been deactivated"

    if invite.expires_at:
        # Normalize timezone for comparison (SQLite may return naive datetimes)
        expires_at = invite.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at < datetime.now(timezone.utc):
            return False, "Invite code has expired"

    if invite.max_uses is not None and invite.use_count >= invite.max_uses:
        return False, "Invite code has reached maximum uses"

    return True, None


async def use_invite_code(
    session: AsyncSession,
    code: str,
    user_id: int,
) -> InviteCode:
    """
    Consume an invite code during user registration.

    Args:
        session: Database session
        code: The invite code string
        user_id: ID of the user who registered with this code

    Returns:
        The InviteCode that was used

    Raises:
        InviteError: If the code is invalid or cannot be used
    """
    is_valid, error = await validate_invite_code(session, code)
    if not is_valid:
        raise InviteError(ErrorCode.InvalidInviteCode, error)

    invite = await get_invite_code(session, code)

    # Atomically claim a use slot instead of read-then-write. A conditional
    # UPDATE that increments use_count only while the code is still under its
    # cap (or uncapped) means concurrent registrations against the same code
    # can never exceed max_uses: exactly one racer wins the last slot and the
    # rest get rowcount 0. The earlier validate_invite_code() call is only a
    # fast-path check; this UPDATE is the real guard.
    claim = (
        update(InviteCode)
        .where(
            InviteCode.id == invite.id,
            or_(
                col(InviteCode.max_uses).is_(None),
                col(InviteCode.use_count) < col(InviteCode.max_uses),
            ),
        )
        .values(use_count=col(InviteCode.use_count) + 1)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(claim)
    if result.rowcount != 1:
        # Another registration consumed the last available use first.
        raise InviteError(
            ErrorCode.InvalidInviteCode, "Invite code has reached maximum uses"
        )

    # Record the use
    use_record = InviteCodeUse(
        invite_code_id=invite.id,
        user_id=user_id,
        used_at=datetime.now(timezone.utc),
    )
    session.add(use_record)

    # Update the user record to reference the invite code
    stmt = select(User).where(User.id == user_id)
    result = await session.exec(stmt)
    user = result.one()
    user.invited_by_code_id = invite.id
    user.invited_by = invite.creator_user_id  # Legacy field

    await session.commit()
    await session.refresh(invite)

    logger.info(f"User {user_id} registered with invite code {code[:8]}...")
    return invite


async def invalidate_invite_code(
    session: AsyncSession,
    invite_code_id: int,
    user_id: int,
) -> InviteCode:
    """
    Invalidate/deactivate an invite code.

    Only the creator or an admin can invalidate a code.

    Args:
        session: Database session
        invite_code_id: ID of the invite code
        user_id: ID of the user trying to invalidate

    Returns:
        The invalidated InviteCode

    Raises:
        InviteError: If code not found or user lacks permission
    """
    invite = await get_invite_code_by_id(session, invite_code_id)
    if invite is None:
        raise InviteError(ErrorCode.InviteCodeNotFound, "Invite code not found")

    # Check permission - only creator or admin can invalidate
    if invite.creator_user_id != user_id:
        # Check if user has admin permission
        from txwtf.core import authorize_database_session

        try:
            await authorize_database_session(session, PermissionCode.InviteCodeAdmin)
        except PermissionError:
            raise InviteError(
                ErrorCode.AccessDenied,
                "Only the creator or admin can invalidate this invite code",
            )

    invite.is_active = False
    await session.commit()
    await session.refresh(invite)

    logger.info(f"Invite code {invite.code[:8]}... invalidated by user {user_id}")
    return invite


async def reactivate_invite_code(
    session: AsyncSession,
    invite_code_id: int,
    user_id: int,
) -> InviteCode:
    """
    Reactivate a previously invalidated invite code.

    Only the creator or an admin can reactivate a code.

    Args:
        session: Database session
        invite_code_id: ID of the invite code
        user_id: ID of the user trying to reactivate

    Returns:
        The reactivated InviteCode

    Raises:
        InviteError: If code not found or user lacks permission
    """
    invite = await get_invite_code_by_id(session, invite_code_id)
    if invite is None:
        raise InviteError(ErrorCode.InviteCodeNotFound, "Invite code not found")

    # Check permission - only creator or admin can reactivate
    if invite.creator_user_id != user_id:
        from txwtf.core import authorize_database_session

        try:
            await authorize_database_session(session, PermissionCode.InviteCodeAdmin)
        except PermissionError:
            raise InviteError(
                ErrorCode.AccessDenied,
                "Only the creator or admin can reactivate this invite code",
            )

    invite.is_active = True
    await session.commit()
    await session.refresh(invite)

    logger.info(f"Invite code {invite.code[:8]}... reactivated by user {user_id}")
    return invite


# =============================================================================
# User Invite Code Management
# =============================================================================


async def get_user_invite_codes(
    session: AsyncSession,
    user_id: int,
    include_inactive: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[InviteCode], int]:
    """
    Get all invite codes created by a user.

    Args:
        session: Database session
        user_id: ID of the user
        include_inactive: Whether to include deactivated codes
        limit: Maximum number of results
        offset: Pagination offset

    Returns:
        Tuple of (list of InviteCodes, total count)
    """
    # Build query
    stmt = select(InviteCode).where(InviteCode.creator_user_id == user_id)
    if not include_inactive:
        stmt = stmt.where(InviteCode.is_active == True)

    # Get count
    count_stmt = select(func.count()).select_from(stmt.subquery())
    count_result = await session.exec(count_stmt)
    total = count_result.one()

    # Get results with pagination
    stmt = stmt.order_by(InviteCode.created_at.desc())
    stmt = stmt.offset(offset).limit(max(1, min(limit, 1000)))
    result = await session.exec(stmt)
    codes = result.all()

    return list(codes), total


async def get_invite_code_uses(
    session: AsyncSession,
    invite_code_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Get all uses of an invite code with user details.

    Args:
        session: Database session
        invite_code_id: ID of the invite code
        limit: Maximum number of results
        offset: Pagination offset

    Returns:
        Tuple of (list of use records with user info, total count)
    """
    # Get count
    count_stmt = select(func.count()).where(
        InviteCodeUse.invite_code_id == invite_code_id
    )
    count_result = await session.exec(count_stmt)
    total = count_result.one()

    # Get uses with user info
    stmt = (
        select(InviteCodeUse, User)
        .join(User, InviteCodeUse.user_id == User.id)
        .where(InviteCodeUse.invite_code_id == invite_code_id)
        .order_by(InviteCodeUse.used_at.desc())
        .offset(offset)
        .limit(max(1, min(limit, 1000)))
    )

    result = await session.exec(stmt)
    uses = []
    for use, user in result.all():
        uses.append(
            {
                "id": use.id,
                "user_id": user.id,
                "username": user.username,
                "name": user.name,
                "avatar_url": user.avatar_url,
                "used_at": use.used_at.isoformat() if use.used_at else None,
            }
        )

    return uses, total


# =============================================================================
# Statistics
# =============================================================================


async def get_user_invite_stats(
    session: AsyncSession,
    user_id: int,
) -> Dict[str, Any]:
    """
    Get invite code statistics for a user.

    Args:
        session: Database session
        user_id: ID of the user

    Returns:
        Dict with statistics
    """
    # Total codes created
    total_stmt = select(func.count()).where(InviteCode.creator_user_id == user_id)
    total_result = await session.exec(total_stmt)
    total_codes = total_result.one()

    # Active codes
    active_stmt = select(func.count()).where(
        InviteCode.creator_user_id == user_id, InviteCode.is_active == True
    )
    active_result = await session.exec(active_stmt)
    active_codes = active_result.one()

    # Total uses (registrations through this user's codes)
    uses_stmt = select(func.sum(InviteCode.use_count)).where(
        InviteCode.creator_user_id == user_id
    )
    uses_result = await session.exec(uses_stmt)
    total_uses = uses_result.one() or 0

    return {
        "total_codes": total_codes,
        "active_codes": active_codes,
        "inactive_codes": total_codes - active_codes,
        "total_registrations": total_uses,
    }


# =============================================================================
# Invite Tree (for future trust web)
# =============================================================================


async def get_invite_chain(
    session: AsyncSession,
    user_id: int,
    max_depth: int = 10,
) -> List[Dict[str, Any]]:
    """
    Get the invite chain for a user (who invited who).

    Returns the chain from the given user up to the root.

    Args:
        session: Database session
        user_id: ID of the user to trace
        max_depth: Maximum depth to trace

    Returns:
        List of user info dicts from user -> root inviter
    """
    chain = []
    current_user_id = user_id

    for _ in range(max_depth):
        stmt = select(User).where(User.id == current_user_id)
        result = await session.exec(stmt)
        user = result.first()

        if user is None:
            break

        chain.append(
            {
                "id": user.id,
                "username": user.username,
                "name": user.name,
                "avatar_url": user.avatar_url,
            }
        )

        # Move to inviter
        if user.invited_by is None:
            break
        current_user_id = user.invited_by

    return chain


async def get_invited_users(
    session: AsyncSession,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Get users that were invited by a specific user (directly).

    Args:
        session: Database session
        user_id: ID of the inviter
        limit: Maximum number of results
        offset: Pagination offset

    Returns:
        Tuple of (list of user info dicts, total count)
    """
    # Count
    count_stmt = select(func.count()).where(User.invited_by == user_id)
    count_result = await session.exec(count_stmt)
    total = count_result.one()

    # Get users
    stmt = (
        select(User)
        .where(User.invited_by == user_id)
        .order_by(User.id.desc())
        .offset(offset)
        .limit(max(1, min(limit, 1000)))
    )

    result = await session.exec(stmt)
    users = []
    for user in result.all():
        users.append(
            {
                "id": user.id,
                "username": user.username,
                "name": user.name,
                "avatar_url": user.avatar_url,
            }
        )

    return users, total
