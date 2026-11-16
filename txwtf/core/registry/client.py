"""
Async Redis client for the registry module.

Provides connection management, Lua script loading with dependency resolution,
and script execution utilities.
"""

import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urlparse

import redis.asyncio as redis
import yaml

logger = logging.getLogger(__name__)

# Constants
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
LUA_DIR = Path(__file__).parent / "lua"


def split_redis_url(url: str) -> Tuple[str, int, Optional[str], int, str]:
    """
    Parse a Redis URL into components.

    Args:
        url: Redis URL (e.g., redis://localhost:6379/0)

    Returns:
        Tuple of (hostname, port, password, db, scheme)

    Raises:
        ValueError: If the URL scheme is not redis or rediss.
    """
    parsed = urlparse(url)

    if parsed.scheme not in ("redis", "rediss"):
        raise ValueError(f"Invalid Redis URL scheme: {parsed.scheme}")

    hostname = parsed.hostname or "localhost"
    port = parsed.port or 6379
    password = parsed.password
    db = int(parsed.path[1:]) if parsed.path and len(parsed.path) > 1 else 0

    return (hostname, port, password, db, parsed.scheme)


class RegistryClient:
    """
    Async Redis client for registry operations.

    Manages a single connection to Redis and provides Lua script loading
    with automatic dependency resolution.

    Usage:
        client = await RegistryClient.create("redis://localhost:6379/0")
        result = await client.eval_script("txwtf.core.obj_set", [...], [...])
        await client.close()
    """

    def __init__(
        self,
        redis_url: str = DEFAULT_REDIS_URL,
        client_name: Optional[str] = None,
    ):
        """
        Initialize the registry client.

        Args:
            redis_url: Redis connection URL.
            client_name: Optional name for this client connection.
        """
        self._redis_url = redis_url
        self._client_name = client_name
        self._client: Optional[redis.Redis] = None
        self._meta: Optional[Dict[str, Any]] = None
        self._script_cache: Dict[Tuple[str, ...], str] = {}

    @classmethod
    async def create(
        cls,
        redis_url: str = DEFAULT_REDIS_URL,
        client_name: Optional[str] = None,
    ) -> "RegistryClient":
        """
        Create and connect a new RegistryClient.

        Args:
            redis_url: Redis connection URL.
            client_name: Optional name for this client connection.

        Returns:
            Connected RegistryClient instance.
        """
        instance = cls(redis_url, client_name)
        await instance.connect()
        return instance

    async def connect(self) -> None:
        """
        Establish connection to Redis.
        """
        if self._client is not None:
            return

        hostname, port, password, db, scheme = split_redis_url(self._redis_url)
        ssl = scheme == "rediss"

        self._client = redis.Redis(
            host=hostname,
            port=port,
            password=password,
            db=db,
            ssl=ssl,
            decode_responses=False,  # We handle decoding ourselves
        )

        if self._client_name:
            try:
                await self._client.client_setname(self._client_name)
            except Exception as e:
                logger.debug(f"Could not set client name: {e}")

        logger.debug(f"Connected to Redis at {self._redis_url}")

    async def close(self) -> None:
        """
        Close the Redis connection.
        """
        if self._client is not None:
            await self._client.close()
            self._client = None
            logger.debug("Redis connection closed")

    @property
    def client(self) -> redis.Redis:
        """
        Get the underlying Redis client.

        Raises:
            RuntimeError: If not connected.
        """
        if self._client is None:
            raise RuntimeError("Not connected to Redis. Call connect() first.")
        return self._client

    def _load_meta(self) -> Dict[str, Any]:
        """
        Load and cache the Lua script dependency metadata.
        """
        if self._meta is not None:
            return self._meta

        meta_file = LUA_DIR / "meta.yaml"
        with open(meta_file, "r") as f:
            self._meta = yaml.safe_load(f.read())

        return self._meta

    def _resolve_dependencies(self, *module_names: str) -> List[str]:
        """
        Resolve Lua module dependencies: a depth-first post-order walk from
        the requested modules, so every module comes after its dependencies.

        The walk visits the requested modules, and each module's deps, in the
        order given, and that order is load-bearing: meta.yaml does not list
        every implicit dependency (e.g. ``txwtf.core.is_index`` declares none
        but needs the ``txwtf`` table from ``txwtf.init``), and callers rely on
        naming ``txwtf.init`` first. A generic topological sort (graphlib's
        Kahn order) reorders such modules and breaks the scripts, so this
        reproduces the networkx ``dfs_postorder_nodes`` order it replaces.

        Args:
            module_names: The modules to load.

        Returns:
            Ordered list of all modules including dependencies.
        """
        deps = self._load_meta().get("deps", {})
        order: List[str] = []
        seen = set()

        def visit(module: str) -> None:
            seen.add(module)
            for dep in deps.get(module) or []:
                if dep not in seen:
                    visit(dep)
            order.append(module)

        for module in module_names:
            if module not in seen:
                visit(module)
        return order

    def get_lua_code(self, *module_names: str) -> str:
        """
        Get concatenated Lua code for the specified modules with dependencies.

        Args:
            module_names: The Lua modules to load.

        Returns:
            Combined Lua code string.
        """
        cache_key = tuple(sorted(module_names))
        if cache_key in self._script_cache:
            return self._script_cache[cache_key]

        modules_to_load = self._resolve_dependencies(*module_names)

        code_parts = []
        for module in modules_to_load:
            mod_parts = module.split(".")
            filename = LUA_DIR / "/".join(mod_parts[:-1]) / f"{mod_parts[-1]}.lua"

            with open(filename, "r") as f:
                code_parts.append(f"\n-- module: {module}\n{f.read()}\n")

        combined = "".join(code_parts)
        self._script_cache[cache_key] = combined
        return combined

    async def eval_script(
        self,
        *module_names: str,
        script_suffix: str,
        keys: List[Any],
        args: List[Any],
        timeout: float = 120.0,
        retry_delay: float = 0.1,
    ) -> Any:
        """
        Execute a Lua script with the specified modules loaded.

        Args:
            module_names: Lua modules to include.
            script_suffix: Lua code to append (the actual script body).
            keys: Redis KEYS to pass to the script.
            args: Redis ARGV to pass to the script.
            timeout: Maximum time to wait if Redis is busy.
            retry_delay: Delay between retries when busy.

        Returns:
            Script result from Redis.

        Raises:
            redis.ResponseError: If script execution fails after timeout.
        """
        lua_code = self.get_lua_code(*module_names) + script_suffix

        start = time.time()
        warning_start = start

        while True:
            try:
                return await self.client.eval(lua_code, len(keys), *keys, *args)
            except redis.ResponseError as e:
                error_msg = str(e).lower()
                if "busy" not in error_msg:
                    raise

                now = time.time()
                if now - warning_start > 10.0:
                    logger.warning(f"Redis busy: {e}")
                    warning_start = now

                elapsed = now - start
                if elapsed > timeout:
                    raise

                await self._async_sleep(retry_delay)

    async def _async_sleep(self, seconds: float) -> None:
        """Async sleep helper."""
        import asyncio

        await asyncio.sleep(seconds)

    async def pipeline(self) -> redis.client.Pipeline:
        """
        Get a Redis pipeline for batched operations.
        """
        return self.client.pipeline()

    async def flushdb(self) -> None:
        """
        Flush the current database.

        WARNING: This deletes all data in the current Redis database.
        """
        await self.client.flushdb()
        logger.warning("Redis database flushed")


# Module-level singleton for convenience
_default_client: Optional[RegistryClient] = None


async def get_client(
    redis_url: Optional[str] = None,
    client_name: Optional[str] = None,
) -> RegistryClient:
    """
    Get or create the default registry client.

    Args:
        redis_url: Redis connection URL. If None, uses existing client or DEFAULT_REDIS_URL.
        client_name: Optional name for this client connection.

    Returns:
        The shared RegistryClient instance.
    """
    global _default_client

    # If client exists and no URL specified, return existing client
    if _default_client is not None and redis_url is None:
        return _default_client

    # Use default URL if none specified
    if redis_url is None:
        redis_url = DEFAULT_REDIS_URL

    if _default_client is None:
        _default_client = await RegistryClient.create(redis_url, client_name)
    elif _default_client._redis_url != redis_url:
        # URL changed, reconnect
        await _default_client.close()
        _default_client = await RegistryClient.create(redis_url, client_name)

    return _default_client


async def close_client() -> None:
    """
    Close the default registry client if open.
    """
    global _default_client

    if _default_client is not None:
        await _default_client.close()
        _default_client = None
