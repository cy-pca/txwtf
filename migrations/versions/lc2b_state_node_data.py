"""Settings on the state tree: fill ``state_node`` from the old tables.

LC2 of docs/roadmap/LIBCVC_INTEGRATION.md (section 3). Runs
``txwtf.core.settings_import.import_legacy``, which:

- walks ``globalsettings`` into dotted paths (where one setting has two rows,
  the oldest is the setting, as the old code read it);
- folds in the flat ``_fed_*`` rows (``federation.enabled``,
  ``oidc.subject_format``, ...), whose leaf names don't collide with the
  ``federation`` tree's;
- moves per-user data under ``users.<id>``: private content-retention
  policies (``retention.content.private.u<id>.*``) and every ``userpreference``
  (``users.<id>.prefs.<key>``);
- types the values (booleans to ``true``/``false``, comma-separated lists to
  JSON lists; JSON, decimals and datetimes checked), flags the secrets;
- and gives ``state_acl`` its first rows.

It does nothing if ``state_node`` already has rows: the backend fills an empty
one from the old tables when it starts (the production script starts it
before it runs ``alembic upgrade``). The old tables stay, read-only, for one
release; the downgrade empties the new ones, and the old code reads the old
tables as they were when this ran.

Revision ID: lc2b
Revises: lc2a
Create Date: 2026-12-10
"""

import logging
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "lc2b"
down_revision: Union[str, None] = "lc2a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")


def upgrade() -> None:
    from txwtf.core.settings_import import import_legacy

    report = import_legacy(op.get_bind())
    logger.info("lc2b: %s", report.summary())


def downgrade() -> None:
    op.execute("DELETE FROM state_acl")
    op.execute("DELETE FROM state_node")
