"""An in-memory FreeIPA for tests: the JSON-RPC commands txwtf uses, served
through ``httpx.MockTransport``.

Responses follow what FreeIPA 4.13 sends (checked against the
``quay.io/freeipa/freeipa-server:almalinux-9-4.13.4`` image): attributes as
lists, ``failed`` member maps inside successful results, errors as
``{"code", "name", "message", "data"}``, and a 401 for a missing or stale
session. It is a model of the behaviour txwtf depends on, not of FreeIPA: no
ACIs, no password policy, no LDAP.

``fail_next`` queues faults for the next requests: an int is an HTTP status,
an exception is raised as a transport error.
"""

from __future__ import annotations

import copy
import json
import secrets
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

import httpx

API_VERSION = "2.257"
SERVER_VERSION = "4.13.4"


class _Err(Exception):
    def __init__(self, code: int, name: str, message: str, data=None):
        super().__init__(message)
        self.code = code
        self.name = name
        self.message = message
        self.data = data or {}


def _nf(kind: str, name: str) -> _Err:
    return _Err(4001, "NotFound", f"{name}: {kind} not found", {"reason": ""})


def _dup(kind: str, name: str) -> _Err:
    return _Err(4002, "DuplicateEntry", f'{kind} with name "{name}" already exists', {})


def _nochange() -> _Err:
    return _Err(4202, "EmptyModlist", "no modifications to be performed", {})


def _listify(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


class FakeFreeIPA:
    """One fake server. ``transport()`` gives the MockTransport to hand to
    :class:`txwtf.core.freeipa.FreeIPAClient`."""

    def __init__(
        self,
        *,
        server: str = "ipa.example.test",
        username: str = "txwtf-sync",
        password: str = "fake-service-password",
    ):
        self.server = server
        self.username = username
        self.password = password
        self.reject_reason = "invalid-password"
        #: session token -> the user it belongs to
        self.sessions: Dict[str, str] = {}
        #: other accounts' passwords: uid -> [password, expired]; an
        #: admin-set one (passwd) is expired until the user changes it
        self.passwords: Dict[str, List[Any]] = {}
        self.roles: Dict[str, Dict[str, set]] = {}
        self.pwpolicies: Dict[str, Dict[str, Any]] = {}
        self._current_user: Optional[str] = None
        self.calls: List[Tuple[str, list, dict]] = []
        self.requests: List[httpx.Request] = []
        self.logins = 0
        self.fail_next: List[Any] = []
        self._next_uidnumber = 1_000_001
        self.users: Dict[str, Dict[str, Any]] = {}
        self.preserved: Dict[str, Dict[str, Any]] = {}
        self.groups: Dict[str, Dict[str, Any]] = {
            "admins": {
                "cn": ["admins"],
                "gidnumber": ["1000000"],
                "member_user": ["admin"],
            },
            "ipausers": {"cn": ["ipausers"]},
            "editors": {"cn": ["editors"], "gidnumber": ["1000002"]},
        }
        self.hosts: Dict[str, Dict[str, Any]] = {}
        self.hostgroups: Dict[str, Dict[str, Any]] = {}
        self.hbacrules: Dict[str, Dict[str, Any]] = {
            "allow_all": {
                "cn": ["allow_all"],
                "ipaenabledflag": [True],
                "usercategory": ["all"],
                "hostcategory": ["all"],
                "servicecategory": ["all"],
                "description": ["Allow all users to access any host from any host"],
            }
        }
        self.sudorules: Dict[str, Dict[str, Any]] = {}
        self.hbacsvcs = {
            "sshd",
            "login",
            "sudo",
            "sudo-i",
            "su",
            "su-l",
            "systemd-user",
        }
        self.config = {
            "ipamaxusernamelength": ["32"],
            "ipadefaultloginshell": ["/bin/sh"],
        }

    # ---- transport ------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def expire_sessions(self) -> None:
        self.sessions.clear()

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_next:
            fault = self.fail_next.pop(0)
            if isinstance(fault, BaseException):
                raise fault
            if callable(fault):
                return fault(request)
            return httpx.Response(int(fault), text="fault")
        if request.headers.get("referer") != f"https://{self.server}/ipa":
            return self._error_response(
                0, _Err(911, "RefererError", "Missing or invalid HTTP Referer")
            )
        path = request.url.path
        if path == "/ipa/session/login_password":
            return self._login(request)
        if path == "/ipa/session/change_password":
            return self._change_password(request)
        if path == "/ipa/session/json":
            if self._session_of(request) not in self.sessions:
                return httpx.Response(401, text="Unauthorized")
            self._current_user = self.sessions[self._session_of(request)]
            body = json.loads(request.content)
            method = body["method"].split("/", 1)[0]
            args, opts = body["params"]
            return self._dispatch(body.get("id"), method, args, opts)
        return httpx.Response(404, text="not found")

    def _login(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        user, password = form.get("user"), form.get("password")
        other = self.passwords.get(user)
        if other is not None and other[0] == password:
            if other[1]:
                return httpx.Response(
                    401,
                    text="Unauthorized",
                    headers={"X-IPA-Rejection-Reason": "password-expired"},
                )
        elif user != self.username or password != self.password:
            return httpx.Response(
                401,
                text="Unauthorized",
                headers={"X-IPA-Rejection-Reason": self.reject_reason},
            )
        token = secrets.token_hex(16)
        self.sessions[token] = user
        self.logins += 1
        return httpx.Response(
            200,
            text="",
            headers={
                "Set-Cookie": f"ipa_session=MagBearerToken={token};"
                " path=/ipa; httponly; secure; SameSite=strict"
            },
        )

    def _change_password(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        user = form.get("user")
        current = self.passwords.get(user)
        if current is None or current[0] != form.get("old_password"):
            return httpx.Response(
                200, text="", headers={"X-IPA-Pwchange-Result": "invalid-password"}
            )
        if len(form.get("new_password") or "") < 8:
            return httpx.Response(
                200,
                text="",
                headers={
                    "X-IPA-Pwchange-Result": "policy-error",
                    "X-IPA-Pwchange-Policy-Error": "Constraint violation: Password is too short",
                },
            )
        self.passwords[user] = [form["new_password"], False]
        return httpx.Response(200, text="", headers={"X-IPA-Pwchange-Result": "ok"})

    def _session_of(self, request: httpx.Request) -> Optional[str]:
        raw = request.headers.get("cookie") or ""
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "ipa_session" and value.startswith("MagBearerToken="):
                return value[len("MagBearerToken=") :]
        return None

    def _error_response(self, rid, err: _Err) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "result": None,
                "error": {
                    "code": err.code,
                    "message": err.message,
                    "data": err.data,
                    "name": err.name,
                },
                "id": rid,
                "principal": f"{self.username}@EXAMPLE.TEST",
                "version": SERVER_VERSION,
            },
        )

    def _dispatch(self, rid, method: str, args: list, opts: dict) -> httpx.Response:
        self.calls.append((method, copy.deepcopy(args), copy.deepcopy(opts)))
        try:
            result = self.run(method, args, opts)
        except _Err as err:
            return self._error_response(rid, err)
        return httpx.Response(
            200,
            json={
                "result": result,
                "error": None,
                "id": rid,
                "principal": f"{self.username}@EXAMPLE.TEST",
                "version": SERVER_VERSION,
            },
        )

    def methods(self) -> List[str]:
        return [m for m, _, _ in self.calls]

    # ---- commands -------------------------------------------------------

    def run(self, method: str, args: list, opts: dict) -> Dict[str, Any]:
        version = opts.get("version")
        if version and tuple(int(p) for p in version.split(".")) > (2, 257):
            raise _Err(
                901,
                "VersionError",
                f"{version} client incompatible with {API_VERSION} server",
            )
        handler: Callable = getattr(self, "_" + method, None)
        if handler is None:
            raise _Err(905, "CommandError", f"unknown command '{method}'")
        return handler(args, opts)

    def _ping(self, args, opts):
        return {
            "summary": f"IPA server version {SERVER_VERSION}. API version {API_VERSION}",
            "messages": [],
        }

    def _env(self, args, opts):
        values = {"domain": "example.test", "realm": "EXAMPLE.TEST"}
        keys = args or list(values)
        return {
            "result": {k: values[k] for k in keys if k in values},
            "count": len(keys),
            "total": len(values),
            "summary": None,
        }

    def _whoami(self, args, opts):
        return {
            "object": "user",
            "command": "user_show/1",
            "arguments": [self._current_user or self.username],
        }

    # accounts, roles and password policies (the bootstrap's commands)

    def _passwd(self, args, opts):
        uid = args[0].split("@", 1)[0].lower()
        if uid not in self.users:
            raise _nf("user", uid)
        self.passwords[uid] = [args[1], True]
        return {"result": True, "value": f"{uid}@EXAMPLE.TEST", "summary": None}

    PRIVILEGES = (
        "User Administrators",
        "Group Administrators",
        "Host Administrators",
        "Host Group Administrators",
        "HBAC Administrator",
        "Sudo Administrator",
        "Stage User Administrators",
    )

    def _role_add(self, args, opts):
        name = args[0]
        if name.lower() in {r.lower() for r in self.roles}:
            raise _dup("role", name)
        self.roles[name] = {"privileges": set(), "members": set()}
        return {"result": {"cn": [name]}, "value": name, "summary": None}

    def _role_member(self, name, kind, names, known, field):
        if name not in self.roles:
            raise _nf("role", name)
        failed, done = [], 0
        for n in names:
            if n not in known:
                failed.append([n, "no such entry"])
            elif n in self.roles[name][field]:
                failed.append([n, "This entry is already a member"])
            else:
                self.roles[name][field].add(n)
                done += 1
        return {
            "result": {"cn": [name]},
            "failed": {"member": {kind: failed}},
            "completed": done,
        }

    def _role_add_privilege(self, args, opts):
        return self._role_member(
            args[0],
            "privilege",
            _listify(opts.get("privilege")),
            self.PRIVILEGES,
            "privileges",
        )

    def _role_add_member(self, args, opts):
        return self._role_member(
            args[0], "user", _listify(opts.get("user")), set(self.users), "members"
        )

    def _pwpolicy_show(self, args, opts):
        if args[0] not in self.pwpolicies:
            raise _nf("password policy", args[0])
        return {
            "result": dict(self.pwpolicies[args[0]]),
            "value": args[0],
            "summary": None,
        }

    def _pwpolicy_add(self, args, opts):
        name = args[0]
        if name not in self.groups:
            raise _nf("group", name)
        priority = int(opts.get("cospriority"))
        for other, policy in self.pwpolicies.items():
            if policy["cospriority"] == [str(priority)]:
                raise _Err(
                    3009,
                    "ValidationError",
                    f"invalid 'priority': priority must be a unique value ({priority} already used by {other})",
                )
        self.pwpolicies[name] = {
            "cn": [name],
            "krbmaxpwdlife": [str(opts.get("krbmaxpwdlife"))],
            "cospriority": [str(priority)],
        }
        return {"result": dict(self.pwpolicies[name]), "value": name, "summary": None}

    def _config_show(self, args, opts):
        return {"result": copy.deepcopy(self.config), "value": None, "summary": None}

    def _batch(self, args, opts):
        results = []
        for item in args:
            method = item["method"].split("/", 1)[0]
            a, o = item["params"]
            try:
                r = self.run(method, a, o)
                r = dict(r)
                r["error"] = None
                results.append(r)
            except _Err as err:
                results.append(
                    {
                        "error": err.message,
                        "error_code": err.code,
                        "error_name": err.name,
                        "error_kw": err.data,
                    }
                )
        return {"count": len(results), "results": results}

    # users

    #: What user_show and user_find leave out without all=True.
    _ALL_ONLY = ("cn", "userclass", "ipasshpubkey", "krbpasswordexpiration")

    def _user_entry(self, uid: str, all: bool = True) -> Dict[str, Any]:
        if uid not in self.users:
            raise _nf("user", uid)
        entry = copy.deepcopy(self.users[uid])
        if entry.get("ipasshpubkey"):
            entry["sshpubkeyfp"] = [f"SHA256:fake {k}" for k in entry["ipasshpubkey"]]
        if not all:
            for key in self._ALL_ONLY:
                entry.pop(key, None)
        entry["memberof_group"] = sorted(
            cn for cn, g in self.groups.items() if uid in g.get("member_user", [])
        )
        entry["nsaccountlock"] = bool(entry.get("nsaccountlock", False))
        return entry

    def _user_show(self, args, opts):
        uid = args[0].lower()
        if uid in self.preserved and uid not in self.users:
            entry = copy.deepcopy(self.preserved[uid])
            entry["preserved"] = True
            return {"result": entry, "value": uid, "summary": None}
        return {
            "result": self._user_entry(uid, bool(opts.get("all"))),
            "value": uid,
            "summary": None,
        }

    def _user_find(self, args, opts):
        criteria = (args[0] if args else "") or ""
        pool = self.preserved if opts.get("preserved") else self.users
        out = []
        for uid in sorted(pool):
            if criteria and criteria.lower() not in uid:
                continue
            if opts.get("uid") and opts["uid"].lower() != uid:
                continue
            if opts.get("in_group") and uid not in self.groups.get(
                opts["in_group"], {}
            ).get("member_user", []):
                continue
            out.append(
                self._user_entry(uid, bool(opts.get("all")))
                if pool is self.users
                else dict(pool[uid])
            )
        return {
            "result": out,
            "count": len(out),
            "truncated": False,
            "summary": f"{len(out)} users matched",
        }

    def _user_add(self, args, opts):
        uid = args[0].lower()
        if uid in self.users or uid in self.preserved:
            raise _dup("user", uid)
        if uid in self.groups:
            raise _Err(
                4024,
                "ManagedGroupExistsError",
                f"Unable to create private group. A group '{uid}' already exists.",
                {"group": uid},
            )
        for required in ("givenname", "sn"):
            if not opts.get(required):
                raise _Err(3007, "RequirementError", f"'{required}' is required")
        entry = {
            "uid": [uid],
            "givenname": [opts["givenname"]],
            "sn": [opts["sn"]],
            "cn": [opts.get("cn") or f"{opts['givenname']} {opts['sn']}"],
            "uidnumber": [str(self._next_uidnumber)],
            "gidnumber": [str(self._next_uidnumber)],
            "homedirectory": [f"/home/{uid}"],
            "krbprincipalname": [f"{uid}@EXAMPLE.TEST"],
            "nsaccountlock": bool(opts.get("nsaccountlock", False)),
        }
        self._next_uidnumber += 1
        for key in (
            "mail",
            "ipasshpubkey",
            "userclass",
            "ipauserauthtype",
            "ipaidpsub",
        ):
            if opts.get(key):
                entry[key] = _listify(opts[key])
        if opts.get("ipaidpconfiglink"):
            entry["ipaidpconfiglink"] = [opts["ipaidpconfiglink"]]
        self.users[uid] = entry
        self.groups["ipausers"].setdefault("member_user", []).append(uid)
        return {
            "result": self._user_entry(uid),
            "value": uid,
            "summary": f'Added user "{uid}"',
        }

    def _user_mod(self, args, opts):
        uid = args[0].lower()
        if uid not in self.users:
            raise _nf("user", uid)
        entry = self.users[uid]
        changed = False
        if opts.get("rename"):
            new = opts["rename"].lower()
            if new in self.users:
                raise _dup("user", new)
            entry["uid"] = [new]
            self.users[new] = self.users.pop(uid)
            for g in self.groups.values():
                if uid in g.get("member_user", []):
                    g["member_user"] = [
                        new if m == uid else m for m in g["member_user"]
                    ]
            uid = new
            changed = True
        for key, value in opts.items():
            if key in ("version", "rename", "all", "raw"):
                continue
            new_value = _listify(value)
            if key == "nsaccountlock":
                new_value = bool(value)
            if entry.get(key, [] if key != "nsaccountlock" else False) != new_value:
                if new_value == [] or new_value == [""]:
                    entry.pop(key, None)
                else:
                    entry[key] = new_value
                changed = True
        if not changed:
            raise _nochange()
        return {
            "result": self._user_entry(uid),
            "value": uid,
            "summary": f'Modified user "{uid}"',
        }

    def _user_disable(self, args, opts):
        uid = args[0].lower()
        if uid not in self.users:
            raise _nf("user", uid)
        if self.users[uid].get("nsaccountlock"):
            raise _Err(4010, "AlreadyInactive", "This entry is already disabled")
        self.users[uid]["nsaccountlock"] = True
        return {
            "result": True,
            "value": uid,
            "summary": f'Disabled user account "{uid}"',
        }

    def _user_enable(self, args, opts):
        uid = args[0].lower()
        if uid not in self.users:
            raise _nf("user", uid)
        if not self.users[uid].get("nsaccountlock"):
            raise _Err(4009, "AlreadyActive", "This entry is already enabled")
        self.users[uid]["nsaccountlock"] = False
        return {
            "result": True,
            "value": uid,
            "summary": f'Enabled user account "{uid}"',
        }

    def _user_del(self, args, opts):
        uid = args[0].lower()
        if uid not in self.users:
            raise _nf("user", uid)
        entry = self.users.pop(uid)
        for g in self.groups.values():
            if uid in g.get("member_user", []):
                g["member_user"].remove(uid)
        if opts.get("preserve"):
            self.preserved[uid] = entry
        return {
            "result": {"failed": []},
            "value": [uid],
            "summary": f'Deleted user "{uid}"',
        }

    # groups

    def _group_show(self, args, opts):
        cn = args[0].lower()
        if cn not in self.groups:
            raise _nf("group", cn)
        return {"result": copy.deepcopy(self.groups[cn]), "value": cn, "summary": None}

    def _group_add(self, args, opts):
        cn = args[0].lower()
        if cn in self.groups:
            raise _dup("group", cn)
        entry: Dict[str, Any] = {"cn": [cn]}
        if opts.get("description"):
            entry["description"] = [opts["description"]]
        if not opts.get("nonposix"):
            entry["gidnumber"] = [str(self._next_uidnumber)]
            self._next_uidnumber += 1
        self.groups[cn] = entry
        return {
            "result": copy.deepcopy(entry),
            "value": cn,
            "summary": f'Added group "{cn}"',
        }

    def _group_del(self, args, opts):
        cn = args[0].lower()
        if cn not in self.groups:
            raise _nf("group", cn)
        del self.groups[cn]
        # FreeIPA's referential integrity drops the group from everything
        # that named it.
        for coll in (self.groups, self.hbacrules, self.sudorules):
            for entry in coll.values():
                for field in ("member_group", "memberuser_group"):
                    if cn in entry.get(field, []):
                        entry[field].remove(cn)
        return {
            "result": {"failed": []},
            "value": [cn],
            "summary": f'Deleted group "{cn}"',
        }

    def _member_op(
        self,
        entry: Dict[str, Any],
        add: bool,
        opts: dict,
        kinds: Dict[str, Tuple[str, Callable[[str], bool]]],
        attr: str,
    ) -> Dict[str, Any]:
        failed: Dict[str, List] = {kind: [] for kind in kinds}
        completed = 0
        for kind, (field, exists) in kinds.items():
            for name in _listify(opts.get(kind)):
                key = name.lower() if kind != "host" else name.lower()
                current = entry.setdefault(field, [])
                if not exists(key):
                    failed[kind].append([name, "no such entry"])
                elif add and key in current:
                    failed[kind].append([name, "This entry is already a member"])
                elif not add and key not in current:
                    failed[kind].append([name, "This entry is not a member"])
                else:
                    if add:
                        current.append(key)
                    else:
                        current.remove(key)
                    completed += 1
                if not current:
                    entry.pop(field, None)
        return {
            "result": copy.deepcopy(entry),
            "failed": {attr: failed},
            "completed": completed,
        }

    def _group_kinds(self):
        return {
            "user": ("member_user", lambda n: n in self.users),
            "group": ("member_group", lambda n: n in self.groups),
        }

    def _group_add_member(self, args, opts):
        cn = args[0].lower()
        if cn not in self.groups:
            raise _nf("group", cn)
        return self._member_op(
            self.groups[cn], True, opts, self._group_kinds(), "member"
        )

    def _group_remove_member(self, args, opts):
        cn = args[0].lower()
        if cn not in self.groups:
            raise _nf("group", cn)
        return self._member_op(
            self.groups[cn], False, opts, self._group_kinds(), "member"
        )

    # hosts

    def _host_entry(self, fqdn: str) -> Dict[str, Any]:
        if fqdn not in self.hosts:
            raise _nf("host", fqdn)
        entry = copy.deepcopy(self.hosts[fqdn])
        entry.pop("_otp", None)
        entry["has_keytab"] = bool(entry.get("has_keytab", False))
        entry["has_password"] = bool(self.hosts[fqdn].get("_otp"))
        entry["memberof_hostgroup"] = sorted(
            cn for cn, g in self.hostgroups.items() if fqdn in g.get("member_host", [])
        )
        return entry

    def _host_show(self, args, opts):
        fqdn = args[0].lower()
        return {"result": self._host_entry(fqdn), "value": fqdn, "summary": None}

    def _host_add(self, args, opts):
        fqdn = args[0].lower()
        if fqdn in self.hosts:
            raise _dup("host", fqdn)
        if not opts.get("force"):
            raise _Err(
                4019,
                "DNSNotARecordError",
                f"Host '{fqdn}' does not have corresponding DNS A/AAAA record",
            )
        entry: Dict[str, Any] = {
            "fqdn": [fqdn],
            "krbprincipalname": [f"host/{fqdn}@EXAMPLE.TEST"],
            "has_keytab": False,
        }
        if opts.get("description"):
            entry["description"] = [opts["description"]]
        if opts.get("userclass"):
            entry["userclass"] = _listify(opts["userclass"])
        out_extra = {}
        if opts.get("random"):
            otp = secrets.token_urlsafe(16)
            entry["_otp"] = otp
            out_extra["randompassword"] = otp
        elif opts.get("userpassword"):
            entry["_otp"] = opts["userpassword"]
        self.hosts[fqdn] = entry
        result = self._host_entry(fqdn)
        result.update(out_extra)
        return {"result": result, "value": fqdn, "summary": f'Added host "{fqdn}"'}

    def _host_mod(self, args, opts):
        fqdn = args[0].lower()
        if fqdn not in self.hosts:
            raise _nf("host", fqdn)
        entry = self.hosts[fqdn]
        out_extra = {}
        if opts.get("random") or opts.get("userpassword"):
            if entry.get("has_keytab"):
                raise _Err(
                    3009,
                    "ValidationError",
                    "Password cannot be set on enrolled host.",
                )
            otp = opts.get("userpassword") or secrets.token_urlsafe(16)
            entry["_otp"] = otp
            if opts.get("random"):
                out_extra["randompassword"] = otp
        elif not any(k for k in opts if k not in ("version",)):
            raise _nochange()
        result = self._host_entry(fqdn)
        result.update(out_extra)
        return {"result": result, "value": fqdn, "summary": f'Modified host "{fqdn}"'}

    def enroll(self, fqdn: str) -> None:
        """What ipa-client-install does: spend the password, get a keytab."""
        self.hosts[fqdn]["_otp"] = None
        self.hosts[fqdn]["has_keytab"] = True

    def _host_del(self, args, opts):
        fqdn = args[0].lower()
        if fqdn not in self.hosts:
            raise _nf("host", fqdn)
        del self.hosts[fqdn]
        for coll in (self.hostgroups, self.hbacrules, self.sudorules):
            for entry in coll.values():
                for field in ("member_host", "memberhost_host"):
                    if fqdn in entry.get(field, []):
                        entry[field].remove(fqdn)
        return {
            "result": {"failed": []},
            "value": [fqdn],
            "summary": f'Deleted host "{fqdn}"',
        }

    def _host_disable(self, args, opts):
        fqdn = args[0].lower()
        if fqdn not in self.hosts:
            raise _nf("host", fqdn)
        if not self.hosts[fqdn].get("has_keytab"):
            raise _Err(4010, "AlreadyInactive", "This entry is already disabled")
        self.hosts[fqdn]["has_keytab"] = False
        return {"result": True, "value": fqdn, "summary": f'Disabled host "{fqdn}"'}

    def _hostgroup_show(self, args, opts):
        cn = args[0].lower()
        if cn not in self.hostgroups:
            raise _nf("host group", cn)
        return {
            "result": copy.deepcopy(self.hostgroups[cn]),
            "value": cn,
            "summary": None,
        }

    def _hostgroup_add(self, args, opts):
        cn = args[0].lower()
        if cn in self.hostgroups:
            raise _dup("hostgroup", cn)
        entry: Dict[str, Any] = {"cn": [cn]}
        if opts.get("description"):
            entry["description"] = [opts["description"]]
        self.hostgroups[cn] = entry
        return {
            "result": copy.deepcopy(entry),
            "value": cn,
            "summary": f'Added hostgroup "{cn}"',
        }

    def _hostgroup_kinds(self):
        return {
            "host": ("member_host", lambda n: n in self.hosts),
            "hostgroup": ("member_hostgroup", lambda n: n in self.hostgroups),
        }

    def _hostgroup_add_member(self, args, opts):
        cn = args[0].lower()
        if cn not in self.hostgroups:
            raise _nf("host group", cn)
        return self._member_op(
            self.hostgroups[cn], True, opts, self._hostgroup_kinds(), "member"
        )

    def _hostgroup_remove_member(self, args, opts):
        cn = args[0].lower()
        if cn not in self.hostgroups:
            raise _nf("host group", cn)
        return self._member_op(
            self.hostgroups[cn], False, opts, self._hostgroup_kinds(), "member"
        )

    # HBAC and sudo rules

    def _rule_coll(self, prefix: str) -> Dict[str, Dict[str, Any]]:
        return self.hbacrules if prefix == "hbacrule" else self.sudorules

    def _rule_get(self, prefix: str, name: str) -> Dict[str, Any]:
        coll = self._rule_coll(prefix)
        if name not in coll:
            raise _nf("HBAC rule" if prefix == "hbacrule" else "sudo rule", name)
        return coll[name]

    def _rule_find(self, prefix, args, opts):
        # Like FreeIPA: find returns only the name and the flag, no members
        # and no description.
        criteria = (args[0] if args else "") or ""
        out = [
            {
                "cn": list(e["cn"]),
                "ipaenabledflag": list(e.get("ipaenabledflag", [True])),
            }
            for n, e in sorted(self._rule_coll(prefix).items())
            if not criteria or criteria in n
        ]
        return {"result": out, "count": len(out), "truncated": False, "summary": None}

    def _hbacrule_show(self, args, opts):
        return {
            "result": copy.deepcopy(self._rule_get("hbacrule", args[0])),
            "value": args[0],
            "summary": None,
        }

    def _hbacrule_find(self, args, opts):
        return self._rule_find("hbacrule", args, opts)

    def _hbacrule_add(self, args, opts):
        name = args[0]
        if name in self.hbacrules:
            raise _dup("HBAC rule", name)
        entry: Dict[str, Any] = {
            "cn": [name],
            "ipaenabledflag": [True],
            "accessruletype": ["allow"],
        }
        for key in ("description", "usercategory", "hostcategory", "servicecategory"):
            if opts.get(key):
                entry[key] = [opts[key]]
        self.hbacrules[name] = entry
        return {
            "result": copy.deepcopy(entry),
            "value": name,
            "summary": f'Added HBAC rule "{name}"',
        }

    def _sudorule_show(self, args, opts):
        return {
            "result": copy.deepcopy(self._rule_get("sudorule", args[0])),
            "value": args[0],
            "summary": None,
        }

    def _sudorule_find(self, args, opts):
        return self._rule_find("sudorule", args, opts)

    def _sudorule_add(self, args, opts):
        name = args[0]
        if name in self.sudorules:
            raise _dup("sudo rule", name)
        entry: Dict[str, Any] = {"cn": [name], "ipaenabledflag": [True]}
        for key in (
            "description",
            "usercategory",
            "hostcategory",
            "cmdcategory",
            "ipasudorunasusercategory",
            "ipasudorunasgroupcategory",
        ):
            if opts.get(key):
                entry[key] = [opts[key]]
        self.sudorules[name] = entry
        return {
            "result": copy.deepcopy(entry),
            "value": name,
            "summary": f'Added Sudo Rule "{name}"',
        }

    def _rule_del(self, prefix, args):
        self._rule_get(prefix, args[0])
        del self._rule_coll(prefix)[args[0]]
        return {"result": {"failed": []}, "value": [args[0]], "summary": None}

    def _hbacrule_del(self, args, opts):
        return self._rule_del("hbacrule", args)

    def _sudorule_del(self, args, opts):
        return self._rule_del("sudorule", args)

    def _set_enabled(self, prefix, name, flag):
        # FreeIPA answers success whether or not the flag changed.
        entry = self._rule_get(prefix, name)
        entry["ipaenabledflag"] = [flag]
        return {"result": True, "value": name, "summary": None}

    def _hbacrule_enable(self, args, opts):
        return self._set_enabled("hbacrule", args[0], True)

    def _hbacrule_disable(self, args, opts):
        return self._set_enabled("hbacrule", args[0], False)

    def _rule_member(self, prefix, part, add, args, opts):
        entry = self._rule_get(prefix, args[0])
        if part == "user":
            category = "usercategory"
            kinds = {
                "user": ("memberuser_user", lambda n: n in self.users),
                "group": ("memberuser_group", lambda n: n in self.groups),
            }
            attr = "memberuser"
        elif part == "host":
            category = "hostcategory"
            kinds = {
                "host": ("memberhost_host", lambda n: n in self.hosts),
                "hostgroup": ("memberhost_hostgroup", lambda n: n in self.hostgroups),
            }
            attr = "memberhost"
        else:
            category = "servicecategory"
            kinds = {
                "hbacsvc": ("memberservice_hbacsvc", lambda n: n in self.hbacsvcs),
                "hbacsvcgroup": ("memberservice_hbacsvcgroup", lambda n: False),
            }
            attr = "memberservice"
        if add and entry.get(category) == ["all"]:
            raise _Err(
                3009,
                "ValidationError",
                f"invalid '{part}': {part}s cannot be added when {part} category='all'",
            )
        return self._member_op(entry, add, opts, kinds, attr)

    def __getattr__(self, name: str):
        # hbacrule_add_user, sudorule_remove_host, ... share one implementation.
        for prefix in ("hbacrule", "sudorule"):
            for verb in ("add", "remove"):
                for part in ("user", "host", "service"):
                    if name == f"_{prefix}_{verb}_{part}" and not (
                        prefix == "sudorule" and part == "service"
                    ):
                        return lambda args, opts: self._rule_member(
                            prefix, part, verb == "add", args, opts
                        )
        raise AttributeError(name)

    def _sudorule_add_option(self, args, opts):
        entry = self._rule_get("sudorule", args[0])
        option = opts["ipasudoopt"]
        current = entry.setdefault("ipasudoopt", [])
        if option in current:
            raise _Err(4002, "DuplicateEntry", "This entry already exists")
        current.append(option)
        return {"result": copy.deepcopy(entry), "value": args[0], "summary": None}

    def _sudorule_remove_option(self, args, opts):
        entry = self._rule_get("sudorule", args[0])
        option = opts["ipasudoopt"]
        if option not in entry.get("ipasudoopt", []):
            raise _Err(
                4026, "AttrValueNotFound", f"ipasudoopt does not contain '{option}'"
            )
        entry["ipasudoopt"].remove(option)
        return {"result": copy.deepcopy(entry), "value": args[0], "summary": None}
