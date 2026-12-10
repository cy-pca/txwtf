"""
TX.WTF's settings on the state tree, kept in the database (LC2).

docs/roadmap/LIBCVC_INTEGRATION.md section 3. ``state_node`` is the truth; this
module holds it in memory as a tree, typed, and writes through to it.

- **Reads** come from memory: no SELECT and no COMMIT. ``get``, ``get_int``,
  ``get_bool`` and the rest parse by each node's ``type``. A session sees its
  own writes before it commits them.
- **Writes** are validated (``settings_schema.encode``) and written to
  ``state_node`` in the caller's transaction with ``rev + 1``. When it commits,
  they apply to the tree and a ``{path, rev}`` event (``system.setting_changed``)
  goes on the bus as ``internal.settings.changed``, which no WebSocket reaches, so every
  other worker reads the node again. A worker that sees a rev it skipped
  reloads that subtree, and every worker checks the table's revision sum
  every ``RECONCILE_SECONDS`` and reloads it when it differs, which catches an
  event the bus lost.
- **At start** (``start``), the whole table is loaded, the tree is mirrored
  into ``txwtf.cvc.tree()``, and the worker listens on the bus.
- **Secrets never enter the tree.** Their rows stay in ``state_node`` with
  ``secret`` set; ``get_secret`` reads one from the table, and the tree holds
  ``<path>.set`` (true when it has a value), so an admin screen can say so.
- **Who may read and write**, for what reads the tree on a caller's behalf
  (``GET /settings/tree``, and LC3's publishing), is ``state_acl``, by path
  prefix and deny by default (``can_read``, ``can_write``;
  ``settings_schema.acl_allows``): admins read and write settings, users their
  own ``users.<id>``, and only the service its signing keys.

Why the tree TX.WTF reads is its own, not libcvc's: hosted, the Host applies a
write on the relay's next step, so a read through it right after a write would
miss it. Each write is mirrored into ``txwtf.cvc.tree()`` (plain or hosted), so
libcvc's tree has every setting, for LC3 to publish.

The functions in ``txwtf.core`` that predate the tree (``get_setting``,
``set_setting``, the preference functions, ``_fed_get`` and ``_fed_set``) are
shims over the ``legacy_*`` functions here, which keep their behaviour: their
permission tiers (SettingRead, and the AsOwner and AsGroup tiers following each
node's owner), their errors, and the spelling each setting's readers parse
(``settings_schema.legacy_text``). Two things change: ``state_acl`` decides a
user's ``users.<id>`` and the service's own keys there too, and the tiers no
longer write a secret.

Each database has its own store (tests make many), found from a session's
engine. Stores of other engines on the same database in this process take a
commit's changes too.
"""

import asyncio
import logging
import os
import weakref
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import Session as _OrmSession

from txwtf.core import settings_schema as schema
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.errors import PermissionError, SettingsError
from txwtf.core.settings_import import STATE_ACL, STATE_NODE

logger = logging.getLogger(__name__)

CHANNEL = "internal.settings.changed"
RECONCILE_SECONDS = float(os.environ.get("TXWTF_SETTINGS_RECONCILE_SECONDS", "30"))
# Every this many reconcile ticks, reload the whole table regardless.
FULL_RELOAD_TICKS = 20

_PENDING = "txwtf.settings.pending"
# The relay's own namespaces (no client is sent them, and a program mustn't write
# them) and the one server.ari publishes: settings stay out of these in the mirror.
_TREE_RESERVED = frozenset(
    {"conf", "ui", "arisrv", "ariadne", "state_exec", "room", "txwtf"}
)


@dataclass(frozen=True)
class Node:
    """A setting as the tree holds it. A secret's ``value`` is never here."""

    path: str
    value: Optional[str]
    type: str = "str"
    secret: bool = False
    owner_id: Optional[int] = None
    rev: int = 0
    modified_time: Optional[datetime] = None
    modified_by: Optional[int] = None
    secret_set: bool = False  # a secret that has a value
    deleted: bool = False  # only in a session's uncommitted changes

    def typed(self):
        return schema.decode(self.type, self.value)


def _node_from_row(r) -> Node:
    secret = bool(r.secret)
    return Node(
        path=r.path,
        value=None if secret else r.value,
        type=r.type or "str",
        secret=secret,
        owner_id=r.owner_id,
        rev=int(r.rev or 0),
        modified_time=r.modified_time,
        modified_by=r.modified_by,
        secret_set=bool(secret and r.has_value),
    )


def _select_nodes():
    """state_node's rows, with a secret's value left in the table."""
    has_value = sa.and_(STATE_NODE.c.value.is_not(None), STATE_NODE.c.value != "")
    return sa.select(
        STATE_NODE.c.path,
        sa.case((STATE_NODE.c.secret, sa.null()), else_=STATE_NODE.c.value).label(
            "value"
        ),
        STATE_NODE.c.type,
        STATE_NODE.c.secret,
        STATE_NODE.c.owner_id,
        STATE_NODE.c.rev,
        STATE_NODE.c.modified_time,
        STATE_NODE.c.modified_by,
        has_value.label("has_value"),
    )


# -- the store ------------------------------------------------------------------------


class Store:
    """One database's settings in memory: the tree TX.WTF reads."""

    def __init__(self, engine):
        # Weakly: the store is the value of a weak map keyed by the engine.
        self._engine = weakref.ref(engine)
        self.nodes: Dict[str, Node] = {}
        # path -> how many nodes are at or below it; a path with a count is in the
        # tree, with or without a node of its own (its children's parent).
        self._under: Dict[str, int] = {}
        self._kids: Dict[str, Set[str]] = {}
        self.acl: List[Tuple[str, Optional[str], Optional[str]]] = []
        self.loaded = False
        self.tree = None  # txwtf.cvc's tree, once mirrored (start)
        self._seq = 0  # one more for every node a commit applied here
        self._touched: Dict[str, int] = {}
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop = None
        self._subscription = None
        self._reconciler: Optional[asyncio.Task] = None

    @property
    def engine(self):
        engine = self._engine()
        if engine is None:
            raise RuntimeError("settings: this store's engine is gone")
        return engine

    # -- the index --

    def _link(self, path: str) -> None:
        for p in schema.prefixes(path):
            n = self._under.get(p, 0)
            self._under[p] = n + 1
            if n == 0:
                self._kids.setdefault(schema.parent(p), set()).add(p.rpartition(".")[2])

    def _unlink(self, path: str) -> None:
        for p in schema.prefixes(path):
            n = self._under.get(p, 0) - 1
            if n <= 0:
                self._under.pop(p, None)
                kids = self._kids.get(schema.parent(p))
                if kids is not None:
                    kids.discard(p.rpartition(".")[2])
                    if not kids:
                        self._kids.pop(schema.parent(p), None)
            else:
                self._under[p] = n

    def _put(self, node: Node) -> None:
        old = self.nodes.get(node.path)
        self.nodes[node.path] = node
        if old is None:
            self._link(node.path)
        self._mirror(node)

    def _drop(self, path: str) -> None:
        old = self.nodes.pop(path, None)
        if old is not None:
            self._unlink(path)
            self._mirror_gone(old)

    def _replace_all(self, nodes: Iterable[Node], keep_since: Optional[int]) -> None:
        """Make the store ``nodes``, except a node a commit applied after
        ``keep_since`` (a read that started before that commit can't know it)."""
        fresh = {n.path: n for n in nodes}
        for path in list(self.nodes):
            if path not in fresh and not self._kept(path, keep_since):
                self._drop(path)
        for path, n in fresh.items():
            if self._kept(path, keep_since):
                continue
            old = self.nodes.get(path)
            if old != n:
                self._put(n)

    def _kept(self, path: str, keep_since: Optional[int]) -> bool:
        return keep_since is not None and self._touched.get(path, -1) > keep_since

    # -- reads --

    def node(self, path: str) -> Optional[Node]:
        return self.nodes.get(path)

    def exists(self, path: str) -> bool:
        """Whether ``path`` is in the tree: a node, or the parent of one."""
        return path in self._under

    def children(self, path: str) -> List[str]:
        return sorted(self._kids.get(path, ()))

    def subtree(self, prefix: str = "") -> List[Node]:
        return [self.nodes[p] for p in sorted(self.nodes) if schema.under(p, prefix)]

    def get(self, path: str, default: Any = None) -> Any:
        """The typed value at ``path`` (None for a secret), or ``default``."""
        n = self.nodes.get(path)
        if n is None or n.value is None:
            return default
        return n.typed()

    def get_str(self, path: str, default: Optional[str] = None) -> Optional[str]:
        n = self.nodes.get(path)
        return default if n is None or n.value is None else n.value

    def get_int(self, path: str, default: int = 0) -> int:
        return _coerce(self.get(path), int, default)

    def get_float(self, path: str, default: float = 0.0) -> float:
        return _coerce(self.get(path), float, default)

    def get_bool(self, path: str, default: bool = False) -> bool:
        v = self.get(path)
        if v is None:
            return default
        try:
            return schema.parse_bool(v)
        except ValueError:
            return default

    def get_json(self, path: str, default: Any = None) -> Any:
        n = self.nodes.get(path)
        if n is None or n.value is None:
            return default
        try:
            return n.typed() if n.type == "json" else schema.decode("json", n.value)
        except ValueError:
            return default

    def dump(self, prefix: str = "") -> Dict[str, Any]:
        """The subtree at ``prefix`` as nested dicts: a node with children is a dict
        (its own value under ``""``), a leaf its typed value, and a secret
        ``{"set": <bool>}``. Secrets' values are never here."""
        out: Dict[str, Any] = {}
        for n in self.subtree(prefix):
            segs = n.path.split(".")
            d = out
            for s in segs[:-1]:
                cur = d.get(s)
                if not isinstance(cur, dict):
                    d[s] = cur = {} if cur is None else {"": cur}
                d = cur
            leaf: Any = {"set": n.secret_set} if n.secret else n.typed()
            last = segs[-1]
            if isinstance(d.get(last), dict) and not n.secret:
                d[last][""] = leaf
            else:
                d[last] = leaf
        return out

    # -- access --

    # -- loading --

    def _the_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    @property
    def shared_connection(self) -> bool:
        """Whether the engine's pool hands every caller one connection (in-memory
        SQLite). Then a connection of the store's own would be the caller's, and
        returning it to the pool would roll the caller's transaction back: the
        store reads through the caller's session, and nothing reloads in the
        background (there's one process, and one store, on such a database)."""
        from sqlalchemy.pool import SingletonThreadPool, StaticPool

        return isinstance(
            _sync_engine(self.engine).pool, (StaticPool, SingletonThreadPool)
        )

    async def ensure_loaded(self, session=None) -> "Store":
        if not self.loaded:
            async with self._the_lock():
                if not self.loaded:
                    await self.load(session)
        return self

    async def _read_table(self, session=None):
        acl_q = sa.select(
            STATE_ACL.c.prefix, STATE_ACL.c.read_code, STATE_ACL.c.write_code
        )
        if session is not None:
            # In the caller's transaction: a read, never a commit or a rollback.
            rows = (await session.execute(_select_nodes())).all()
            acl = (await session.execute(acl_q)).all()
        else:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(_select_nodes())).all()
                acl = (await conn.execute(acl_q)).all()
        return [_node_from_row(r) for r in rows], [tuple(a) for a in acl]

    async def load(self, session=None) -> None:
        """Read the whole table (a few hundred rows) into memory, through
        ``session`` if given."""
        since = self._seq
        nodes, acl = await self._read_table(session)
        self.acl = acl or list(schema.default_acl())
        self._replace_all(nodes, since if self.loaded else None)
        self.loaded = True

    async def reload_node(self, path: str) -> None:
        """Read the node at ``path`` again."""
        if self.shared_connection:
            return
        since = self._seq
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(_select_nodes().where(STATE_NODE.c.path == path))
            ).first()
        if self._kept(path, since):
            return
        if row is None:
            self._drop(path)
        else:
            n = _node_from_row(row)
            if self.nodes.get(path) != n:
                self._put(n)

    async def reload(self, prefix: str = "") -> None:
        """Read ``prefix``'s subtree (the whole table for "") again."""
        if self.shared_connection:
            return
        if not prefix:
            await self.load()
            return
        since = self._seq
        q = _select_nodes().where(
            sa.or_(
                STATE_NODE.c.path == prefix,
                STATE_NODE.c.path.startswith(prefix + ".", autoescape=True),
            )
        )
        async with self.engine.connect() as conn:
            rows = (await conn.execute(q)).all()
        fresh = {r.path: _node_from_row(r) for r in rows}
        for path in [p for p in self.nodes if schema.under(p, prefix)]:
            if path not in fresh and not self._kept(path, since):
                self._drop(path)
        for path, n in fresh.items():
            if not self._kept(path, since) and self.nodes.get(path) != n:
                self._put(n)

    # -- changes --

    def apply(self, changes: Iterable[Node]) -> None:
        """Apply committed changes. A node that is already at the same or a later
        rev here (another commit came first) is left as it is."""
        for n in changes:
            cur = self.nodes.get(n.path)
            if cur is not None and cur.rev > n.rev:
                continue
            self._seq += 1
            self._touched[n.path] = self._seq
            if n.deleted:
                self._drop(n.path)
            else:
                self._put(replace(n, deleted=False))

    async def on_changed(self, path: str, rev: int) -> None:
        """Another worker committed ``path`` at ``rev``: read it again, or its
        subtree if this worker missed a rev in between."""
        if not self.loaded:
            return
        try:
            schema.split(path)
        except ValueError:
            return
        cur = self.nodes.get(path)
        have = cur.rev if cur is not None else 0
        if rev <= have:
            return
        try:
            if rev == have + 1:
                await self.reload_node(path)
            else:
                await self.reload(path)
                logger.info(
                    "settings: %s went from rev %d to %d here; reloaded its subtree",
                    path,
                    have,
                    rev,
                )
        except Exception:
            logger.exception("settings: couldn't reload %s", path)

    async def checksum_matches(self) -> bool:
        if self.shared_connection:
            return True
        async with self.engine.connect() as conn:
            count, total = (
                await conn.execute(
                    sa.select(
                        sa.func.count(),
                        sa.func.coalesce(sa.func.sum(STATE_NODE.c.rev), 0),
                    )
                )
            ).one()
        return int(count) == len(self.nodes) and int(total) == sum(
            n.rev for n in self.nodes.values()
        )

    # -- the libcvc tree --

    def _mirror(self, n: Node) -> None:
        tree = self.tree
        if tree is None or n.path.split(".", 1)[0] in _TREE_RESERVED:
            return
        try:
            if n.secret:
                tree.set(n.path + ".set", "true" if n.secret_set else "false")
            else:
                tree.set(n.path, n.value if n.value is not None else "")
        except Exception:
            logger.exception("settings: couldn't mirror %s into the state tree", n.path)

    def _mirror_gone(self, n: Node) -> None:
        # pycvc's Host has no delete yet (LIBCVC_INTEGRATION L2): empty it.
        if self.tree is None:
            return
        self._mirror(replace(n, value=None, secret_set=False))

    def mirror_all(self) -> None:
        for n in list(self.nodes.values()):
            self._mirror(n)


def _coerce(v, kind, default):
    if v is None:
        return default
    try:
        return kind(v)
    except (TypeError, ValueError, ArithmeticError):
        return default


# -- finding a session's store ---------------------------------------------------------

_stores: "weakref.WeakKeyDictionary[Any, Store]" = weakref.WeakKeyDictionary()


def _sync_engine(engine):
    return getattr(engine, "sync_engine", engine)


def _engine_of(session):
    bind = getattr(session, "bind", None)
    if bind is None:
        bind = session.sync_session.get_bind()
    return bind


def store(engine) -> Store:
    """The store for ``engine`` (an AsyncEngine), made on first use, unloaded."""
    key = _sync_engine(engine)
    s = _stores.get(key)
    if s is None:
        s = _stores[key] = Store(engine)
    elif s._engine() is None:  # a new AsyncEngine over the same engine
        s._engine = weakref.ref(engine)
    return s


def store_of(session) -> Store:
    return store(_engine_of(session))


async def loaded(session_or_engine) -> Store:
    """The store for a session's (or an engine's) database, loaded. A first load
    for a session reads through it."""
    if hasattr(session_or_engine, "sync_session"):
        return await store_of(session_or_engine).ensure_loaded(session_or_engine)
    return await store(session_or_engine).ensure_loaded()


def _database(engine) -> Optional[str]:
    """A key naming ``engine``'s database, or None for an in-memory SQLite one
    (each engine has its own)."""
    url = _sync_engine(engine).url
    if url.get_backend_name() == "sqlite" and (
        not url.database or url.database == ":memory:" or "mode=memory" in str(url)
    ):
        return None
    return url.render_as_string(hide_password=True)


def _peers(s: Store) -> List[Store]:
    """The other stores in this process on ``s``'s database."""
    db = _database(s.engine)
    if db is None:
        return []
    out = []
    for o in list(_stores.values()):
        other = o._engine()
        if o is not s and other is not None and _database(other) == db:
            out.append(o)
    return out


def forget(engine) -> None:
    """Drop what every store on ``engine``'s database holds (its tables were
    dropped): the next read loads them again."""
    db = _database(engine)
    for k, s in list(_stores.items()):
        other = s._engine()
        if other is None:
            continue
        if _sync_engine(other) is _sync_engine(engine) or (
            db is not None and _database(other) == db
        ):
            s.nodes.clear()
            s._under.clear()
            s._kids.clear()
            s._touched.clear()
            s.loaded = False


# -- a session's uncommitted changes -----------------------------------------------------


def _pending(session, s: Store) -> Dict[str, Node]:
    return session.info.setdefault(_PENDING, {}).setdefault(s, {})


def _pending_view(session, s: Store) -> Dict[str, Node]:
    return session.info.get(_PENDING, {}).get(s, {})


def view(session, s: Store, path: str) -> Optional[Node]:
    """The node at ``path`` as ``session`` sees it: its own writes first."""
    pend = _pending_view(session, s)
    if path in pend:
        n = pend[path]
        return None if n.deleted else n
    return s.nodes.get(path)


def _private_retention_users(session, s: Store) -> List[int]:
    """The users with a private retention policy (moved under ``users.<id>``)."""
    out = []
    for uid in children(session, s, schema.USERS):
        p = ".".join([schema.USERS, uid, schema.PRIVATE_RETENTION])
        if uid.isdigit() and exists(session, s, p):
            out.append(int(uid))
    return out


def legacy_exists(session, s: Store, path: str) -> bool:
    """``exists``, where ``retention.content.private`` (and its parents) is in the
    tree while any user's policy is, as its rows were before LC2 moved them."""
    if exists(session, s, path):
        return True
    if schema.under(schema.PRIVATE_RETENTION, path):
        return bool(_private_retention_users(session, s))
    return False


def exists(session, s: Store, path: str) -> bool:
    """Whether ``path`` is in the tree, as ``session`` sees it."""
    pend = _pending_view(session, s)
    if not pend:
        return s.exists(path)
    if view(session, s, path) is not None:
        return True
    if any(
        not n.deleted and schema.under(p, path) for p, n in pend.items() if p != path
    ):
        return True
    gone = {p for p, n in pend.items() if n.deleted}
    if not gone:
        return s.exists(path)
    return any(p not in gone for p in s.nodes if schema.under(p, path))


def children(session, s: Store, path: str) -> List[str]:
    """The names under ``path``, as ``session`` sees them."""
    names = set(s.children(path))
    pend = _pending_view(session, s)
    if pend:
        depth = len(path.split(".")) if path else 0
        for p, n in pend.items():
            if not n.deleted and schema.under(p, path) and p != path:
                names.add(p.split(".")[depth])
        names = {c for c in names if exists(session, s, _child(path, c))}
    return sorted(names)


def _child(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


@event.listens_for(_OrmSession, "after_commit")
def _after_commit(sync_session) -> None:
    pending = sync_session.info.pop(_PENDING, None)
    if not pending:
        return
    events: List[Tuple[str, int]] = []
    for s, changes in pending.items():
        nodes = list(changes.values())
        s.apply(nodes)
        for peer in _peers(s):
            if peer.loaded:
                peer.apply(nodes)
        events += [(n.path, n.rev) for n in nodes]
    _announce(events)


@event.listens_for(_OrmSession, "after_rollback")
def _after_rollback(sync_session) -> None:
    sync_session.info.pop(_PENDING, None)


@event.listens_for(_OrmSession, "after_soft_rollback")
def _after_soft_rollback(sync_session, previous_transaction) -> None:
    sync_session.info.pop(_PENDING, None)


# -- the bus -------------------------------------------------------------------------

_announcements: Set[asyncio.Task] = set()


def _announce(events: List[Tuple[str, int]]) -> None:
    if not events:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_publish(events))
    _announcements.add(task)
    task.add_done_callback(_announcements.discard)


async def _publish(events: List[Tuple[str, int]]) -> None:
    from txwtf.core.events import (
        EventCategory,
        EventType,
        TxEvent,
        get_event_bus,
    )

    try:
        bus = get_event_bus()
    except RuntimeError:
        return  # no bus (a test, a CLI): other workers catch up by reconciling
    for path, rev in events:
        try:
            await bus.publish(
                TxEvent(
                    event_type=EventType.SYSTEM_SETTING_CHANGED,
                    category=EventCategory.SYSTEM,
                    channel=CHANNEL,
                    data={"path": path, "rev": rev},
                )
            )
        except Exception as e:
            logger.warning(
                "settings: couldn't announce %s (%s); other workers will reconcile",
                path,
                type(e).__name__,
            )
            return


async def listen(s: Store, bus=None) -> None:
    """Apply other workers' changes to ``s`` as they're announced on the bus."""
    from txwtf.core.events import get_event_bus

    bus = bus or get_event_bus()

    async def on_event(ev) -> None:
        data = ev.data or {}
        path, rev = data.get("path"), data.get("rev")
        if isinstance(path, str) and isinstance(rev, int):
            await s.on_changed(path, rev)

    s._subscription = (bus, await bus.subscribe(CHANNEL, on_event))


async def _reconcile(s: Store) -> None:
    if s.shared_connection:
        return
    tick = 0
    while True:
        await asyncio.sleep(RECONCILE_SECONDS)
        tick += 1
        try:
            if tick % FULL_RELOAD_TICKS == 0 or not await s.checksum_matches():
                await s.load()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("settings: reconcile failed (%s)", type(e).__name__)


async def start(
    engine, *, bus=None, tree=None, reconcile: bool = True, listen_bus: bool = True
) -> Store:
    """Load ``engine``'s settings, mirror them into the state tree (``tree``, by
    default ``txwtf.cvc.tree()``), listen on the bus (``listen_bus``; or call
    ``listen`` once the bus is up), and reconcile periodically. The backend's
    start calls it."""
    s = store(engine)
    s.loaded = False
    await s.ensure_loaded()
    if tree is None:
        try:
            from txwtf import cvc

            tree = cvc.tree()
        except ImportError as e:
            logger.warning("settings: no state tree to mirror into (%s)", e)
    s.tree = tree
    s.mirror_all()
    if listen_bus:
        try:
            await listen(s, bus)
        except RuntimeError:
            logger.info("settings: no event bus; workers converge by reconciling")
    if reconcile and RECONCILE_SECONDS > 0:
        s._reconciler = asyncio.get_running_loop().create_task(_reconcile(s))
    return s


async def stop(engine) -> None:
    s = _stores.get(_sync_engine(engine))
    if s is None:
        return
    if s._reconciler is not None:
        s._reconciler.cancel()
        try:
            await s._reconciler
        except (asyncio.CancelledError, Exception):
            pass
        s._reconciler = None
    if s._subscription is not None:
        bus, sub = s._subscription
        s._subscription = None
        try:
            await bus.unsubscribe(sub)
        except Exception:
            pass
    s.tree = None


# -- permissions -----------------------------------------------------------------------

ALL = None  # a principal that holds every code: root, an admin, or bootstrap


@dataclass
class Principal:
    user_id: Optional[int]
    codes: Optional[FrozenSet[str]]  # None: every code

    def holds(self, code: str) -> bool:
        return self.codes is None or code in self.codes


async def principal(session) -> Principal:
    """Who ``session`` acts for and the codes they hold, decided as
    ``txwtf.core.authorize_database_session`` decides them."""
    from txwtf.core import _get_groups, _get_users_permissions, _real_user_count
    from txwtf.core.model import User
    from sqlmodel import select

    if not hasattr(session, "__user_id") or getattr(session, "__user_id") is None:
        return Principal(None, frozenset())
    uid = getattr(session, "__user_id")
    if uid == 0:
        return Principal(0, ALL)
    user = (await session.exec(select(User).where(User.id == uid))).first()
    if user is not None and user.is_admin:
        return Principal(uid, ALL)
    if len(await _get_groups(session)) == 0 and await _real_user_count(session) == 0:
        return Principal(uid, ALL)
    names = set()
    for c in await _get_users_permissions(session, uid):
        try:
            names.add(PermissionCode(int(c)).name)
        except ValueError:
            pass
    return Principal(uid, frozenset(names))


# The old functions' codes (txwtf.core.codes), for each operation: the one that
# reaches any setting, then the AsOwner and AsGroup tiers.
_LEGACY_CODES = {
    "read": ("SettingRead", "SettingReadAsOwner", "SettingReadAsGroup"),
    "has": ("SettingHas", "SettingHasAsOwner", "SettingHasAsGroup"),
    "list": ("SettingList", "SettingListAsOwner", "SettingListAsGroup"),
    "write": ("SettingSet", "SettingsSetAsOwner", "SettingsSetAsGroup"),
}


@dataclass
class Grant:
    """What a caller's settings codes give it through the old functions."""

    full: bool = False  # any setting, secrets too
    owner: bool = False  # the ...AsOwner tier: its own settings and unowned ones
    group: bool = False  # the ...AsGroup tier: settings of users in groups it admins

    @property
    def any(self) -> bool:
        return self.full or self.owner or self.group


def legacy_grant(who: Principal, op: str) -> Grant:
    if who.codes is ALL:
        return Grant(full=True)
    full, owner, group = _LEGACY_CODES[op]
    return Grant(who.holds(full), who.holds(owner), who.holds(group))


def acl_governed(path: str) -> bool:
    """Whether ``path``'s access is state_acl's alone, through the old functions
    too: a user's own data (``users.<id>``), and the service's own keys."""
    return schema.user_of(path) is not None or path in schema.SERVICE_ONLY


def acl_allows(s: Store, who: Principal, path: str, op: str) -> bool:
    """state_acl's answer (``settings_schema.acl_allows``) for ``who``."""
    return schema.acl_allows(
        s.acl,
        path,
        op,
        user_id=who.user_id,
        codes=None if who.codes is ALL else who.codes,
    )


async def _tier_allows(session, who: Principal, g: Grant, owner: Optional[int]) -> bool:
    from txwtf.core import _is_user_group_admin_of

    if g.owner and owner == who.user_id:
        return True
    if g.group and owner is not None:
        return await _is_user_group_admin_of(session, who.user_id, owner)
    return False


async def can_read(session, path: str, s: Optional[Store] = None) -> bool:
    """Whether ``session``'s caller may read ``path`` by state_acl: what the
    tree route, and LC3's publishing, show them."""
    s = s or await loaded(session)
    return acl_allows(s, await principal(session), path, "read")


async def can_write(session, path: str, s: Optional[Store] = None) -> bool:
    s = s or await loaded(session)
    return acl_allows(s, await principal(session), path, "write")


def _denied() -> PermissionError:
    return PermissionError(ErrorCode.AccessDenied, "No permission to read this setting")


def _legacy_entitled(s: Store, who: Principal, path: str, op: str) -> bool:
    """The old functions' up-front check: any of the operation's settings codes,
    or state_acl's leave for a path it governs. (The walk then decides the path
    itself.)"""
    if legacy_grant(who, op).any:
        return True
    return acl_governed(path) and acl_allows(s, who, path, op)


async def _walk(session, s: Store, who: Principal, path: str, op: str):
    """The old per-segment check, from the root down to ``path``. A full grant
    reads each node; the owner and group tiers read one that's the caller's own
    (or a group member's), or unowned and not secret. Where state_acl governs a
    node (``acl_governed``), it decides. Raises SettingDoesntExist at the first
    segment that isn't there and PermissionError at one the caller may not
    read, in that order, as the old check did."""
    g = legacy_grant(who, op)
    for p in schema.prefixes(path):
        n = view(session, s, p)
        if n is None and not legacy_exists(session, s, p):
            raise SettingsError(ErrorCode.SettingDoesntExist, p)
        if acl_governed(p):
            if not acl_allows(s, who, p, op):
                raise _denied()
            continue
        if g.full:
            continue
        if not g.any:
            raise _denied()
        owner = n.owner_id if n is not None else None
        if owner is None:
            segs = p.split(".")
            if schema.is_secret_var(segs[-1], segs[:-1]) or (
                n is not None and n.secret
            ):
                raise _denied()
        elif not await _tier_allows(session, who, g, owner):
            raise _denied()


def _modify_denied() -> PermissionError:
    return PermissionError(
        ErrorCode.AccessDenied, "No permission to modify this setting"
    )


async def _check_write(session, s: Store, who: Principal, path: str) -> Grant:
    """The old write check: SettingSet writes anything; the owner and group tiers
    make new settings (theirs) and change their own (or a group member's).
    They never write a secret now, new or not. state_acl decides the paths it
    governs."""
    if acl_governed(path):
        if acl_allows(s, who, path, "write"):
            return Grant(full=True)
        raise _modify_denied()
    g = legacy_grant(who, "write")
    if not g.any:
        raise PermissionError(ErrorCode.AccessDenied, "No permission to set settings")
    if g.full:
        return g
    if schema.is_secret(path):
        raise _modify_denied()
    n = view(session, s, path)
    if n is None and not exists(session, s, path):
        return g  # a new node, which will be the caller's
    owner = n.owner_id if n is not None else None
    if owner is not None and await _tier_allows(session, who, g, owner):
        return g
    raise _modify_denied()


# -- writing ---------------------------------------------------------------------------

_KEEP = object()


async def _upsert(session, row: Dict[str, Any]) -> Tuple[int, Optional[int]]:
    """Insert or update ``row`` in the caller's transaction; returns its new rev
    and its owner (an existing row keeps its own)."""
    t = STATE_NODE
    dialect = session.get_bind().dialect.name
    if dialect in ("postgresql", "sqlite"):
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        ins = insert(t).values(**row, rev=1)
        set_ = {
            "value": ins.excluded.value,
            "type": ins.excluded.type,
            "secret": ins.excluded.secret,
            "rev": t.c.rev + 1,
            "modified_time": ins.excluded.modified_time,
            "modified_by": ins.excluded.modified_by,
        }
        stmt = ins.on_conflict_do_update(index_elements=["path"], set_=set_).returning(
            t.c.rev, t.c.owner_id
        )
        rev, owner = (await session.execute(stmt)).one()
        return int(rev), owner
    res = await session.execute(
        t.update()
        .where(t.c.path == row["path"])
        .values(
            value=row["value"],
            type=row["type"],
            secret=row["secret"],
            rev=t.c.rev + 1,
            modified_time=row["modified_time"],
            modified_by=row["modified_by"],
        )
    )
    if res.rowcount:
        rev, owner = (
            await session.execute(
                sa.select(t.c.rev, t.c.owner_id).where(t.c.path == row["path"])
            )
        ).one()
        return int(rev), owner
    await session.execute(t.insert().values(**row, rev=1))
    return 1, row["owner_id"]


def _failure(e: Exception) -> str:
    orig = getattr(e, "orig", None)
    return type(e).__name__ + (f", {type(orig).__name__}" if orig else "")


def _write_failed(path: str, failure: str) -> SettingsError:
    """A database error, re-raised outside its handler: SQLAlchemy's quotes the
    statement's parameters, and a secret's value is one of them."""
    return SettingsError(
        ErrorCode.InvalidInput, f"{path}: the database refused the write ({failure})"
    )


def _session_user(session) -> Optional[int]:
    return getattr(session, "__user_id", None)


async def write(
    session,
    path: str,
    value: Any,
    *,
    type: Optional[str] = None,
    secret: Optional[bool] = None,
    owner_id: Any = _KEEP,
    legacy: Optional[str] = None,
    commit: bool = False,
    s: Optional[Store] = None,
) -> Node:
    """Write ``value`` at ``path`` in ``session``'s transaction. No permission
    check: callers check (``can_write``) or are the system. The type is ``type``,
    else the node's own if it has one other than str, else the known spec's.
    Raises SettingsError (InvalidInput) for a value that isn't that type."""
    schema.split(path)
    s = s or await loaded(session)
    spec = schema.spec_for(path)
    cur = view(session, s, path)
    t = type or (spec.type if spec.type != "str" else (cur.type if cur else "str"))
    try:
        if t == spec.type:
            text = schema.encode(
                t,
                value,
                spec.legacy if legacy is None else legacy,
                words=spec.words,
                nullable=spec.nullable,
            )
        else:
            text = schema.encode(t, value, legacy or schema.LEGACY_TEXT)
    except schema.ValueError_ as e:
        raise SettingsError(ErrorCode.InvalidInput, f"{path}: {e}") from None
    is_secret = (
        bool(secret)
        if secret is not None
        else (spec.secret or (cur.secret if cur else False))
    )
    owner = (cur.owner_id if cur else None) if owner_id is _KEEP else owner_id
    if (
        cur is not None
        and cur.type == t
        and cur.secret == is_secret
        and cur.owner_id == owner
        and not is_secret
        and cur.value == text
    ):
        return cur  # unchanged: no write, as before
    now = datetime.now(timezone.utc)
    row = {
        "path": path,
        "value": text,
        "type": t,
        "secret": is_secret,
        "owner_id": owner,
        "modified_time": now,
        "modified_by": _session_user(session),
    }
    # A node's owner is set when it's made: an existing row (even one this worker
    # hasn't seen yet) keeps its own.
    failure = None
    try:
        rev, owner = await _upsert(session, row)
    except sa.exc.StatementError as e:
        failure = _failure(e)
    if failure is not None:
        raise _write_failed(path, failure)
    node = Node(
        path=path,
        value=None if is_secret else text,
        type=t,
        secret=is_secret,
        owner_id=owner,
        rev=rev,
        modified_time=now,
        modified_by=row["modified_by"],
        secret_set=bool(is_secret and text),
    )
    _pending(session, s)[path] = node
    if commit:
        await session.commit()
    return node


async def delete(session, path: str, *, commit: bool = False) -> bool:
    """Delete the node at ``path`` (not its children) in ``session``'s transaction;
    returns whether there was one."""
    s = await loaded(session)
    cur = view(session, s, path)
    stmt = STATE_NODE.delete().where(STATE_NODE.c.path == path)
    failure = rev = None
    try:
        if session.get_bind().dialect.name in ("postgresql", "sqlite"):
            rev = (await session.execute(stmt.returning(STATE_NODE.c.rev))).scalar()
        elif (await session.execute(stmt)).rowcount:
            rev = cur.rev if cur else 0
    except sa.exc.StatementError as e:
        failure = _failure(e)
    if failure is not None:
        raise _write_failed(path, failure)
    if rev is None:
        return False
    _pending(session, s)[path] = Node(
        path=path, value=None, rev=int(rev or 0) + 1, deleted=True
    )
    if commit:
        await session.commit()
    return True


# -- reading, for new code -----------------------------------------------------------------


async def get(session, path: str, default: Any = None) -> Any:
    """The typed value at ``path`` as ``session`` sees it, or ``default``. A
    secret reads as ``default``: use ``get_secret``. No permission check."""
    s = await loaded(session)
    n = view(session, s, path)
    if n is None or n.value is None:
        return default
    return n.typed()


async def get_bool(session, path: str, default: bool = False) -> bool:
    v = await get(session, path)
    if v is None:
        return default
    try:
        return schema.parse_bool(v)
    except ValueError:
        return default


async def get_int(session, path: str, default: int = 0) -> int:
    return _coerce(await get(session, path), int, default)


async def get_float(session, path: str, default: float = 0.0) -> float:
    return _coerce(await get(session, path), float, default)


async def get_str(session, path: str, default: Optional[str] = None) -> Optional[str]:
    s = await loaded(session)
    n = view(session, s, path)
    return default if n is None or n.value is None else n.value


async def get_secret(
    session, path: str, default: Optional[str] = None
) -> Optional[str]:
    """A secret's value, read from ``state_node`` in ``session`` (it sees its own
    uncommitted write). The only way to a secret; it is never in the tree."""
    row = (
        await session.execute(
            sa.select(STATE_NODE.c.value).where(STATE_NODE.c.path == path)
        )
    ).first()
    if row is None or row.value is None:
        return default
    return row.value


async def tree_dump(session, prefix: str = "") -> Dict[str, Any]:
    """The subtree at ``prefix`` (see ``Store.dump``); no secret's value."""
    s = await loaded(session)
    return s.dump(prefix)


# -- the shims' behaviour ----------------------------------------------------------------


@dataclass
class SettingRecord:
    """What ``get_setting_record`` and ``set_setting`` return: a setting as the
    old row read. ``id`` is its path, so ``parent_id=record.id`` still names it."""

    path: str
    val: Optional[str]
    user_id: Optional[int] = None
    rev: int = 0
    type: str = "str"
    secret: bool = False
    modified_time: Optional[datetime] = None
    stored: bool = True  # False for a default no row holds

    @property
    def id(self) -> str:
        return self.path

    @property
    def var(self) -> str:
        return self.path.rpartition(".")[2]

    @property
    def parent_id(self) -> Optional[str]:
        return schema.parent(self.path) or None


async def legacy_text(session, n: Node) -> Optional[str]:
    """What a shim returns for node ``n``: its text in its setting's legacy
    spelling, a secret read from the table."""
    text = (await get_secret(session, n.path)) if n.secret else n.value
    spec = schema.spec_for(n.path)
    if n.type != spec.type:
        return text
    return schema.legacy_text(n.type, text, spec.legacy)


def _record(n: Optional[Node], path: str, val: Optional[str]) -> SettingRecord:
    if n is None:
        return SettingRecord(path=path, val=val)
    return SettingRecord(
        path=path,
        val=val,
        user_id=n.owner_id,
        rev=n.rev,
        type=n.type,
        secret=n.secret,
        modified_time=n.modified_time,
    )


async def legacy_get(
    session,
    path: str,
    *,
    shown: str,
    default: Any = None,
    create: bool = False,
    check: bool = True,
) -> SettingRecord:
    """``get_setting_record``: the record at ``path``. With ``check``, the
    caller's settings tiers apply as before. A missing setting raises
    SettingDoesntExist (named ``shown``), or with ``create`` is ``str(default)``,
    which is no longer written."""
    s = await loaded(session)
    if check:
        who = await principal(session)
        if not _legacy_entitled(s, who, path, "read"):
            raise PermissionError(
                ErrorCode.AccessDenied, "No permission to read settings"
            )
        try:
            await _walk(session, s, who, path, op="read")
        except SettingsError:
            if not create:
                raise SettingsError(ErrorCode.SettingDoesntExist, shown) from None
    n = view(session, s, path)
    if n is None:
        if legacy_exists(session, s, path):
            return _record(None, path, None)  # a parent: no value of its own
        if not create:
            raise SettingsError(ErrorCode.SettingDoesntExist, shown)
        rec = _record(None, path, str(default) if default is not None else None)
        rec.stored = False
        return rec
    return _record(n, path, await legacy_text(session, n))


async def legacy_value(session, path: str) -> Optional[str]:
    """``_fed_get``: the text at ``path`` in its legacy spelling, or None. No
    permission check, as before."""
    s = await loaded(session)
    n = view(session, s, path)
    if n is None:
        return None
    return await legacy_text(session, n)


async def legacy_set(
    session, path: str, value: Any, *, check: bool = True, commit: bool = True
) -> SettingRecord:
    """``set_setting``: write ``value`` at ``path`` as ``str(value)`` was written,
    typed by its spec. With ``check``, the caller's settings tiers apply: a new
    node written under an owner or group tier is the caller's."""
    s = await loaded(session)
    owner: Any = _KEEP
    if check:
        who = await principal(session)
        g = await _check_write(session, s, who, path)
        if (
            not g.full
            and view(session, s, path) is None
            and not exists(session, s, path)
            and who.user_id
        ):
            owner = who.user_id
    # The text the old code would have stored, typed (or refused) from there.
    v = value if isinstance(value, str) else str(value)
    n = await write(session, path, v, owner_id=owner, s=s)
    if commit:
        await session.commit()
    return _record(n, path, await legacy_text(session, n))


async def legacy_has(session, path: str) -> bool:
    s = await loaded(session)
    who = await principal(session)
    if not _legacy_entitled(s, who, path, "has"):
        raise PermissionError(ErrorCode.AccessDenied, "No permission to check settings")
    try:
        await _walk(session, s, who, path, op="has")
    except (SettingsError, PermissionError):
        return False
    return True


async def legacy_list(session, path: str, *, shown: str) -> List[str]:
    """``list_setting``: the names under ``path`` the caller's tiers may see. A
    user's private retention policy, moved under ``users.<id>``, is listed under
    ``retention.content.private`` as ``u<id>``, as before."""
    s = await loaded(session)
    who = await principal(session)
    if not _legacy_entitled(s, who, path, "list"):
        raise PermissionError(ErrorCode.AccessDenied, "No permission to list settings")
    names: List[Tuple[str, str]] = [
        (c, _child(path, c)) for c in children(session, s, path)
    ]
    moved = _private_retention_users(session, s)
    if path == schema.PRIVATE_RETENTION:
        for uid in moved:
            p = ".".join([schema.USERS, str(uid), schema.PRIVATE_RETENTION])
            names.append((schema.private_retention_alias(uid), p))
    elif moved and schema.under(schema.PRIVATE_RETENTION, path):
        # A parent of it: the next segment down is in the tree.
        name = schema.PRIVATE_RETENTION.split(".")[len(path.split(".")) if path else 0]
        if name not in {n for n, _ in names}:
            names.append((name, _child(path, name)))
    if not names and not legacy_exists(session, s, path):
        raise SettingsError(ErrorCode.SettingDoesntExist, shown)
    out = []
    g = legacy_grant(who, "list")
    for name, p in names:
        if acl_governed(p):
            if acl_allows(s, who, p, "list"):
                out.append(name)
            continue
        if g.full:
            out.append(name)
            continue
        if not g.any:
            continue
        n = view(session, s, p)
        owner = n.owner_id if n is not None else None
        if owner is None:
            segs = p.split(".")
            if not (schema.is_secret_var(segs[-1], segs[:-1]) or (n and n.secret)):
                out.append(name)
        elif await _tier_allows(session, who, g, owner):
            out.append(name)
    return out


# -- preferences -----------------------------------------------------------------------


@dataclass
class PreferenceRecord:
    """What ``set_user_preference`` returns, as the old row read."""

    user_id: int
    key: str
    value: Optional[str]
    modified_time: Optional[datetime] = None

    @property
    def created_time(self) -> Optional[datetime]:
        return self.modified_time


async def _pref_value(session, n: Node) -> Optional[str]:
    # A preference named like a secret (an API key, say) is one.
    return (await get_secret(session, n.path)) if n.secret else n.value


async def get_preference(session, user_id: int, key: str, default=None):
    s = await loaded(session)
    n = view(session, s, schema.pref_path(user_id, key))
    return default if n is None else await _pref_value(session, n)


async def set_preference(
    session, user_id: int, key: str, value, *, commit: bool = True
) -> PreferenceRecord:
    path = schema.pref_path(user_id, key)
    v = value if value is None or isinstance(value, str) else str(value)
    n = await write(session, path, v, type="str", owner_id=int(user_id))
    if commit:
        await session.commit()
    return PreferenceRecord(int(user_id), key, v, n.modified_time)


async def delete_preference(session, user_id: int, key: str, *, commit=True) -> bool:
    gone = await delete(session, schema.pref_path(user_id, key))
    if gone and commit:
        await session.commit()
    return gone


async def all_preferences(session, user_id: int) -> Dict[str, Optional[str]]:
    s = await loaded(session)
    base = f"{schema.USERS}.{int(user_id)}.{schema.PREFS}"
    out = {}
    for seg in children(session, s, base):
        n = view(session, s, _child(base, seg))
        if n is not None:
            out[schema.pref_key(seg)] = await _pref_value(session, n)
    return out


# -- startup ---------------------------------------------------------------------------


def prepare(conn) -> None:
    """Make state_node ready on a sync connection, in its transaction (``init_db``
    runs it after creating tables): import the old tables if state_node is empty
    and they have rows, and write state_acl's first rows if it has none."""
    from txwtf.core import settings_import

    if settings_import.state_node_empty(conn) and settings_import.legacy_rows(conn):
        report = settings_import.import_legacy(conn)
        logger.warning(
            "settings: state_node was empty and the old settings tables weren't; "
            "imported them (LC2's migration hadn't run): %s",
            report.summary(),
        )
    else:
        settings_import.ensure_acl(conn)
