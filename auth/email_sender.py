from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class EmailSender(Protocol):
    async def send_otp(self, to: str, code: str, expires_minutes: int) -> None: ...


_OTP_HTML = """\
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:32px;background:#1a1a1a;font-family:Segoe UI,Inter,system-ui,sans-serif;color:#f0f0f0">
  <div style="max-width:480px;margin:0 auto;background:#242424;border:1px solid #3a3a3a;border-radius:8px;padding:32px">
    <div style="color:#6aa7ff;font-size:13px;font-weight:700;margin-bottom:16px">shift88</div>
    <h1 style="margin:0 0 12px;font-size:22px;font-weight:700;color:#f0f0f0">Verification Code</h1>
    <p style="margin:0 0 24px;color:#8e98a5;font-size:14px;line-height:1.5">
      Use the code below to access your shift88 dashboard.
      It expires in <strong style="color:#f0f0f0">{expires_minutes} minutes</strong>.
    </p>
    <div style="text-align:center;padding:20px;background:#1c1c1c;border:1px solid #4a4a4a;border-radius:6px;margin-bottom:24px">
      <span style="font-family:DejaVu Sans Mono,Consolas,monospace;font-size:36px;font-weight:700;letter-spacing:10px;color:#2fbf7e">{code}</span>
    </div>
    <p style="margin:0;color:#8e98a5;font-size:12px;line-height:1.5">
      If you did not request this code, you can ignore this email.
      Do not share this code with anyone.
    </p>
  </div>
</body>
</html>"""

_OTP_TEXT = "Your shift88 verification code: {code}\nExpires in {expires_minutes} minutes.\nDo not share this code."


def _otp_html(code: str, expires_minutes: int) -> str:
    return _OTP_HTML.format(code=code, expires_minutes=expires_minutes)


def _otp_text(code: str, expires_minutes: int) -> str:
    return _OTP_TEXT.format(code=code, expires_minutes=expires_minutes)


def make_email_sender(
    provider: str,
    api_key: str = "",
    from_addr: str = "",
    smtp_host: str = "",
    smtp_port: int = 587,
    smtp_user: str = "",
    smtp_password: str = "",
    smtp_tls: bool = True,
) -> EmailSender:
    p = (provider or "smtp").lower().strip()
    if p == "console":
        return _ConsoleEmailSender()
    if p == "resend":
        from auth.providers.resend_sender import ResendEmailSender
        return ResendEmailSender(api_key=api_key, from_addr=from_addr)
    if p == "sendgrid":
        from auth.providers.sendgrid_sender import SendGridEmailSender
        return SendGridEmailSender(api_key=api_key, from_addr=from_addr)
    from auth.providers.smtp_sender import SMTPEmailSender
    return SMTPEmailSender(
        host=smtp_host,
        port=smtp_port,
        user=smtp_user,
        password=smtp_password,
        from_addr=from_addr,
        use_tls=smtp_tls,
    )


class _ConsoleEmailSender:
    """Development provider — prints the OTP code to stdout instead of sending email.

    Safe for local testing: no external service required, no email sent.
    Enable with MG_EMAIL_PROVIDER=console in .env.local.
    """

    async def send_otp(self, to: str, code: str, expires_minutes: int) -> None:
        border = "=" * 54
        print(f"\n{border}")
        print(f"  [mg-auth] OTP CODE for {to}")
        print(f"  Code     : {code}")
        print(f"  Expires  : {expires_minutes} min")
        print(f"{border}\n", flush=True)
