"""
email_notifier.py
==================
Sends "device went offline" alert emails, typically via Gmail SMTP.

Because most phones show a push notification for new emails (via the
Gmail app or any mail client), this is a simple, reliable way to get a
network alert on your phone without needing a dedicated notification
service - as long as the sending computer can reach the SMTP server
(commonly blocked in some corporate/domain networks; see README.md).

This module NEVER raises: a failed notification must not crash the
scan thread that calls it. Failures are written to
``logs/email_errors.log`` (and to stderr when a console is attached)
so they are diagnosable even when the app is packaged with
`pyinstaller --windowed`, which has no visible console at all.
"""

from __future__ import annotations

import datetime as _dt
import smtplib
import sys
from email.message import EmailMessage
from typing import List, Optional

from config import (
    EMAIL_APP_PASSWORD,
    EMAIL_ENABLED,
    EMAIL_RECIPIENTS,
    EMAIL_SENDER_ADDRESS,
    EMAIL_SMTP_PORT,
    EMAIL_SMTP_SERVER,
    LOGS_DIR,
)


class EmailNotifier:
    """Sends alert emails over SMTP (defaults to Gmail's SMTP server)."""

    def __init__(
        self,
        enabled: bool = EMAIL_ENABLED,
        smtp_server: str = EMAIL_SMTP_SERVER,
        smtp_port: int = EMAIL_SMTP_PORT,
        sender_address: str = EMAIL_SENDER_ADDRESS,
        app_password: str = EMAIL_APP_PASSWORD,
        recipients: Optional[List[str]] = None,
    ) -> None:
        self.enabled = enabled
        self._smtp_server = smtp_server
        self._smtp_port = smtp_port
        self._sender_address = sender_address
        self._app_password = app_password
        self._recipients: List[str] = (
            recipients if recipients is not None else list(EMAIL_RECIPIENTS)
        )

    def is_configured(self) -> bool:
        """Return True if enough info is present to attempt sending."""
        return bool(self._sender_address and self._app_password and self._recipients)

    def send_alert(self, subject: str, body: str) -> bool:
        """Send an alert email, with an automatic port fallback.

        Safe to call from any thread (including a ping worker thread) -
        this performs blocking network I/O, so never call it from the
        GUI main thread.

        Some corporate firewalls/antivirus products intercept and reset
        STARTTLS (port 587) traffic specifically while leaving Gmail's
        implicit-SSL port (465) alone, or vice versa. To maximize the
        chance of getting through without any manual reconfiguration,
        this method tries the configured port first and, if that fails
        for a network reason, automatically retries on the other port.

        Returns:
            True if the email was sent successfully on either attempt,
            False otherwise (including when alerts are disabled/unconfigured).
        """
        if not self.enabled:
            return False
        if not self.is_configured():
            self._report_failure(
                "Email alerts are enabled but not fully configured "
                "(sender/app password/recipients missing); skipping."
            )
            return False

        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self._sender_address
        message["To"] = ", ".join(self._recipients)
        message.set_content(body)

        if self._try_send(message, self._smtp_port):
            return True

        fallback_port = 465 if self._smtp_port != 465 else 587
        self._report_failure(
            f"Primary SMTP attempt on port {self._smtp_port} failed; "
            f"retrying automatically on port {fallback_port}."
        )
        return self._try_send(message, fallback_port)

    def _try_send(self, message: EmailMessage, port: int) -> bool:
        """Attempt one SMTP send on the given port.

        Port 465 uses implicit SSL (`SMTP_SSL`); every other port
        (587, 25, ...) uses plaintext-then-STARTTLS, which is what
        Gmail expects on 587.
        """
        try:
            if port == 465:
                with smtplib.SMTP_SSL(self._smtp_server, port, timeout=15) as server:
                    server.login(self._sender_address, self._app_password)
                    server.send_message(message)
            else:
                with smtplib.SMTP(self._smtp_server, port, timeout=15) as server:
                    server.starttls()
                    server.login(self._sender_address, self._app_password)
                    server.send_message(message)
            return True
        except (smtplib.SMTPException, OSError) as exc:
            # OSError covers connection refused/timeout/reset/DNS failure -
            # the typical signature of a firewall or antivirus silently
            # (or forcibly) blocking outbound SMTP on a domain-joined machine.
            self._report_failure(
                f"SMTP attempt on port {port} failed: {type(exc).__name__}: {exc}"
            )
            return False

    @staticmethod
    def _report_failure(message: str) -> None:
        """Best-effort failure reporting that never raises.

        Writes to stderr when a console is attached (normal `python
        main.py` runs), and ALWAYS writes to `logs/email_errors.log` so
        the failure is still visible from a `--windowed` .exe, which has
        no console at all.
        """
        timestamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{timestamp}] [EmailNotifier] {message}"

        if sys.stderr is not None:
            try:
                print(line, file=sys.stderr)
            except (OSError, ValueError):
                pass

        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            log_path = LOGS_DIR / "email_errors.log"
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass
