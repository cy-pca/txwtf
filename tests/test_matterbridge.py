"""
Tests for the txwtf.core.matterbridge module.

Tests cover:
- Username redaction/hashing
- Media URL extraction
- Message parsing from API response
- Digest collector message processing
- Digest creation with public flag detection
- Attachment download (mocked)
- Timer-based digest triggering
"""

import asyncio
import os
import tempfile
import time
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from txwtf.core.matterbridge import (
    DEFAULT_DIGEST_INTERVAL,
    MatterbridgeAttachment,
    MatterbridgeDigestCollector,
    MatterbridgeMessage,
    download_attachment,
    extract_media_urls,
    redact_username,
)


class TestRedactUsername(unittest.TestCase):
    """Tests for the redact_username function."""

    def test_redact_username_basic(self):
        """Test basic username redaction."""
        result = redact_username("testuser")
        # MD5 of "testuser" is 5d9c68c6c50ed3d02a2fcf54f63993b6
        self.assertEqual(result, "5d9c68c6")
        self.assertEqual(len(result), 8)

    def test_redact_username_empty(self):
        """Test redaction of empty username returns empty."""
        result = redact_username("")
        self.assertEqual(result, "")

    def test_redact_username_custom_truncate(self):
        """Test custom truncation length."""
        result = redact_username("testuser", truncate=4)
        self.assertEqual(result, "5d9c")
        self.assertEqual(len(result), 4)

    def test_redact_username_same_input_same_output(self):
        """Test that same username always produces same hash."""
        result1 = redact_username("alice")
        result2 = redact_username("alice")
        self.assertEqual(result1, result2)

    def test_redact_username_different_inputs(self):
        """Test that different usernames produce different hashes."""
        result1 = redact_username("alice")
        result2 = redact_username("bob")
        self.assertNotEqual(result1, result2)

    def test_redact_username_unicode(self):
        """Test redaction of unicode usernames."""
        result = redact_username("用户名")
        self.assertEqual(len(result), 8)
        # Should be consistent
        self.assertEqual(result, redact_username("用户名"))


class TestExtractMediaUrls(unittest.TestCase):
    """Tests for the extract_media_urls function."""

    def test_extract_single_image_url(self):
        """Test extracting a single image URL."""
        text = "Check out this image: https://example.com/photo.jpg"
        result = extract_media_urls(text)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0], ("https://example.com/photo.jpg", "photo.jpg"))

    def test_extract_multiple_urls(self):
        """Test extracting multiple media URLs."""
        text = "Images: https://example.com/a.png and https://example.com/b.gif"
        result = extract_media_urls(text)
        self.assertEqual(len(result), 2)
        self.assertIn(("https://example.com/a.png", "a.png"), result)
        self.assertIn(("https://example.com/b.gif", "b.gif"), result)

    def test_extract_no_urls(self):
        """Test text without media URLs returns empty list."""
        text = "Just some regular text without any URLs"
        result = extract_media_urls(text)
        self.assertEqual(result, [])

    def test_extract_various_extensions(self):
        """Test extraction of various media file types."""
        extensions = [
            "jpg",
            "jpeg",
            "png",
            "gif",
            "webp",
            "mp4",
            "webm",
            "mp3",
            "ogg",
            "wav",
            "pdf",
        ]
        for ext in extensions:
            text = f"https://example.com/file.{ext}"
            result = extract_media_urls(text)
            self.assertEqual(len(result), 1, f"Failed for extension: {ext}")
            self.assertEqual(result[0][1], f"file.{ext}")

    def test_extract_case_insensitive(self):
        """Test that extraction is case-insensitive for extensions."""
        text = "https://example.com/photo.JPG https://example.com/image.PNG"
        result = extract_media_urls(text)
        self.assertEqual(len(result), 2)

    def test_extract_with_query_params(self):
        """Test URL extraction strips query parameters from filename."""
        text = "https://cdn.example.com/image.jpg?token=abc123&size=large"
        result = extract_media_urls(text)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][1], "image.jpg")

    def test_extract_ignores_non_media_urls(self):
        """Test that non-media URLs are ignored."""
        text = "Visit https://example.com/page.html or https://example.com/data.json"
        result = extract_media_urls(text)
        self.assertEqual(result, [])


class TestMatterbridgeMessage(unittest.TestCase):
    """Tests for the MatterbridgeMessage dataclass."""

    def test_from_api_response_full(self):
        """Test creating message from full API response."""
        data = {
            "text": "Hello world!",
            "username": "alice",
            "gateway": "irc-discord",
            "channel": "#general",
            "account": "irc.freenode",
            "id": "msg-123",
            "event": "message",
            "protocol": "irc",
            "parent_id": "",
            "avatar": "https://example.com/avatar.png",
        }
        msg = MatterbridgeMessage.from_api_response(data)

        self.assertEqual(msg.text, "Hello world!")
        self.assertEqual(msg.username, "alice")
        self.assertEqual(msg.gateway, "irc-discord")
        self.assertEqual(msg.channel, "#general")
        self.assertEqual(msg.account, "irc.freenode")
        self.assertEqual(msg.id, "msg-123")
        self.assertEqual(msg.event, "message")
        self.assertEqual(msg.protocol, "irc")
        self.assertEqual(msg.avatar, "https://example.com/avatar.png")
        self.assertIsInstance(msg.timestamp, datetime)

    def test_from_api_response_minimal(self):
        """Test creating message from minimal API response."""
        data = {
            "text": "Test message",
            "username": "bob",
            "gateway": "test",
            "channel": "lobby",
            "account": "test.server",
        }
        msg = MatterbridgeMessage.from_api_response(data)

        self.assertEqual(msg.text, "Test message")
        self.assertEqual(msg.username, "bob")
        # Missing fields should be empty strings
        self.assertEqual(msg.id, "")
        self.assertEqual(msg.event, "")
        self.assertEqual(msg.protocol, "")

    def test_from_api_response_empty(self):
        """Test creating message from empty response."""
        data = {}
        msg = MatterbridgeMessage.from_api_response(data)

        self.assertEqual(msg.text, "")
        self.assertEqual(msg.username, "")
        self.assertEqual(msg.gateway, "")
        self.assertEqual(msg.channel, "")


class TestMatterbridgeDigestCollector(unittest.IsolatedAsyncioTestCase):
    """Tests for the MatterbridgeDigestCollector class."""

    def setUp(self):
        """Set up test fixtures."""
        self.temp_dir = tempfile.mkdtemp()
        self.collector = MatterbridgeDigestCollector(
            api_url="http://localhost:4242",
            digest_interval=1,  # 1 second for faster tests
            attachment_dir=self.temp_dir,
        )

    def tearDown(self):
        """Clean up temp directory."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    async def test_get_channel_key(self):
        """Test channel key generation."""
        msg = MatterbridgeMessage(
            text="test",
            username="user",
            gateway="irc-discord",
            channel="#general",
            account="test",
        )
        key = self.collector._get_channel_key(msg)
        self.assertEqual(key, "irc-discord:#general")

    async def test_process_message_adds_to_storage(self):
        """Test that processing a message adds it to storage."""
        msg = MatterbridgeMessage(
            text="Hello world!",
            username="alice",
            gateway="test",
            channel="lobby",
            account="test",
        )

        await self.collector._process_message(msg)

        channel_key = "test:lobby"
        self.assertIn(channel_key, self.collector._messages)
        self.assertEqual(len(self.collector._messages[channel_key]), 1)
        self.assertEqual(self.collector._messages[channel_key][0].text, "Hello world!")

    async def test_process_message_resets_timer(self):
        """Test that processing a message resets the timer."""
        msg = MatterbridgeMessage(
            text="Hello",
            username="alice",
            gateway="test",
            channel="lobby",
            account="test",
        )

        before = time.time()
        await self.collector._process_message(msg)
        after = time.time()

        channel_key = "test:lobby"
        last_time = self.collector._last_message_time[channel_key]
        self.assertGreaterEqual(last_time, before)
        self.assertLessEqual(last_time, after)

    async def test_create_digest_basic(self):
        """Test basic digest creation."""
        # Add messages
        msg1 = MatterbridgeMessage(
            text="First message",
            username="alice",
            gateway="test",
            channel="lobby",
            account="test",
        )
        msg2 = MatterbridgeMessage(
            text="Second message",
            username="bob",
            gateway="test",
            channel="lobby",
            account="test",
        )

        await self.collector._process_message(msg1)
        await self.collector._process_message(msg2)

        # Set up callback to capture digest
        digest_results = []

        def on_digest(channel_key, digest_text, attachments, is_public):
            digest_results.append(
                {
                    "channel_key": channel_key,
                    "digest_text": digest_text,
                    "attachments": attachments,
                    "is_public": is_public,
                }
            )

        self.collector.set_digest_callback(on_digest)

        # Create digest
        await self.collector._create_digest("test:lobby")

        # Verify
        self.assertEqual(len(digest_results), 1)
        result = digest_results[0]
        self.assertEqual(result["channel_key"], "test:lobby")
        self.assertIn("First message", result["digest_text"])
        self.assertIn("Second message", result["digest_text"])
        self.assertFalse(result["is_public"])

    async def test_create_digest_public_flag(self):
        """Test that +public! flag is detected."""
        msg = MatterbridgeMessage(
            text="This should be +public! visible",
            username="alice",
            gateway="test",
            channel="lobby",
            account="test",
        )

        await self.collector._process_message(msg)

        digest_results = []

        def on_digest(channel_key, digest_text, attachments, is_public):
            digest_results.append({"is_public": is_public})

        self.collector.set_digest_callback(on_digest)
        await self.collector._create_digest("test:lobby")

        self.assertTrue(digest_results[0]["is_public"])

    async def test_create_digest_clears_messages(self):
        """Test that creating digest clears the message buffer."""
        msg = MatterbridgeMessage(
            text="Test",
            username="alice",
            gateway="test",
            channel="lobby",
            account="test",
        )

        await self.collector._process_message(msg)
        self.assertIn("test:lobby", self.collector._messages)

        self.collector.set_digest_callback(lambda *args: None)
        await self.collector._create_digest("test:lobby")

        # Messages should be cleared
        self.assertNotIn("test:lobby", self.collector._messages)
        self.assertNotIn("test:lobby", self.collector._last_message_time)

    async def test_check_digests_respects_interval(self):
        """Test that digests are only created after interval expires."""
        msg = MatterbridgeMessage(
            text="Test",
            username="alice",
            gateway="test",
            channel="lobby",
            account="test",
        )

        await self.collector._process_message(msg)

        digest_results = []

        def on_digest(channel_key, digest_text, attachments, is_public):
            digest_results.append(channel_key)

        self.collector.set_digest_callback(on_digest)

        # Check immediately - should not create digest
        await self.collector._check_digests()
        self.assertEqual(len(digest_results), 0)

        # Wait for interval to expire
        await asyncio.sleep(1.5)

        # Now digest should be created
        await self.collector._check_digests()
        self.assertEqual(len(digest_results), 1)

    async def test_username_redaction_in_digest(self):
        """Test that usernames are redacted in digest output."""
        msg = MatterbridgeMessage(
            text="Hello!",
            username="secretuser",
            gateway="test",
            channel="lobby",
            account="test",
        )

        await self.collector._process_message(msg)

        digest_results = []

        def on_digest(channel_key, digest_text, attachments, is_public):
            digest_results.append(digest_text)

        self.collector.set_digest_callback(on_digest)
        await self.collector._create_digest("test:lobby")

        digest_text = digest_results[0]
        # Username should not appear
        self.assertNotIn("secretuser", digest_text)
        # Redacted hash should appear
        self.assertIn(redact_username("secretuser"), digest_text)

    async def test_multiple_channels(self):
        """Test handling messages from multiple channels."""
        msg1 = MatterbridgeMessage(
            text="Channel 1 message",
            username="alice",
            gateway="test",
            channel="lobby",
            account="test",
        )
        msg2 = MatterbridgeMessage(
            text="Channel 2 message",
            username="bob",
            gateway="test",
            channel="general",
            account="test",
        )

        await self.collector._process_message(msg1)
        await self.collector._process_message(msg2)

        self.assertIn("test:lobby", self.collector._messages)
        self.assertIn("test:general", self.collector._messages)
        self.assertEqual(len(self.collector._messages["test:lobby"]), 1)
        self.assertEqual(len(self.collector._messages["test:general"]), 1)


class TestDownloadAttachment(unittest.IsolatedAsyncioTestCase):
    """Tests for the download_attachment function."""

    def setUp(self):
        """Set up temp directory for downloads."""
        self.temp_dir = tempfile.mkdtemp()

    def tearDown(self):
        """Clean up temp directory."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    # NOTE: ``download_attachment`` was hardened against SSRF: it now validates
    # the (untrusted) URL with ``assert_safe_url`` and fetches through
    # ``net_guard.safe_get`` (size-capped, per-hop-revalidated redirects) instead
    # of a raw ``httpx.AsyncClient.head``/``get``. These tests therefore mock the
    # guarded entry points that the current implementation actually calls, so the
    # real (guarded) success/failure paths are exercised. ``assert_safe_url`` is
    # patched to a no-op so the tests stay hermetic (no live DNS resolution).
    @patch("txwtf.core.matterbridge.assert_safe_url")
    @patch("txwtf.core.matterbridge.safe_get")
    async def test_download_attachment_success(self, mock_safe_get, mock_assert):
        """Test successful attachment download."""
        # Mock the guarded GET response returned by safe_get.
        mock_resp = MagicMock()
        mock_resp.headers = {"content-type": "image/jpeg"}
        mock_resp.content = b"fake image data"
        mock_resp.raise_for_status = MagicMock()
        mock_safe_get.return_value = mock_resp

        result = await download_attachment(
            "https://example.com/photo.jpg",
            self.temp_dir,
        )

        self.assertIsNotNone(result)
        self.assertEqual(result.url, "https://example.com/photo.jpg")
        self.assertEqual(result.filename, "photo.jpg")
        self.assertEqual(result.mimetype, "image/jpeg")
        self.assertTrue(os.path.exists(result.local_path))

        # The SSRF guard must have run on the untrusted URL, and the fetch must
        # have gone through the size-capped safe_get (not a raw client).
        mock_assert.assert_called_once_with("https://example.com/photo.jpg")
        mock_safe_get.assert_called_once()
        _, kwargs = mock_safe_get.call_args
        self.assertEqual(kwargs.get("max_bytes"), 16 * 1024 * 1024)

    @patch("txwtf.core.matterbridge.assert_safe_url")
    @patch("txwtf.core.matterbridge.safe_get")
    async def test_download_attachment_too_large(self, mock_safe_get, mock_assert):
        """Test that oversized attachments are rejected."""
        # safe_get streams the body and aborts once the cap is exceeded, raising
        # ResponseTooLargeError; download_attachment must swallow it and return None.
        from txwtf.core.net_guard import ResponseTooLargeError

        mock_safe_get.side_effect = ResponseTooLargeError(
            "response body exceeded the limit"
        )

        result = await download_attachment(
            "https://example.com/large.zip",
            self.temp_dir,
            max_size=16 * 1024 * 1024,  # 16MB limit
        )

        self.assertIsNone(result)
        # The cap must be forwarded to the guarded fetch.
        _, kwargs = mock_safe_get.call_args
        self.assertEqual(kwargs.get("max_bytes"), 16 * 1024 * 1024)

    @patch("txwtf.core.matterbridge.assert_safe_url")
    @patch("txwtf.core.matterbridge.safe_get")
    async def test_download_attachment_error(self, mock_safe_get, mock_assert):
        """Test handling of download errors."""
        mock_safe_get.side_effect = Exception("Connection failed")

        result = await download_attachment(
            "https://example.com/photo.jpg",
            self.temp_dir,
        )

        self.assertIsNone(result)

    @patch("txwtf.core.matterbridge.safe_get")
    async def test_download_attachment_rejects_unsafe_url(self, mock_safe_get):
        """An SSRF-unsafe URL must be rejected before any fetch is attempted."""
        from txwtf.core.net_guard import UnsafeURLError

        with patch(
            "txwtf.core.matterbridge.assert_safe_url",
            side_effect=UnsafeURLError("blocked"),
        ):
            result = await download_attachment(
                "http://169.254.169.254/latest/meta-data/",
                self.temp_dir,
            )

        self.assertIsNone(result)
        # The guard rejected the URL, so no fetch should have happened.
        mock_safe_get.assert_not_called()


class TestMatterbridgeDigestCollectorWithMediaUrls(unittest.IsolatedAsyncioTestCase):
    """Tests for digest collector with media URL extraction."""

    def setUp(self):
        """Set up test fixtures."""
        self.temp_dir = tempfile.mkdtemp()
        self.collector = MatterbridgeDigestCollector(
            api_url="http://localhost:4242",
            digest_interval=1,
            attachment_dir=self.temp_dir,
        )

    def tearDown(self):
        """Clean up temp directory."""
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @patch("txwtf.core.matterbridge.download_attachment")
    async def test_process_message_extracts_and_downloads_media(self, mock_download):
        """Test that media URLs in messages trigger downloads."""
        # Mock successful download
        mock_attachment = MatterbridgeAttachment(
            url="https://example.com/image.png",
            filename="image.png",
            mimetype="image/png",
            local_path="/tmp/image.png",
        )
        mock_download.return_value = mock_attachment

        msg = MatterbridgeMessage(
            text="Check this out: https://example.com/image.png",
            username="alice",
            gateway="test",
            channel="lobby",
            account="test",
        )

        await self.collector._process_message(msg)

        # Verify download was called
        mock_download.assert_called_once()

        # Verify attachment was stored
        channel_key = "test:lobby"
        self.assertEqual(len(self.collector._attachments[channel_key]), 1)
        self.assertEqual(
            self.collector._attachments[channel_key][0].filename, "image.png"
        )

    @patch("txwtf.core.matterbridge.download_attachment")
    async def test_digest_includes_attachments(self, mock_download):
        """Test that digest callback receives attachments."""
        mock_attachment = MatterbridgeAttachment(
            url="https://example.com/photo.jpg",
            filename="photo.jpg",
            mimetype="image/jpeg",
            local_path=os.path.join(self.temp_dir, "photo.jpg"),
        )
        mock_download.return_value = mock_attachment

        # Create a fake file so cleanup doesn't fail
        with open(mock_attachment.local_path, "w") as f:
            f.write("fake")

        msg = MatterbridgeMessage(
            text="Image: https://example.com/photo.jpg",
            username="alice",
            gateway="test",
            channel="lobby",
            account="test",
        )

        await self.collector._process_message(msg)

        digest_results = []

        def on_digest(channel_key, digest_text, attachments, is_public):
            digest_results.append({"attachments": attachments})

        self.collector.set_digest_callback(on_digest)
        await self.collector._create_digest("test:lobby")

        self.assertEqual(len(digest_results[0]["attachments"]), 1)
        self.assertEqual(digest_results[0]["attachments"][0].filename, "photo.jpg")


class TestMatterbridgeAttachment(unittest.TestCase):
    """Tests for MatterbridgeAttachment dataclass."""

    def test_attachment_creation(self):
        """Test creating an attachment."""
        att = MatterbridgeAttachment(
            url="https://example.com/file.png",
            filename="file.png",
            mimetype="image/png",
            local_path="/tmp/file.png",
        )

        self.assertEqual(att.url, "https://example.com/file.png")
        self.assertEqual(att.filename, "file.png")
        self.assertEqual(att.mimetype, "image/png")
        self.assertEqual(att.local_path, "/tmp/file.png")

    def test_attachment_default_local_path(self):
        """Test that local_path defaults to empty string."""
        att = MatterbridgeAttachment(
            url="https://example.com/file.png",
            filename="file.png",
            mimetype="image/png",
        )

        self.assertEqual(att.local_path, "")


if __name__ == "__main__":
    unittest.main()


class TestMatterbridgeDigestCLI(unittest.TestCase):
    """Tests for the matterbridge-digest CLI command."""

    def test_cli_help(self):
        """Test that CLI help displays correctly."""
        from click.testing import CliRunner
        from txwtf.__main__ import root

        runner = CliRunner()
        result = runner.invoke(root, ["matterbridge-digest", "--help"])

        self.assertEqual(result.exit_code, 0)
        self.assertIn("matterbridge", result.output.lower())
        self.assertIn("--api-url", result.output)
        self.assertIn("--backend-url", result.output)
        self.assertIn("--username", result.output)
        self.assertIn("--password", result.output)
        self.assertIn("--digest-interval", result.output)
        self.assertIn("+public!", result.output)

    def test_cli_requires_api_url(self):
        """Test that --api-url is required."""
        from click.testing import CliRunner
        from txwtf.__main__ import root

        runner = CliRunner()
        result = runner.invoke(
            root,
            [
                "matterbridge-digest",
                "--backend-url",
                "http://localhost:8086",
                "--username",
                "test",
                "--password",
                "test",
            ],
        )

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("api-url", result.output.lower())

    def test_cli_requires_backend_url(self):
        """Test that --backend-url is required."""
        from click.testing import CliRunner
        from txwtf.__main__ import root

        runner = CliRunner()
        result = runner.invoke(
            root,
            [
                "matterbridge-digest",
                "--api-url",
                "http://localhost:4242",
                "--username",
                "test",
                "--password",
                "test",
            ],
        )

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("backend-url", result.output.lower())

    def test_cli_requires_username(self):
        """Test that --username is required."""
        from click.testing import CliRunner
        from txwtf.__main__ import root

        runner = CliRunner()
        result = runner.invoke(
            root,
            [
                "matterbridge-digest",
                "--api-url",
                "http://localhost:4242",
                "--backend-url",
                "http://localhost:8086",
                "--password",
                "test",
            ],
        )

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("username", result.output.lower())

    def test_cli_requires_password(self):
        """Test that --password is required."""
        from click.testing import CliRunner
        from txwtf.__main__ import root

        runner = CliRunner()
        result = runner.invoke(
            root,
            [
                "matterbridge-digest",
                "--api-url",
                "http://localhost:4242",
                "--backend-url",
                "http://localhost:8086",
                "--username",
                "test",
            ],
        )

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("password", result.output.lower())

    def test_cli_default_digest_interval(self):
        """Test that digest-interval defaults to 900 seconds (15 minutes)."""
        from click.testing import CliRunner
        from txwtf.__main__ import root

        runner = CliRunner()
        result = runner.invoke(root, ["matterbridge-digest", "--help"])

        self.assertIn("900", result.output)
        self.assertIn("15 minutes", result.output)

    def test_cli_auto_relogin_flag(self):
        """Test that --auto-relogin flag is present and defaults to enabled."""
        from click.testing import CliRunner
        from txwtf.__main__ import root

        runner = CliRunner()
        result = runner.invoke(root, ["matterbridge-digest", "--help"])

        self.assertEqual(result.exit_code, 0)
        self.assertIn("--auto-relogin", result.output)
        self.assertIn("--no-auto-relogin", result.output)
        self.assertIn("default: enabled", result.output)
