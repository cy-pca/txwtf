"""
IP Geolocation service using MaxMind GeoLite2 databases.

This module provides IP-to-location lookups using the free GeoLite2 databases
from MaxMind. You'll need to download the database files separately.

Database download:
1. Create a MaxMind account at https://www.maxmind.com/en/geolite2/signup
2. Download GeoLite2-City.mmdb from your account
3. Place the file in the configured database path

This product includes GeoLite2 data created by MaxMind, available from
https://www.maxmind.com.
"""

import os
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional, Tuple
from pathlib import Path

try:
    import geoip2.database
    import geoip2.errors

    GEOIP2_AVAILABLE = True
except ImportError:
    GEOIP2_AVAILABLE = False

logger = logging.getLogger(__name__)


@dataclass
class GeoLocation:
    """Geographic location information for an IP address."""

    country_code: Optional[str] = None
    country_name: Optional[str] = None
    region: Optional[str] = None
    #: ISO 3166-2 code of the most specific subdivision (``US-TX``).
    region_code: Optional[str] = None
    city: Optional[str] = None
    timezone: Optional[str] = (
        None  # IANA timezone identifier (e.g., "America/New_York")
    )
    latitude: Optional[float] = None
    longitude: Optional[float] = None

    def __bool__(self) -> bool:
        """Returns True if any location data is available."""
        return any(
            [
                self.country_code,
                self.country_name,
                self.region,
                self.city,
                self.timezone,
            ]
        )


class GeoIPService:
    """
    Service for looking up geographic locations from IP addresses.

    Uses MaxMind GeoLite2-City database for lookups.
    """

    _instance: Optional["GeoIPService"] = None
    _reader: Optional["geoip2.database.Reader"] = None

    #: How often (seconds) a lookup may stat the database file to see whether
    #: it changed. MaxMind republishes GeoLite2 twice a week; picking a new
    #: file up within a minute, without a restart, is plenty.
    RELOAD_CHECK_SECONDS = 60.0
    #: Addresses kept in the country cache (per loaded database).
    COUNTRY_CACHE_SIZE = 8192

    def __init__(self, database_path: Optional[str] = None):
        """
        Initialize the GeoIP service.

        Args:
            database_path: Path to the GeoLite2-City.mmdb file.
                          If not provided, will check GEOIP_DATABASE_PATH env var,
                          then look in common locations.
        """
        self._database_path = database_path
        self._reader = None
        self._loaded_path: Optional[str] = None
        self._loaded_mtime: Optional[float] = None
        self._last_check = 0.0
        self._country_cache: "OrderedDict[str, Tuple[Optional[str], Optional[str]]]" = (
            OrderedDict()
        )
        self._load_database()

    @classmethod
    def get_instance(cls, database_path: Optional[str] = None) -> "GeoIPService":
        """Get or create the singleton instance of GeoIPService."""
        if cls._instance is None or (
            database_path and database_path != cls._instance._database_path
        ):
            cls._instance = cls(database_path)
        return cls._instance

    @classmethod
    def reset_instance(cls):
        """Reset the singleton instance (useful for testing)."""
        if cls._instance and cls._instance._reader:
            cls._instance._reader.close()
        cls._instance = None

    def _find_database(self) -> Optional[str]:
        """Find the GeoLite2 database file."""
        # Check environment variable first
        env_path = os.environ.get("GEOIP_DATABASE_PATH")
        if env_path and os.path.exists(env_path):
            return env_path

        # Check common locations
        search_paths = [
            "/var/lib/GeoIP/GeoLite2-City.mmdb",
            "/usr/share/GeoIP/GeoLite2-City.mmdb",
            "/opt/geoip/GeoLite2-City.mmdb",
            os.path.expanduser("~/.geoip/GeoLite2-City.mmdb"),
            "./data/GeoLite2-City.mmdb",
            "./GeoLite2-City.mmdb",
        ]

        for path in search_paths:
            if os.path.exists(path):
                return path

        return None

    def _load_database(self):
        """Load the GeoIP database."""
        if not GEOIP2_AVAILABLE:
            logger.warning(
                "geoip2 package not installed. IP geolocation will be disabled. "
                "Install it with: pip install 'txwtf[geo]'"
            )
            return

        db_path = self._database_path or self._find_database()

        if not db_path:
            logger.info("GeoIP database not found. IP geolocation will be disabled.")
            return

        try:
            mtime = os.path.getmtime(db_path)
            reader = geoip2.database.Reader(db_path)
        except Exception as e:
            logger.error(f"Failed to load GeoIP database: {e}")
            return
        old, self._reader = self._reader, reader
        self._loaded_path, self._loaded_mtime = db_path, mtime
        self._country_cache.clear()
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        logger.info(f"GeoIP database loaded from: {db_path}")

    def _maybe_reload(self) -> None:
        """Reopen the database when its file changed, or appeared.

        Stats the file at most every ``RELOAD_CHECK_SECONDS``. A database
        installed after startup is picked up the same way, so geolocation
        doesn't need a restart to start working either.
        """
        if not GEOIP2_AVAILABLE:
            return
        now = time.monotonic()
        if now - self._last_check < self.RELOAD_CHECK_SECONDS:
            return
        self._last_check = now
        path = self._database_path or self._find_database()
        if not path:
            return
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return
        if path != self._loaded_path or mtime != self._loaded_mtime:
            self._load_database()

    def is_available(self) -> bool:
        """Check if the GeoIP service is available and ready for lookups."""
        return self._reader is not None

    def lookup(self, ip_address: str) -> GeoLocation:
        """
        Look up geographic location for an IP address.

        Args:
            ip_address: The IP address to look up (IPv4 or IPv6).

        Returns:
            GeoLocation with available geographic data.
            Returns empty GeoLocation if lookup fails or service unavailable.
        """
        self._maybe_reload()
        if not self._reader or not ip_address:
            return GeoLocation()

        # Skip private/reserved IP addresses
        if self._is_private_ip(ip_address):
            return GeoLocation()

        try:
            response = self._reader.city(ip_address)

            return GeoLocation(
                country_code=response.country.iso_code,
                country_name=response.country.name,
                region=(
                    response.subdivisions.most_specific.name
                    if response.subdivisions
                    else None
                ),
                region_code=(
                    f"{response.country.iso_code}-"
                    f"{response.subdivisions.most_specific.iso_code}"
                    if response.subdivisions
                    and response.country.iso_code
                    and response.subdivisions.most_specific.iso_code
                    else None
                ),
                city=response.city.name,
                timezone=response.location.time_zone if response.location else None,
                latitude=response.location.latitude if response.location else None,
                longitude=response.location.longitude if response.location else None,
            )
        except geoip2.errors.AddressNotFoundError:
            # IP not in database - this is normal for some IPs
            return GeoLocation()
        except Exception as e:
            logger.debug(f"GeoIP lookup failed for {ip_address}: {e}")
            return GeoLocation()

    def place(self, ip_address: str) -> Tuple[Optional[str], Optional[str]]:
        """The ISO country and ISO 3166-2 region codes for an address; cached.

        For logging every request: one database lookup per distinct address
        (per loaded database), not per request. Private and unknown addresses
        are ``(None, None)``; an address placed in a country but no
        subdivision has region None.
        """
        if not ip_address:
            return None, None
        self._maybe_reload()
        if not self._reader:
            return None, None
        cache = self._country_cache
        if ip_address in cache:
            cache.move_to_end(ip_address)
            return cache[ip_address]
        found = self.lookup(ip_address)
        codes = (found.country_code, found.region_code)
        cache[ip_address] = codes
        if len(cache) > self.COUNTRY_CACHE_SIZE:
            cache.popitem(last=False)
        return codes

    def country_code(self, ip_address: str) -> Optional[str]:
        """The ISO country code for an address, or None; cached (see place)."""
        return self.place(ip_address)[0]

    def region_code(self, ip_address: str) -> Optional[str]:
        """The ISO 3166-2 region code (``US-TX``), or None; cached (see place)."""
        return self.place(ip_address)[1]

    def _is_private_ip(self, ip_address: str) -> bool:
        """Check if an IP address is private/reserved."""
        if not ip_address:
            return True

        # Handle IPv6-mapped IPv4 addresses
        if ip_address.startswith("::ffff:"):
            ip_address = ip_address[7:]

        # Check IPv4 private ranges
        parts = ip_address.split(".")
        if len(parts) == 4:
            try:
                first = int(parts[0])
                second = int(parts[1])

                # 10.0.0.0/8
                if first == 10:
                    return True
                # 172.16.0.0/12
                if first == 172 and 16 <= second <= 31:
                    return True
                # 192.168.0.0/16
                if first == 192 and second == 168:
                    return True
                # 127.0.0.0/8 (loopback)
                if first == 127:
                    return True
                # 0.0.0.0/8
                if first == 0:
                    return True
            except ValueError:
                pass

        # Check IPv6 private/reserved ranges
        if ":" in ip_address:
            ip_lower = ip_address.lower()
            # Loopback
            if ip_lower == "::1":
                return True
            # Link-local
            if ip_lower.startswith("fe80:"):
                return True
            # Unique local
            if ip_lower.startswith("fc") or ip_lower.startswith("fd"):
                return True

        return False

    def close(self):
        """Close the database reader."""
        if self._reader:
            self._reader.close()
            self._reader = None


def get_geo_service(database_path: Optional[str] = None) -> GeoIPService:
    """
    Get the GeoIP service instance.

    This is the recommended way to access the GeoIP service.

    Args:
        database_path: Optional path to the GeoLite2-City.mmdb file.

    Returns:
        The GeoIPService singleton instance.
    """
    return GeoIPService.get_instance(database_path)


def lookup_ip(ip_address: str) -> GeoLocation:
    """
    Convenience function to look up an IP address.

    Args:
        ip_address: The IP address to look up.

    Returns:
        GeoLocation with available geographic data.
    """
    return get_geo_service().lookup(ip_address)


def country_code(ip_address: str) -> Optional[str]:
    """The ISO country code for an address, or None (cached per address)."""
    return get_geo_service().country_code(ip_address)


def place(ip_address: str) -> Tuple[Optional[str], Optional[str]]:
    """The ISO country and region codes for an address (cached per address)."""
    return get_geo_service().place(ip_address)
