"""Each user's call and DM rules (docs/roadmap/CALLS_AND_GUESTS.md, section 4).

One ``CallPolicy`` row per user, made the first time they set anything; no row
means every default. Read and set through ``GET/PUT /calls/policy``.

========================  ==============================================  =========
Field                     Values (default first)                          Checked
========================  ==============================================  =========
``from``                  ``everyone``, ``accounts``, ``contacts``        C1d
``anonymous``             ``allow``, ``block``                            C1d
``countries_mode``        ``off``, ``deny``, ``allow``                    C1d
``countries``             ISO 3166-1 alpha-2 codes, at most 250           C1d
``in_call``               ``mutuals``, ``busy``                           C1c
``dms.guests``            ``allow``, ``block``                            here
========================  ==============================================  =========

``dms.guests`` is checked when a guest starts a 1:1 DM
(:func:`txwtf.core.social.may_start_conversation`).
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import CallPolicy

FROM_CHOICES = ("everyone", "accounts", "contacts")
ANONYMOUS_CHOICES = ("allow", "block")
COUNTRIES_MODES = ("off", "deny", "allow")
IN_CALL_CHOICES = ("mutuals", "busy")
DMS_GUESTS_CHOICES = ("allow", "block")
MAX_COUNTRIES = 250

#: The 249 officially assigned ISO 3166-1 alpha-2 codes, and XK (Kosovo), which
#: GeoLite2 places callers in although ISO hasn't assigned it.
ASSIGNED_COUNTRIES = frozenset("""
    AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ
    BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
    CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ
    DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
    GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY
    HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP
    KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY
    MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ
    NA NC NE NF NG NI NL NO NP NR NU NZ OM
    PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW
    SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ
    TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ
    UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
    XK
    """.split())


def _countries(policy: CallPolicy) -> List[str]:
    return [c for c in (policy.countries or "").split(",") if c]


async def get_call_policy(session: AsyncSession, user_id: int) -> Optional[CallPolicy]:
    """The user's row, or None (every default)."""
    return await session.get(CallPolicy, user_id)


def policy_view(policy: Optional[CallPolicy]) -> Dict[str, Any]:
    """The policy as ``/calls/policy`` shows it, defaults filled in."""
    policy = policy or CallPolicy(user_id=0)
    return {
        "from": policy.ring_from,
        "anonymous": policy.anonymous,
        "countries_mode": policy.countries_mode,
        "countries": _countries(policy),
        "in_call": policy.in_call,
        "dms": {"guests": policy.dms_guests},
    }


def _choice(value: Any, choices, name: str) -> str:
    if value not in choices:
        raise ValueError("{} must be one of: {}".format(name, ", ".join(choices)))
    return value


def _country(code: Any) -> str:
    from txwtf.core.country_policy import normalize_country

    cleaned = normalize_country(code)
    if cleaned not in ASSIGNED_COUNTRIES:
        raise ValueError("not an assigned ISO 3166-1 country code: {!r}".format(code))
    return cleaned


async def set_call_policy(
    session: AsyncSession, user_id: int, changes: Dict[str, Any]
) -> CallPolicy:
    """Apply the fields in ``changes`` (the ``policy_view`` shape; any subset)
    to the user's policy, making the row if needed. ValueError when a value
    isn't one the field takes. Two first PUTs racing both land: the loser
    applies its changes to the row the winner made."""
    for attempt in range(2):
        policy = await get_call_policy(session, user_id) or CallPolicy(user_id=user_id)
        _apply(policy, changes)
        session.add(policy)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            if attempt:
                raise
            continue
        await session.refresh(policy)
        return policy
    raise RuntimeError("unreachable")


def _apply(policy: CallPolicy, changes: Dict[str, Any]) -> None:
    if "from" in changes:
        policy.ring_from = _choice(changes["from"], FROM_CHOICES, "from")
    if "anonymous" in changes:
        policy.anonymous = _choice(changes["anonymous"], ANONYMOUS_CHOICES, "anonymous")
    if "countries_mode" in changes:
        policy.countries_mode = _choice(
            changes["countries_mode"], COUNTRIES_MODES, "countries_mode"
        )
    if "countries" in changes:
        raw = changes["countries"] or []
        if not isinstance(raw, list):
            raise ValueError("countries must be a list")
        codes = sorted({_country(c) for c in raw})
        if len(codes) > MAX_COUNTRIES:
            raise ValueError("at most {} countries".format(MAX_COUNTRIES))
        policy.countries = ",".join(codes)
    if "in_call" in changes:
        policy.in_call = _choice(changes["in_call"], IN_CALL_CHOICES, "in_call")
    dms = changes.get("dms")
    if dms is not None:
        if not isinstance(dms, dict):
            raise ValueError("dms must be an object")
        if "guests" in dms:
            policy.dms_guests = _choice(dms["guests"], DMS_GUESTS_CHOICES, "dms.guests")
    policy.updated_at = datetime.now(timezone.utc)


async def guests_may_dm(session: AsyncSession, user_id: int) -> bool:
    """``dms.guests``: whether a guest may start a DM with ``user_id``."""
    policy = await get_call_policy(session, user_id)
    return policy is None or policy.dms_guests == "allow"
