# Database Migrations

This directory contains Alembic database migrations for the TX.WTF application.

## Setup

1. Ensure alembic is installed:
   ```bash
   pip install alembic
   ```

2. Set the database URL environment variable:
   ```bash
   export TXWTF_DATABASE_URL="postgresql+asyncpg://user:pass@localhost/txwtf"
   ```

## Running Migrations

### Apply all pending migrations:
```bash
alembic upgrade head
```

### Revert last migration:
```bash
alembic downgrade -1
```

### Revert all migrations:
```bash
alembic downgrade base
```

### Check current migration version:
```bash
alembic current
```

### Show migration history:
```bash
alembic history
```

## Creating New Migrations

### Auto-generate from model changes:
```bash
alembic revision --autogenerate -m "Description of changes"
```

### Create empty migration (for data migrations):
```bash
alembic revision -m "Description of migration"
```

## Stamping Existing Database

If your database was created without Alembic and matches the current models,
you can stamp it as being at the latest migration without running migrations:

```bash
alembic stamp head
```

This marks the database as already having all migrations applied.

## Migration Strategy for Existing Production Database

When transitioning from `create_all()` to Alembic migrations:

1. **Stamp the current state**: If the database schema already matches
   the models, stamp it at head:
   ```bash
   alembic stamp head
   ```

2. **Check for schema differences**: If you're unsure, you can generate
   a migration and inspect what changes Alembic would make:
   ```bash
   alembic revision --autogenerate -m "check schema"
   # Review the generated migration file
   # Delete it if it shows changes that already exist
   ```

3. **Manual schema sync**: If there are differences, you may need to:
   - Manually adjust the migration to skip already-applied changes
   - Or stamp at a specific migration point

## Environment Variables

- `TXWTF_DATABASE_URL`: Primary database URL
- `DATABASE_URL`: Fallback database URL

Both should be in SQLAlchemy async format:
- PostgreSQL: `postgresql+asyncpg://user:pass@host:port/dbname`
- SQLite: `sqlite+aiosqlite:///./path/to/db.sqlite`
