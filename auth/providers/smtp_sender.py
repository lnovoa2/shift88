from __future__ import annotations

import asyncio
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from auth.email_sender import _otp_html, _otp_text


class SMTPEmailSender:
    def __init__(
        self,
        host: str,
        port: int = 587,
        user: str = "",
        password: str = "",
        from_addr: str = "",
        use_tls: bool = True,
    ) -> None:
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        self._from_addr = from_addr or user
        self._use_tls = use_tls

    def _send_sync(self, to: str, code: str, expires_minutes: int) -> None:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = "shift88 — Verify your authentication"
        msg["From"] = self._from_addr
        msg["To"] = to
        msg.attach(MIMEText(_otp_text(code, expires_minutes), "plain", "utf-8"))
        msg.attach(MIMEText(_otp_html(code, expires_minutes), "html", "utf-8"))

        context = ssl.create_default_context()
        if self._use_tls:
            with smtplib.SMTP(self._host, self._port, timeout=15) as smtp:
                smtp.starttls(context=context)
                if self._user:
                    smtp.login(self._user, self._password)
                smtp.sendmail(self._from_addr, [to], msg.as_bytes())
        else:
            with smtplib.SMTP(self._host, self._port, timeout=15) as smtp:
                if self._user:
                    smtp.login(self._user, self._password)
                smtp.sendmail(self._from_addr, [to], msg.as_bytes())

    async def send_otp(self, to: str, code: str, expires_minutes: int) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._send_sync, to, code, expires_minutes)
