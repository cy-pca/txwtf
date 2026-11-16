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
from dataclasses import dataclass
from typing import Optional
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
            self._reader = geoip2.database.Reader(db_path)
            logger.info(f"GeoIP database loaded from: {db_path}")
        except Exception as e:
            logger.error(f"Failed to load GeoIP database: {e}")
            self._reader = None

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
