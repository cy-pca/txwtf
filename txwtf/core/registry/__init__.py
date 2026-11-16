"""
txwtf.core.registry - Hierarchical settings registry backed by Redis.

This module provides a Windows Registry / DNS-like hierarchical key-value
store backed by Redis with Lua scripts for atomic operations.

Quick Start:
    from txwtf.core.registry import (
        get_registry, set_registry, has_registry, remove_registry,
        list_registry, find_registry, clear_registry, inc_registry
    )

    # Set a value
    await set_registry("app", "config", "theme", "dark")

    # Get a value
    theme = await get_registry("app", "config", "theme")  # "dark"

    # Get a subtree
    config = await get_registry("app", "config")  # {"theme": "dark"}

    # Check existence
    exists = await has_registry("app", "config", "theme")  # True

    # List children
    children = await list_registry("app", "config")  # {"theme"}

    # Find matching keys
    results = await find_registry("app", pattern="th.*")

    # Increment numeric value
    await set_registry("app", "counter", 0)
    new_val = await inc_registry("app", "counter", 1)  # 1

    # Remove a key
    await remove_registry("app", "config", "theme")

Events:
    Registry changes can emit events via txwtf.core.events. To enable:

        from txwtf.core.registry import configure_events
        configure_events(enabled=True)

    Events emitted:
        - registry.value_set: When a value is set
        - registry.value_removed: When a value is removed
        - registry.cleared: When registry is cleared
"""

import logging
from typing import Any, Dict, List, Optional, Set

from .client import (
    RegistryClient,
    close_client,
    get_client,
    split_redis_url,
    DEFAULT_REDIS_URL,
)
from .marshalling import marshall_in, marshall_out, NIL_SENTINEL
from .ops import (
    ensure_list_exists,
    get_child_prefix,
    get_list,
    get_root_id,
    has_list,
    has_object,
    list_length,
    list_push,
    move_from_list,
    move_to_list,
    new_object_id,
    object_children,
    object_delete,
    object_find,
    object_get_by_id,
    object_id,
    object_ids,
    object_increment,
    object_increment_int,
    object_key,
    object_num_children,
    object_set,
    object_set_values,
    object_values,
    flush_registry,
)
from .utils import (
    _collapse_dict,
    _get_depth,
    _get_leaves,
    _inflate_list,
    _is_index,
    _rm_dict_value,
    _set_dict,
    _set_dict_value,
    _set_list_value,
)

__all__ = [
    # High-level API
    "get_registry",
    "set_registry",
    "has_registry",
    "remove_registry",
    "list_registry",
    "find_registry",
    "clear_registry",
    "inc_registry",
    # Client management
    "init_registry",
    "close_registry",
    "configure_events",
    # Re-exports for advanced usage
    "RegistryClient",
    "get_client",
    "close_client",
    "split_redis_url",
    "DEFAULT_REDIS_URL",
    # Constants
    "get_root_id",
    "get_child_prefix",
    "new_object_id",
    # Low-level ops (for advanced usage)
    "object_id",
    "object_ids",
    "object_get_by_id",
    "object_set",
    "object_values",
    "object_set_values",
    "object_delete",
    "object_find",
    "object_children",
    "object_num_children",
    "object_key",
    "object_increment",
    "object_increment_int",
    "has_object",
    "has_list",
    "list_length",
    "flush_registry",
    # List conversion operations
    "move_to_list",
    "move_from_list",
    "get_list",
    "ensure_list_exists",
    "list_push",
]

logger = logging.getLogger(__name__)

# Module-level configuration
_events_enabled = False
_event_channel_prefix = "events.registry"


def configure_events(
    enabled: bool = True,
    channel_prefix: str = "events.registry",
) -> None:
    """
    Configure event emission for registry changes.

    Args:
        enabled: Whether to emit events on changes.
        channel_prefix: Prefix for event channels.
    """
    global _events_enabled, _event_channel_prefix
    _events_enabled = enabled
    _event_channel_prefix = channel_prefix


async def _emit_registry_event(
    event_type: str,
    keys: tuple,
    data: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Emit a registry change event if events are enabled.
    """
    if not _events_enabled:
        return

    try:
        from txwtf.core.events import TxEvent, EventCategory, emit_event

        event = TxEvent(
            event_type=event_type,
            category=EventCategory.SYSTEM,
            channel=f"{_event_channel_prefix}.{'.'.join(str(k) for k in keys)}",
            data=data or {"keys": list(keys)},
        )
        await emit_event(event)
    except ImportError:
        logger.debug("Events module not available, skipping event emission")
    except Exception as e:
        logger.warning(f"Failed to emit registry event: {e}")


# =============================================================================
# High-Level API
# =============================================================================


async def init_registry(
    redis_url: str = DEFAULT_REDIS_URL,
    client_name: Optional[str] = None,
) -> RegistryClient:
    """
    Initialize the registry connection.

    Args:
        redis_url: Redis connection URL.
        client_name: Optional name for the client connection.

    Returns:
        The connected RegistryClient.
    """
    return await get_client(redis_url, client_name)


async def close_registry() -> None:
    """
    Close the registry connection.
    """
    await close_client()


async def get_registry(
    *keys: Any,
    default: Any = None,
    depth: int = 256,
    client: Optional[RegistryClient] = None,
) -> Any:
    """
    Get a value or subtree from the registry.

    Args:
        keys: Key path to the value.
        default: Value to return if key doesn't exist.
        depth: Maximum depth when retrieving subtrees.
        client: Optional registry client.

    Returns:
        The value at the key path, or a dict for subtrees.

    Example:
        # Get scalar value
        theme = await get_registry("app", "config", "theme")

        # Get entire subtree
        config = await get_registry("app", "config")
    """
    if not keys:
        # Return entire registry tree from root
        result = await object_values(depth=depth, client=client)
        return result if result else default

    # Check if key exists
    if not await has_object(*keys, client=client):
        return default

    # Get values at this key path
    result = await object_values(*keys, depth=depth, client=client)
    return result if result else default


async def set_registry(
    *keys: Any,
    expire: int = 0,
    client: Optional[RegistryClient] = None,
) -> None:
    """
    Set a value in the registry.

    The last element is the value; preceding elements form the key path.

    Args:
        keys: Key path followed by the value.
        expire: Optional TTL in seconds (0 = no expiry).
        client: Optional registry client.

    Example:
        # Set scalar value
        await set_registry("app", "config", "theme", "dark")

        # Set dict/tree
        await set_registry("app", "config", {"theme": "dark", "font": "mono"})
    """
    if len(keys) < 2:
        raise ValueError("At least one key and a value are required")

    value = keys[-1]

    if isinstance(value, (dict, list, tuple)):
        await object_set_values(*keys, expire=expire, client=client)
    else:
        await object_set(*keys, expire=expire, client=client)

    await _emit_registry_event(
        "registry.value_set",
        keys[:-1],
        {"keys": list(keys[:-1]), "value_type": type(value).__name__},
    )


async def has_registry(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> bool:
    """
    Check if a key path exists in the registry.

    Args:
        keys: Key path to check.
        client: Optional registry client.

    Returns:
        True if the key exists.
    """
    return await has_object(*keys, client=client)


async def remove_registry(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> None:
    """
    Remove a key and its subtree from the registry.

    Args:
        keys: Key path to remove.
        client: Optional registry client.
    """
    if not keys:
        raise ValueError("At least one key is required")

    await object_delete(*keys, client=client)

    await _emit_registry_event(
        "registry.value_removed",
        keys,
        {"keys": list(keys)},
    )


async def list_registry(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> Set[Any]:
    """
    List child keys at a key path.

    Args:
        keys: Key path to list children of.
        client: Optional registry client.

    Returns:
        Set of child key names.
    """
    return await object_children(*keys, client=client)


async def find_registry(
    *keys: Any,
    pattern: str = ".*",
    depth: int = 256,
    client: Optional[RegistryClient] = None,
) -> List[List[Any]]:
    """
    Find keys matching a pattern.

    Args:
        keys: Key path to start search from.
        pattern: Regex pattern to match against keys.
        depth: Maximum depth to search.
        client: Optional registry client.

    Returns:
        List of matching key paths.
    """
    return await object_find(*keys, pattern=pattern, depth=depth, client=client)


async def clear_registry(
    client: Optional[RegistryClient] = None,
) -> None:
    """
    Clear all data from the registry.

    WARNING: This deletes all data in the current Redis database.

    Args:
        client: Optional registry client.
    """
    await flush_registry(client=client)

    await _emit_registry_event("registry.cleared", (), {"action": "flush"})


async def inc_registry(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> Any:
    """
    Increment a numeric value in the registry.

    The last element is the amount to increment by.

    Args:
        keys: Key path followed by increment amount.
        client: Optional registry client.

    Returns:
        The new value after incrementing.

    Example:
        await set_registry("stats", "visits", 0)
        new_count = await inc_registry("stats", "visits", 1)  # 1
    """
    return await object_increment(*keys, client=client)
