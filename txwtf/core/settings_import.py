"""
Fill ``state_node`` from ``globalsettings`` and ``userpreference`` (LC2).

docs/roadmap/LIBCVC_INTEGRATION.md section 3. ``import_legacy(conn)`` is the
data step of LC2's migration, and the settings service runs it too when it
finds ``state_node`` empty while the old tables have rows: the production
script starts the backend before it runs ``alembic upgrade``, and a backend
that read an empty table would make a new OIDC and federation signing key.

What it does, on one SQLAlchemy connection, in the caller's transaction:

- walks ``globalsettings`` from each root down, joining ``var`` names into
  dotted paths. Where one setting has more than one row (two callers created
  it at once), the oldest row (lowest id) is the setting, as the old code read
  it, and the others, with everything under them, are left out and reported;
- folds the flat root rows whose ``var`` holds dots (``federation.enabled``,
  ``oidc.subject_format``: what ``_fed_get`` and ``_fed_set`` keep) into the
  tree at the path they spell. Their leaf names don't collide with the
  ``federation`` tree's; if one did, the flat row would win and be reported;
- moves per-user data under ``users.<id>``:
  ``retention.content.private.u<id>.<leaf>`` to
  ``users.<id>.retention.content.private.<leaf>`` (still unowned, as it was
  written as root), and each ``userpreference`` to
  ``users.<user_id>.prefs.<key>``, owned by that user (a key that isn't a path
  segment is escaped: ``settings_schema.pref_segment``);
- types each value by ``txwtf.core.settings_schema``: booleans become
  ``true``/``false``, comma-separated lists JSON lists, and JSON, decimals and
  datetimes are checked. A value that doesn't parse as its setting's type stays
  ``str``, as it was, and is reported;
- flags the secrets;
- leaves out a row with no value and nothing to keep (no owner) that only
  joins its children to the root: the tree has its parents implicitly;
- and writes ``state_acl``'s first rows (``settings_schema.default_acl``).

Two runs at once import once, and a failed write never quotes a value
(``ImportFailed``).

Nothing is deleted or changed in the old tables. It never logs a value.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import sqlalchemy as sa

from txwtf.core import settings_schema as schema

logger = logging.getLogger(__name__)

# The tables as this import reads and writes them, defined here rather than taken
# from the models so the migration that runs it keeps working as they change.
_GS = sa.table(
    "globalsettings",
    sa.column("id", sa.Integer),
    sa.column("var", sa.String),
    sa.column("val", sa.Text),
    sa.column("parent_id", sa.Integer),
    sa.column("user_id", sa.Integer),
    sa.column("created_time", sa.DateTime(timezone=True)),
    sa.column("modified_time", sa.DateTime(timezone=True)),
)
_PREF = sa.table(
    "userpreference",
    sa.column("id", sa.Integer),
    sa.column("user_id", sa.Integer),
    sa.column("key", sa.String),
    sa.column("value", sa.String),
    sa.column("created_time", sa.DateTime(timezone=True)),
    sa.column("modified_time", sa.DateTime(timezone=True)),
)
STATE_NODE = sa.table(
    "state_node",
    sa.column("path", sa.String),
    sa.column("value", sa.Text),
    sa.column("type", sa.String),
    sa.column("secret", sa.Boolean),
    sa.column("owner_id", sa.Integer),
    sa.column("rev", sa.BigInteger),
    sa.column("modified_time", sa.DateTime(timezone=True)),
    sa.column("modified_by", sa.Integer),
)
STATE_ACL = sa.table(
    "state_acl",
    sa.column("prefix", sa.String),
    sa.column("read_code", sa.String),
    sa.column("write_code", sa.String),
)


@dataclass
class Report:
    """What an import did. It names paths, never values."""

    skipped: bool = False  # state_node already had rows
    settings_rows: int = 0
    preference_rows: int = 0
    nodes: int = 0
    flat_merged: List[str] = field(default_factory=list)
    flat_collisions: List[str] = field(default_factory=list)
    moved_private_retention: List[str] = field(default_factory=list)
    preferences: int = 0
    typed: Dict[str, int] = field(default_factory=dict)
    untyped: List[str] = field(default_factory=list)  # didn't parse as their type
    secrets: List[str] = field(default_factory=list)
    duplicates: List[str] = field(default_factory=list)  # shadowed rows' paths
    # Row ids no walk from a root reached: a missing parent, a loop, or a row under
    # a duplicate that was left out.
    orphans: List[int] = field(default_factory=list)
    invalid: List[str] = field(default_factory=list)  # paths that can't be nodes
    acl_rows: int = 0

    def summary(self) -> str:
        if self.skipped:
            return "state_node already has rows; nothing imported"
        return (
            f"{self.nodes} nodes from {self.settings_rows} settings rows and "
            f"{self.preference_rows} preferences; {len(self.flat_merged)} flat rows "
            f"merged, {len(self.moved_private_retention)} private retention values "
            f"moved, {len(self.secrets)} secrets, typed {dict(sorted(self.typed.items()))}, "
            f"{len(self.untyped)} left as str, {len(self.duplicates)} duplicate "
            f"rows left out, {len(self.orphans)} orphans, {len(self.invalid)} "
            f"invalid paths"
        )


@dataclass
class _Node:
    path: str
    value: Optional[str]
    type: str
    secret: bool
    owner_id: Optional[int]
    modified_time: Optional[datetime]


def _when(row) -> Optional[datetime]:
    t = row.modified_time or row.created_time
    if t is not None and t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t


def _typed(path: str, val: Optional[str], report: Report) -> Tuple[str, Optional[str]]:
    spec = schema.spec_for(path)
    if spec.type == "str":
        return "str", val
    try:
        value = schema.encode_for(path, val)
    except schema.ValueError_:
        report.untyped.append(path)
        return "str", val
    report.typed[spec.type] = report.typed.get(spec.type, 0) + 1
    return spec.type, value


def build(conn) -> Tuple[List[_Node], Report]:
    """The nodes the old tables hold, and the report; writes nothing."""
    report = Report()
    rows = conn.execute(
        sa.select(
            _GS.c.id,
            _GS.c.var,
            _GS.c.val,
            _GS.c.parent_id,
            _GS.c.user_id,
            _GS.c.created_time,
            _GS.c.modified_time,
        ).order_by(_GS.c.id)
    ).all()
    report.settings_rows = len(rows)
    by_id = {r.id: r for r in rows}
    kids: Dict[Optional[int], List] = {}
    for r in rows:
        if r.parent_id is not None and r.parent_id not in by_id:
            report.orphans.append(r.id)
            continue
        kids.setdefault(r.parent_id, []).append(r)

    nodes: Dict[str, _Node] = {}
    flat: Dict[str, _Node] = {}

    def add(path: str, r, has_children: bool, into: Dict[str, _Node]) -> None:
        path = schema.legacy_path(path.split("."))
        if r.val is None and r.user_id is None and has_children:
            return  # only a parent: the tree has it implicitly
        try:
            schema.split(path)
        except ValueError:
            report.invalid.append(path)
            return
        type_, value = _typed(path, r.val, report)
        # The row's owner stays its owner: a private retention policy was written
        # as root, unowned, and moving it doesn't change who may read it.
        owner = r.user_id
        if schema.user_of(path) is not None:
            report.moved_private_retention.append(path)
        secret = schema.spec_for(path).secret
        into[path] = _Node(path, value, type_, secret, owner, _when(r))

    # Walk down from the roots. (parent_id, var) pairs with more than one row keep
    # the oldest; the rest, and their subtrees, were never read, so they stay out.
    stack: List[Tuple[Optional[int], str]] = [(None, "")]
    seen = set()
    reached = set()
    while stack:
        parent_id, parent_path = stack.pop()
        if parent_id in seen:
            continue
        seen.add(parent_id)
        named: Dict[str, List] = {}
        for r in kids.get(parent_id, []):
            named.setdefault(r.var, []).append(r)
        for var, group in named.items():
            group.sort(key=lambda r: r.id)
            first = group[0]
            reached.update(r.id for r in group)
            if parent_id is None and "." in var:
                # A flat _fed_* row: its var is a dotted path of its own.
                add(var, first, bool(kids.get(first.id)), flat)
                report.flat_merged.append(var)
            elif "." in var:
                # Below the root, no code could name it (a var is an identifier).
                report.invalid.append(f"{parent_path}.{var}")
            else:
                path = f"{parent_path}.{var}" if parent_path else var
                add(path, first, bool(kids.get(first.id)), nodes)
                stack.append((first.id, path))
            for dup in group[1:]:
                report.duplicates.append(f"{parent_path}.{var}" if parent_path else var)
    # Rows no walk reached: under a duplicate left out, or on a parent chain that
    # never meets a root (a loop).
    report.orphans += sorted(
        r.id for r in rows if r.id not in reached and r.id not in report.orphans
    )
    for path, node in flat.items():
        if path in nodes:
            report.flat_collisions.append(path)
        nodes[path] = node

    prefs = conn.execute(
        sa.select(
            _PREF.c.id,
            _PREF.c.user_id,
            _PREF.c.key,
            _PREF.c.value,
            _PREF.c.created_time,
            _PREF.c.modified_time,
        ).order_by(_PREF.c.id)
    ).all()
    report.preference_rows = len(prefs)
    for p in prefs:
        try:
            path = schema.pref_path(p.user_id, p.key)
            schema.split(path)
        except ValueError:
            report.invalid.append(f"users.{p.user_id}.prefs.<key {p.id}>")
            continue
        secret = schema.spec_for(path).secret  # e.g. a key named like an API key
        nodes[path] = _Node(path, p.value, "str", secret, p.user_id, _when(p))
        report.preferences += 1

    report.secrets = sorted(n.path for n in nodes.values() if n.secret)
    report.nodes = len(nodes)
    return sorted(nodes.values(), key=lambda n: n.path), report


class ImportFailed(RuntimeError):
    """Writing the imported rows failed. It names the table and the error's
    class, never the rows: a database error quotes its parameters, and those
    hold the secrets."""


# The import's lock on PostgreSQL (pg_advisory_xact_lock): two backends starting
# at once on an empty table would both import.
_LOCK_KEY = 0x7478774C4332  # "txwLC2" in ASCII


def _lock(conn) -> None:
    if conn.dialect.name == "postgresql":
        conn.execute(sa.text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK_KEY})


def _insert(conn, table, rows) -> None:
    """Insert ``rows``, skipping any whose key a concurrent writer took first.
    A failure is re-raised as ImportFailed, outside the handler, so neither the
    exception nor its context carries the parameters."""
    dialect = conn.dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert

        stmt = insert(table).on_conflict_do_nothing()
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert

        stmt = insert(table).on_conflict_do_nothing()
    elif dialect in ("mysql", "mariadb"):
        stmt = table.insert().prefix_with("IGNORE")
    else:
        stmt = table.insert()
    failure = None
    try:
        conn.execute(stmt, rows)
    except sa.exc.StatementError as e:
        orig = getattr(e, "orig", None)
        failure = type(e).__name__ + (f", {type(orig).__name__}" if orig else "")
    if failure is not None:
        raise ImportFailed(f"settings import: writing {table.name} failed ({failure})")


def state_node_empty(conn) -> bool:
    return conn.execute(sa.select(STATE_NODE.c.path).limit(1)).first() is None


def legacy_rows(conn) -> bool:
    """Whether the old tables have any rows (and exist)."""
    insp = sa.inspect(conn)
    tables = set(insp.get_table_names())
    for t, tbl in (("globalsettings", _GS), ("userpreference", _PREF)):
        if t in tables and conn.execute(sa.select(tbl.c.id).limit(1)).first():
            return True
    return False


def ensure_acl(conn) -> int:
    """Write state_acl's first rows if it has none; returns how many it wrote."""
    if conn.execute(sa.select(STATE_ACL.c.prefix).limit(1)).first() is not None:
        return 0
    rows = [
        {"prefix": p, "read_code": r, "write_code": w}
        for p, r, w in schema.default_acl()
    ]
    _insert(conn, STATE_ACL, rows)
    return len(rows)


def import_legacy(conn, *, force: bool = False) -> Report:
    """Fill state_node from the old tables, unless it has rows already (or
    ``force``, which replaces them; for tests). Also writes state_acl's first rows.
    Runs in the caller's transaction. Two runs at once import once: on
    PostgreSQL the second waits for the first and finds rows; elsewhere its
    inserts skip the rows the first wrote. A failed write raises ImportFailed,
    which never quotes a value."""
    _lock(conn)
    if not force and not state_node_empty(conn):
        report = Report(skipped=True)
        report.acl_rows = ensure_acl(conn)
        return report
    nodes, report = build(conn)
    if force:
        conn.execute(STATE_NODE.delete())
    if nodes:
        _insert(
            conn,
            STATE_NODE,
            [
                {
                    "path": n.path,
                    "value": n.value,
                    "type": n.type,
                    "secret": n.secret,
                    "owner_id": n.owner_id,
                    "rev": 1,
                    "modified_time": n.modified_time,
                    "modified_by": None,
                }
                for n in nodes
            ],
        )
    report.acl_rows = ensure_acl(conn)
    if report.duplicates:
        logger.warning(
            "settings import: %d duplicate rows were never read and are left out: %s",
            len(report.duplicates),
            sorted(set(report.duplicates)),
        )
    if report.untyped:
        logger.warning(
            "settings import: %d values don't parse as their setting's type and "
            "stay str: %s",
            len(report.untyped),
            report.untyped,
        )
    if report.flat_collisions:
        logger.warning(
            "settings import: flat rows collide with tree settings, the flat ones "
            "win: %s",
            report.flat_collisions,
        )
    if report.orphans or report.invalid:
        logger.warning(
            "settings import: left out %d orphan rows (ids %s) and %d invalid paths %s",
            len(report.orphans),
            report.orphans,
            len(report.invalid),
            report.invalid,
        )
    logger.info("settings import: %s", report.summary())
    return report
