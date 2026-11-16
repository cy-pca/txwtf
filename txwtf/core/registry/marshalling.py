"""
Value marshalling for Redis registry.

This module handles serialization and deserialization of Python values
to/from Redis-compatible string representations.
"""

from decimal import Decimal
from typing import Any

import yaml

# Sentinel value for None in Redis lists
NIL_SENTINEL = "__nil__"


def marshall_out(value: Any) -> str:
    """
    Convert a Python value to a Redis-storable string.

    - None is stored as a special sentinel value
    - Floats and Decimals are stored as string representations
    - Other values are YAML-serialized

    Args:
        value: Any Python value to serialize

    Returns:
        String representation suitable for Redis storage
    """
    # Handle None specially with a sentinel
    if value is None:
        return NIL_SENTINEL

    # Use raw strings for floats and Decimals
    if isinstance(value, (float, Decimal)):
        return str(value)

    # If the value can be parsed as a decimal,
    # force a raw string so it can be reinterpreted as a decimal later
    try:
        return str(Decimal(str(value)))
    except Exception:
        pass

    return yaml.dump(value)


def marshall_in(
    value: str,
    no_decimal: bool = False,
    no_yaml: bool = False,
    no_int: bool = False,
) -> Any:
    """
    Convert a Redis string value back to a Python value.

    Attempts to interpret the value in this order:
    1. As an integer (unless no_int=True)
    2. As a Decimal (unless no_decimal=True)
    3. As a YAML value (unless no_yaml=True)
    4. As a raw string

    Args:
        value: String value from Redis
        no_decimal: Skip Decimal interpretation
        no_yaml: Skip YAML interpretation
        no_int: Skip integer interpretation

    Returns:
        Interpreted Python value
    """
    if value == NIL_SENTINEL:
        return None

    # First try to interpret as an integer
    if not no_int:
        try:
            return int(value)
        except (ValueError, TypeError):
            pass

    # Next try to interpret string float as Decimal
    if not no_decimal:
        try:
            return Decimal(str(value))
        except Exception:
            pass

    # If that fails, use yaml to reconstruct the value in python
    if not no_yaml:
        return yaml.safe_load(value)

    return value
