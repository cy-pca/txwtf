"""
Matterbridge client module for tx.wtf.

Provides functionality to listen to matterbridge API messages and
compile digests for posting to WordPress via email.

Matterbridge API: https://github.com/42wim/matterbridge
"""

import asyncio
import hashlib
import logging
import mimetypes
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple, Any

import httpx

from txwtf.core.net_guard import assert_safe_url, safe_get

logger = logging.getLogger(__name__)

# Default timer duration (15 minutes)
DEFAULT_DIGEST_INTERVAL = 15 * 60


@dataclass
class MatterbridgeMessage:
    """Represents a message from matterbridge."""

    text: str
    username: str
    gateway: str
    channel: str
    account: str
    timestamp: datetime = field(default_factory=datetime.now)
    id: str = ""
    event: str = ""
    protocol: str = ""
    parent_id: str = ""
    avatar: str = ""

    @classmethod
    def from_api_response(cls, data: Dict[str, Any]) -> "MatterbridgeMessage":
        """Create a message from matterbridge API response."""
        return cls(
            text=data.get("text", ""),
            username=data.get("username", ""),
            gateway=data.get("gateway", ""),
            channel=data.get("channel", ""),
            account=data.get("account", ""),
            id=data.get("id", ""),
            event=data.get("event", ""),
            protocol=data.get("protocol", ""),
            parent_id=data.get("parent_id", ""),
            avatar=data.get("avatar", ""),
            timestamp=datetime.now(),
        )


@dataclass
class MatterbridgeAttachment:
    """Represents an attachment from a matterbridge message."""

    url: str
    filename: str
    mimetype: str
    local_path: str = ""


def redact_username(username: str, truncate: int = 8) -> str:
    """
    Hash a username for privacy.

    Args:
        username: The username to redact
        truncate: Number of characters to keep from the hash

    Returns:
        Truncated MD5 hash of the username
    """
    if not username:
        return username
    return hashlib.md5(username.encode()).hexdigest()[:truncate]


def extract_media_urls(text: str) -> List[Tuple[str, str]]:
    """
    Extract media URLs from message text.

    Args:
        text: Message text that may contain URLs

    Returns:
        List of (url, filename) tuples
    """
    # Common image/media URL patterns
    url_pattern = r'https?://[^\s<>"{}|\\^`\[\]]+\.(?:jpg|jpeg|png|gif|webp|mp4|webm|mp3|ogg|wav|pdf)'
    urls = re.findall(url_pattern, text, re.IGNORECASE)
    results = []
    for url in urls:
        # Extract filename from URL
        filename = url.split("/")[-1].split("?")[0]
        results.append((url, filename))
    return results


async def download_attachment(
    url: str,
    dest_dir: str,
    max_size: int = 16 * 1024 * 1024,
    timeout: float = 30.0,
) -> Optional[MatterbridgeAttachment]:
    """
    Download an attachment from a URL.

    Args:
        url: URL to download
        dest_dir: Directory to save the file
        max_size: Maximum file size in bytes
        timeout: Request timeout in seconds

    Returns:
        MatterbridgeAttachment if successful, None otherwise
    """
    try:
        # SSRF guard: the URL comes from an untrusted chat message. Validate the
        # destination before connecting and stream the body with an early-abort
        # size cap. A BOUNDED number of redirects is allowed because CDN
        # attachment URLs (Discord/Slack) routinely 30x-redirect; ``safe_get``
        # re-validates EACH hop's destination against the SSRF guard before
        # following it, so a public URL still cannot reach internal infra.
        assert_safe_url(url)
        resp = await safe_get(
            url,
            max_bytes=max_size,
            timeout=timeout,
            max_redirects=3,
        )
        resp.raise_for_status()

        # Get filename and mimetype
        filename = url.split("/")[-1].split("?")[0]
        content_type = resp.headers.get("content-type", "application/octet-stream")
        mimetype = content_type.split(";")[0].strip()

        # Save to temp file
        os.makedirs(dest_dir, exist_ok=True)
        local_path = os.path.join(dest_dir, filename)

        # Avoid filename collisions
        counter = 1
        base, ext = os.path.splitext(local_path)
        while os.path.exists(local_path):
            local_path = f"{base}_{counter}{ext}"
            counter += 1

        with open(local_path, "wb") as f:
            f.write(resp.content)

        logger.info(f"Downloaded attachment: {url} -> {local_path}")

        return MatterbridgeAttachment(
            url=url,
            filename=filename,
            mimetype=mimetype,
            local_path=local_path,
        )

    except Exception as e:
        logger.error(f"Failed to download attachment {url}: {e}")
        return None


class MatterbridgeDigestCollector:
    """
    Collects messages from matterbridge and creates digests.

    Messages are collected in time-based blocks. The timer resets
    each time a new message arrives. After the interval expires with
    no new messages, the digest is compiled and posted.
    """

    def __init__(
        self,
        api_url: str,
        digest_interval: int = DEFAULT_DIGEST_INTERVAL,
        attachment_dir: Optional[str] = None,
        max_attachment_size: int = 16 * 1024 * 1024,
    ):
        """
        Initialize the digest collector.

        Args:
            api_url: Matterbridge API base URL (e.g., http://localhost:4242)
            digest_interval: Seconds of inactivity before digest is posted
            attachment_dir: Directory to store downloaded attachments
            max_attachment_size: Maximum attachment size in bytes
        """
        self.api_url = api_url.rstrip("/")
        self.digest_interval = digest_interval
        self.attachment_dir = attachment_dir or tempfile.mkdtemp(prefix="matterbridge_")
        self.max_attachment_size = max_attachment_size

        # Message storage by gateway/channel
        self._messages: Dict[str, List[MatterbridgeMessage]] = {}
        self._attachments: Dict[str, List[MatterbridgeAttachment]] = {}
        self._last_message_time: Dict[str, float] = {}
        self._lock = threading.Lock()

        # Callbacks
        self._on_digest_ready: Optional[Callable] = None

        # State
        self._running = False
        self._stream_task: Optional[asyncio.Task] = None
        self._timer_task: Optional[asyncio.Task] = None

    def set_digest_callback(
        self, callback: Callable[[str, str, List[MatterbridgeAttachment], bool], None]
    ) -> None:
        """
        Set callback for when a digest is ready.

        Callback signature: (channel: str, digest_text: str, attachments: List, is_public: bool)
        """
        self._on_digest_ready = callback

    def _get_channel_key(self, msg: MatterbridgeMessage) -> str:
        """Get unique key for a channel."""
        return f"{msg.gateway}:{msg.channel}"

    async def _process_message(self, msg: MatterbridgeMessage) -> None:
        """Process an incoming message."""
        channel_key = self._get_channel_key(msg)

        # Redact username
        redacted_user = redact_username(msg.username)

        # Format message with redacted username
        formatted_msg = f"(*{redacted_user}*) {msg.text}"

        # Extract and download any media
        media_urls = extract_media_urls(msg.text)
        attachments = []
        for url, filename in media_urls:
            attachment = await download_attachment(
                url, self.attachment_dir, self.max_attachment_size
            )
            if attachment:
                attachments.append(attachment)

        with self._lock:
            # Initialize channel if needed
            if channel_key not in self._messages:
                self._messages[channel_key] = []
                self._attachments[channel_key] = []

            # Add message
            self._messages[channel_key].append(msg)
            self._attachments[channel_key].extend(attachments)

            # Reset timer
            self._last_message_time[channel_key] = time.time()

        logger.debug(f"Processed message in {channel_key}: {formatted_msg[:50]}...")

    async def _check_digests(self) -> None:
        """Check for channels ready to digest."""
        now = time.time()
        channels_to_digest = []

        with self._lock:
            for channel_key, last_time in list(self._last_message_time.items()):
                if channel_key in self._messages and self._messages[channel_key]:
                    if now - last_time >= self.digest_interval:
                        channels_to_digest.append(channel_key)

        for channel_key in channels_to_digest:
            await self._create_digest(channel_key)

    async def _create_digest(self, channel_key: str) -> None:
        """Create and post a digest for a channel."""
        with self._lock:
            messages = self._messages.pop(channel_key, [])
            attachments = self._attachments.pop(channel_key, [])
            self._last_message_time.pop(channel_key, None)

        if not messages:
            return

        # Build digest text
        lines = []
        is_public = False

        for msg in messages:
            redacted_user = redact_username(msg.username)
            line = f"(*{redacted_user}*) {msg.text}"
            lines.append(line)

            # Check for public flag
            if "+public!" in msg.text:
                is_public = True

        digest_text = "\r\n".join(lines)

        logger.info(
            f"Created digest for {channel_key}: {len(messages)} messages, "
            f"{len(attachments)} attachments, public={is_public}"
        )

        # Call the callback
        if self._on_digest_ready:
            try:
                self._on_digest_ready(channel_key, digest_text, attachments, is_public)
            except Exception as e:
                logger.error(f"Digest callback failed: {e}")

        # Clean up attachment files after posting
        for attachment in attachments:
            if attachment.local_path and os.path.exists(attachment.local_path):
                try:
                    os.remove(attachment.local_path)
                except Exception as e:
                    logger.warning(f"Failed to remove attachment file: {e}")

    async def _stream_messages(self) -> None:
        """Connect to matterbridge SSE stream and process messages."""
        stream_url = f"{self.api_url}/api/stream"
        logger.info(f"Connecting to matterbridge stream: {stream_url}")

        while self._running:
            try:
                async with httpx.AsyncClient(timeout=None) as client:
                    async with client.stream("GET", stream_url) as response:
                        response.raise_for_status()
                        logger.info("Connected to matterbridge stream")

                        async for line in response.aiter_lines():
                            if not self._running:
                                break

                            line = line.strip()
                            if not line:
                                continue

                            # SSE format: "data: {...json...}"
                            if line.startswith("data:"):
                                data_str = line[5:].strip()
                                if data_str:
                                    try:
                                        import json

                                        data = json.loads(data_str)
                                        msg = MatterbridgeMessage.from_api_response(
                                            data
                                        )
                                        if msg.text:  # Skip empty messages
                                            await self._process_message(msg)
                                    except Exception as e:
                                        logger.debug(f"Failed to parse message: {e}")

            except httpx.HTTPStatusError as e:
                logger.error(f"HTTP error from matterbridge: {e}")
                if self._running:
                    await asyncio.sleep(5)
            except httpx.ConnectError as e:
                logger.error(f"Failed to connect to matterbridge: {e}")
                if self._running:
                    await asyncio.sleep(5)
            except Exception as e:
                logger.error(f"Stream error: {e}")
                if self._running:
                    await asyncio.sleep(5)

    async def _timer_loop(self) -> None:
        """Periodically check for digests ready to post."""
        while self._running:
            await asyncio.sleep(1.0)
            await self._check_digests()

    async def start(self) -> None:
        """Start listening to matterbridge and collecting digests."""
        if self._running:
            return

        self._running = True
        logger.info(
            f"Starting matterbridge digest collector "
            f"(interval={self.digest_interval}s, api={self.api_url})"
        )

        # Start stream and timer tasks
        self._stream_task = asyncio.create_task(self._stream_messages())
        self._timer_task = asyncio.create_task(self._timer_loop())

    async def stop(self) -> None:
        """Stop the collector and flush any pending digests."""
        if not self._running:
            return

        logger.info("Stopping matterbridge digest collector")
        self._running = False

        # Cancel tasks
        if self._stream_task:
            self._stream_task.cancel()
            try:
                await self._stream_task
            except asyncio.CancelledError:
                pass

        if self._timer_task:
            self._timer_task.cancel()
            try:
                await self._timer_task
            except asyncio.CancelledError:
                pass

        # Flush pending digests
        with self._lock:
            channels = list(self._messages.keys())

        for channel_key in channels:
            await self._create_digest(channel_key)

    async def run_forever(self) -> None:
        """Run the collector until interrupted."""
        await self.start()
        try:
            # Wait for both tasks
            tasks = [t for t in [self._stream_task, self._timer_task] if t is not None]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            await self.stop()
