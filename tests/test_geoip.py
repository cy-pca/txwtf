"""
Tests for the GeoIP service.

This module tests:
1. GeoLocation dataclass
2. GeoIPService singleton pattern
3. Private IP detection
4. Lookup functionality (mocked when no database available)
5. Country code to flag conversion
"""

import unittest
from unittest.mock import MagicMock, patch
import os

from txwtf.core.geo import (
    GeoLocation,
    GeoIPService,
    get_geo_service,
    lookup_ip,
)


class TestGeoLocation(unittest.TestCase):
    """Tests for the GeoLocation dataclass."""

    def test_empty_location_is_falsy(self):
        """Test that an empty GeoLocation is falsy."""
        geo = GeoLocation()
        self.assertFalse(bool(geo))

    def test_location_with_country_is_truthy(self):
        """Test that a GeoLocation with country code is truthy."""
        geo = GeoLocation(country_code="US")
        self.assertTrue(bool(geo))

    def test_location_with_any_field_is_truthy(self):
        """Test that a GeoLocation with any field is truthy."""
        geo = GeoLocation(city="New York")
        self.assertTrue(bool(geo))

        geo = GeoLocation(region="California")
        self.assertTrue(bool(geo))

        geo = GeoLocation(country_name="United States")
        self.assertTrue(bool(geo))

    def test_location_fields(self):
        """Test that GeoLocation fields are accessible."""
        geo = GeoLocation(
            country_code="US",
            country_name="United States",
            region="California",
            city="San Francisco",
        )
        self.assertEqual(geo.country_code, "US")
        self.assertEqual(geo.country_name, "United States")
        self.assertEqual(geo.region, "California")
        self.assertEqual(geo.city, "San Francisco")


class TestGeoIPServicePrivateIP(unittest.TestCase):
    """Tests for private IP detection."""

    def setUp(self):
        # Reset singleton between tests
        GeoIPService.reset_instance()
        # Create service without database
        self.service = GeoIPService()

    def tearDown(self):
        GeoIPService.reset_instance()

    def test_loopback_ipv4(self):
        """Test that 127.0.0.1 is detected as private."""
        self.assertTrue(self.service._is_private_ip("127.0.0.1"))

    def test_loopback_range(self):
        """Test that 127.x.x.x range is detected as private."""
        self.assertTrue(self.service._is_private_ip("127.0.0.1"))
        self.assertTrue(self.service._is_private_ip("127.255.255.255"))

    def test_private_10_range(self):
        """Test that 10.x.x.x range is detected as private."""
        self.assertTrue(self.service._is_private_ip("10.0.0.1"))
        self.assertTrue(self.service._is_private_ip("10.255.255.255"))

    def test_private_172_range(self):
        """Test that 172.16-31.x.x range is detected as private."""
        self.assertTrue(self.service._is_private_ip("172.16.0.1"))
        self.assertTrue(self.service._is_private_ip("172.31.255.255"))
        # 172.15 should not be private
        self.assertFalse(self.service._is_private_ip("172.15.0.1"))
        # 172.32 should not be private
        self.assertFalse(self.service._is_private_ip("172.32.0.1"))

    def test_private_192_168_range(self):
        """Test that 192.168.x.x range is detected as private."""
        self.assertTrue(self.service._is_private_ip("192.168.0.1"))
        self.assertTrue(self.service._is_private_ip("192.168.255.255"))

    def test_public_ip_not_private(self):
        """Test that public IPs are not detected as private."""
        self.assertFalse(self.service._is_private_ip("8.8.8.8"))
        self.assertFalse(self.service._is_private_ip("1.1.1.1"))
        self.assertFalse(self.service._is_private_ip("142.250.185.206"))

    def test_ipv6_loopback(self):
        """Test that IPv6 loopback is detected as private."""
        self.assertTrue(self.service._is_private_ip("::1"))

    def test_ipv6_link_local(self):
        """Test that IPv6 link-local is detected as private."""
        self.assertTrue(self.service._is_private_ip("fe80::1"))

    def test_ipv6_unique_local(self):
        """Test that IPv6 unique local addresses are detected as private."""
        self.assertTrue(self.service._is_private_ip("fc00::1"))
        self.assertTrue(self.service._is_private_ip("fd00::1"))

    def test_empty_ip(self):
        """Test that empty IP is treated as private."""
        self.assertTrue(self.service._is_private_ip(""))
        self.assertTrue(self.service._is_private_ip(None))

    def test_ipv6_mapped_ipv4(self):
        """Test that IPv6-mapped IPv4 addresses are handled."""
        # Private IPv4 mapped to IPv6
        self.assertTrue(self.service._is_private_ip("::ffff:192.168.1.1"))
        # Public IPv4 mapped to IPv6
        self.assertFalse(self.service._is_private_ip("::ffff:8.8.8.8"))

    def test_ipv6_mapped_ipv4_any_case(self):
        """The ``::ffff:`` prefix is matched in any case and spelling."""
        self.assertTrue(self.service._is_private_ip("::FFFF:10.0.0.1"))
        self.assertTrue(self.service._is_private_ip("0:0:0:0:0:ffff:a00:1"))
        self.assertFalse(self.service._is_private_ip("::FFFF:8.8.8.8"))

    def test_ipv6_link_local_whole_range(self):
        """fe80::/10 runs to febf::; fe81: through febf: are link-local too."""
        for addr in ("fe81::1", "fe9a::1", "feab::1", "febf:ffff::1", "FE80::1"):
            self.assertTrue(self.service._is_private_ip(addr), addr)
        self.assertTrue(self.service._is_private_ip("fe80::1%eth0"))
        # fec0::/10 is past the link-local range.
        self.assertFalse(self.service._is_private_ip("fec0::1"))

    def test_ipv6_public_not_private(self):
        """Global unicast IPv6 is looked up; ULA is fc00::/7 only."""
        self.assertFalse(self.service._is_private_ip("2001:4860:4860::8888"))
        self.assertFalse(self.service._is_private_ip("2a00:1450:4001::1"))
        # Starts with "fc" as text but is ::fc0:1, not unique-local.
        self.assertFalse(self.service._is_private_ip("fc0::1"))

    def test_ipv4_link_local(self):
        self.assertTrue(self.service._is_private_ip("169.254.10.1"))

    def test_shared_and_documentation_ranges(self):
        """Nothing that isn't globally routable is looked up."""
        for addr in ("100.64.0.1", "203.0.113.7", "198.51.100.9", "2001:db8::1"):
            self.assertTrue(self.service._is_private_ip(addr), addr)

    def test_not_an_address(self):
        """Junk is never looked up."""
        self.assertTrue(self.service._is_private_ip("unknown"))
        self.assertTrue(self.service._is_private_ip("1.2.3"))


class TestGeoIPServiceLookup(unittest.TestCase):
    """Tests for GeoIP lookup functionality."""

    def setUp(self):
        GeoIPService.reset_instance()

    def tearDown(self):
        GeoIPService.reset_instance()

    def test_lookup_private_ip_returns_empty(self):
        """Test that looking up a private IP returns empty GeoLocation."""
        service = GeoIPService()
        result = service.lookup("192.168.1.1")
        self.assertFalse(bool(result))

    def test_lookup_without_database_returns_empty(self):
        """Test that lookup returns empty when no database is loaded."""
        # Explicit nonexistent path forces _reader = None regardless of
        # system-installed GeoLite2 databases the autodiscovery would find.
        service = GeoIPService(database_path="/nonexistent/GeoLite2-City.mmdb")
        result = service.lookup("8.8.8.8")
        self.assertFalse(bool(result))

    def test_is_available_without_database(self):
        """Test that is_available returns False without database."""
        service = GeoIPService(database_path="/nonexistent/GeoLite2-City.mmdb")
        self.assertFalse(service.is_available())


class TestGeoIPSingleton(unittest.TestCase):
    """Tests for the singleton pattern."""

    def setUp(self):
        GeoIPService.reset_instance()

    def tearDown(self):
        GeoIPService.reset_instance()

    def test_get_instance_returns_same_instance(self):
        """Test that get_instance returns the same instance."""
        service1 = GeoIPService.get_instance()
        service2 = GeoIPService.get_instance()
        self.assertIs(service1, service2)

    def test_reset_instance_creates_new_instance(self):
        """Test that reset_instance allows creating a new instance."""
        service1 = GeoIPService.get_instance()
        GeoIPService.reset_instance()
        service2 = GeoIPService.get_instance()
        self.assertIsNot(service1, service2)

    def test_convenience_function_uses_singleton(self):
        """Test that get_geo_service returns the singleton."""
        service1 = get_geo_service()
        service2 = get_geo_service()
        self.assertIs(service1, service2)


class TestCountryFlag(unittest.TestCase):
    """Tests for the country flag emoji conversion (in frontend)."""

    def test_country_code_to_flag_logic(self):
        """Test the country code to flag emoji conversion logic.

        This tests the same algorithm used in the JavaScript frontend.
        """

        def get_country_flag(country_code):
            """Python implementation of the JS getCountryFlag function."""
            if not country_code or len(country_code) != 2:
                return ""
            code = country_code.upper()
            # Convert each letter to regional indicator symbol
            codepoint1 = 0x1F1E6 + (ord(code[0]) - 65)
            codepoint2 = 0x1F1E6 + (ord(code[1]) - 65)
            return chr(codepoint1) + chr(codepoint2)

        # Test common country codes
        self.assertEqual(get_country_flag("US"), "🇺🇸")
        self.assertEqual(get_country_flag("GB"), "🇬🇧")
        self.assertEqual(get_country_flag("CA"), "🇨🇦")
        self.assertEqual(get_country_flag("DE"), "🇩🇪")
        self.assertEqual(get_country_flag("JP"), "🇯🇵")
        self.assertEqual(get_country_flag("AU"), "🇦🇺")
        self.assertEqual(get_country_flag("FR"), "🇫🇷")

        # Test lowercase (should work too)
        self.assertEqual(get_country_flag("us"), "🇺🇸")

        # Test invalid inputs
        self.assertEqual(get_country_flag(""), "")
        self.assertEqual(get_country_flag("USA"), "")
        self.assertEqual(get_country_flag("A"), "")
        self.assertEqual(get_country_flag(None), "")


class TestGeoIPWithMockedDatabase(unittest.TestCase):
    """Tests for GeoIP service with mocked database responses."""

    def setUp(self):
        GeoIPService.reset_instance()

    def tearDown(self):
        GeoIPService.reset_instance()

    @patch("txwtf.core.geo.GEOIP2_AVAILABLE", True)
    def test_lookup_returns_correct_structure(self):
        """Test that lookup returns properly structured GeoLocation."""
        # Create mock reader
        mock_reader = MagicMock()
        mock_response = MagicMock()
        mock_response.country.iso_code = "US"
        mock_response.country.name = "United States"
        mock_response.subdivisions.most_specific.name = "California"
        mock_response.city.name = "San Francisco"
        mock_reader.city.return_value = mock_response

        service = GeoIPService()
        service._reader = mock_reader

        result = service.lookup("8.8.8.8")

        self.assertEqual(result.country_code, "US")
        self.assertEqual(result.country_name, "United States")
        self.assertEqual(result.region, "California")
        self.assertEqual(result.city, "San Francisco")


if __name__ == "__main__":
    unittest.main()
