"""FreeIPA, machines and SSH keys (docs/roadmap/FREEIPA_INTEGRATION.md, F2).

Admin (``FreeIPAAdmin``)::

    GET  /admin/freeipa/settings              freeipa.* (the password: set or not)
    PUT  /admin/freeipa/settings              any subset; validated before any is stored
    GET  /admin/freeipa/status                server, allow_all, counts, the job
    POST /admin/freeipa/sync                  a full reconcile now
    GET  /admin/freeipa/users                 pushed accounts (?state=conflict)
    POST /admin/freeipa/users/{user_id}/link  adopt an existing FreeIPA account
    PUT  /admin/freeipa/users/{user_id}/uid   push under another uid
    GET  /admin/freeipa/groups                mapped groups
    PUT  /admin/freeipa/groups/{group_id}     map a group ({"ipa_name": ...} optional)
    DELETE /admin/freeipa/groups/{group_id}   unmap it

Machines (``MachineOwn`` for your own, ``MachineAdmin`` for any)::

    POST   /machines                          register; the one-time password is in
                                              this response and nowhere else
    GET    /machines                          yours (?all=true: every one, MachineAdmin)
    GET    /machines/{id}
    POST   /machines/{id}/otp                 a new enrollment password
    DELETE /machines/{id}
    GET    /machines/{id}/grants
    POST   /machines/{id}/grants              {"username"|"user_id"|"group"|"group_id", "sudo"}
    DELETE /machines/{id}/grants/{grant_id}

SSH keys (``SSHKeyManageSelf``, ``SSHKeyAdmin``), kept while the integration
is off so they are in place when it comes on::

    GET/POST /user/ssh-keys, DELETE /user/ssh-keys/{id}
    GET /admin/users/{user_id}/ssh-keys, DELETE /admin/users/{user_id}/ssh-keys/{id}

Everything else answers 503 while ``freeipa.enabled`` is off or the
connection is not configured. A change that is saved and then pushed answers
with the push's report under ``sync``: ``sync.ran`` false (FreeIPA unreachable,
or the service account refused) means it is saved and the periodic job will
push it. A call that must reach FreeIPA to do anything (registering a machine,
a new enrollment password) answers 502 when it can't.
"""

import logging
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select
from typing_extensions import Annotated

from txwtf.core import freeipa_sync
from txwtf.core.codes import PermissionCode
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.freeipa import FreeIPAAuthError, FreeIPAError
from txwtf.core.freeipa_sync import FreeIPASyncError
from txwtf.core.model import (
    FreeIPAAccount,
    FreeIPAGroupMap,
    Group,
    Machine,
    MachineGrant,
    User,
    UserSSHKey,
)

logger = logging.getLogger(__name__)


def _iso(value) -> Optional[str]:
    return value.isoformat() if value is not None else None


def machine_view(machine: Machine, owner: Optional[str] = None) -> Dict[str, Any]:
    return {
        "id": machine.id,
        "name": machine.name,
        "fqdn": machine.fqdn,
        "owner_user_id": machine.owner_user_id,
        "owner": owner,
        "description": machine.description,
        "state": machine.state,
        "reason": machine.reason,
        "enrolled_at": _iso(machine.enrolled_at),
        "synced_at": _iso(machine.synced_at),
        "created_at": _iso(machine.created_at),
    }


def grant_view(grant: MachineGrant, name: Optional[str] = None) -> Dict[str, Any]:
    return {
        "id": grant.id,
        "machine_id": grant.machine_id,
        "user_id": grant.user_id,
        "group_id": grant.group_id,
        "name": name,
        "sudo": grant.sudo,
        "granted_by": grant.granted_by,
        "created_at": _iso(grant.created_at),
    }


def key_view(key: UserSSHKey) -> Dict[str, Any]:
    return {
        "id": key.id,
        "key_type": key.key_type,
        "fingerprint": key.fingerprint,
        "comment": key.comment,
        "bits": key.bits,
        "key": f"{key.key_type} {key.key_data}"
        + (f" {key.comment}" if key.comment else ""),
        "created_at": _iso(key.created_at),
    }


def account_view(account: FreeIPAAccount, username: Optional[str]) -> Dict[str, Any]:
    return {
        "user_id": account.user_id,
        "username": username,
        "uid": account.uid_override or account.uid,
        "state": account.state,
        "reason": account.reason,
        "linked": account.linked,
        "created_in_ipa": account.created_in_ipa,
        "synced_at": _iso(account.synced_at),
    }


@asynccontextmanager
async def _freeipa_errors():
    """FreeIPASyncError -> its status; FreeIPA failing -> 502. FreeIPA's
    messages name entries, never the request's options."""
    try:
        yield
    except FreeIPASyncError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message)
    except FreeIPAAuthError as exc:
        logger.warning("FreeIPA refused the service account: %s", exc)
        raise HTTPException(
            status_code=502, detail=f"FreeIPA refused the service account: {exc}"
        )
    except FreeIPAError as exc:
        raise HTTPException(status_code=502, detail=f"FreeIPA: {exc}")


def get_freeipa_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    from txwtf.api import JWTBearer, map_txwtf_errors
    from txwtf.core import user_has_permission

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(tags=["freeipa"])

    def _admin(token_payload, code=PermissionCode.FreeIPAAdmin):
        return get_session(
            engine, user_id=token_payload["user_id"], required_perms=[code]
        )

    async def _can(user_id: int, code: PermissionCode) -> bool:
        async with get_session(engine, user_id=user_id) as session:
            return await user_has_permission(session, user_id, code)

    async def _require(user_id: int, code: PermissionCode) -> None:
        if not await _can(user_id, code):
            raise HTTPException(status_code=401, detail="Access denied")

    async def _machine_access(user_id: int, machine_id: int) -> Dict[str, Any]:
        """The machine, if the caller owns it (with MachineOwn) or holds
        MachineAdmin; 404 otherwise, so ids don't leak."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            machine = await session.get(Machine, machine_id)
        if machine is None:
            raise HTTPException(status_code=404, detail="No such machine")
        admin = await _can(user_id, PermissionCode.MachineAdmin)
        if not admin and not (
            machine.owner_user_id == user_id
            and await _can(user_id, PermissionCode.MachineOwn)
        ):
            raise HTTPException(status_code=404, detail="No such machine")
        return {"machine": machine, "admin": admin}

    async def _owner_names(ids) -> Dict[int, str]:
        ids = set(ids)
        if not ids:
            return {}
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            rows = (await session.exec(select(User).where(User.id.in_(ids)))).all()
        return {u.id: u.username for u in rows}

    # ---- admin ----------------------------------------------------------

    @router.get("/admin/freeipa/settings", summary="FreeIPA settings")
    async def get_settings(token_payload: Annotated[dict, Depends(jwt)]):
        async with map_txwtf_errors():
            async with _admin(token_payload) as session:
                return (await freeipa_sync.get_sync_settings(session)).public()

    @router.put("/admin/freeipa/settings", summary="Change FreeIPA settings")
    async def put_settings(
        token_payload: Annotated[dict, Depends(jwt)],
        body: Dict[str, Any] = Body(
            ..., examples=[{"server": "ipa1.ipa.example.org", "enabled": True}]
        ),
    ):
        """Any subset, by name. An empty ``password`` keeps the stored one."""
        async with map_txwtf_errors():
            async with _admin(token_payload) as session:
                try:
                    settings = await freeipa_sync.set_sync_settings(session, body)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
        logger.info(
            "FreeIPA settings set by user %s: %s",
            token_payload["user_id"],
            sorted(body),
        )
        return settings.public()

    @router.get("/admin/freeipa/status", summary="FreeIPA integration status")
    async def get_status(
        request: Request, token_payload: Annotated[dict, Depends(jwt)]
    ):
        async with map_txwtf_errors():
            async with _admin(token_payload):
                pass
        async with _freeipa_errors():
            return await freeipa_sync.status(
                engine, job=getattr(request.app, "_freeipa_sync_job", None)
            )

    @router.post("/admin/freeipa/sync", summary="Run a full FreeIPA sync now")
    async def post_sync(token_payload: Annotated[dict, Depends(jwt)]):
        async with map_txwtf_errors():
            async with _admin(token_payload):
                pass
        async with _freeipa_errors():
            report = await freeipa_sync.reconcile(engine)
        return report.as_dict()

    @router.get("/admin/freeipa/users", summary="Accounts pushed to FreeIPA")
    async def get_accounts(
        token_payload: Annotated[dict, Depends(jwt)],
        state: Optional[str] = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> List[Dict[str, Any]]:
        async with map_txwtf_errors():
            async with _admin(token_payload) as session:
                stmt = select(FreeIPAAccount).order_by(FreeIPAAccount.user_id)
                if state:
                    stmt = stmt.where(FreeIPAAccount.state == state)
                rows = (await session.exec(stmt.offset(offset).limit(limit))).all()
        names = await _owner_names(r.user_id for r in rows)
        return [account_view(r, names.get(r.user_id)) for r in rows]

    @router.post("/admin/freeipa/users/{user_id}/link", summary="Link an account")
    async def post_link(
        user_id: int,
        token_payload: Annotated[dict, Depends(jwt)],
        body: Dict[str, Any] = Body(..., examples=[{"uid": "joe"}]),
    ):
        async with map_txwtf_errors():
            async with _admin(token_payload):
                pass
        async with _freeipa_errors():
            account, report = await freeipa_sync.link_account(
                engine, user_id, str(body.get("uid") or "")
            )
        logger.info(
            "FreeIPA account for user %s linked by user %s",
            user_id,
            token_payload["user_id"],
        )
        names = await _owner_names([user_id])
        return {**account_view(account, names.get(user_id)), "sync": report.as_dict()}

    @router.put("/admin/freeipa/users/{user_id}/uid", summary="Override a uid")
    async def put_uid(
        user_id: int,
        token_payload: Annotated[dict, Depends(jwt)],
        body: Dict[str, Any] = Body(..., examples=[{"uid": "joe-r"}]),
    ):
        async with map_txwtf_errors():
            async with _admin(token_payload):
                pass
        async with _freeipa_errors():
            account, report = await freeipa_sync.set_uid_override(
                engine, user_id, str(body.get("uid") or "")
            )
        names = await _owner_names([user_id])
        return {**account_view(account, names.get(user_id)), "sync": report.as_dict()}

    @router.get("/admin/freeipa/groups", summary="Groups mapped to FreeIPA")
    async def get_groups(token_payload: Annotated[dict, Depends(jwt)]):
        async with map_txwtf_errors():
            async with _admin(token_payload) as session:
                rows = (
                    await session.exec(
                        select(FreeIPAGroupMap, Group)
                        .where(Group.id == FreeIPAGroupMap.group_id)
                        .order_by(FreeIPAGroupMap.group_id)
                    )
                ).all()
        return [
            {
                "group_id": m.group_id,
                "group": g.name,
                "ipa_name": m.ipa_name,
                "implicit": m.implicit,
                "created_at": _iso(m.created_at),
            }
            for m, g in rows
        ]

    @router.put("/admin/freeipa/groups/{group_id}", summary="Map a group")
    async def put_group(
        group_id: int,
        token_payload: Annotated[dict, Depends(jwt)],
        body: Optional[Dict[str, Any]] = Body(default=None),
    ):
        async with map_txwtf_errors():
            async with _admin(token_payload):
                pass
        ipa_name = (body or {}).get("ipa_name")
        async with _freeipa_errors():
            mapping, report = await freeipa_sync.map_group(
                engine,
                group_id,
                ipa_name=str(ipa_name) if ipa_name else None,
                by_user_id=token_payload["user_id"],
            )
        return {
            "group_id": mapping.group_id,
            "ipa_name": mapping.ipa_name,
            "implicit": mapping.implicit,
            "sync": report.as_dict(),
        }

    @router.delete("/admin/freeipa/groups/{group_id}", summary="Unmap a group")
    async def delete_group(group_id: int, token_payload: Annotated[dict, Depends(jwt)]):
        async with map_txwtf_errors():
            async with _admin(token_payload):
                pass
        async with _freeipa_errors():
            report = await freeipa_sync.unmap_group(engine, group_id)
        return {"group_id": group_id, "mapped": False, "sync": report.as_dict()}

    # ---- machines -------------------------------------------------------

    @router.post("/machines", summary="Register a machine")
    async def post_machine(
        token_payload: Annotated[dict, Depends(jwt)],
        body: Dict[str, Any] = Body(..., examples=[{"name": "build1"}]),
    ):
        """Registers ``<name>.<freeipa.host_domain>`` as a FreeIPA host and
        returns its one-time enrollment password with the
        ``ipa-client-install`` line to run. The password is not stored: keep
        it, or ask for a new one while the machine is not enrolled."""
        user_id = token_payload["user_id"]
        await _require(user_id, PermissionCode.MachineOwn)
        async with _freeipa_errors():
            result = await freeipa_sync.register_machine(
                engine,
                user_id,
                str(body.get("name") or ""),
                str(body.get("description") or ""),
            )
        machine = result["machine"]
        logger.info(
            "Machine %s (%s) registered by user %s", machine.id, machine.fqdn, user_id
        )
        names = await _owner_names([machine.owner_user_id])
        return {
            "machine": machine_view(machine, names.get(machine.owner_user_id)),
            "otp": result["otp"],
            "install_command": result["install_command"],
            "warnings": result["warnings"],
            "sync": result["sync"],
        }

    @router.get("/machines", summary="Your machines (or every one)")
    async def get_machines(
        token_payload: Annotated[dict, Depends(jwt)],
        all: bool = Query(default=False),
    ) -> List[Dict[str, Any]]:
        user_id = token_payload["user_id"]
        if all:
            await _require(user_id, PermissionCode.MachineAdmin)
        else:
            await _require(user_id, PermissionCode.MachineOwn)
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            stmt = select(Machine).order_by(Machine.id)
            if not all:
                stmt = stmt.where(Machine.owner_user_id == user_id)
            rows = (await session.exec(stmt)).all()
        names = await _owner_names(m.owner_user_id for m in rows)
        return [machine_view(m, names.get(m.owner_user_id)) for m in rows]

    @router.get("/machines/{machine_id}", summary="One machine")
    async def get_machine(
        machine_id: int, token_payload: Annotated[dict, Depends(jwt)]
    ):
        found = await _machine_access(token_payload["user_id"], machine_id)
        machine = found["machine"]
        names = await _owner_names([machine.owner_user_id])
        return machine_view(machine, names.get(machine.owner_user_id))

    @router.post("/machines/{machine_id}/otp", summary="New enrollment password")
    async def post_otp(machine_id: int, token_payload: Annotated[dict, Depends(jwt)]):
        """Only while the machine is not enrolled, unless the caller holds
        MachineAdmin: then its keytab is removed and it must enroll again."""
        found = await _machine_access(token_payload["user_id"], machine_id)
        async with _freeipa_errors():
            result = await freeipa_sync.reset_machine_otp(
                engine, machine_id, admin=found["admin"]
            )
        logger.info(
            "Enrollment password for machine %s reset by user %s",
            machine_id,
            token_payload["user_id"],
        )
        return result

    @router.delete("/machines/{machine_id}", summary="Remove a machine")
    async def delete_machine(
        machine_id: int, token_payload: Annotated[dict, Depends(jwt)]
    ):
        await _machine_access(token_payload["user_id"], machine_id)
        async with _freeipa_errors():
            report = await freeipa_sync.delete_machine(engine, machine_id)
        logger.info(
            "Machine %s removed by user %s", machine_id, token_payload["user_id"]
        )
        return {"id": machine_id, "deleted": True, "sync": report.as_dict()}

    async def _grant_names(grants) -> Dict[int, str]:
        users = {g.user_id for g in grants if g.user_id}
        groups = {g.group_id for g in grants if g.group_id}
        out: Dict[int, str] = {}
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            unames = {}
            if users:
                unames = {
                    u.id: u.username
                    for u in (
                        await session.exec(select(User).where(User.id.in_(users)))
                    ).all()
                }
            gnames = {}
            if groups:
                gnames = {
                    g.id: g.name
                    for g in (
                        await session.exec(select(Group).where(Group.id.in_(groups)))
                    ).all()
                }
        for g in grants:
            out[g.id] = unames.get(g.user_id) if g.user_id else gnames.get(g.group_id)
        return out

    @router.get("/machines/{machine_id}/grants", summary="Who has access")
    async def get_grants(machine_id: int, token_payload: Annotated[dict, Depends(jwt)]):
        await _machine_access(token_payload["user_id"], machine_id)
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            grants = (
                await session.exec(
                    select(MachineGrant)
                    .where(MachineGrant.machine_id == machine_id)
                    .order_by(MachineGrant.id)
                )
            ).all()
        names = await _grant_names(grants)
        return [grant_view(g, names.get(g.id)) for g in grants]

    @router.post("/machines/{machine_id}/grants", summary="Grant access")
    async def post_grant(
        machine_id: int,
        token_payload: Annotated[dict, Depends(jwt)],
        body: Dict[str, Any] = Body(..., examples=[{"username": "ada", "sudo": False}]),
    ):
        """Name one user (``username`` or ``user_id``) or one group (``group``
        or ``group_id``). Granting an existing grantee again updates ``sudo``."""
        await _machine_access(token_payload["user_id"], machine_id)
        user_id = body.get("user_id")
        group_id = body.get("group_id")
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            if body.get("username"):
                user = (
                    await session.exec(
                        select(User).where(User.username == str(body["username"]))
                    )
                ).first()
                if user is None:
                    raise HTTPException(status_code=404, detail="No such user")
                user_id = user.id
            if body.get("group"):
                group = (
                    await session.exec(
                        select(Group).where(Group.name == str(body["group"]))
                    )
                ).first()
                if group is None:
                    raise HTTPException(status_code=404, detail="No such group")
                group_id = group.id
        for value in (user_id, group_id):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int)
            ):
                raise HTTPException(status_code=400, detail="ids are integers")
        sudo = body.get("sudo", False)
        if not isinstance(sudo, bool):
            raise HTTPException(status_code=400, detail="sudo is true or false")
        async with _freeipa_errors():
            grant, report = await freeipa_sync.add_grant(
                engine,
                machine_id,
                user_id=user_id,
                group_id=group_id,
                sudo=sudo,
                by_user_id=token_payload["user_id"],
            )
        logger.info(
            "Machine %s: grant %s (user %s, group %s, sudo %s) by user %s",
            machine_id,
            grant.id,
            grant.user_id,
            grant.group_id,
            grant.sudo,
            token_payload["user_id"],
        )
        names = await _grant_names([grant])
        return {**grant_view(grant, names.get(grant.id)), "sync": report.as_dict()}

    @router.delete("/machines/{machine_id}/grants/{grant_id}", summary="Revoke access")
    async def delete_grant(
        machine_id: int, grant_id: int, token_payload: Annotated[dict, Depends(jwt)]
    ):
        await _machine_access(token_payload["user_id"], machine_id)
        async with _freeipa_errors():
            report = await freeipa_sync.remove_grant(engine, machine_id, grant_id)
        logger.info(
            "Machine %s: grant %s revoked by user %s",
            machine_id,
            grant_id,
            token_payload["user_id"],
        )
        return {"id": grant_id, "deleted": True, "sync": report.as_dict()}

    # ---- SSH keys -------------------------------------------------------

    @router.get("/user/ssh-keys", summary="Your SSH public keys")
    async def get_keys(token_payload: Annotated[dict, Depends(jwt)]):
        user_id = token_payload["user_id"]
        async with map_txwtf_errors():
            async with _admin(
                token_payload, PermissionCode.SSHKeyManageSelf
            ) as session:
                keys = await freeipa_sync.list_ssh_keys(session, user_id)
        return [key_view(k) for k in keys]

    @router.post("/user/ssh-keys", summary="Add an SSH public key")
    async def post_key(
        token_payload: Annotated[dict, Depends(jwt)],
        body: Dict[str, Any] = Body(
            ..., examples=[{"key": "ssh-ed25519 AAAA... me@laptop"}]
        ),
    ):
        """One key in ``authorized_keys`` form, without options. Ed25519,
        ECDSA, their FIDO ``sk-`` forms, and RSA of 3072 bits or more."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors():
            async with _admin(
                token_payload, PermissionCode.SSHKeyManageSelf
            ) as session:
                try:
                    key = await freeipa_sync.add_ssh_key(
                        session, user_id, str(body.get("key") or "")
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
        logger.info("SSH key %s added by user %s", key.fingerprint, user_id)
        return key_view(key)

    @router.delete("/user/ssh-keys/{key_id}", summary="Remove an SSH public key")
    async def delete_key(key_id: int, token_payload: Annotated[dict, Depends(jwt)]):
        user_id = token_payload["user_id"]
        async with map_txwtf_errors():
            async with _admin(
                token_payload, PermissionCode.SSHKeyManageSelf
            ) as session:
                if not await freeipa_sync.remove_ssh_key(session, user_id, key_id):
                    raise HTTPException(status_code=404, detail="No such key")
        return {"id": key_id, "deleted": True}

    @router.get("/admin/users/{user_id}/ssh-keys", summary="A user's SSH keys")
    async def admin_get_keys(
        user_id: int, token_payload: Annotated[dict, Depends(jwt)]
    ):
        async with map_txwtf_errors():
            async with _admin(token_payload, PermissionCode.SSHKeyAdmin) as session:
                keys = await freeipa_sync.list_ssh_keys(session, user_id)
        return [key_view(k) for k in keys]

    @router.delete(
        "/admin/users/{user_id}/ssh-keys/{key_id}", summary="Remove a user's SSH key"
    )
    async def admin_delete_key(
        user_id: int, key_id: int, token_payload: Annotated[dict, Depends(jwt)]
    ):
        async with map_txwtf_errors():
            async with _admin(token_payload, PermissionCode.SSHKeyAdmin) as session:
                if not await freeipa_sync.remove_ssh_key(session, user_id, key_id):
                    raise HTTPException(status_code=404, detail="No such key")
        logger.info(
            "SSH key %s of user %s removed by user %s",
            key_id,
            user_id,
            token_payload["user_id"],
        )
        return {"id": key_id, "deleted": True}

    return router
