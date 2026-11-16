"""Email utilities and wallet-focused email service."""

import asyncio
import contextlib
import logging
import mimetypes
import secrets
import smtplib
import imaplib
from datetime import datetime, timedelta, timezone
import email as email_module
from email import encoders
from email.mime.audio import MIMEAudio
from email.mime.base import MIMEBase
from email.mime.image import MIMEImage
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Optional, List, Dict, Any, Tuple

import aiosmtplib
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.errors import EmailError
from txwtf.core.model import (
    EmailVerification,
    EmailConfig as EmailConfigModel,
    EmailVerificationPurpose,
    NotificationType,
    User,
)
from txwtf.core.notification import create_notification

logger = logging.getLogger(__name__)


class EmailConfig:
    """Email server configuration."""

    def __init__(
        self,
        smtp_host: str = "",
        smtp_port: int = 587,
        smtp_username: str = "",
        smtp_password: str = "",
        smtp_use_tls: bool = True,
        smtp_use_ssl: bool = False,
        smtp_from_address: str = "",
        smtp_from_name: str = "tx.wtf",
        imap_host: str = "",
        imap_port: int = 993,
        imap_username: str = "",
        imap_password: str = "",
        imap_use_ssl: bool = True,
        email_enabled: bool = False,
    ):
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.smtp_username = smtp_username
        self.smtp_password = smtp_password
        self.smtp_use_tls = smtp_use_tls
        self.smtp_use_ssl = smtp_use_ssl
        self.smtp_from_address = smtp_from_address
        self.smtp_from_name = smtp_from_name
        self.imap_host = imap_host
        self.imap_port = imap_port
        self.imap_username = imap_username
        self.imap_password = imap_password
        self.imap_use_ssl = imap_use_ssl
        self.email_enabled = email_enabled

    @property
    def smtp_configured(self) -> bool:
        """Check if SMTP settings are configured."""
        return bool(self.smtp_host and self.smtp_from_address)

    @property
    def imap_configured(self) -> bool:
        """Check if IMAP settings are configured."""
        return bool(self.imap_host)

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary (excluding passwords)."""
        return {
            "email_enabled": self.email_enabled,
            "smtp_host": self.smtp_host,
            "smtp_port": self.smtp_port,
            "smtp_username": self.smtp_username,
            "smtp_use_tls": self.smtp_use_tls,
            "smtp_use_ssl": self.smtp_use_ssl,
            "smtp_from_address": self.smtp_from_address,
            "smtp_from_name": self.smtp_from_name,
            "smtp_configured": self.smtp_configured,
            "imap_host": self.imap_host,
            "imap_port": self.imap_port,
            "imap_username": self.imap_username,
            "imap_use_ssl": self.imap_use_ssl,
            "imap_configured": self.imap_configured,
        }


async def send_email(
    config: EmailConfig,
    to_address: str,
    subject: str,
    body_text: str,
    body_html: Optional[str] = None,
) -> bool:
    """
    Send an email via SMTP.

    Args:
        config: Email configuration
        to_address: Recipient email address
        subject: Email subject line
        body_text: Plain text body
        body_html: Optional HTML body

    Returns:
        True if email was sent successfully
    """
    if not config.smtp_configured:
        logger.warning("SMTP not configured, cannot send email")
        return False

    if not config.email_enabled:
        logger.warning("Email is disabled globally, not sending")
        return False

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"{config.smtp_from_name} <{config.smtp_from_address}>"
        msg["To"] = to_address

        # Add plain text part
        msg.attach(MIMEText(body_text, "plain"))

        # Add HTML part if provided
        if body_html:
            msg.attach(MIMEText(body_html, "html"))

        # Connect and send
        if config.smtp_use_ssl:
            server = smtplib.SMTP_SSL(config.smtp_host, config.smtp_port)
        else:
            server = smtplib.SMTP(config.smtp_host, config.smtp_port)
            if config.smtp_use_tls:
                server.starttls()

        if config.smtp_username and config.smtp_password:
            server.login(config.smtp_username, config.smtp_password)

        server.sendmail(config.smtp_from_address, to_address, msg.as_string())
        server.quit()

        logger.info(f"Email sent successfully to {to_address}: {subject}")
        return True

    except Exception as e:
        logger.error(f"Failed to send email to {to_address}: {e}")
        return False


async def send_email_with_attachments(
    config: EmailConfig,
    to_address: str,
    subject: str,
    body_text: str,
    body_html: Optional[str] = None,
    attachments: Optional[List[Tuple[str, str, str]]] = None,
) -> bool:
    """
    Send an email with attachments via SMTP.

    Args:
        config: Email configuration
        to_address: Recipient email address
        subject: Email subject line
        body_text: Plain text body
        body_html: Optional HTML body
        attachments: List of (local_path, display_name, mimetype) tuples

    Returns:
        True if email was sent successfully
    """
    if not config.smtp_configured:
        logger.warning("SMTP not configured, cannot send email")
        return False

    if not config.email_enabled:
        logger.warning("Email is disabled globally, not sending")
        return False

    try:
        msg = MIMEMultipart("mixed")
        msg["Subject"] = subject
        msg["From"] = f"{config.smtp_from_name} <{config.smtp_from_address}>"
        msg["To"] = to_address

        # Create a body part container
        body_part = MIMEMultipart("alternative")
        body_part.attach(MIMEText(body_text, "plain", "utf-8"))
        if body_html:
            body_part.attach(MIMEText(body_html, "html", "utf-8"))
        msg.attach(body_part)

        # Add attachments
        if attachments:
            for local_path, display_name, mimetype in attachments:
                if not mimetype:
                    ctype, encoding = mimetypes.guess_type(local_path)
                    if ctype is None or encoding is not None:
                        ctype = "application/octet-stream"
                    mimetype = ctype

                maintype, subtype = mimetype.split("/", 1)

                # Handle different MIME types
                mime_handlers = {
                    "text": MIMEText,
                    "image": MIMEImage,
                    "audio": MIMEAudio,
                }

                try:
                    with open(local_path, "rb") as f:
                        file_data = f.read()

                    if maintype in mime_handlers:
                        part = mime_handlers[maintype](file_data, _subtype=subtype)
                    else:
                        part = MIMEBase(maintype, subtype)
                        part.set_payload(file_data)
                        encoders.encode_base64(part)

                    part.add_header(
                        "Content-Disposition", "attachment", filename=display_name
                    )
                    msg.attach(part)
                    logger.debug(f"Attached file: {display_name} ({mimetype})")

                except Exception as e:
                    logger.warning(f"Failed to attach file {local_path}: {e}")

        # Connect and send
        if config.smtp_use_ssl:
            server = smtplib.SMTP_SSL(config.smtp_host, config.smtp_port)
        else:
            server = smtplib.SMTP(config.smtp_host, config.smtp_port)
            if config.smtp_use_tls:
                server.starttls()

        if config.smtp_username and config.smtp_password:
            server.login(config.smtp_username, config.smtp_password)

        server.sendmail(config.smtp_from_address, to_address, msg.as_string())
        server.quit()

        logger.info(
            f"Email with {len(attachments or [])} attachments sent to {to_address}: {subject}"
        )
        return True

    except Exception as e:
        logger.error(f"Failed to send email with attachments to {to_address}: {e}")
        return False


async def send_verification_email(
    config: EmailConfig,
    to_address: str,
    username: str,
    verification_code: str,
    site_name: str = "tx.wtf",
) -> bool:
    """
    Send an email verification code to a user.

    Args:
        config: Email configuration
        to_address: User's email address
        username: User's username
        verification_code: The verification code
        site_name: Name of the site

    Returns:
        True if email was sent successfully
    """
    subject = f"{site_name} - Verify Your Email Address"

    body_text = f"""Hello {username},

Welcome to {site_name}! Please verify your email address by entering the following code in your profile settings:

Verification Code: {verification_code}

This code will expire in 24 hours.

If you did not create an account on {site_name}, please ignore this email.

- The {site_name} Team
"""

    body_html = f"""
<html>
<body style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
    <div style="background: #1a1a2e; color: #eee; padding: 20px; text-align: center;">
        <h1 style="margin: 0;">{site_name}</h1>
    </div>
    <div style="padding: 20px; background: #f5f5f5;">
        <h2>Verify Your Email Address</h2>
        <p>Hello <strong>{username}</strong>,</p>
        <p>Welcome to {site_name}! Please verify your email address by entering the following code in your profile settings:</p>
        <div style="background: #fff; border: 2px solid #3273dc; border-radius: 8px; padding: 20px; text-align: center; margin: 20px 0;">
            <span style="font-size: 32px; font-weight: bold; letter-spacing: 4px; color: #3273dc;">{verification_code}</span>
        </div>
        <p style="color: #666;">This code will expire in 24 hours.</p>
        <p style="color: #999; font-size: 12px;">If you did not create an account on {site_name}, please ignore this email.</p>
    </div>
    <div style="padding: 10px; text-align: center; color: #999; font-size: 12px;">
        &copy; {site_name}
    </div>
</body>
</html>
"""

    return await send_email(config, to_address, subject, body_text, body_html)


async def send_welcome_email(
    config: EmailConfig,
    to_address: str,
    username: str,
    name: Optional[str] = None,
    site_name: str = "tx.wtf",
    site_url: str = "",
) -> bool:
    """
    Send a welcome email to a freshly-registered user.

    The email greets the user, reminds them of the username they signed up
    with (so they can recover from a forgotten username later), and points
    them at the site.
    """
    display_name = name or username
    subject = f"Welcome to {site_name}!"

    body_text = f"""Hello {display_name},

Welcome to {site_name}! Your account has been created.

Your username is: {username}

Keep this somewhere safe — you'll need it to log in. If you ever forget
your password, use the "Forgot password?" link on the login screen to
reset it via this email address.

We've sent you a separate email with a verification code — please verify
your email so you can receive notifications and reset your password if
you ever need to.

See you on {site_name}!

- The {site_name} Team
"""

    site_link = (
        f'<p><a href="{site_url}" style="display: inline-block; background: #3273dc;'
        " color: #fff; padding: 10px 24px; border-radius: 4px;"
        f' text-decoration: none;">Open {site_name}</a></p>'
        if site_url
        else ""
    )

    body_html = f"""
<html>
<body style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
    <div style="background: #1a1a2e; color: #eee; padding: 20px; text-align: center;">
        <h1 style="margin: 0;">Welcome to {site_name}</h1>
    </div>
    <div style="padding: 20px; background: #f5f5f5;">
        <p>Hello <strong>{display_name}</strong>,</p>
        <p>Your account on {site_name} has been created.</p>
        <div style="background: #fff; border: 2px solid #3273dc; border-radius: 8px; padding: 16px; margin: 20px 0;">
            <p style="margin: 0; color: #666;">Your username</p>
            <p style="margin: 4px 0 0 0; font-size: 22px; font-weight: bold; color: #3273dc;">{username}</p>
        </div>
        <p>Keep this somewhere safe — you'll need it to log in. If you ever forget
        your password, use the <em>Forgot password?</em> link on the login screen to
        reset it via this email address.</p>
        <p>We've sent you a separate email with a verification code — please verify
        your email so you can receive notifications and reset your password if you
        ever need to.</p>
        {site_link}
    </div>
    <div style="padding: 10px; text-align: center; color: #999; font-size: 12px;">
        &copy; {site_name}
    </div>
</body>
</html>
"""

    return await send_email(config, to_address, subject, body_text, body_html)


async def send_password_reset_email(
    config: EmailConfig,
    to_address: str,
    username: str,
    reset_code: str,
    site_name: str = "tx.wtf",
) -> bool:
    """
    Send a password-reset code to a user who used the "Forgot password?" flow.
    """
    subject = f"{site_name} - Reset your password"

    body_text = f"""Hello {username},

Someone (hopefully you) asked to reset the password for your {site_name}
account. Enter this code on the password-reset screen to choose a new
password:

Reset Code: {reset_code}

This code will expire in 1 hour.

If you did NOT request a password reset, you can safely ignore this
email — your password has not been changed.

- The {site_name} Team
"""

    body_html = f"""
<html>
<body style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
    <div style="background: #1a1a2e; color: #eee; padding: 20px; text-align: center;">
        <h1 style="margin: 0;">{site_name}</h1>
    </div>
    <div style="padding: 20px; background: #f5f5f5;">
        <h2>Reset your password</h2>
        <p>Hello <strong>{username}</strong>,</p>
        <p>Someone (hopefully you) asked to reset the password for your
        {site_name} account. Enter this code on the password-reset screen
        to choose a new password:</p>
        <div style="background: #fff; border: 2px solid #3273dc; border-radius: 8px; padding: 20px; text-align: center; margin: 20px 0;">
            <span style="font-size: 32px; font-weight: bold; letter-spacing: 4px; color: #3273dc;">{reset_code}</span>
        </div>
        <p style="color: #666;">This code will expire in 1 hour.</p>
        <p style="color: #999; font-size: 12px;">If you did NOT request a password reset, you can safely ignore this email — your password has not been changed.</p>
    </div>
    <div style="padding: 10px; text-align: center; color: #999; font-size: 12px;">
        &copy; {site_name}
    </div>
</body>
</html>
"""

    return await send_email(config, to_address, subject, body_text, body_html)


async def send_login_2fa_email(
    config: EmailConfig,
    to_address: str,
    username: str,
    code: str,
    site_name: str = "tx.wtf",
    expires_minutes: int = 5,
) -> bool:
    """
    Send the emailed second-factor code for a login attempt (#16).

    Only sent after the password was verified, so the wording tells the
    recipient what to do if they did NOT just sign in: the password is
    already known to whoever triggered this.
    """
    subject = f"{site_name} - Your sign-in code"

    body_text = f"""Hello {username},

Someone just signed in to your {site_name} account with your password.
Enter this code to finish signing in:

Sign-in Code: {code}

This code will expire in {expires_minutes} minutes and can be used once.

If you did NOT just sign in, someone else knows your password: change it
now from the "Forgot password?" link on the sign-in screen.

- The {site_name} Team
"""

    body_html = f"""
<html>
<body style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
    <div style="background: #1a1a2e; color: #eee; padding: 20px; text-align: center;">
        <h1 style="margin: 0;">{site_name}</h1>
    </div>
    <div style="padding: 20px; background: #f5f5f5;">
        <h2>Your sign-in code</h2>
        <p>Hello <strong>{username}</strong>,</p>
        <p>Someone just signed in to your {site_name} account with your
        password. Enter this code to finish signing in:</p>
        <div style="background: #fff; border: 2px solid #3273dc; border-radius: 8px; padding: 20px; text-align: center; margin: 20px 0;">
            <span style="font-size: 32px; font-weight: bold; letter-spacing: 4px; color: #3273dc;">{code}</span>
        </div>
        <p style="color: #666;">This code will expire in {expires_minutes} minutes and can be used once.</p>
        <p style="color: #999; font-size: 12px;">If you did NOT just sign in, someone else knows your password: change it now from the "Forgot password?" link on the sign-in screen.</p>
    </div>
    <div style="padding: 10px; text-align: center; color: #999; font-size: 12px;">
        &copy; {site_name}
    </div>
</body>
</html>
"""

    return await send_email(config, to_address, subject, body_text, body_html)


async def send_notification_digest_email(
    config: EmailConfig,
    to_address: str,
    username: str,
    notification_count: int,
    notification_summaries: List[str],
    site_name: str = "tx.wtf",
    site_url: str = "",
) -> bool:
    """
    Send a notification digest email to a user.

    Args:
        config: Email configuration
        to_address: User's email address
        username: User's username
        notification_count: Total number of unread notifications
        notification_summaries: List of notification summary strings
        site_name: Name of the site
        site_url: URL of the site

    Returns:
        True if email was sent successfully
    """
    subject = f"{site_name} - You have {notification_count} unread notification{'s' if notification_count != 1 else ''}"

    summaries_text = "\n".join(f"  - {s}" for s in notification_summaries[:10])
    if notification_count > 10:
        summaries_text += f"\n  ... and {notification_count - 10} more"

    body_text = f"""Hello {username},

You have {notification_count} unread notification{'s' if notification_count != 1 else ''} on {site_name}:

{summaries_text}

Log in to {site_name} to view your notifications.

- The {site_name} Team
"""

    summaries_html = "".join(
        f'<li style="padding: 4px 0;">{s}</li>' for s in notification_summaries[:10]
    )
    if notification_count > 10:
        summaries_html += f'<li style="padding: 4px 0; color: #999;">... and {notification_count - 10} more</li>'

    body_html = f"""
<html>
<body style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
    <div style="background: #1a1a2e; color: #eee; padding: 20px; text-align: center;">
        <h1 style="margin: 0;">{site_name}</h1>
    </div>
    <div style="padding: 20px; background: #f5f5f5;">
        <h2>You have {notification_count} unread notification{'s' if notification_count != 1 else ''}</h2>
        <p>Hello <strong>{username}</strong>,</p>
        <ul style="background: #fff; border-radius: 8px; padding: 15px 15px 15px 30px; margin: 15px 0;">
            {summaries_html}
        </ul>
        <p>
            <a href="{site_url}" style="display: inline-block; background: #3273dc; color: #fff; padding: 10px 24px; border-radius: 4px; text-decoration: none;">
                View Notifications
            </a>
        </p>
    </div>
    <div style="padding: 10px; text-align: center; color: #999; font-size: 12px;">
        &copy; {site_name}
    </div>
</body>
</html>
"""

    return await send_email(config, to_address, subject, body_text, body_html)


async def get_email_config_from_settings(session) -> EmailConfig:
    """
    Load email configuration from site settings.

    Args:
        session: Database session

    Returns:
        EmailConfig populated from site settings
    """
    from txwtf.core import get_setting

    # email/* rows are server-level config but may have been stamped with
    # the user_id of whichever admin first saved them. Reading them under
    # an ordinary user session would otherwise raise AccessDenied and
    # silently disable outbound email (e.g. verification codes).
    # Endpoint-level required_perms still gate who can hit these paths.
    kw = {"check_ownership": False}

    config = EmailConfig(
        smtp_host=await get_setting(session, "email", "smtp", "host", default="", **kw)
        or "",
        smtp_port=int(
            await get_setting(session, "email", "smtp", "port", default="587", **kw)
            or "587"
        ),
        smtp_username=await get_setting(
            session, "email", "smtp", "username", default="", **kw
        )
        or "",
        smtp_password=await get_setting(
            session, "email", "smtp", "password", default="", **kw
        )
        or "",
        smtp_use_tls=(
            await get_setting(session, "email", "smtp", "use_tls", default="1", **kw)
            or "1"
        )
        == "1",
        smtp_use_ssl=(
            await get_setting(session, "email", "smtp", "use_ssl", default="0", **kw)
            or "0"
        )
        == "1",
        smtp_from_address=await get_setting(
            session, "email", "smtp", "from_address", default="", **kw
        )
        or "",
        smtp_from_name=await get_setting(
            session, "email", "smtp", "from_name", default="tx.wtf", **kw
        )
        or "tx.wtf",
        imap_host=await get_setting(session, "email", "imap", "host", default="", **kw)
        or "",
        imap_port=int(
            await get_setting(session, "email", "imap", "port", default="993", **kw)
            or "993"
        ),
        imap_username=await get_setting(
            session, "email", "imap", "username", default="", **kw
        )
        or "",
        imap_password=await get_setting(
            session, "email", "imap", "password", default="", **kw
        )
        or "",
        imap_use_ssl=(
            await get_setting(session, "email", "imap", "use_ssl", default="1", **kw)
            or "1"
        )
        == "1",
        email_enabled=(
            await get_setting(session, "email", "enabled", default="0", **kw) or "0"
        )
        == "1",
    )
    return config


async def save_email_config_to_settings(session, config: EmailConfig) -> None:
    """
    Save email configuration to site settings.

    Args:
        session: Database session
        config: EmailConfig to save
    """
    from txwtf.core import set_setting

    await set_setting(session, "email", "smtp", "host", config.smtp_host)
    await set_setting(session, "email", "smtp", "port", str(config.smtp_port))
    await set_setting(session, "email", "smtp", "username", config.smtp_username)
    if config.smtp_password:
        await set_setting(session, "email", "smtp", "password", config.smtp_password)
    await set_setting(
        session, "email", "smtp", "use_tls", "1" if config.smtp_use_tls else "0"
    )
    await set_setting(
        session, "email", "smtp", "use_ssl", "1" if config.smtp_use_ssl else "0"
    )
    await set_setting(
        session, "email", "smtp", "from_address", config.smtp_from_address
    )
    await set_setting(session, "email", "smtp", "from_name", config.smtp_from_name)
    await set_setting(session, "email", "imap", "host", config.imap_host)
    await set_setting(session, "email", "imap", "port", str(config.imap_port))
    await set_setting(session, "email", "imap", "username", config.imap_username)
    if config.imap_password:
        await set_setting(session, "email", "imap", "password", config.imap_password)
    await set_setting(
        session, "email", "imap", "use_ssl", "1" if config.imap_use_ssl else "0"
    )
    await set_setting(session, "email", "enabled", "1" if config.email_enabled else "0")


async def check_smtp_connection(config: EmailConfig) -> Dict[str, Any]:
    """
    Test SMTP connection with the given configuration.

    Returns:
        Dict with 'success' bool and 'message' string
    """
    if not config.smtp_configured:
        return {"success": False, "message": "SMTP not configured"}

    try:
        if config.smtp_use_ssl:
            server = smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, timeout=10)
        else:
            server = smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=10)
            if config.smtp_use_tls:
                server.starttls()

        if config.smtp_username and config.smtp_password:
            server.login(config.smtp_username, config.smtp_password)

        server.quit()
        return {"success": True, "message": "SMTP connection successful"}

    except Exception as e:
        return {"success": False, "message": str(e)}


async def check_imap_connection(config: EmailConfig) -> Dict[str, Any]:
    """
    Test IMAP connection with the given configuration.

    Returns:
        Dict with 'success' bool and 'message' string
    """
    if not config.imap_configured:
        return {"success": False, "message": "IMAP not configured"}

    try:
        if config.imap_use_ssl:
            mail = imaplib.IMAP4_SSL(config.imap_host, config.imap_port)
        else:
            mail = imaplib.IMAP4(config.imap_host, config.imap_port)

        if config.imap_username and config.imap_password:
            mail.login(config.imap_username, config.imap_password)

        mail.logout()
        return {"success": True, "message": "IMAP connection successful"}

    except Exception as e:
        return {"success": False, "message": str(e)}


# =============================================================================
# Wallet-focused Email Service
# =============================================================================


class EmailService:
    """Database-backed email utilities for wallet flows."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self._config: Optional[EmailConfigModel] = None

    async def _get_config(self) -> EmailConfigModel:
        if self._config:
            return self._config
        stmt = select(EmailConfigModel).limit(1)
        result = await self._session.exec(stmt)
        config = result.first()
        if not config:
            config = EmailConfigModel()
            self._session.add(config)
            await self._session.commit()
            await self._session.refresh(config)
        self._config = config
        return config

    def _generate_code(self, length: int) -> str:
        return "".join(secrets.choice("0123456789") for _ in range(length))

    async def send_verification_email(
        self,
        user_id: int,
        purpose: EmailVerificationPurpose,
        *,
        related_id: Optional[int] = None,
        related_type: Optional[str] = None,
    ) -> Tuple[EmailVerification, str]:
        config = await self._get_config()
        # Check the unified email_enabled setting
        email_config = await get_email_config_from_settings(self._session)
        if not email_config.email_enabled:
            raise EmailError(ErrorCode.EmailNotEnabled, "Email is not enabled")

        user = await self._session.get(User, user_id)
        if not user:
            raise EmailError(ErrorCode.UserDoesNotExist, "User not found")

        code = self._generate_code(config.verification_code_length)
        # SECURITY: hash the code with the keyed+salted scheme shared with the
        # rest of core (HMAC-SHA256 keyed from the JWT secret, see
        # core.set_code_hmac_key, + a per-record salt), so a database leak
        # alone cannot brute-force these low-entropy (6-digit)
        # email-verification / withdrawal-2FA codes offline. The
        # stored value is ``"<salt>$<digest>"`` and fits the String(128) column.
        from txwtf.core import _hash_verification_code

        code_hash = _hash_verification_code(code)
        expires_at = datetime.now(timezone.utc) + timedelta(
            minutes=config.verification_code_expiry_minutes
        )

        verification = EmailVerification(
            user_id=user_id,
            email=user.email,
            purpose=purpose,
            # SECURITY: do not persist the plaintext code; only the hash
            # (code_hash) is stored and used for constant-time verification.
            # The plaintext is returned to the caller below to be emailed.
            code="",
            code_hash=code_hash,
            related_id=related_id,
            related_type=related_type,
            expires_at=expires_at,
        )
        self._session.add(verification)
        await self._session.commit()
        await self._session.refresh(verification)

        subject, body = self._prepare_verification_email(
            user, purpose, code, related_type
        )
        await self._send_email(user.email, subject, body, config)

        await create_notification(
            self._session,
            user_id,
            NotificationType.EMAIL_VERIFICATION_SENT,
            subject,
            related_id=verification.id,
            related_type="email_verification",
        )
        await self._session.commit()
        return verification, code

    async def verify_code(
        self,
        user_id: int,
        code: str,
        purpose: EmailVerificationPurpose,
        *,
        related_id: Optional[int] = None,
    ) -> bool:
        # SECURITY: look up the pending verification by user/purpose, NOT by the
        # submitted code's hash. Selecting by code_hash meant a wrong guess
        # simply matched no row and never incremented ``attempts``, so
        # ``max_attempts`` was dead and the code (both email verification and
        # withdrawal 2FA) was brute-forceable. Bind attempts to the most recent
        # pending record and compare the code hash in constant time.
        stmt = select(EmailVerification).where(
            EmailVerification.user_id == user_id,
            EmailVerification.purpose == purpose,
            EmailVerification.verified == False,
        )
        if related_id is not None:
            stmt = stmt.where(EmailVerification.related_id == related_id)
        stmt = stmt.order_by(EmailVerification.created_at.desc())
        result = await self._session.exec(stmt)
        verification = result.first()
        if not verification:
            raise EmailError(
                ErrorCode.EmailVerificationInvalid, "Invalid verification code"
            )
        now = datetime.now(timezone.utc)
        expires_at = verification.expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at and now > expires_at:
            raise EmailError(
                ErrorCode.EmailVerificationExpired, "Verification code expired"
            )
        # Already locked out from prior failed guesses: reject and burn the code.
        if verification.attempts >= verification.max_attempts:
            verification.verified = True
            verification.verified_at = now
            self._session.add(verification)
            await self._session.commit()
            raise EmailError(
                ErrorCode.EmailVerificationAttemptsExceeded,
                "Maximum attempts exceeded",
            )

        # Constant-time comparison against the stored keyed+salted hash
        # (``_verify_verification_code`` reconstructs the salt from the stored
        # value and compares with ``hmac.compare_digest`` internally).
        from txwtf.core import _verify_verification_code

        if not _verify_verification_code(code, verification.code_hash):
            verification.attempts += 1
            if verification.attempts >= verification.max_attempts:
                # Too many failures: invalidate so it can no longer be guessed.
                verification.verified = True
                verification.verified_at = now
            self._session.add(verification)
            await self._session.commit()
            raise EmailError(
                ErrorCode.EmailVerificationInvalid, "Invalid verification code"
            )

        verification.attempts += 1
        verification.verified = True
        verification.verified_at = now
        self._session.add(verification)
        await self._session.commit()
        return True

    async def send_notification_email(
        self,
        user_id: int,
        subject: str,
        body: str,
    ) -> bool:
        config = await self._get_config()
        # Check the unified email_enabled setting
        email_config = await get_email_config_from_settings(self._session)
        if not email_config.email_enabled:
            return False
        user = await self._session.get(User, user_id)
        if not user or not user.email_verified:
            return False
        await self._send_email(user.email, subject, body, config)
        return True

    async def cleanup_expired_codes(self) -> int:
        now = datetime.now(timezone.utc)
        stmt = select(EmailVerification).where(
            EmailVerification.expires_at < now,
            EmailVerification.verified == False,
        )
        result = await self._session.exec(stmt)
        records = result.all()
        count = 0
        for record in records:
            await self._session.delete(record)
            count += 1
        if count:
            await self._session.commit()
        return count

    def _prepare_verification_email(
        self,
        user: User,
        purpose: EmailVerificationPurpose,
        code: str,
        related_type: Optional[str],
    ) -> Tuple[str, str]:
        if purpose == EmailVerificationPurpose.WITHDRAWAL_2FA:
            subject = "TX.WTF - Withdrawal Confirmation"
            body = (
                f"Hello {user.name or user.username},\n\n"
                "A withdrawal has been requested from your account.\n"
                f"Enter this code to confirm: {code}\n\n"
                "If this wasn't you, contact support immediately."
            )
        else:
            subject = "TX.WTF - Verify Your Email"
            body = (
                f"Hello {user.name or user.username},\n\n"
                "Use the following code to verify your email address:\n"
                f"{code}\n\n"
                "This code expires in 15 minutes."
            )
        return subject, body

    async def _send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        config: EmailConfigModel,
    ) -> None:
        message = MIMEMultipart()
        message["From"] = f"{config.from_name} <{config.from_email}>"
        message["To"] = to_email
        message["Subject"] = subject
        if config.reply_to_email:
            message["Reply-To"] = config.reply_to_email
        message.attach(MIMEText(body, "plain"))

        smtp = aiosmtplib.SMTP(
            hostname=config.smtp_host,
            port=config.smtp_port,
            use_tls=config.smtp_use_ssl,
            start_tls=config.smtp_use_tls and not config.smtp_use_ssl,
        )
        try:
            await smtp.connect()
            if config.smtp_user:
                await smtp.login(config.smtp_user, config.smtp_password or "")
            await smtp.send_message(message)
        except aiosmtplib.SMTPException as exc:
            raise EmailError(ErrorCode.GenericError, f"Failed to send email: {exc}")
        finally:
            with contextlib.suppress(Exception):
                await smtp.quit()
