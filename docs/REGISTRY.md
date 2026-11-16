# TX.WTF Registry Module

## Overview

The Registry module provides a Redis-backed hierarchical key-value store for txwtf, similar to the Windows Registry or DNS namespace. It enables storing, retrieving, and querying configuration and state data using path-based addressing.

This module is ported from the `atxcf-catx` project's `redis-list-objects` branch, adapted for txwtf's async architecture and patterns.

> The registry is for **small, structured key-value state**. For **large binary
> artifacts** (bot memory snapshots, embedding packs, arbitrary blobs) use the
> durable [Blob Store](BLOB_STORE.md) over the `/social/files` API, which
> provides stable id/url, bytes-by-id, in-place updates, and tag/purpose search.

## Features

- **Hierarchical Key Paths**: Address values using path-like keys (e.g., `"core", "databases", "main"`)
- **Nested Data Structures**: Store and retrieve Python dicts, lists, and scalar values
- **Atomic Operations**: Redis Lua scripts ensure atomicity for complex operations
- **Search/Find**: Query for keys matching patterns at any depth
- **Interleaving**: Set nested values without disturbing existing siblings

## Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│                      Public API                                      │
│  get_registry() / set_registry() / has_registry() / etc.           │
└─────────────────────────────────────────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    Redis Operations (Async)                          │
│  redis_object_set() / redis_object_values() / redis_object_find()   │
└─────────────────────────────────────────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    Redis Lua Scripts                                 │
│  obj_set.lua / get_all_values.lua / obj_find.lua / etc.            │
└─────────────────────────────────────────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────────┐
│                         Redis Server                                 │
│  Hashes (objects) + Lists (arrays) + Key Expiry                     │
└─────────────────────────────────────────────────────────────────────┘
```

## Module Structure

```
txwtf/core/registry/
├── __init__.py           # Public API exports
├── client.py             # Async Redis client management
├── ops.py                # Redis operations (async wrappers for Lua scripts)
├── marshalling.py        # Value serialization/deserialization
├── utils.py              # Helper functions (_collapse_dict, _inflate_list, etc.)
└── lua/
    ├── meta.yaml         # Lua script dependency graph
    └── txwtf/
        └── core/
            ├── init.lua
            ├── tablelength.lua
            ├── startswith.lua
            ├── has_key.lua
            ├── zip.lua
            ├── is_index.lua
            ├── create_root_object.lua
            ├── getobj.lua
            ├── getobjs.lua
            ├── obj_id.lua
            ├── obj_ids.lua
            ├── obj_id_from_keylist.lua
            ├── obj_set.lua
            ├── obj_del.lua
            ├── obj_unlink.lua
            ├── obj_inc.lua
            ├── obj_value.lua
            ├── obj_find.lua
            ├── obj_list.lua
            ├── obj_conv.lua
            ├── object_key.lua
            ├── objects_from_ids.lua
            ├── num_children.lua
            ├── get_all_values.lua
            └── set_all_values.lua
```

## Public API

All functions are async and use path-based key addressing:

```python
from txwtf.core.registry import (
    get_registry,
    set_registry,
    has_registry,
    remove_registry,
    list_registry,
    find_registry,
    clear_registry,
    inc_registry,
)

# Set a nested value (last argument is the value)
await set_registry("core", "databases", "main", "sqlite:///db.sqlite")

# Set a dict that interleaves with existing data
await set_registry("core", "options", {"debug": True, "log_level": "INFO"})

# Get a value
url = await get_registry("core", "databases", "main")
# Returns: "sqlite:///db.sqlite"

# Get a subtree as dict
options = await get_registry("core", "options")
# Returns: {"debug": True, "log_level": "INFO"}

# Check existence
exists = await has_registry("core", "databases", "main")
# Returns: True

# List child keys
children = await list_registry("core", "databases")
# Returns: ["main", "cache", "logs"]

# Find keys matching a pattern
matches = await find_registry("core", pattern=".*_url", max_depth=5)
# Returns: [["core", "redis_url"], ["core", "database_url"], ...]

# Remove a key and its children
await remove_registry("core", "databases", "cache")

# Increment a numeric value
new_val = await inc_registry("stats", "request_count", 1)

# Clear all registry data
await clear_registry()
```

## Data Model

### Redis Storage

Objects are stored as Redis hashes with the following fields:

| Field | Description |
|-------|-------------|
| `id` | Object's unique key (UUID-based) |
| `parent_id` | Parent object's ID |
| `name` | This object's name in parent's namespace |
| `value` | The stored value (marshalled) |
| `create_time` | Creation timestamp |
| `modify_time` | Last modification timestamp |
| `_txwtf_child__{name}` | References to child objects |

### List Storage

When a key's children are array indices (0, 1, 2...), they can be stored as a Redis list for efficiency:

- List key: `{obj_id}::list`
- Enables efficient `lpush`, `rpush`, `lrange` operations
- Automatic conversion between hash children and list representation

### Value Marshalling

| Python Type | Redis Storage |
|-------------|---------------|
| `int` | String (parsed back as int) |
| `float` / `Decimal` | String representation |
| `str` | Direct string |
| `dict` / `list` | YAML serialized |
| `None` | `__nil__` sentinel |

## Configuration

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `TXWTF_REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL |
| `TXWTF_REGISTRY_ROOT` | `txwtf_1` | Root object key prefix |

### Redis URL Format

```
redis://[[username]:[password]@][host][:port][/database]
rediss://...  # For TLS connections
```

## Integration with txwtf Events

The registry integrates with txwtf's event system for change notifications:

```python
from txwtf.core.events import subscribe, EventType

# Subscribe to registry changes
@subscribe(EventType.REGISTRY_CHANGED)
async def on_registry_change(event):
    key_path = event.data["key_path"]
    old_value = event.data.get("old_value")
    new_value = event.data["new_value"]
    print(f"Registry changed: {key_path}")
```

Events are emitted for:
- `REGISTRY_CHANGED` - Value set or updated
- `REGISTRY_DELETED` - Key removed

## Testing

### Requirements

Registry tests require a Redis-protocol server; the project uses Valkey. Use Docker for integration testing:

```bash
# Start Valkey for testing
docker run -d --name redis-test -p 6379:6379 valkey/valkey:9.1.2-alpine

# Run tests
pytest txwtf/tests/test_registry.py -v

# Or use docker-compose
docker-compose -f docker-compose.test.yml up --abort-on-container-exit
```

### Test Configuration

Tests use a separate Redis database (default: db 15) to avoid conflicts:

```python
# In conftest.py
@pytest.fixture
async def registry_client():
    """Fixture that provides a clean registry for each test."""
    await clear_registry()
    yield
    await clear_registry()
```

### Docker Compose Test Environment

```yaml
# docker-compose.test.yml
version: '3.8'
services:
  redis:
    image: valkey/valkey:9.1.2-alpine
    ports:
      - "6379:6379"
    healthcheck:
      test: ["CMD", "valkey-cli", "ping"]
      interval: 5s
      timeout: 3s
      retries: 5

  test:
    build:
      context: .
      dockerfile: Dockerfile.test
    depends_on:
      redis:
        condition: service_healthy
    environment:
      - TXWTF_REDIS_URL=redis://redis:6379/15
    command: pytest txwtf/tests/test_registry.py -v
```

## Known Limitations

### List Handling

The conversion between Python lists and Redis native lists is now fully implemented
with the following operations:

- `move_to_list(*keys)` - Convert hash children with index keys to a native Redis list
- `move_from_list(*keys)` - Convert a native Redis list back to hash children
- `get_list(*keys)` - Get the contents of a native Redis list
- `has_list(*keys)` - Check if a native list exists
- `list_length(*keys)` - Get the length of a native list
- `ensure_list_exists(*keys)` - Ensure a list exists, converting if needed

**Behavior notes:**

1. **Sparse arrays**: Gaps are filled with `None` values when converting to list
2. **Nil values not copied back**: When converting from list back to hash, `None` entries are skipped
3. **Mixed key types**: Only keys that are valid indices (0, 1, 2...) are converted to list elements
4. **String index coercion**: String keys like "0", "1" are coerced to integer indices
5. **Idempotent operations**: Calling `move_to_list` twice is safe (second call is a no-op)

See `tests/test_registry.py::TestListConversion` for comprehensive examples.

## Porting Notes

This module is ported from `atxcf-catx` (branch: `redis-list-objects`) with the following changes:

| atxcf | txwtf | Notes |
|-------|-------|-------|
| Sync API | Async API | All operations are `async def` |
| `Profile`/`ProfileGroup` | Removed | Simplified to single client |
| `StateObj`/`AtxcfSetting` | Removed | Direct Redis ops only ("fast" path) |
| `set_setting()` | `set_registry()` | Renamed for clarity |
| `atxcf` Lua namespace | `txwtf` | Updated in all scripts |
| Redis pub/sub notifications | txwtf events | Uses existing event system |

## Dependencies

These dependencies are included in `pyproject.toml`:

```
redis>=5.0.0      # Async Redis client
networkx>=3.0     # Lua script dependency resolution
```

To install, use Poetry:

```bash
poetry install
```

## Examples

### Application Configuration

```python
# Initialize default config on startup
await set_registry("config", {
    "site_name": "TX.WTF",
    "debug": False,
    "features": {
        "markets": True,
        "loans": True,
        "social": False,
    }
})

# Check if a feature is enabled
if await get_registry("config", "features", "markets"):
    enable_market_routes()

# Update a single setting without disturbing others
await set_registry("config", "debug", True)
```

### User Preferences

```python
async def get_user_preference(user_id: int, key: str, default=None):
    if await has_registry("users", user_id, "prefs", key):
        return await get_registry("users", user_id, "prefs", key)
    return default

async def set_user_preference(user_id: int, key: str, value):
    await set_registry("users", user_id, "prefs", key, value)
```

### Caching with Expiry

```python
# Set with expiry (requires extend to API - future enhancement)
await set_registry("cache", "exchange_rates", rates, expire=300)
```

### Statistics Counters

```python
# Atomic increment
await inc_registry("stats", "api", "requests", 1)
await inc_registry("stats", "api", "errors", 1)

# Get stats
api_stats = await get_registry("stats", "api")
# Returns: {"requests": 12345, "errors": 42}
```

## Future Enhancements

1. **Key expiry support** - TTL for cached values
2. **Transactions** - Multi-key atomic operations
3. **Watch/subscribe** - Real-time updates via WebSocket
4. **Backup/restore** - Export/import registry state
5. **Admin UI** - Visual registry browser

## See Also

- [ARCHITECTURE.md](ARCHITECTURE.md) - System architecture overview
- [API_REFERENCE.md](API_REFERENCE.md) - REST API documentation
- [DATA_RETENTION.md](DATA_RETENTION.md) - Data lifecycle management
