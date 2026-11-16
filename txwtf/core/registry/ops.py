"""
Registry Redis operations.

Low-level async functions for interacting with the registry stored in Redis.
These functions use Lua scripts for atomic operations.
"""

import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Set, Union

from .client import RegistryClient, get_client
from .marshalling import marshall_in, marshall_out, NIL_SENTINEL
from .utils import _collapse_dict, _inflate_list, _is_index

logger = logging.getLogger(__name__)


def get_root_id() -> str:
    """
    Get the root object key for the registry hierarchy.

    Returns:
        The root object ID string.
    """
    # Using version 1 to match Lua init.lua
    return "txwtf_1"


def get_child_prefix() -> str:
    """
    Get the prefix used for child object references.

    Returns:
        The child prefix string.
    """
    return "_txwtf_child__"


def new_object_id() -> str:
    """
    Generate a new unique object ID.

    Returns:
        A new UUID-based object ID.
    """
    return f"txwtf_1:{uuid.uuid1()}"


async def object_id(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> Optional[str]:
    """
    Get the Redis object ID for a key path.

    Args:
        keys: The key path in the hierarchy.
        client: Optional registry client (uses default if not provided).

    Returns:
        The object ID string, or None if not found.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    return txwtf.core.obj_id(KEYS)
    """
    key_list = [str(k) for k in keys]

    result = await client.eval_script(
        "txwtf.core.obj_id",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )

    if result is not None:
        return marshall_in(result.decode())
    return None


async def object_get_by_id(
    obj_id: str,
    client: Optional[RegistryClient] = None,
) -> Optional[Dict[str, Any]]:
    """
    Get an object by its Redis ID directly.

    Args:
        obj_id: The object ID to retrieve.
        client: Optional registry client.

    Returns:
        Dict with object fields (id, value, parent, modify_time, etc.)
        or None if not found.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    local result = txwtf.core.getobj(KEYS[1], 1)
    if result == nil then
        return nil
    end
    -- result is {keys, values, children}
    -- We want to return a flat list of key-value pairs
    local keys = result[1]
    local vals = result[2]
    local retval = {}
    for i=1,txwtf.core.tablelength(keys) do
        table.insert(retval, keys[i])
        table.insert(retval, vals[i])
    end
    return retval
    """

    result = await client.eval_script(
        "txwtf.core.getobj",
        script_suffix=script_suffix,
        keys=[obj_id],
        args=[],
    )

    if result is None:
        return None

    # Result is a flat list of key-value pairs
    obj = {}
    if isinstance(result, list):
        for i in range(0, len(result), 2):
            key = result[i]
            value = result[i + 1] if i + 1 < len(result) else None
            if isinstance(key, bytes):
                key = key.decode()
            if isinstance(value, bytes):
                value = value.decode()
            obj[key] = value
    return obj if obj else None


async def object_ids(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> List[Optional[str]]:
    """
    Get all object IDs along a key path.

    Args:
        keys: The key path in the hierarchy.
        client: Optional registry client.

    Returns:
        List of object IDs (None for non-existent keys).
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    return txwtf.core.obj_ids(KEYS)
    """
    key_list = [str(k) for k in keys]

    result = await client.eval_script(
        "txwtf.core.obj_ids",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )

    return [marshall_in(item.decode()) if item else None for item in result]


async def object_set(
    *keys: Any,
    mod_time: Optional[float] = None,
    expire: int = 0,
    client: Optional[RegistryClient] = None,
) -> Any:
    """
    Set a value in the registry hierarchy.

    The last element of keys is the value to set; preceding elements
    form the key path.

    Args:
        keys: Key path followed by the value (e.g., "a", "b", 42).
        mod_time: Optional modification timestamp (defaults to now).
        expire: Optional TTL in seconds (0 = no expiry).
        client: Optional registry client.

    Returns:
        Result from Redis (the object ID).
    """
    if len(keys) < 2:
        raise ValueError("At least one key and a value are required")

    if client is None:
        client = await get_client()

    if mod_time is None:
        mod_time = time.time()

    script_suffix = """
    local len = txwtf.core.tablelength(KEYS)
    local key_list = { unpack(KEYS, 1, len-2) }
    local value = KEYS[len-1]
    local mod_time = KEYS[len]
    return txwtf.core.obj_set(key_list, value, mod_time, ARGV[1])
    """

    key_list = [str(k) for k in keys[:-1]]
    key_list.append(marshall_out(keys[-1]))  # value
    key_list.append(marshall_out(mod_time))  # mod_time

    return await client.eval_script(
        "txwtf.core.obj_set",
        script_suffix=script_suffix,
        keys=key_list,
        args=[expire],
    )


async def object_values(
    *keys: Any,
    depth: int = 256,
    start: int = 0,
    stop: int = -1,
    client: Optional[RegistryClient] = None,
) -> Any:
    """
    Get all values in a subtree of the registry.

    Args:
        keys: Key path to the subtree root.
        depth: Maximum depth to traverse.
        start: Start index for list slicing.
        stop: Stop index for list slicing (-1 = end).
        client: Optional registry client.

    Returns:
        Dict/list structure of values in the subtree.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    return txwtf.core.get_all_values(
      txwtf.core.obj_id(KEYS), ARGV[1], ARGV[2], ARGV[3])
    """

    key_list = [str(k) for k in keys]
    args = [int(depth), int(start), int(stop)]

    result = await client.eval_script(
        "txwtf.core.obj_id",
        "txwtf.core.get_all_values",
        script_suffix=script_suffix,
        keys=key_list,
        args=args,
    )

    # Decode and marshall in all values
    decoded = [item.decode() if isinstance(item, bytes) else item for item in result]
    marshalled = [marshall_in(rv) for rv in decoded]

    # Inflate the flattened list into a dict tree
    values = _inflate_list(marshalled)

    # Marshall in the keys to handle numeric keys correctly
    keys = [marshall_in(str(k)) for k in keys]

    # Navigate to the requested subtree
    if values:
        for key in [get_root_id()] + list(keys):
            if _is_index(key):
                key = int(key)
            if isinstance(values, dict) and key in values:
                values = values[key]
            elif (
                isinstance(values, list) and isinstance(key, int) and key < len(values)
            ):
                values = values[key]
            else:
                return {}

    return values


async def object_set_values(
    *keys: Any,
    mod_time: Optional[float] = None,
    expire: int = 0,
    client: Optional[RegistryClient] = None,
) -> Any:
    """
    Set multiple values in the registry hierarchy.

    Like object_set, but if the value is a dict/list, recursively
    sets all nested values.

    Args:
        keys: Key path followed by the value (dict/list or scalar).
        mod_time: Optional modification timestamp.
        expire: Optional TTL in seconds.
        client: Optional registry client.

    Returns:
        Result from Redis.
    """
    if len(keys) < 1:
        raise ValueError("At least a value is required")

    if len(keys) == 1 and not isinstance(keys[0], (dict, list, tuple)):
        raise ValueError("Single argument must be a dict/list")

    if client is None:
        client = await get_client()

    if mod_time is None:
        mod_time = time.time()

    prefix = keys[:-1]
    value = keys[-1]

    # For scalar values, use simple set
    if not isinstance(value, (dict, list, tuple)):
        return await object_set(*keys, mod_time=mod_time, expire=expire, client=client)

    # For collections, collapse and set all values atomically
    collapsed = _collapse_dict(value, list(prefix))

    # Marshall out all values in the collapsed list
    i = 0
    while i < len(collapsed):
        num_args = collapsed[i]
        collapsed[i + num_args] = marshall_out(collapsed[i + num_args])
        i += num_args + 1

    script_suffix = """
    return txwtf.core.set_all_values(KEYS, ARGV[1], ARGV[2])
    """

    args = [marshall_out(mod_time), expire]

    return await client.eval_script(
        "txwtf.core.set_all_values",
        script_suffix=script_suffix,
        keys=collapsed,
        args=args,
    )


async def object_delete(
    *keys: Any,
    mod_time: Optional[float] = None,
    client: Optional[RegistryClient] = None,
) -> Any:
    """
    Delete an object from the registry.

    Args:
        keys: Key path to the object to delete.
        mod_time: Optional modification timestamp.
        client: Optional registry client.

    Returns:
        Result from Redis.
    """
    if client is None:
        client = await get_client()

    if mod_time is None:
        mod_time = time.time()

    script_suffix = """
    return txwtf.core.obj_del(KEYS, ARGV[1])
    """

    key_list = [str(k) for k in keys]
    args = [marshall_out(mod_time)]

    return await client.eval_script(
        "txwtf.core.obj_del",
        script_suffix=script_suffix,
        keys=key_list,
        args=args,
    )


async def object_find(
    *keys: Any,
    pattern: str = ".*",
    depth: int = 256,
    client: Optional[RegistryClient] = None,
) -> List[List[Any]]:
    """
    Find objects matching a pattern in the registry.

    Args:
        keys: Key path to start the search from.
        pattern: Regex pattern to match against keys.
        depth: Maximum depth to search.
        client: Optional registry client.

    Returns:
        List of key paths matching the pattern.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    local obj_id = txwtf.core.obj_id(KEYS)
    if obj_id == nil then
      return {}
    end
    local pattern = ARGV[1]
    local depth = tonumber(ARGV[2])
    return txwtf.core.obj_find(obj_id, pattern, depth)
    """

    key_list = [str(k) for k in keys]
    args = [pattern, str(depth)]

    return await client.eval_script(
        "txwtf.core.obj_find",
        script_suffix=script_suffix,
        keys=key_list,
        args=args,
    )


async def object_children(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> Set[Any]:
    """
    Get the child keys of an object.

    Args:
        keys: Key path to the object.
        client: Optional registry client.

    Returns:
        Set of child key names.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    local obj_id = txwtf.core.obj_id(KEYS)
    if obj_id == nil then
      return nil
    end
    return txwtf.core.obj_child_keys(obj_id)
    """

    key_list = [str(k) for k in keys]

    result = await client.eval_script(
        "txwtf.core.obj_id",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )

    if result is None:
        return set()

    decoded = [val.decode() if isinstance(val, bytes) else val for val in result]
    return set([marshall_in(val) for val in decoded])


async def object_num_children(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> Optional[int]:
    """
    Get the number of children for an object.

    Args:
        keys: Key path to the object.
        client: Optional registry client.

    Returns:
        Number of children, or None if object doesn't exist.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    local obj_id = txwtf.core.obj_id(KEYS)
    if obj_id == nil then
      return nil
    end
    return txwtf.core.num_children(obj_id)
    """

    key_list = [str(k) for k in keys]

    return await client.eval_script(
        "txwtf.core.obj_id",
        "txwtf.core.num_children",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )


async def object_key(
    obj_id: str,
    client: Optional[RegistryClient] = None,
) -> Optional[List[Any]]:
    """
    Get the key path for an object ID.

    Args:
        obj_id: The object ID to look up.
        client: Optional registry client.

    Returns:
        List of keys from root to this object, or None.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    return txwtf.core.object_key(KEYS[1])
    """

    result = await client.eval_script(
        "txwtf.core.object_key",
        script_suffix=script_suffix,
        keys=[obj_id],
        args=[],
    )

    if result is None:
        return None

    return [marshall_in(item.decode()) if item else None for item in result]


async def object_increment(
    *keys: Any,
    mod_time: Optional[float] = None,
    client: Optional[RegistryClient] = None,
) -> Any:
    """
    Increment a numeric value in the registry.

    The last element of keys is the amount to increment by.

    Args:
        keys: Key path followed by the increment amount.
        mod_time: Optional modification timestamp.
        client: Optional registry client.

    Returns:
        The new value after incrementing.
    """
    if len(keys) < 2:
        raise ValueError("At least one key and an increment value are required")

    if client is None:
        client = await get_client()

    if mod_time is None:
        mod_time = time.time()

    script_suffix = """
    local len = txwtf.core.tablelength(KEYS)
    local key_list = { unpack(KEYS, 1, len-2) }
    local value = KEYS[len-1]
    local mod_time = KEYS[len]
    return txwtf.core.obj_inc(key_list, value, mod_time)
    """

    key_list = [str(k) for k in keys[:-1]]
    key_list.append(marshall_out(keys[-1]))
    key_list.append(marshall_out(mod_time))

    result = await client.eval_script(
        "txwtf.core.obj_inc",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )

    if result is not None:
        return marshall_in(result.decode())
    return None


async def object_increment_int(
    *keys: Any,
    mod_time: Optional[float] = None,
    client: Optional[RegistryClient] = None,
) -> Optional[int]:
    """
    Increment an integer value in the registry.

    Args:
        keys: Key path followed by the increment amount.
        mod_time: Optional modification timestamp.
        client: Optional registry client.

    Returns:
        The new integer value after incrementing.
    """
    if len(keys) < 2:
        raise ValueError("At least one key and an increment value are required")

    if client is None:
        client = await get_client()

    if mod_time is None:
        mod_time = time.time()

    script_suffix = """
    local len = txwtf.core.tablelength(KEYS)
    local key_list = { unpack(KEYS, 1, len-2) }
    local value = KEYS[len-1]
    local mod_time = KEYS[len]
    return txwtf.core.obj_inc_int(key_list, value, mod_time)
    """

    key_list = [str(k) for k in keys[:-1]]
    key_list.append(marshall_out(keys[-1]))
    key_list.append(marshall_out(mod_time))

    return await client.eval_script(
        "txwtf.core.obj_inc",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )


async def has_object(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> bool:
    """
    Check if an object exists at the given key path.

    Args:
        keys: Key path to check.
        client: Optional registry client.

    Returns:
        True if the object exists.
    """
    obj_id = await object_id(*keys, client=client)
    return obj_id is not None


async def list_length(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> Optional[int]:
    """
    Get the length of a list at the given key path.

    Args:
        keys: Key path to the list.
        client: Optional registry client.

    Returns:
        The list length, or None if not a list.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    return txwtf.core._obj_llen(KEYS)
    """

    key_list = [str(k) for k in keys]

    return await client.eval_script(
        "txwtf.core.obj_conv",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )


async def has_list(
    *keys: Any,
    client: Optional[RegistryClient] = None,
) -> bool:
    """
    Check if a list exists at the given key path.

    Args:
        keys: Key path to check.
        client: Optional registry client.

    Returns:
        True if a list exists at this path.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    return txwtf.core._obj_has_list(KEYS)
    """

    key_list = [str(k) for k in keys]

    result = await client.eval_script(
        "txwtf.core.obj_conv",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )

    return bool(result)


async def move_to_list(
    *keys: Any,
    mod_time: Optional[float] = None,
    client: Optional[RegistryClient] = None,
) -> None:
    """
    Convert hash-based child objects to a native Redis list.

    This operation:
    1. Collects all child keys that are valid indices (0, 1, 2, ...)
    2. Creates a Redis list at obj_id::list with the values
    3. Removes the index keys from the hash object
    4. Fills gaps with None (NIL sentinel)

    This is useful for improving performance when storing arrays
    that will be accessed sequentially or by index.

    Args:
        keys: Key path to the object to convert.
        mod_time: Optional modification timestamp.
        client: Optional registry client.
    """
    if client is None:
        client = await get_client()

    if mod_time is None:
        mod_time = time.time()

    script_suffix = """
    local len = txwtf.core.tablelength(KEYS)
    local key_list = { unpack(KEYS, 1, len-1) }
    local mod_time = KEYS[len]
    txwtf.core._obj_move_to_list(key_list, mod_time)
    return 1
    """

    key_list = [str(k) for k in keys]
    key_list.append(marshall_out(mod_time))

    await client.eval_script(
        "txwtf.core.obj_conv",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )


async def move_from_list(
    *keys: Any,
    mod_time: Optional[float] = None,
    client: Optional[RegistryClient] = None,
) -> None:
    """
    Convert a native Redis list back to hash-based child objects.

    This operation:
    1. Reads the Redis list at obj_id::list
    2. Creates hash object children for each non-nil element
    3. Deletes the Redis list
    4. Nil values are NOT copied back (sparse arrays become dense)

    Args:
        keys: Key path to the object to convert.
        mod_time: Optional modification timestamp.
        client: Optional registry client.
    """
    if client is None:
        client = await get_client()

    if mod_time is None:
        mod_time = time.time()

    script_suffix = """
    local len = txwtf.core.tablelength(KEYS)
    local key_list = { unpack(KEYS, 1, len-1) }
    local mod_time = KEYS[len]
    txwtf.core._obj_move_from_list(key_list, mod_time)
    return 1
    """

    key_list = [str(k) for k in keys]
    key_list.append(marshall_out(mod_time))

    await client.eval_script(
        "txwtf.core.obj_conv",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )


async def get_list(
    *keys: Any,
    start: int = 0,
    stop: int = -1,
    client: Optional[RegistryClient] = None,
) -> List[Any]:
    """
    Get the native Redis list for an object, if one exists.

    Args:
        keys: Key path to the object.
        start: Start index (0-based, inclusive).
        stop: Stop index (-1 for end, inclusive).
        client: Optional registry client.

    Returns:
        List of values (may include None for gaps).
        Empty list if no list exists.
    """
    if client is None:
        client = await get_client()

    script_suffix = """
    local len = txwtf.core.tablelength(KEYS)
    local key_list = { unpack(KEYS, 1, len-2) }
    local start = tonumber(KEYS[len-1])
    local stop = tonumber(KEYS[len])
    return txwtf.core._obj_list(key_list, start, stop)
    """

    key_list = [str(k) for k in keys]
    key_list.append(str(start))
    key_list.append(str(stop))

    result = await client.eval_script(
        "txwtf.core.obj_conv",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )

    if result is None:
        return []

    # Decode and unmarshall the list elements
    decoded = []
    for item in result:
        if isinstance(item, bytes):
            item = item.decode()
        # Get the actual value from the object ID
        if item and item != NIL_SENTINEL:
            # item is an object ID, fetch its value
            obj = await object_get_by_id(item, client=client)
            if obj and "value" in obj:
                decoded.append(marshall_in(obj["value"]))
            else:
                decoded.append(None)
        else:
            decoded.append(None)

    return decoded


async def ensure_list_exists(
    *keys: Any,
    mod_time: Optional[float] = None,
    expire: Optional[int] = None,
    client: Optional[RegistryClient] = None,
) -> None:
    """
    Ensure a native Redis list exists for the object.

    If the object has index-like children but no list, this will
    convert them to a list. If a list already exists, this is a no-op.

    Args:
        keys: Key path to the object.
        mod_time: Optional modification timestamp.
        expire: Optional TTL in seconds.
        client: Optional registry client.
    """
    if client is None:
        client = await get_client()

    if mod_time is None:
        mod_time = time.time()

    script_suffix = """
    local len = txwtf.core.tablelength(KEYS)
    local key_list = { unpack(KEYS, 1, len-2) }
    local mod_time = KEYS[len-1]
    local expire = KEYS[len]
    if expire == "" then expire = nil else expire = tonumber(expire) end
    txwtf.core._ensure_list_exists(key_list, mod_time, expire)
    return 1
    """

    key_list = [str(k) for k in keys]
    key_list.append(marshall_out(mod_time))
    key_list.append(str(expire) if expire is not None else "")

    await client.eval_script(
        "txwtf.core.obj_list",
        script_suffix=script_suffix,
        keys=key_list,
        args=[],
    )


async def list_push(
    *keys: Any,
    values: List[Any],
    mod_time: Optional[float] = None,
    expire: Optional[int] = None,
    client: Optional[RegistryClient] = None,
) -> int:
    """
    Push values onto the beginning of a list (lpush).

    Args:
        keys: Key path to the list.
        values: Values to push onto the list.
        mod_time: Optional modification timestamp.
        expire: Optional TTL in seconds.
        client: Optional registry client.

    Returns:
        The new length of the list.
    """
    if client is None:
        client = await get_client()

    if mod_time is None:
        mod_time = time.time()

    script_suffix = """
    local len = txwtf.core.tablelength(KEYS)
    local key_list = { unpack(KEYS, 1, len-3) }
    local mod_time = KEYS[len-2]
    local expire = KEYS[len-1]
    local num_values = tonumber(KEYS[len])
    if expire == "" then expire = nil else expire = tonumber(expire) end

    -- values are in ARGV
    local values = {}
    for i=1,num_values do
      table.insert(values, ARGV[i])
    end

    return txwtf.core.obj_lpush(key_list, values, mod_time, expire)
    """

    key_list = [str(k) for k in keys]
    key_list.append(marshall_out(mod_time))
    key_list.append(str(expire) if expire is not None else "")
    key_list.append(str(len(values)))

    args = [marshall_out(v) for v in values]

    result = await client.eval_script(
        "txwtf.core.obj_list",
        script_suffix=script_suffix,
        keys=key_list,
        args=args,
    )

    return int(result) if result else 0


async def flush_registry(
    client: Optional[RegistryClient] = None,
) -> None:
    """
    Flush all registry data from Redis.

    WARNING: This deletes all data in the current Redis database.

    Args:
        client: Optional registry client.
    """
    if client is None:
        client = await get_client()

    await client.flushdb()
