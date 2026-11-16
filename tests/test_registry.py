"""
Tests for the txwtf.core.registry module.

Tests cover:
- Marshalling (value serialization/deserialization)
- Utility functions (dict collapse/inflate, etc.)
- Client connection management
- Registry operations (set, get, delete, find, etc.)
- High-level API

Note: Tests requiring Redis are marked with @pytest.mark.redis and
will be skipped if Redis is not available. Use docker-compose.test.yml
to run Redis for integration tests.
"""

import pytest
from decimal import Decimal
from typing import Any, Dict, List

from txwtf.core.registry.marshalling import marshall_in, marshall_out, NIL_SENTINEL
from txwtf.core.registry.utils import (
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

# =============================================================================
# Marshalling Tests
# =============================================================================


class TestMarshalling:
    """Tests for value marshalling (serialization/deserialization)."""

    def test_marshall_out_string(self):
        """Test marshalling a string."""
        result = marshall_out("hello")
        assert result == "hello\n...\n"  # yaml adds trailing

    def test_marshall_out_int(self):
        """Test marshalling an integer."""
        result = marshall_out(42)
        # Ints that look like decimals get converted to string representation
        assert result == "42"

    def test_marshall_out_float(self):
        """Test marshalling a float."""
        result = marshall_out(3.14)
        assert result == "3.14"

    def test_marshall_out_decimal(self):
        """Test marshalling a Decimal."""
        result = marshall_out(Decimal("123.456"))
        assert result == "123.456"

    def test_marshall_out_none(self):
        """Test marshalling None."""
        result = marshall_out(None)
        assert result == NIL_SENTINEL

    def test_marshall_out_dict(self):
        """Test marshalling a dictionary."""
        result = marshall_out({"key": "value"})
        assert "key: value" in result

    def test_marshall_out_list(self):
        """Test marshalling a list."""
        result = marshall_out([1, 2, 3])
        assert "- 1" in result or "1" in result

    def test_marshall_in_string(self):
        """Test unmarshalling a string."""
        result = marshall_in("hello")
        assert result == "hello"

    def test_marshall_in_int(self):
        """Test unmarshalling an integer string."""
        result = marshall_in("42")
        assert result == 42

    def test_marshall_in_decimal(self):
        """Test unmarshalling a decimal string."""
        result = marshall_in("123.456")
        assert result == Decimal("123.456")

    def test_marshall_in_nil(self):
        """Test unmarshalling the NIL sentinel."""
        result = marshall_in(NIL_SENTINEL)
        assert result is None

    def test_marshall_in_yaml_dict(self):
        """Test unmarshalling a YAML dict."""
        result = marshall_in("key: value\n")
        assert result == {"key": "value"}

    def test_marshall_roundtrip_dict(self):
        """Test roundtrip for a complex dict."""
        original = {"nested": {"value": 42}, "list": [1, 2, 3]}
        marshalled = marshall_out(original)
        result = marshall_in(marshalled)
        assert result == original

    def test_marshall_roundtrip_decimal(self):
        """Test roundtrip for Decimal values."""
        original = Decimal("999.123456789")
        marshalled = marshall_out(original)
        result = marshall_in(marshalled)
        assert result == original


# =============================================================================
# Utility Function Tests
# =============================================================================


class TestGetLeaves:
    """Tests for _get_leaves function."""

    def test_get_leaves_flat_dict(self):
        """Test getting leaves from a flat dict."""
        result = _get_leaves([], {"a": 1, "b": 2})
        assert set([tuple(r[0]) for r in result]) == {("a",), ("b",)}
        assert set([r[1] for r in result]) == {1, 2}

    def test_get_leaves_nested_dict(self):
        """Test getting leaves from a nested dict."""
        result = _get_leaves([], {"a": {"b": 1}})
        assert result == [(["a", "b"], 1)]

    def test_get_leaves_with_list(self):
        """Test getting leaves from a structure with lists."""
        result = _get_leaves([], {"items": [10, 20]})
        assert len(result) == 2
        paths = [tuple(r[0]) for r in result]
        assert ("items", 0) in paths
        assert ("items", 1) in paths

    def test_get_leaves_scalar(self):
        """Test getting leaves from a scalar value."""
        result = _get_leaves(["prefix"], 42)
        assert result == [(["prefix"], 42)]

    def test_get_leaves_empty_dict(self):
        """Test getting leaves from an empty dict."""
        result = _get_leaves([], {})
        assert result == []


class TestGetDepth:
    """Tests for _get_depth function."""

    def test_depth_flat_dict(self):
        """Test depth of a flat dict."""
        assert _get_depth({"a": 1, "b": 2}) == 1

    def test_depth_nested_dict(self):
        """Test depth of a nested dict."""
        assert _get_depth({"a": {"b": {"c": 1}}}) == 3

    def test_depth_mixed(self):
        """Test depth with mixed nesting."""
        assert _get_depth({"a": 1, "b": {"c": {"d": 2}}}) == 3


class TestCollapseInflate:
    """Tests for _collapse_dict and _inflate_list functions."""

    def test_collapse_simple(self):
        """Test collapsing a simple dict."""
        result = _collapse_dict({"a": 1})
        # Format: [num_args, key1, value, ...]
        assert result == [2, "a", 1]

    def test_collapse_nested(self):
        """Test collapsing a nested dict."""
        result = _collapse_dict({"a": {"b": 1}})
        assert result == [3, "a", "b", 1]

    def test_collapse_with_prefix(self):
        """Test collapsing with a prefix."""
        result = _collapse_dict({"a": 1}, prefix=["root"])
        assert result == [3, "root", "a", 1]

    def test_inflate_simple(self):
        """Test inflating a simple collapsed list."""
        result = _inflate_list([2, "a", 1])
        assert result == {"a": 1}

    def test_inflate_nested(self):
        """Test inflating a nested collapsed list."""
        result = _inflate_list([3, "a", "b", 1])
        assert result == {"a": {"b": 1}}

    def test_roundtrip(self):
        """Test collapse/inflate roundtrip."""
        original = {"a": {"b": 1}, "c": 2}
        collapsed = _collapse_dict(original)
        result = _inflate_list(collapsed)
        assert result == original

    def test_roundtrip_with_list(self):
        """Test collapse/inflate roundtrip with lists."""
        original = {"items": [10, 20, 30]}
        collapsed = _collapse_dict(original)
        result = _inflate_list(collapsed)
        # Lists become nested dicts/lists after roundtrip
        # The structure is reconstructed based on integer keys
        assert result == {"items": [10, 20, 30]}


class TestIsIndex:
    """Tests for _is_index function."""

    def test_is_index_positive_int(self):
        """Test with a positive integer."""
        assert _is_index(0) is True
        assert _is_index(1) is True
        assert _is_index(100) is True

    def test_is_index_negative_int(self):
        """Test with a negative integer."""
        assert _is_index(-1) is False
        assert _is_index(-100) is False

    def test_is_index_string(self):
        """Test with a string."""
        assert _is_index("foo") is False
        assert _is_index("0") is False  # Without check_cast

    def test_is_index_string_with_cast(self):
        """Test with a string and check_cast=True."""
        assert _is_index("5", check_cast=True) is True
        assert _is_index("-1", check_cast=True) is False
        assert _is_index("foo", check_cast=True) is False

    def test_is_index_bool(self):
        """Test that booleans are not considered indices."""
        assert _is_index(True) is False
        assert _is_index(False) is False


class TestSetListValue:
    """Tests for _set_list_value function."""

    def test_set_existing_index(self):
        """Test setting an existing index."""
        lst = [1, 2, 3]
        _set_list_value(lst, 1, 99)
        assert lst == [1, 99, 3]

    def test_set_beyond_length(self):
        """Test setting an index beyond the list length."""
        lst = [1, 2]
        _set_list_value(lst, 5, 99)
        assert lst == [1, 2, None, None, None, 99]

    def test_set_with_fill_value(self):
        """Test setting with a custom fill value."""
        lst = [1]
        _set_list_value(lst, 3, 99, fill_value=0)
        assert lst == [1, 0, 0, 99]


class TestSetDictValue:
    """Tests for _set_dict_value function."""

    def test_set_simple(self):
        """Test setting a simple value."""
        d = {}
        _set_dict_value(d, "a", 1)
        assert d == {"a": 1}

    def test_set_nested(self):
        """Test setting a nested value."""
        d = {}
        _set_dict_value(d, "a", "b", 1)
        assert d == {"a": {"b": 1}}

    def test_set_deeply_nested(self):
        """Test setting a deeply nested value."""
        d = {}
        _set_dict_value(d, "a", "b", "c", "d", 1)
        assert d == {"a": {"b": {"c": {"d": 1}}}}

    def test_set_preserves_siblings(self):
        """Test that setting preserves sibling values."""
        d = {"a": {"existing": True}}
        _set_dict_value(d, "a", "new", 1)
        assert d == {"a": {"existing": True, "new": 1}}


class TestSetDict:
    """Tests for _set_dict function."""

    def test_set_dict_scalar(self):
        """Test setting a scalar value."""
        d = {}
        _set_dict(d, "key", "value")
        assert d == {"key": "value"}

    def test_set_dict_mapping(self):
        """Test setting a mapping value."""
        d = {}
        _set_dict(d, "root", {"a": 1, "b": 2})
        assert d == {"root": {"a": 1, "b": 2}}

    def test_set_dict_merge(self):
        """Test that setting a mapping merges with existing."""
        d = {"root": {"existing": True}}
        _set_dict(d, "root", {"new": 1})
        assert d == {"root": {"existing": True, "new": 1}}


class TestRmDictValue:
    """Tests for _rm_dict_value function."""

    def test_rm_simple(self):
        """Test removing a simple key."""
        d = {"a": 1, "b": 2}
        _rm_dict_value(d, "a")
        assert d == {"b": 2}

    def test_rm_nested(self):
        """Test removing a nested key."""
        d = {"a": {"b": 1, "c": 2}}
        _rm_dict_value(d, "a", "b")
        assert d == {"a": {"c": 2}}

    def test_rm_invalid_key(self):
        """Test removing a non-existent key raises error."""
        d = {"a": 1}
        with pytest.raises((RuntimeError, KeyError)):
            _rm_dict_value(d, "nonexistent")


# =============================================================================
# Redis Integration Tests (require Redis via Docker)
# =============================================================================


@pytest.mark.redis
class TestRegistryClient:
    """Tests for RegistryClient (requires Redis via Docker)."""

    async def test_connect_close(self, redis_client):
        """Test connecting and closing."""
        assert redis_client._client is not None
        await redis_client.close()
        assert redis_client._client is None
        # Reconnect so the fixture teardown can clean up properly
        await redis_client.connect()

    async def test_get_lua_code(self, redis_client):
        """Test Lua code loading."""
        code = redis_client.get_lua_code("txwtf.init", "txwtf.core.obj_set")
        assert "txwtf" in code
        assert "obj_set" in code


@pytest.mark.redis
class TestRegistryOperations:
    """Tests for registry operations (requires Redis via Docker)."""

    async def test_object_set_get(self, redis_client):
        """Test setting and getting a value."""
        from txwtf.core.registry import ops

        await ops.object_set("test", "key", "value", client=redis_client)
        result = await ops.object_values("test", "key", client=redis_client)
        assert result == "value"

    async def test_object_set_nested(self, redis_client):
        """Test setting and getting nested values."""
        from txwtf.core.registry import ops

        await ops.object_set("a", "b", "c", 42, client=redis_client)
        result = await ops.object_values("a", client=redis_client)
        assert result == {"b": {"c": 42}}

    async def test_object_set_values_dict(self, redis_client):
        """Test setting a dict of values."""
        from txwtf.core.registry import ops

        data = {"key1": "val1", "key2": {"nested": True}}
        await ops.object_set_values("root", data, client=redis_client)
        result = await ops.object_values("root", client=redis_client)
        assert result["key1"] == "val1"
        assert result["key2"]["nested"] is True

    async def test_object_delete(self, redis_client):
        """Test deleting an object."""
        from txwtf.core.registry import ops

        await ops.object_set("to_delete", "value", client=redis_client)
        assert await ops.has_object("to_delete", client=redis_client)

        await ops.object_delete("to_delete", client=redis_client)
        assert not await ops.has_object("to_delete", client=redis_client)

    async def test_object_children(self, redis_client):
        """Test listing children."""
        from txwtf.core.registry import ops

        await ops.object_set("parent", "child1", 1, client=redis_client)
        await ops.object_set("parent", "child2", 2, client=redis_client)

        children = await ops.object_children("parent", client=redis_client)
        assert "child1" in children
        assert "child2" in children

    async def test_object_increment(self, redis_client):
        """Test incrementing a value."""
        from txwtf.core.registry import ops

        await ops.object_set("counter", 0, client=redis_client)
        result = await ops.object_increment("counter", 5, client=redis_client)
        assert result == 5

        result = await ops.object_increment("counter", 3, client=redis_client)
        assert result == 8


@pytest.mark.redis
class TestListConversion:
    """Tests for list conversion (Python list <-> Redis native list).

    These tests cover the functionality ported from atxcf-catx's
    redis-list-objects branch.
    """

    async def test_move_to_list_basic(self, redis_client):
        """Test converting dict with index keys to native Redis list."""
        from txwtf.core.registry import ops

        # Set values with index-like keys
        await ops.object_set("test", 0, "first", client=redis_client)
        await ops.object_set("test", 1, "second", client=redis_client)
        await ops.object_set("test", 2, "third", client=redis_client)

        # Verify it's stored as hash children initially
        assert not await ops.has_list("test", client=redis_client)

        # Convert to native list
        await ops.move_to_list("test", client=redis_client)

        # Now it should have a list
        assert await ops.has_list("test", client=redis_client)
        assert await ops.list_length("test", client=redis_client) == 3

    async def test_move_to_list_sparse(self, redis_client):
        """Test converting sparse dict to list (gaps filled with None)."""
        from txwtf.core.registry import ops

        # Set values with gaps
        await ops.object_set("sparse", 0, "zero", client=redis_client)
        await ops.object_set("sparse", 2, "two", client=redis_client)
        await ops.object_set("sparse", 4, "four", client=redis_client)

        # Convert to native list
        await ops.move_to_list("sparse", client=redis_client)

        # Should have 5 elements (0-4) with gaps filled
        assert await ops.list_length("sparse", client=redis_client) == 5

    async def test_move_to_list_idempotent(self, redis_client):
        """Test that calling move_to_list twice is safe."""
        from txwtf.core.registry import ops

        await ops.object_set("test", 0, "a", client=redis_client)
        await ops.object_set("test", 1, "b", client=redis_client)

        # Convert twice
        await ops.move_to_list("test", client=redis_client)
        await ops.move_to_list("test", client=redis_client)

        # Should still be valid
        assert await ops.has_list("test", client=redis_client)
        assert await ops.list_length("test", client=redis_client) == 2

    async def test_move_from_list_basic(self, redis_client):
        """Test converting native Redis list back to hash children."""
        from txwtf.core.registry import ops

        # Set up and convert to list
        await ops.object_set("test", 0, "first", client=redis_client)
        await ops.object_set("test", 1, "second", client=redis_client)
        await ops.move_to_list("test", client=redis_client)
        assert await ops.has_list("test", client=redis_client)

        # Convert back to hash
        await ops.move_from_list("test", client=redis_client)

        # Should no longer have a list
        assert not await ops.has_list("test", client=redis_client)

        # Children should still exist
        children = await ops.object_children("test", client=redis_client)
        assert 0 in children or "0" in children
        assert 1 in children or "1" in children

    async def test_move_from_list_sparse(self, redis_client):
        """Test that None values are not copied back from list."""
        from txwtf.core.registry import ops

        # Set values with gaps
        await ops.object_set("sparse", 0, "zero", client=redis_client)
        await ops.object_set("sparse", 2, "two", client=redis_client)

        await ops.move_to_list("sparse", client=redis_client)
        # List has 3 elements (0, None, 2)
        assert await ops.list_length("sparse", client=redis_client) == 3

        await ops.move_from_list("sparse", client=redis_client)

        # Only 2 children (Nil values not copied back)
        num_children = await ops.object_num_children("sparse", client=redis_client)
        assert num_children == 2

    async def test_get_list(self, redis_client):
        """Test getting list values directly."""
        from txwtf.core.registry import ops

        await ops.object_set("mylist", 0, "a", client=redis_client)
        await ops.object_set("mylist", 1, "b", client=redis_client)
        await ops.object_set("mylist", 2, "c", client=redis_client)
        await ops.move_to_list("mylist", client=redis_client)

        # Get the list
        result = await ops.get_list("mylist", client=redis_client)
        assert len(result) == 3
        assert result[0] == "a"
        assert result[1] == "b"
        assert result[2] == "c"

    async def test_get_list_range(self, redis_client):
        """Test getting a range from a list."""
        from txwtf.core.registry import ops

        for i in range(5):
            await ops.object_set("range_test", i, f"val_{i}", client=redis_client)
        await ops.move_to_list("range_test", client=redis_client)

        # Get middle range
        result = await ops.get_list("range_test", start=1, stop=3, client=redis_client)
        assert len(result) == 3
        assert result[0] == "val_1"
        assert result[2] == "val_3"

    async def test_get_list_empty(self, redis_client):
        """Test getting a list that doesn't exist."""
        from txwtf.core.registry import ops

        result = await ops.get_list("nonexistent", client=redis_client)
        assert result == []

    async def test_has_list_false(self, redis_client):
        """Test has_list when object has no list."""
        from txwtf.core.registry import ops

        await ops.object_set("no_list", "key", "value", client=redis_client)
        assert not await ops.has_list("no_list", client=redis_client)

    async def test_list_length(self, redis_client):
        """Test list length."""
        from txwtf.core.registry import ops

        for i in range(10):
            await ops.object_set("len_test", i, f"v{i}", client=redis_client)
        await ops.move_to_list("len_test", client=redis_client)

        length = await ops.list_length("len_test", client=redis_client)
        assert length == 10

    async def test_ensure_list_exists(self, redis_client):
        """Test ensure_list_exists creates a list if needed."""
        from txwtf.core.registry import ops

        await ops.object_set("ensure", 0, "a", client=redis_client)
        await ops.object_set("ensure", 1, "b", client=redis_client)

        assert not await ops.has_list("ensure", client=redis_client)

        await ops.ensure_list_exists("ensure", client=redis_client)

        assert await ops.has_list("ensure", client=redis_client)

    async def test_ensure_list_exists_noop(self, redis_client):
        """Test ensure_list_exists is a noop when list exists."""
        from txwtf.core.registry import ops

        await ops.object_set("ensure2", 0, "a", client=redis_client)
        await ops.move_to_list("ensure2", client=redis_client)

        # Already has list
        assert await ops.has_list("ensure2", client=redis_client)

        # Should be a noop
        await ops.ensure_list_exists("ensure2", client=redis_client)

        assert await ops.has_list("ensure2", client=redis_client)
        assert await ops.list_length("ensure2", client=redis_client) == 1

    async def test_mixed_keys_not_converted(self, redis_client):
        """Test that non-index keys are not converted to list."""
        from txwtf.core.registry import ops

        # Mix of index and non-index keys
        await ops.object_set("mixed", "name", "Alice", client=redis_client)
        await ops.object_set("mixed", "age", 30, client=redis_client)

        await ops.move_to_list("mixed", client=redis_client)

        # No list should be created (no valid indices)
        assert not await ops.has_list("mixed", client=redis_client)

        # Original keys should remain
        children = await ops.object_children("mixed", client=redis_client)
        assert "name" in children
        assert "age" in children

    async def test_string_index_coercion(self, redis_client):
        """Test that string indices are coerced to ints for list."""
        from txwtf.core.registry import ops

        # Use string keys that look like indices
        await ops.object_set("coerce", "0", "zero", client=redis_client)
        await ops.object_set("coerce", "1", "one", client=redis_client)
        await ops.object_set("coerce", "2", "two", client=redis_client)

        await ops.move_to_list("coerce", client=redis_client)

        # Should have a list
        assert await ops.has_list("coerce", client=redis_client)
        assert await ops.list_length("coerce", client=redis_client) == 3

    async def test_object_get_by_id(self, redis_client):
        """Test getting an object by its ID directly."""
        from txwtf.core.registry import ops

        await ops.object_set("direct", "value", client=redis_client)
        obj_id = await ops.object_id("direct", client=redis_client)
        assert obj_id is not None

        obj = await ops.object_get_by_id(obj_id, client=redis_client)
        assert obj is not None
        assert "value" in obj

    async def test_roundtrip_list_to_values(self, redis_client):
        """Test full roundtrip: set list -> convert -> get values."""
        from txwtf.core.registry import ops

        # Original list
        original = ["apple", "banana", "cherry"]

        # Set via index keys
        for i, v in enumerate(original):
            await ops.object_set("fruits", i, v, client=redis_client)

        # Convert to native list
        await ops.move_to_list("fruits", client=redis_client)

        # Get back via object_values
        result = await ops.object_values("fruits", client=redis_client)

        # Should be a list-like structure
        assert len(result) == 3

    async def test_roundtrip_dict_index_values(self, redis_client):
        """Test roundtrip like atxcf test_core_redis__obj_list_0."""
        from txwtf.core.registry import ops

        # Matches atxcf test case
        test_vals = {1: "klownz", 2: "word", 4: "up"}

        for k, v in test_vals.items():
            await ops.object_set("atxcf_test", k, v, client=redis_client)

        # Before conversion
        assert not await ops.has_list("atxcf_test", client=redis_client)
        children = await ops.object_children("atxcf_test", client=redis_client)
        assert len(children) == 3

        # Convert to list
        await ops.move_to_list("atxcf_test", client=redis_client)
        assert await ops.has_list("atxcf_test", client=redis_client)

        # List should have 5 elements (0-4) with gaps
        length = await ops.list_length("atxcf_test", client=redis_client)
        assert length == 5

        # Convert back
        await ops.move_from_list("atxcf_test", client=redis_client)
        assert not await ops.has_list("atxcf_test", client=redis_client)

        # Should have 3 children (nil values not copied back)
        num_children = await ops.object_num_children("atxcf_test", client=redis_client)
        assert num_children == 3


@pytest.mark.redis
class TestHighLevelAPI:
    """Tests for high-level registry API (requires Redis via Docker)."""

    async def test_set_get_simple(self, registry_initialized):
        """Test simple set/get."""
        from txwtf.core.registry import set_registry, get_registry

        await set_registry("app", "theme", "dark")
        result = await get_registry("app", "theme")
        assert result == "dark"

    async def test_set_get_dict(self, registry_initialized):
        """Test setting and getting a dict."""
        from txwtf.core.registry import set_registry, get_registry

        config = {"theme": "dark", "font_size": 14}
        await set_registry("app", "config", config)
        result = await get_registry("app", "config")
        assert result["theme"] == "dark"
        assert result["font_size"] == 14

    async def test_has_registry(self, registry_initialized):
        """Test checking existence."""
        from txwtf.core.registry import set_registry, has_registry

        assert not await has_registry("nonexistent")
        await set_registry("exists", True)
        assert await has_registry("exists")

    async def test_remove_registry(self, registry_initialized):
        """Test removing a key."""
        from txwtf.core.registry import set_registry, has_registry, remove_registry

        await set_registry("to_remove", "value")
        assert await has_registry("to_remove")

        await remove_registry("to_remove")
        assert not await has_registry("to_remove")

    async def test_list_registry(self, registry_initialized):
        """Test listing children."""
        from txwtf.core.registry import set_registry, list_registry

        await set_registry("parent", "child1", 1)
        await set_registry("parent", "child2", 2)

        children = await list_registry("parent")
        assert "child1" in children
        assert "child2" in children

    async def test_inc_registry(self, registry_initialized):
        """Test incrementing."""
        from txwtf.core.registry import set_registry, inc_registry, get_registry

        await set_registry("counter", 0)
        await inc_registry("counter", 1)
        await inc_registry("counter", 1)

        result = await get_registry("counter")
        assert result == 2

    async def test_get_default(self, registry_initialized):
        """Test getting with a default value."""
        from txwtf.core.registry import get_registry

        result = await get_registry("nonexistent", default="default_value")
        assert result == "default_value"


# =============================================================================
# API Integration Tests (require Redis via Docker)
# =============================================================================


@pytest.mark.redis
class TestRegistryAPI:
    """Tests for the Registry REST API endpoints (requires Redis via Docker)."""

    async def test_set_value(self, registry_api_client):
        """Test setting a value via PUT."""
        response = await registry_api_client.put(
            "/registry/app/config/theme", json={"value": "dark"}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["path"] == "/app/config/theme"
        assert data["value"] == "dark"

    async def test_get_value(self, registry_api_client):
        """Test getting a value via GET."""
        # Set first
        await registry_api_client.put(
            "/registry/app/config/theme", json={"value": "dark"}
        )

        # Get it back
        response = await registry_api_client.get("/registry/app/config/theme")
        assert response.status_code == 200
        data = response.json()
        assert data["exists"] is True
        assert data["value"] == "dark"

    async def test_get_nonexistent(self, registry_api_client):
        """Test getting a nonexistent key."""
        response = await registry_api_client.get("/registry/nonexistent/path")
        assert response.status_code == 200
        data = response.json()
        assert data["exists"] is False

    async def test_get_subtree(self, registry_api_client):
        """Test getting an entire subtree."""
        # Set nested values
        await registry_api_client.put(
            "/registry/app/config", json={"value": {"theme": "dark", "font_size": 14}}
        )

        # Get the subtree
        response = await registry_api_client.get("/registry/app/config")
        assert response.status_code == 200
        data = response.json()
        assert data["exists"] is True
        assert data["value"]["theme"] == "dark"
        assert data["value"]["font_size"] == 14

    async def test_delete_value(self, registry_api_client):
        """Test deleting a value via DELETE."""
        # Set first
        await registry_api_client.put("/registry/to_delete/key", json={"value": "temp"})

        # Verify exists
        response = await registry_api_client.get("/registry/to_delete/key")
        assert response.json()["exists"] is True

        # Delete
        response = await registry_api_client.delete("/registry/to_delete/key")
        assert response.status_code == 200
        assert response.json()["deleted"] is True

        # Verify gone
        response = await registry_api_client.get("/registry/to_delete/key")
        assert response.json()["exists"] is False

    async def test_list_children(self, registry_api_client):
        """Test listing children via GET /_children."""
        # Set up some children
        await registry_api_client.put("/registry/parent/child1", json={"value": 1})
        await registry_api_client.put("/registry/parent/child2", json={"value": 2})

        # List children
        response = await registry_api_client.get("/registry/parent/_children")
        assert response.status_code == 200
        data = response.json()
        assert "child1" in data["children"]
        assert "child2" in data["children"]

    async def test_find(self, registry_api_client):
        """Test finding keys via POST /_find."""
        # Set up some values
        await registry_api_client.put(
            "/registry/app/settings/theme", json={"value": "dark"}
        )
        await registry_api_client.put(
            "/registry/app/settings/theme_alt", json={"value": "light"}
        )
        await registry_api_client.put("/registry/app/other", json={"value": "stuff"})

        # Find keys matching "theme"
        response = await registry_api_client.post(
            "/registry/app/_find", json={"pattern": "theme.*", "depth": 10}
        )
        assert response.status_code == 200
        data = response.json()
        # Should find theme and theme_alt
        paths = ["/".join(str(x) for x in m) for m in data["matches"]]
        assert any("theme" in p for p in paths)

    async def test_increment(self, registry_api_client):
        """Test incrementing via POST /_inc."""
        # Set initial value
        await registry_api_client.put("/registry/stats/counter", json={"value": 10})

        # Increment
        response = await registry_api_client.post(
            "/registry/stats/counter/_inc", json={"amount": 5}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["new_value"] == 15

        # Increment again
        response = await registry_api_client.post(
            "/registry/stats/counter/_inc", json={"amount": -3}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["new_value"] == 12

    async def test_root_path(self, registry_api_client):
        """Test accessing root path."""
        await registry_api_client.put(
            "/registry/root_key", json={"value": "root_value"}
        )

        # Get children at root
        response = await registry_api_client.get("/registry/_children")
        assert response.status_code == 200
        data = response.json()
        assert "children" in data
        assert "root_key" in data["children"]


# =============================================================================
# Client SDK Tests (require Redis via Docker)
# =============================================================================


@pytest.mark.redis
class TestRegistryClientSDK:
    """Tests for the TxwtfClient.registry API (requires Redis via Docker)."""

    async def test_client_set_get(self, registry_txwtf_client):
        """Test setting and getting via client."""
        client = registry_txwtf_client

        # Set a value
        result = await client.registry.set("app", "config", "theme", value="dark")
        assert result["value"] == "dark"

        # Get it back
        value = await client.registry.get("app", "config", "theme")
        assert value == "dark"

    async def test_client_get_default(self, registry_txwtf_client):
        """Test getting with default value via client."""
        client = registry_txwtf_client

        value = await client.registry.get("nonexistent", "key", default="fallback")
        assert value == "fallback"

    async def test_client_has(self, registry_txwtf_client):
        """Test checking existence via client."""
        client = registry_txwtf_client

        assert not await client.registry.has("check", "exists")

        await client.registry.set("check", "exists", value=True)
        assert await client.registry.has("check", "exists")

    async def test_client_delete(self, registry_txwtf_client):
        """Test deleting via client."""
        client = registry_txwtf_client

        await client.registry.set("to_delete", value="temp")
        assert await client.registry.has("to_delete")

        await client.registry.delete("to_delete")
        assert not await client.registry.has("to_delete")

    async def test_client_children(self, registry_txwtf_client):
        """Test listing children via client."""
        client = registry_txwtf_client

        await client.registry.set("parent", "child1", value=1)
        await client.registry.set("parent", "child2", value=2)

        children = await client.registry.children("parent")
        assert "child1" in children
        assert "child2" in children

    async def test_client_increment(self, registry_txwtf_client):
        """Test incrementing via client."""
        client = registry_txwtf_client

        await client.registry.set("counter", value=0)

        new_val = await client.registry.increment("counter", amount=5)
        assert new_val == 5

        new_val = await client.registry.increment("counter", amount=3)
        assert new_val == 8

    async def test_client_get_subtree(self, registry_txwtf_client):
        """Test getting a subtree via client."""
        client = registry_txwtf_client

        await client.registry.set(
            "app",
            "config",
            value={
                "theme": "dark",
                "font_size": 14,
            },
        )

        config = await client.registry.get("app", "config")
        assert config["theme"] == "dark"
        assert config["font_size"] == 14

    async def test_client_aliases(self, registry_txwtf_client):
        """Test that alias methods work (for core.registry compatibility)."""
        client = registry_txwtf_client

        # Test set_registry / get_registry
        await client.registry.set_registry("test", "key", value="value")
        result = await client.registry.get_registry("test", "key")
        assert result == "value"

        # Test has_registry
        assert await client.registry.has_registry("test", "key")

        # Test list_registry
        children = await client.registry.list_registry("test")
        assert "key" in children

        # Test remove_registry
        await client.registry.remove_registry("test", "key")
        assert not await client.registry.has_registry("test", "key")

    async def test_client_find(self, registry_txwtf_client):
        """Test finding keys via client."""
        client = registry_txwtf_client

        await client.registry.set("search", "theme_dark", value="dark")
        await client.registry.set("search", "theme_light", value="light")
        await client.registry.set("search", "other", value="stuff")

        matches = await client.registry.find("search", pattern="theme.*")
        # Should find theme_dark and theme_light
        paths = ["/".join(str(x) for x in m) for m in matches]
        matching = [p for p in paths if "theme" in p]
        assert len(matching) >= 2


@pytest.mark.redis
class TestRegistryLuaExistsChecks:
    """Regressions for ``redis.call("exists", ...)`` used as a boolean in Lua.

    EXISTS returns 0 or 1 and 0 is truthy in Lua, so ``if redis.call("exists",
    k)`` was always true and ``if not redis.call("exists", k)`` never fired.
    """

    async def test_object_ids_dangling_child(self, redis_client):
        """A child pointer whose hash is gone (e.g. expired) maps to None."""
        from txwtf.core.registry import ops

        await ops.object_set("dangle", "child", "v", client=redis_client)
        ids = await ops.object_ids("dangle", "child", client=redis_client)
        assert ids[-1] is not None

        # Simulate the child hash expiring while the parent still points at it.
        await redis_client.client.delete(ids[-1])

        ids = await ops.object_ids("dangle", "child", client=redis_client)
        assert len(ids) == 3
        assert ids[-1] is None
        assert await ops.object_id("dangle", "child", client=redis_client) is None

    async def test_object_ids_dangling_list_element(self, redis_client):
        """A list element whose hash is gone maps to None."""
        from txwtf.core.registry import ops

        await ops.object_set("dl", 0, "a", client=redis_client)
        await ops.object_set("dl", 1, "b", client=redis_client)
        await ops.move_to_list("dl", client=redis_client)
        ids = await ops.object_ids("dl", 1, client=redis_client)
        assert ids[-1] is not None

        await redis_client.client.delete(ids[-1])

        ids = await ops.object_ids("dl", 1, client=redis_client)
        assert len(ids) == 3
        assert ids[-1] is None

    async def test_getobj_depth_one_skips_list_children(self, redis_client):
        """getobj(id, 1) must not walk the list subtree.

        Walking it is O(list size) per call; on a big list that exceeds the
        Lua time limit and wedges the server with BUSY.
        """
        from txwtf.core.registry import ops

        for i in range(3):
            await ops.object_set("biglist", i, f"v{i}", client=redis_client)
        await ops.move_to_list("biglist", client=redis_client)
        obj_id = await ops.object_id("biglist", client=redis_client)

        async def num_children(depth: int) -> int:
            return await redis_client.eval_script(
                "txwtf.core.getobj",
                script_suffix="return #txwtf.core.getobj(KEYS[1], %d)[3]" % depth,
                keys=[obj_id],
                args=[],
            )

        assert await num_children(1) == 0
        assert await num_children(2) == 3
        assert await ops.get_list("biglist", client=redis_client) == ["v0", "v1", "v2"]
