"""
Registry utility functions.

Helper functions for manipulating hierarchical dict/list structures
used by the registry module.
"""

from collections.abc import Mapping
from typing import Any, List, Tuple, Union


def _get_leaves(abs_key: List[Any], s: Any) -> List[Tuple[List[Any], Any]]:
    """
    Returns the leaf nodes of a dict-of-dict tree as a list of tuples
    with a key path and the data at the leaf.

    Also handles nested lists in a similar way by treating them as
    mappings from integer indices to elements.

    Args:
        abs_key: The current key path (list of keys).
        s: The structure to traverse.

    Returns:
        List of (key_path, value) tuples for each leaf.

    Example:
        >>> _get_leaves([], {"a": {"b": 1}, "c": 2})
        [(['a', 'b'], 1), (['c'], 2)]
        >>> _get_leaves([], [10, 20])
        [([0], 10), ([1], 20)]
    """
    if isinstance(s, Mapping):
        leaves = []
        for key, value in s.items():
            leaf_key = abs_key + [key]
            leaves += _get_leaves(leaf_key, value)
        return leaves
    elif isinstance(s, (list, tuple)):
        leaves = []
        for key, value in enumerate(s):
            leaf_key = abs_key + [key]
            leaves += _get_leaves(leaf_key, value)
        return leaves
    return [(abs_key, s)]


def _get_depth(obj_d: Any) -> int:
    """
    Return the depth of the deepest nested key in a dict of dicts.

    Args:
        obj_d: The dict/list structure to measure.

    Returns:
        Maximum depth of nested keys.

    Example:
        >>> _get_depth({"a": {"b": {"c": 1}}})
        3
        >>> _get_depth({"a": 1, "b": 2})
        1
    """
    leaves = _get_leaves([], obj_d)
    if not leaves:
        return 0
    return max([len(v[0]) for v in leaves])


def _collapse_dict(d: Any, prefix: List[Any] = None) -> List[Any]:
    """
    Converts a dict tree to a flat list representation.

    The format is: [num_args, key1, key2, ..., value, num_args, ...]

    This is the inverse of _inflate_list().

    Args:
        d: The dict/list structure to collapse.
        prefix: Optional prefix keys to prepend.

    Returns:
        Flat list representation of the structure.

    Example:
        >>> _collapse_dict({"a": 1, "b": 2})
        [2, 'a', 1, 2, 'b', 2]
    """
    if prefix is None:
        prefix = []

    args = []
    for leaf in _get_leaves([], d):
        leaf_args = list(prefix) + list(leaf[0])
        leaf_args.append(leaf[1])
        args.append(len(leaf_args))
        args += leaf_args
    return args


def _inflate_list(lst: List[Any]) -> dict:
    """
    Converts a collapsed dict list back into a dict tree.

    This is the inverse of _collapse_dict().

    Args:
        lst: Flat list representation from _collapse_dict().

    Returns:
        Reconstructed dict/list structure.

    Example:
        >>> _inflate_list([2, 'a', 1, 2, 'b', 2])
        {'a': 1, 'b': 2}
    """
    retval = {}
    length = len(lst)
    i = 0
    while i < length:
        num_args = lst[i]
        args = lst[i + 1 : i + 1 + num_args]
        _set_dict(retval, *args)
        i += num_args + 1
    return retval


def _is_index(value: Any, check_cast: bool = False) -> bool:
    """
    Returns whether the value is a non-negative integer (valid list index).

    Args:
        value: The value to check.
        check_cast: If True, also try casting strings to int.

    Returns:
        True if value is a valid list index.

    Example:
        >>> _is_index(0)
        True
        >>> _is_index(-1)
        False
        >>> _is_index("5", check_cast=True)
        True
    """
    is_int = False

    # Check type
    if isinstance(value, int) and not isinstance(value, bool):
        is_int = True

    # Check whether cast works
    if not is_int and check_cast:
        try:
            value = int(value)
            is_int = True
        except (ValueError, TypeError):
            pass

    if not is_int:
        return False

    return value >= 0


def _set_list_value(lst: list, idx: int, value: Any, fill_value: Any = None) -> None:
    """
    Sets the element at the specified index to the provided value.

    If the index is out of bounds, the list is expanded to include
    that index, using fill_value for new elements.

    Args:
        lst: The list to modify (in place).
        idx: The index to set.
        value: The value to set.
        fill_value: Value to use for new elements during expansion.

    Example:
        >>> l = [1, 2]
        >>> _set_list_value(l, 5, 99, fill_value=0)
        >>> l
        [1, 2, 0, 0, 0, 99]
    """
    try:
        idx = int(idx)
    except (ValueError, TypeError):
        return

    if idx >= len(lst):
        lst.extend([fill_value for _ in range(idx - len(lst) + 1)])
    lst[idx] = value


def _set_dict_value(d: dict, *args, overwrite: bool = False) -> None:
    """
    Sets a dict tree with a value as specified by args.

    Does so without disturbing other data unless a key overwrites
    an existing key. Integer args imply list indices and will be
    treated as mappings from int to list element.

    Args:
        d: The dict to modify (in place).
        *args: Key path followed by the value (at least 2 args).
        overwrite: If True, overwrite non-container values with containers.

    Raises:
        RuntimeError: If args are invalid or key path conflicts exist.

    Example:
        >>> d = {}
        >>> _set_dict_value(d, "a", "b", 42)
        >>> d
        {'a': {'b': 42}}
    """
    if len(args) < 2:
        raise RuntimeError("invalid number of arguments")

    cur = d
    for i, arg in enumerate(args[:-2]):
        if isinstance(cur, Mapping):
            if arg in cur:
                if isinstance(cur[arg], (Mapping, list, tuple)):
                    cur = cur[arg]
                else:
                    if overwrite:
                        if _is_index(args[i + 1]):
                            cur[arg] = []
                        else:
                            cur[arg] = {}
                        cur = cur[arg]
                    else:
                        raise RuntimeError(f"invalid key {args[:-1]}")
            else:
                if _is_index(args[i + 1]):
                    cur[arg] = []
                else:
                    cur[arg] = {}
                cur = cur[arg]
        else:
            arg = int(arg)
            if arg < len(cur):
                if isinstance(cur[arg], (Mapping, list, tuple)):
                    cur = cur[arg]
                else:
                    if overwrite:
                        if _is_index(args[i + 1]):
                            _set_list_value(cur, arg, [], fill_value=[])
                        else:
                            _set_list_value(cur, arg, {}, fill_value={})
                        cur = cur[int(arg)]
                    else:
                        raise RuntimeError(f"invalid key {args[:-1]}")
            else:
                if _is_index(args[i + 1]):
                    _set_list_value(cur, arg, [], fill_value=[])
                else:
                    _set_list_value(cur, arg, {}, fill_value={})
                cur = cur[int(arg)]

    if isinstance(cur, Mapping):
        cur[args[-2]] = args[-1]
    elif isinstance(cur, (list, tuple)):
        _set_list_value(cur, args[-2], args[-1])
    else:
        raise RuntimeError("Invalid object")


def _set_dict(d: dict, *args) -> None:
    """
    Sets a dict tree with a value as specified with args.

    If the value (the last argument) is a mapping, the values of the
    dict will be set without disturbing other data in the dict tree.

    Args:
        d: The dict to modify (in place).
        *args: Key path followed by the value.

    Raises:
        RuntimeError: If args are invalid.

    Example:
        >>> d = {"existing": True}
        >>> _set_dict(d, "new", {"nested": 1})
        >>> d
        {'existing': True, 'new': {'nested': 1}}
    """
    if len(args) < 1:
        raise RuntimeError("invalid number of arguments")

    if isinstance(args[-1], Mapping):
        for leaf in _get_leaves([], args[-1]):
            leaf_args = list(args[:-1]) + leaf[0]
            leaf_args.append(leaf[1])
            _set_dict_value(d, *leaf_args, overwrite=True)
    else:
        if len(args) < 2:
            raise RuntimeError("Key required for non mapping value")
        _set_dict_value(d, *args, overwrite=True)


def _rm_dict_value(d: dict, *args) -> None:
    """
    Remove a value from a dict-list tree.

    Args:
        d: The dict to modify (in place).
        *args: Key path to the value to remove.

    Raises:
        RuntimeError: If args are invalid or key doesn't exist.

    Example:
        >>> d = {"a": {"b": 1, "c": 2}}
        >>> _rm_dict_value(d, "a", "b")
        >>> d
        {'a': {'c': 2}}
    """
    if len(args) < 1:
        raise RuntimeError("invalid number of arguments")

    cur = d
    for arg in args[:-1]:
        if arg in cur:
            if isinstance(cur[arg], Mapping):
                cur = cur[arg]
            elif isinstance(cur[arg], (list, tuple)):
                cur = cur[int(arg)]
            else:
                raise RuntimeError(f"invalid key {list(args)}")
        else:
            raise RuntimeError(f"invalid key {list(args)}")

    if isinstance(cur, (list, tuple)):
        key = int(args[-1])
    else:
        key = args[-1]
    del cur[key]
