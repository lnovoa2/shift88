from __future__ import annotations

import httpx

from auth.email_sender import _otp_html, _otp_text


class SendGridEmailSender:
    _API_URL = "https://api.sendgrid.com/v3/mail/send"

    def __init__(self, api_key: str, from_addr: str) -> None:
        self._api_key = api_key
        self._from_addr = from_addr

    async def send_otp(self, to: str, code: str, expires_minutes: int) -> None:
        payload = {
            "personalizations": [{"to": [{"email": to}]}],
            "from": {"email": self._from_addr},
            "subject": "shift88 — Verify your authentication",
            "content": [
                {"type": "text/plain", "value": _otp_text(code, expires_minutes)},
                {"type": "text/html", "value": _otp_html(code, expires_minutes)},
            ],
        }
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                self._API_URL,
                json=payload,
                headers={"Authorization": f"Bearer {self._api_key}"},
            )
        if resp.status_code not in (200, 202):
            raise RuntimeError(f"SendGrid error {resp.status_code}: {resp.text[:200]}")
