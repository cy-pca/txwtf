"""
TX.WTF's settings on the state tree, kept in the database (LC2).

docs/roadmap/LIBCVC_INTEGRATION.md section 3. ``state_node`` is the truth; this
module holds it in memory as a tree, typed, and writes through to it.

- **Reads** come from memory: no SELECT and no COMMIT. ``get``, ``get_int``,
  ``get_bool`` and the rest parse by each node's ``type``. A session sees its
  own writes before it commits them.
- **Writes** are validated (``settings_schema.encode``) and written to
  ``state_node`` in the caller's transaction with ``rev + 1``. What a write
  does is decided from the table's row, read under a lock, not from the tree,
  which may be behind another worker's write. A delete leaves a tombstone, so a
  path's rev only goes up. A session's writes are pending per transaction (a
  savepoint's rollback drops its own). When it commits,
  they apply to the tree and a ``{path, rev}`` event (``system.setting_changed``)
  goes on the bus as ``internal.settings.changed``, which no WebSocket reaches, so every
  other worker reads the node again. A worker that sees a rev it skipped
  reloads that subtree, and every worker checks the table's revision sum
  every ``RECONCILE_SECONDS`` and reloads it when it differs, which catches an
  event the bus lost.
- **A restore** under a running backend takes revs back. A read of the table
  on the store's own connection then takes a row whose rev went down, unless
  the path changed here after the read began (``Store._merge``), so the next
  reconcile serves the restored table. Until then a write to such a path, at
  the restored rev + 1, is skipped here as older. Stop the backend around a
  restore all the same: it would read and write a half-restored database.
- **At start** (``start``), the whole table is loaded, the tree is mirrored
  into ``txwtf.cvc.tree()``, and the worker listens on the bus.
- **A read that misses** asks the table if it's of a secret, or an internal
  read with no default of a setting TX.WTF knows (``_read_through``): code that
  finds no signing key or guests group makes one. Other reads with a default
  take the tree's answer, as the per-request ones do.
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
_PRINCIPALS = "txwtf.settings.principals"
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
    if r.type == schema.GONE:  # a deleted setting's tombstone
        return Node(r.path, None, schema.GONE, rev=int(r.rev or 0), deleted=True)
    # A path named like a secret is one, even if its row wasn't flagged.
    secret = bool(r.secret) or schema.is_secret(r.path)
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
        self.gone: Dict[str, int] = {}  # a deleted path -> its tombstone's rev
        # path -> how many nodes are at or below it; a path with a count is in the
        # tree, with or without a node of its own (its children's parent).
        self._under: Dict[str, int] = {}
        self._kids: Dict[str, Set[str]] = {}
        self.acl: List[Tuple[str, Optional[str], Optional[str]]] = []
        self.loaded = False
        self.tree = None  # txwtf.cvc's tree, once mirrored (start)
        # One more for every change to a path here (a commit applied, a read
        # taken); _touched maps each path to the count at its last change.
        self._seq = 0
        self._touched: Dict[str, int] = {}
        # One more for every forget(): a read begun before one takes nothing.
        self._generation = 0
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
        self.gone.pop(node.path, None)
        if old is None:
            self._link(node.path)
        self._mirror(node)

    def _drop(self, path: str, rev: Optional[int] = None) -> None:
        """Take ``path`` out; with ``rev``, remember its tombstone."""
        old = self.nodes.pop(path, None)
        if rev is None:
            self.gone.pop(path, None)
        else:
            self.gone[path] = rev
        if old is not None:
            self._unlink(path)
            self._mirror_gone(old)

    def rev(self, path: str) -> int:
        """The rev this store holds for ``path``: its node's or its tombstone's."""
        n = self.nodes.get(path)
        return n.rev if n is not None else self.gone.get(path, 0)

    def _touch(self, path: str) -> None:
        self._seq += 1
        self._touched[path] = self._seq

    def _merge(self, n: Node, since: Optional[int] = None) -> None:
        """Take ``n``, a row read from the table, unless this store holds a later
        rev of its path that the read may not have seen.

        ``since`` is the ``_seq`` when the read began, for a read on the store's
        own connection. All the store holds of a path it hasn't changed since came
        from the table before that read began, so a lower rev means the table went
        back (a restore), and the row is taken: held on to, the old value would
        stay, and every later write's rev + 1 would be skipped as older. A path
        changed since (``_kept``: a commit applied, another read taken) keeps a
        later rev. Without ``since`` (a read in a caller's transaction, which may
        have begun before what the store holds), a later rev always stays.

        So the store's own connection must be the primary's: a replica's lagging
        revs would be taken for a restore. It is: the backend starts the store
        on ``TXWTF_API_DB_URL``'s engine, and only that store reconciles and
        hears the bus. A session on a replica (``db.get_read_session``,
        ``TXWTF_API_READ_DATABASE_URL``; nothing in txwtf uses one yet) gets a
        store of its own that reads only through sessions."""
        if n.rev < self.rev(n.path) and (since is None or self._kept(n.path, since)):
            return
        if n.deleted:
            if n.path in self.nodes or self.gone.get(n.path) != n.rev:
                self._drop(n.path, n.rev)
                self._touch(n.path)
        elif self.nodes.get(n.path) != n:
            self._put(n)
            self._touch(n.path)

    def _unseen(self, path: str, since: Optional[int]) -> None:
        """A read didn't find ``path``: drop it, unless it changed here after
        ``since`` (the read began before that change)."""
        if (path in self.nodes or path in self.gone) and not self._kept(path, since):
            self._drop(path)
            self._touch(path)

    def _replace_all(
        self, nodes: Iterable[Node], since: Optional[int], own_read: bool
    ) -> None:
        """Make the store ``nodes``, a read of the whole table that began at
        ``since`` (``_merge``, ``_unseen``); ``own_read`` if it was on the store's
        own connection."""
        fresh = {n.path: n for n in nodes}
        for path in list(self.nodes) + list(self.gone):
            if path not in fresh:
                self._unseen(path, since)
        for n in fresh.values():
            self._merge(n, since if own_read else None)

    def _kept(self, path: str, since: Optional[int]) -> bool:
        """Whether ``path`` changed here after ``since``."""
        return since is not None and self._touched.get(path, -1) > since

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
        # Again if a forget() overtook the load, which then took nothing.
        while not self.loaded:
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

    async def load(self, session=None) -> bool:
        """Read the whole table (a few hundred rows) into memory, through
        ``session`` if given. False, taking nothing, if ``forget`` ran while it
        read: the rows may be the dropped tables', at revs the new ones' writes
        would never outrank."""
        gen, since = self._generation, self._seq
        nodes, acl = await self._read_table(session)
        if gen != self._generation:
            return False
        self.acl = acl or list(schema.default_acl())
        self._replace_all(nodes, since, own_read=session is None)
        self.loaded = True
        return True

    async def reload_node(self, path: str) -> None:
        """Read the node at ``path`` again (unless ``forget`` runs meanwhile)."""
        if self.shared_connection:
            return
        gen, since = self._generation, self._seq
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(_select_nodes().where(STATE_NODE.c.path == path))
            ).first()
        if gen != self._generation:
            return
        if row is None:
            self._unseen(path, since)
        else:
            self._merge(_node_from_row(row), since)

    async def reload(self, prefix: str = "") -> None:
        """Read ``prefix``'s subtree (the whole table for "") again (unless
        ``forget`` runs meanwhile)."""
        if self.shared_connection:
            return
        if not prefix:
            await self.load()
            return
        gen, since = self._generation, self._seq
        q = _select_nodes().where(
            sa.or_(
                STATE_NODE.c.path == prefix,
                STATE_NODE.c.path.startswith(prefix + ".", autoescape=True),
            )
        )
        async with self.engine.connect() as conn:
            rows = (await conn.execute(q)).all()
        if gen != self._generation:
            return
        fresh = {r.path: _node_from_row(r) for r in rows}
        local = [
            p for p in list(self.nodes) + list(self.gone) if schema.under(p, prefix)
        ]
        for path in local:
            if path not in fresh:
                self._unseen(path, since)
        for n in fresh.values():
            self._merge(n, since)

    # -- changes --

    def apply(self, changes: Iterable[Node]) -> None:
        """Apply committed changes. A node that is already at the same or a later
        rev here (another commit came first) is left as it is."""
        for n in changes:
            if self.rev(n.path) > n.rev:
                continue
            self._touch(n.path)
            if n.deleted:
                self._drop(n.path, n.rev)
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
        have = self.rev(path)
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
        held = sum(n.rev for n in self.nodes.values()) + sum(self.gone.values())
        return int(count) == len(self.nodes) + len(self.gone) and int(total) == held

    # -- the libcvc tree --

    def _mirror(self, n: Node) -> None:
        tree = self.tree
        root = n.path.split(".", 1)[0]
        # Users' own data stays out until LC3 scopes reads (host.read_scope).
        if tree is None or root in _TREE_RESERVED or root == schema.USERS:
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
    dropped): the next read loads them again. A load or reload reading when
    this runs (the reconciler's, a bus event's) takes nothing when it returns."""
    db = _database(engine)
    for k, s in list(_stores.items()):
        other = s._engine()
        if other is None:
            continue
        if _sync_engine(other) is _sync_engine(engine) or (
            db is not None and _database(other) == db
        ):
            s.nodes.clear()
            s.gone.clear()
            s._under.clear()
            s._kids.clear()
            s._touched.clear()
            s._generation += 1
            s.loaded = False


# -- a session's uncommitted changes -----------------------------------------------------


def _txn(session):
    """The innermost transaction ``session`` is in: a write belongs to it."""
    ss = session.sync_session
    return ss.get_nested_transaction() or ss.get_transaction()


def _pending(session, s: Store) -> Dict[str, List[Tuple[Node, Any, bool]]]:
    """A session's uncommitted changes to ``s``: each path's writes, in order, with
    the transaction each was made in and whether it changed the row."""
    return session.info.setdefault(_PENDING, {}).setdefault(s, {})


def _note_pending(session, s: Store, node: Node, changed: bool) -> None:
    _pending(session, s).setdefault(node.path, []).append(
        (node, _txn(session), changed)
    )


def _pending_view(session, s: Store) -> Dict[str, Node]:
    stacks = session.info.get(_PENDING, {}).get(s, {})
    return {p: st[-1][0] for p, st in stacks.items() if st}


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
    for s, stacks in pending.items():
        nodes = [st[-1][0] for st in stacks.values() if st]
        s.apply(nodes)
        for peer in _peers(s):
            if peer.loaded:
                peer.apply(nodes)
        events += [
            (st[-1][0].path, st[-1][0].rev)
            for st in stacks.values()
            if st and any(changed for _, _, changed in st)
        ]
    _announce(events)


def _within(txn, ancestor) -> bool:
    while txn is not None:
        if txn is ancestor:
            return True
        txn = txn.parent
    return False


@event.listens_for(_OrmSession, "after_soft_rollback")
def _after_soft_rollback(sync_session, previous_transaction) -> None:
    """A rollback drops the changes made in the transaction it ended: a savepoint's
    own, or, for the whole transaction, all of them."""
    pending = sync_session.info.get(_PENDING)
    if not pending:
        return
    if not previous_transaction.nested:
        sync_session.info.pop(_PENDING, None)
        return
    for stacks in pending.values():
        for path in list(stacks):
            kept = [e for e in stacks[path] if not _within(e[1], previous_transaction)]
            if kept:
                stacks[path] = kept
            else:
                del stacks[path]


@event.listens_for(_OrmSession, "after_transaction_end")
def _after_transaction_end(sync_session, transaction) -> None:
    """The session's transaction is over, however it ended (a close, too): nothing
    of it is pending any more, and its caller's permissions may since change."""
    if transaction.parent is None:
        sync_session.info.pop(_PENDING, None)
        sync_session.info.pop(_PRINCIPALS, None)


@event.listens_for(_OrmSession, "after_flush")
def _after_flush(sync_session, flush_context) -> None:
    """A flushed change to users, groups or their permissions: ask again."""
    if _PRINCIPALS not in sync_session.info:
        return
    from txwtf.core.model import Group, GroupAssociation, GroupPermission, User

    kinds = (User, Group, GroupAssociation, GroupPermission)
    changed = (
        list(sync_session.new) + list(sync_session.dirty) + list(sync_session.deleted)
    )
    if any(isinstance(o, kinds) for o in changed):
        sync_session.info.pop(_PRINCIPALS, None)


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
    if not hasattr(session, "__user_id") or getattr(session, "__user_id") is None:
        return Principal(None, frozenset())
    uid = getattr(session, "__user_id")
    if uid == 0:
        return Principal(0, ALL)
    # Asked once a transaction (password_check alone asks nine times), and again
    # after the session changes a user, group or permission.
    cache = session.info.setdefault(_PRINCIPALS, {})
    if uid in cache:
        return cache[uid]
    who = await _principal(session, uid)
    cache[uid] = who
    return who


async def _principal(session, uid: int) -> Principal:
    from txwtf.core import _get_groups, _get_users_permissions, _real_user_count
    from txwtf.core.model import User
    from sqlmodel import select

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


async def _check_write(session, s: Store, who: Principal, path: str, row) -> Grant:
    """The old write check, against ``row``: the table's row for ``path``, read
    under a lock (``_locked_row``), not the tree, which may be behind.

    SettingSet writes anything. The owner and group tiers change their own
    settings (or a group member's), and make new ones (theirs), but not a
    setting TX.WTF knows, which it reads as the system's, nor a secret.
    state_acl decides the paths it governs.
    """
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
    live = _live(row)
    if live is None:
        if schema.is_known(path) or exists(session, s, path):
            raise _modify_denied()  # the system's, or a parent of others
        return g  # a new setting, which will be the caller's
    if live.owner_id is not None and await _tier_allows(session, who, g, live.owner_id):
        return g
    raise _modify_denied()


# -- writing ---------------------------------------------------------------------------

_KEEP = object()
_LOCKING = ("postgresql", "mysql", "mariadb")


def _live(row):
    """``row``, unless it's missing or a tombstone."""
    return row if row is not None and row.type != schema.GONE else None


def _row_select(path: str):
    t = STATE_NODE
    return sa.select(
        t.c.path,
        t.c.value,
        t.c.type,
        t.c.secret,
        t.c.owner_id,
        t.c.rev,
        t.c.modified_time,
        t.c.modified_by,
    ).where(t.c.path == path)


async def _locked_row(session, path: str):
    """The table's row for ``path``, locked for the rest of the caller's
    transaction where the database locks rows (SQLite has one writer)."""
    stmt = _row_select(path)
    if session.get_bind().dialect.name in _LOCKING:
        stmt = stmt.with_for_update()
    return await _guarded(path, session.execute(stmt), lambda r: r.first())


async def _guarded(path: str, pending, take):
    """Run a statement; a database error is re-raised outside its handler, as
    SQLAlchemy's quotes the statement's parameters (a secret's value is one)."""
    failure = None
    try:
        result = await pending
        return take(result)
    except sa.exc.StatementError as e:
        failure = _failure(e)
    raise _write_failed(path, failure)


async def _insert_new(session, row: Dict[str, Any]) -> bool:
    """Insert ``row`` at rev 1 unless the path has a row (a concurrent writer made
    it first); returns whether it did."""
    t = STATE_NODE
    dialect = session.get_bind().dialect.name
    if dialect in ("postgresql", "sqlite"):
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        stmt = (
            insert(t).values(**row, rev=1).on_conflict_do_nothing().returning(t.c.rev)
        )
        rev = await _guarded(row["path"], session.execute(stmt), lambda r: r.scalar())
        return rev is not None
    stmt = t.insert().values(**row, rev=1)
    if dialect in ("mysql", "mariadb"):
        stmt = stmt.prefix_with("IGNORE")
    count = await _guarded(row["path"], session.execute(stmt), lambda r: r.rowcount)
    return bool(count)


async def _store_row(session, path: str, row, new: Dict[str, Any], creating=False):
    """Write ``new`` over ``row`` (the locked row, or None): returns the stored
    (rev, owner_id, changed, row), the last the table's row when nothing changed.

    An unchanged value isn't written; a missing row is inserted, or, if a
    concurrent writer got there first, updated as theirs. A tombstone continues
    its rev. With ``creating`` (an owner or group tier making a setting), losing
    that race refuses the write instead.

    On PostgreSQL and SQLite the UPDATE decides, in its WHERE, whether the value
    changed, and returns the rev and owner it left. SQLite has no row lock, and
    a concurrent writer may commit between ``row``'s read and this write, so the
    rev must be the table's, not ``row``'s plus one. On MySQL ``row`` was read
    FOR UPDATE, and nothing else can write it first."""
    t = STATE_NODE
    if row is None:
        if await _insert_new(session, {**new, "path": path}):
            return 1, new["owner_id"], True, None
        if creating:
            raise _modify_denied()
        row = await _locked_row(session, path)
    values = {k: v for k, v in new.items() if k != "owner_id"}
    if session.get_bind().dialect.name in ("postgresql", "sqlite"):
        changed_where = sa.or_(
            t.c.type == schema.GONE,
            t.c.value.is_distinct_from(new["value"]),
            t.c.type != new["type"],
            t.c.secret != new["secret"],
        )
        # A revived tombstone is the new writer's; a live row keeps its owner.
        owner_expr = sa.case(
            (t.c.type == schema.GONE, new["owner_id"]), else_=t.c.owner_id
        )
        stmt = (
            t.update()
            .where(t.c.path == path, changed_where)
            .values(**values, owner_id=owner_expr, rev=t.c.rev + 1)
            .returning(t.c.rev, t.c.owner_id)
        )
        got = await _guarded(path, session.execute(stmt), lambda r: r.first())
        if got is not None:
            return int(got.rev), got.owner_id, True, None
        fresh = await _locked_row(session, path)
        return int(fresh.rev), fresh.owner_id, False, fresh
    live = _live(row)
    if (
        live is not None
        and live.value == new["value"]
        and live.type == new["type"]
        and bool(live.secret) == new["secret"]
    ):
        return int(live.rev), live.owner_id, False, live
    owner = live.owner_id if live is not None else new["owner_id"]
    values["owner_id"] = owner
    await _guarded(
        path,
        session.execute(
            t.update().where(t.c.path == path).values(**values, rev=t.c.rev + 1)
        ),
        lambda r: r,
    )
    return int(row.rev) + 1, owner, True, None


def _failure(e: Exception) -> str:
    orig = getattr(e, "orig", None)
    return type(e).__name__ + (f", {type(orig).__name__}" if orig else "")


def _write_failed(path: str, failure: str) -> SettingsError:
    return SettingsError(
        ErrorCode.InvalidInput, f"{path}: the database refused the write ({failure})"
    )


def _session_user(session) -> Optional[int]:
    return getattr(session, "__user_id", None)


_UNREAD = object()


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
    row: Any = _UNREAD,
    creating: bool = False,
) -> Node:
    """Write ``value`` at ``path`` in ``session``'s transaction. No permission
    check: callers check (``can_write``) or are the system. The decision is the
    table's, under a lock on the row (``row`` if the caller locked it): the tree
    may be behind another worker's write.

    The type is ``type``, else the node's own if it has one other than str, else
    the known spec's. Raises SettingsError (InvalidInput) for a value that isn't
    that type. A new node's owner is ``owner_id``; an existing one keeps its own."""
    try:
        schema.split(path)
    except ValueError as e:
        raise SettingsError(ErrorCode.InvalidInput, str(e)) from None
    s = s or await loaded(session)
    if row is _UNREAD:
        row = await _locked_row(session, path)
    live = _live(row)
    spec = schema.spec_for(path)
    t = type or (spec.type if spec.type != "str" else (live.type if live else "str"))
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
        else (spec.secret or bool(live is not None and live.secret))
    )
    now = datetime.now(timezone.utc)
    new = {
        "value": text,
        "type": t,
        "secret": is_secret,
        "owner_id": None if owner_id is _KEEP else owner_id,
        "modified_time": now,
        "modified_by": _session_user(session),
    }
    rev, owner, changed, current = await _store_row(session, path, row, new, creating)
    if changed:
        when, by = now, new["modified_by"]
    else:  # as the table has it; the tree may not have caught up with it
        when, by = current.modified_time, current.modified_by
    node = Node(
        path=path,
        value=None if is_secret else text,
        type=t,
        secret=is_secret,
        owner_id=owner,
        rev=rev,
        modified_time=when,
        modified_by=by,
        secret_set=bool(is_secret and text),
    )
    _note_pending(session, s, node, changed)
    if commit:
        await session.commit()
    return node


async def delete(session, path: str, *, commit: bool = False) -> bool:
    """Delete the node at ``path`` (not its children) in ``session``'s transaction;
    returns whether there was one. The row stays as a tombstone (type ``gone``,
    no value), so a later write to the path goes on from its rev."""
    s = await loaded(session)
    try:
        schema.split(path)
    except ValueError:
        return False
    row = _live(await _locked_row(session, path))
    if row is None:
        return False
    t = STATE_NODE
    stmt = (
        t.update()
        .where(t.c.path == path, t.c.type != schema.GONE)
        .values(
            value=None,
            type=schema.GONE,
            secret=False,
            rev=t.c.rev + 1,
            modified_time=datetime.now(timezone.utc),
            modified_by=_session_user(session),
        )
    )
    if session.get_bind().dialect.name in ("postgresql", "sqlite"):
        # The rev the table left (SQLite has no row lock to hold ``row``'s).
        got = await _guarded(
            path, session.execute(stmt.returning(t.c.rev)), lambda r: r.scalar()
        )
        if got is None:
            return False  # a concurrent writer deleted it first
        new_rev = int(got)
    else:
        await _guarded(path, session.execute(stmt), lambda r: r)
        new_rev = int(row.rev) + 1
    _note_pending(
        session,
        s,
        Node(path=path, value=None, type=schema.GONE, rev=new_rev, deleted=True),
        True,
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


def _read_through(path: str, internal: bool, defaulted: bool) -> bool:
    """Whether a read that misses in the tree asks the table. The tree may be
    behind another worker's write, and code that finds no key makes one: a
    secret always asks, and so does an internal read of a setting TX.WTF knows
    when it has no default (guests.group_id, say). A read with a default (the
    per-request ones) takes the tree's answer."""
    if schema.spec_for(path).secret:
        return True
    return internal and not defaulted and schema.is_known(path)


async def _row_node(session, s: Store, path: str) -> Optional[Node]:
    """The table's node at ``path`` (read in ``session``), which the store takes
    too if it's newer than what it holds; None if there's none."""
    gen = s._generation
    row = (
        await session.execute(_select_nodes().where(STATE_NODE.c.path == path))
    ).first()
    if row is None:
        return None
    n = _node_from_row(row)
    if gen == s._generation:
        s._merge(n)
    return None if n.deleted else n


def _flat_hidden(who: Principal, path: str) -> bool:
    """The folded _fed_* settings' values were never reachable through
    get_setting: only the service reads them there."""
    return path in schema.FLAT_PATHS and who.user_id != 0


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
    n = view(session, s, path)
    if n is None and _read_through(path, not check, create):
        n = await _row_node(session, s, path)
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
        if n is not None and _flat_hidden(who, path):
            raise _denied()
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
    permission check, as before. A miss asks the table (``_read_through``):
    finding no signing key, the caller would make a new one."""
    s = await loaded(session)
    n = view(session, s, path)
    if n is None and _read_through(path, True, False):
        n = await _row_node(session, s, path)
    if n is None:
        return None
    return await legacy_text(session, n)


async def legacy_set(
    session, path: str, value: Any, *, check: bool = True, commit: bool = True
) -> SettingRecord:
    """``set_setting``: write ``value`` at ``path`` as ``str(value)`` was written,
    typed by its spec. With ``check``, the caller's settings tiers apply, against
    the table's row (locked): a new node written under an owner or group tier is
    the caller's."""
    s = await loaded(session)
    try:
        schema.split(path)
    except ValueError as e:
        raise SettingsError(ErrorCode.InvalidInput, str(e)) from None
    row = await _locked_row(session, path)
    owner: Any = _KEEP
    creating = False
    if check:
        who = await principal(session)
        g = await _check_write(session, s, who, path, row)
        if not g.full and _live(row) is None:
            creating = True
            owner = who.user_id or None
    # The text the old code would have stored, typed (or refused) from there.
    v = value if isinstance(value, str) else str(value)
    n = await write(session, path, v, owner_id=owner, s=s, row=row, creating=creating)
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
    return not _flat_hidden(who, path)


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


def _pref_path(user_id: int, key: str) -> Optional[str]:
    try:
        path = schema.pref_path(user_id, key)
        schema.split(path)
    except ValueError:
        return None
    return path


async def get_preference(session, user_id: int, key: str, default=None):
    path = _pref_path(user_id, key)
    if path is None:
        return default
    s = await loaded(session)
    n = view(session, s, path)
    return default if n is None else await _pref_value(session, n)


def _bad_pref(why: str) -> SettingsError:
    return SettingsError(ErrorCode.InvalidInput, why)


async def set_preference(
    session, user_id: int, key: str, value, *, commit: bool = True
) -> PreferenceRecord:
    """Set a preference, held as the old table held them: a key of up to 256
    characters, a value of up to 512, and at most MAX_PREFS_PER_USER a user."""
    if not isinstance(key, str) or len(key) > schema.MAX_PREF_KEY:
        raise _bad_pref(f"a preference key is at most {schema.MAX_PREF_KEY} characters")
    path = _pref_path(user_id, key)
    if path is None:
        raise _bad_pref("this preference key can't be stored (it's too long escaped)")
    v = value if value is None or isinstance(value, str) else str(value)
    if v is not None and len(v) > schema.MAX_PREF_VALUE:
        raise _bad_pref(
            f"a preference value is at most {schema.MAX_PREF_VALUE} characters"
        )
    s = await loaded(session)
    base = f"{schema.USERS}.{int(user_id)}.{schema.PREFS}"
    if view(session, s, path) is None and (
        len(children(session, s, base)) >= schema.MAX_PREFS_PER_USER
    ):
        raise _bad_pref(f"a user has at most {schema.MAX_PREFS_PER_USER} preferences")
    n = await write(session, path, v, type="str", owner_id=int(user_id), s=s)
    if commit:
        await session.commit()
    return PreferenceRecord(int(user_id), key, v, n.modified_time)


async def delete_preference(session, user_id: int, key: str, *, commit=True) -> bool:
    path = _pref_path(user_id, key)
    if path is None:
        return False
    gone = await delete(session, path)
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


# Every alembic revision before LC2's data step (lc2b). A database at one of
# these (or with no alembic_version: built by create_all) hasn't had its old
# settings imported; any other has, and an empty state_node there is a restore
# to look at, not something to fill from the old tables.
_PRE_LC2 = frozenset(
    {
        "a1b2c3",
        "a335fa1d1ae0",
        "a3b4c5",
        "a7b8c9",
        "a9b0c1",
        "b0c1d2",
        "b1c2d3e4f5g6",
        "b2c3d4",
        "b4c5d6",
        "b8c9d0",
        "b9c0d1",
        "c1a0e7",
        "c1a0e8",
        "c1a0e9",
        "c1a0ea",
        "c1a0eb",
        "c1a0ec",
        "c1a0ed",
        "c1a0ee",
        "c1a0ef",
        "c1a0f0",
        "c1a0f1",
        "c1d2e3",
        "c2d3e4f5g6h7",
        "c3d4e5",
        "c9d0e1",
        "d0e1f2",
        "d21c1a",
        "d21c1b",
        "d21c1c",
        "d21c1e",
        "d2e3f4",
        "d3e4f5g6h7i8",
        "d5e6f7",
        "e1f2a3",
        "e3f4g5",
        "e4f5g6h7i8j9",
        "f2a3b4",
        "f5g6h7i8j9k0",
        "f7a8b9",
        "g6h7i8j9k0l1",
        "g8h9i0",
        "h1i2j3",
        "h7i8j9k0l2",
        "i2j3k4",
        "i8j9k0l3m4n5",
        "initial_baseline",
        "j3k4l5",
        "j9k0l3m4n6o7",
        "k0l3m4n7p8q9",
        "k4l5m6",
        "l1m2n3o4p6",
        "l5m6n7",
        "lc2a",
        "m2n3o4p5q6",
        "m6n7o8",
        "n3o4p5q6r7",
        "n7o8p9",
        "o4p5q6r7s8",
        "p5q6r7s8t9",
        "q6r7s8t9u0",
        "r7s8t9u0v1",
        "s8t9u0v1w2",
        "s8t9u0v2",
        "t9u0v3",
        "u1v2w3",
        "v2w3x4",
        "w3x4y5",
        "x4y5z6",
        "y5z6a7",
        "z6a7b8",
    }
)


def _lc2_imported(conn) -> bool:
    """Whether alembic says LC2's import (lc2b) has run on this database."""
    if "alembic_version" not in set(sa.inspect(conn).get_table_names()):
        return False
    versions = {
        r[0] for r in conn.execute(sa.text("SELECT version_num FROM alembic_version"))
    }
    return bool(versions) and not versions <= _PRE_LC2


def prepare(conn) -> None:
    """Make state_node ready on a sync connection, in its transaction (``init_db``
    runs it after creating tables).

    - Before LC2's migration has run (the production script starts the backend
      before ``alembic upgrade``), an empty state_node is filled from the old
      tables once, so nothing reads it empty and makes new signing keys.
    - After it, an empty state_node isn't filled: the old tables are a release
      old, and their secrets with them. That's logged as an error to look at.
    - state_acl gets its first rows if it has none.
    """
    from txwtf.core import settings_import

    if settings_import.state_node_empty(conn) and settings_import.legacy_rows(conn):
        if _lc2_imported(conn):
            logger.error(
                "settings: state_node is empty but this database ran LC2's import "
                "(lc2b); the old settings tables are NOT imported again. Restore "
                "state_node, or import them deliberately "
                "(txwtf.core.settings_import.import_legacy)."
            )
            settings_import.ensure_acl(conn)
            return
        report = settings_import.import_legacy(conn)
        logger.warning(
            "settings: state_node was empty and the old settings tables weren't; "
            "imported them (LC2's migration hadn't run): %s",
            report.summary(),
        )
    else:
        settings_import.ensure_acl(conn)
