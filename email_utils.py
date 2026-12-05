import os
import re
import json
import base64
import asyncio
import socket
import urllib.error
import urllib.request
import smtplib
import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Load environment configurations from .env file
load_dotenv()

# Load environment configurations
SMTP_HOST = os.getenv("SMTP_HOST", "")
smtp_port_raw = os.getenv("SMTP_PORT", "")
try:
    SMTP_PORT = int(smtp_port_raw) if smtp_port_raw else 587
except ValueError:
    SMTP_PORT = 587
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "")

# Hostinger Mail API (optional). When HOSTINGER_MAIL_API_KEY is set it is used instead of SMTP.
HOSTINGER_MAIL_API_KEY = os.getenv("HOSTINGER_MAIL_API_KEY", "")
HOSTINGER_MAIL_MAILBOX_ID = os.getenv("HOSTINGER_MAIL_MAILBOX_ID", "")  # optional; auto-detected via /me
HOSTINGER_MAIL_API_BASE = "https://api.mail.hostinger.com"
_mailbox_id_cache = {"id": HOSTINGER_MAIL_MAILBOX_ID}


def _hostinger_request(method: str, path: str, payload: dict = None):
    """Blocking call to the Hostinger Mail API. Returns parsed JSON (or None for empty bodies)."""
    req = urllib.request.Request(
        HOSTINGER_MAIL_API_BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {HOSTINGER_MAIL_API_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            # Cloudflare in front of the API rejects Python's default urllib User-Agent (error 1010)
            "User-Agent": "SpaceIO-CRM/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = resp.read()
        if not body:
            return None
        try:
            return json.loads(body)
        except ValueError:
            # A 2xx with a non-JSON body still means the API accepted the request.
            return None


def _definitely_not_sent(exc: Exception) -> bool:
    """True only when the Hostinger API certainly did not accept the email, so falling back to SMTP
    cannot produce a duplicate. Timeouts and unknown errors are ambiguous (the API may have queued
    the email already), so they are NOT retried over SMTP."""
    if isinstance(exc, urllib.error.HTTPError):
        return 400 <= exc.code < 500
    if isinstance(exc, urllib.error.URLError):
        return not isinstance(exc.reason, (socket.timeout, TimeoutError))
    if isinstance(exc, RuntimeError):  # e.g. no accessible mailbox, raised before sending
        return True
    return False


def _send_via_hostinger_api(to_email: str, subject: str, body_html: str, attachments: list = None):
    if not _mailbox_id_cache["id"]:
        me = _hostinger_request("GET", "/api/v1/me")
        mailboxes = (me or {}).get("data", {}).get("mailboxes", [])
        match = next((m for m in mailboxes if m.get("address") == SMTP_FROM), None) or (mailboxes[0] if mailboxes else None)
        if not match:
            raise RuntimeError("Hostinger Mail API token has no accessible mailbox")
        _mailbox_id_cache["id"] = match["resourceId"]

    payload = {"to": [to_email], "subject": subject, "html": body_html}
    if attachments:
        payload["attachments"] = [
            {
                "filename": filename,
                "content": base64.b64encode(data).decode(),
                "contentType": mime_type,
            }
            for data, mime_type, filename in attachments
        ]
    _hostinger_request("POST", f"/api/v1/mailboxes/{_mailbox_id_cache['id']}/send", payload)


def get_verification_html(otp_code: str) -> str:
    """
    Returns a beautifully styled HTML email template for email verification.
    """
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Verify Your Email</title>
        <style>
            body {{
                font-family: 'Outfit', 'Inter', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                background-color: #f8fafc;
                margin: 0;
                padding: 0;
                color: #1e293b;
            }}
            .container {{
                max-width: 550px;
                margin: 40px auto;
                background: #ffffff;
                border-radius: 24px;
                padding: 40px;
                box-shadow: 0 4px 20px rgba(0, 0, 0, 0.03), 0 10px 30px rgba(0, 0, 0, 0.02);
                border: 1px solid #f1f5f9;
            }}
            .header {{
                display: flex;
                align-items: center;
                gap: 10px;
                margin-bottom: 30px;
                border-bottom: 1px solid #f1f5f9;
                padding-bottom: 20px;
            }}
            .logo-text {{
                font-size: 20px;
                font-weight: 900;
                letter-spacing: -0.5px;
                color: #0f172a;
            }}
            .logo-suffix {{
                color: #8ebb96;
            }}
            h2 {{
                font-size: 22px;
                font-weight: 800;
                color: #0f172a;
                margin-top: 0;
                margin-bottom: 12px;
                letter-spacing: -0.3px;
            }}
            p {{
                font-size: 13.5px;
                line-height: 1.6;
                color: #64748b;
                margin-bottom: 24px;
                font-weight: 500;
            }}
            .code-card {{
                background-color: #e5f4e8;
                border: 1px dashed #8ebb96;
                border-radius: 16px;
                padding: 24px;
                text-align: center;
                margin-bottom: 28px;
            }}
            .code-title {{
                font-size: 10px;
                font-weight: 800;
                text-transform: uppercase;
                letter-spacing: 1.5px;
                color: #30573e;
                margin-bottom: 8px;
            }}
            .otp-code {{
                font-size: 36px;
                font-weight: 900;
                letter-spacing: 6px;
                color: #30573e;
                font-family: monospace;
                margin: 0;
            }}
            .validity {{
                font-size: 11px;
                font-weight: 700;
                color: #64748b;
                margin-top: 10px;
            }}
            .footer {{
                margin-top: 35px;
                border-top: 1px solid #f1f5f9;
                padding-top: 20px;
                text-align: center;
                font-size: 11px;
                color: #94a3b8;
                font-weight: 600;
            }}
            .footer-links {{
                margin-bottom: 8px;
            }}
            .footer-links a {{
                color: #30573e;
                text-decoration: none;
                margin: 0 8px;
            }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <span class="logo-text">Space<span class="logo-suffix">IO</span> CRM</span>
            </div>
            <h2>Verify your email address</h2>
            <p>Thank you for choosing SpaceIO CRM. To complete your registration and activate your account subscription, please use the 6-digit verification code below:</p>
            <div class="code-card">
                <div class="code-title">Verification Code</div>
                <div class="otp-code">{otp_code}</div>
                <div class="validity">Expires in 5 minutes</div>
            </div>
            <p>If you did not initiate this request, you can safely ignore this email. Someone else may have typed your email address by mistake.</p>
            <div class="footer">
                <div class="footer-links">
                    <a href="#">Support</a> &bull; <a href="#">Privacy Policy</a> &bull; <a href="#">Terms of Service</a>
                </div>
                &copy; {1 + 2025} SpaceIO CRM. All rights reserved.
            </div>
        </div>
    </body>
    </html>
    """

def get_reset_password_html(otp_code: str) -> str:
    """
    Returns a beautifully styled HTML email template for password reset.
    """
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Reset Your Password</title>
        <style>
            body {{
                font-family: 'Outfit', 'Inter', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                background-color: #f8fafc;
                margin: 0;
                padding: 0;
                color: #1e293b;
            }}
            .container {{
                max-width: 550px;
                margin: 40px auto;
                background: #ffffff;
                border-radius: 24px;
                padding: 40px;
                box-shadow: 0 4px 20px rgba(0, 0, 0, 0.03), 0 10px 30px rgba(0, 0, 0, 0.02);
                border: 1px solid #f1f5f9;
            }}
            .header {{
                display: flex;
                align-items: center;
                gap: 10px;
                margin-bottom: 30px;
                border-bottom: 1px solid #f1f5f9;
                padding-bottom: 20px;
            }}
            .logo-text {{
                font-size: 20px;
                font-weight: 900;
                letter-spacing: -0.5px;
                color: #0f172a;
            }}
            .logo-suffix {{
                color: #8ebb96;
            }}
            h2 {{
                font-size: 22px;
                font-weight: 800;
                color: #0f172a;
                margin-top: 0;
                margin-bottom: 12px;
                letter-spacing: -0.3px;
            }}
            p {{
                font-size: 13.5px;
                line-height: 1.6;
                color: #64748b;
                margin-bottom: 24px;
                font-weight: 500;
            }}
            .code-card {{
                background-color: #fef3c7;
                border: 1px dashed #d97706;
                border-radius: 16px;
                padding: 24px;
                text-align: center;
                margin-bottom: 28px;
            }}
            .code-title {{
                font-size: 10px;
                font-weight: 800;
                text-transform: uppercase;
                letter-spacing: 1.5px;
                color: #78350f;
                margin-bottom: 8px;
            }}
            .otp-code {{
                font-size: 36px;
                font-weight: 900;
                letter-spacing: 6px;
                color: #78350f;
                font-family: monospace;
                margin: 0;
            }}
            .validity {{
                font-size: 11px;
                font-weight: 700;
                color: #64748b;
                margin-top: 10px;
            }}
            .footer {{
                margin-top: 35px;
                border-top: 1px solid #f1f5f9;
                padding-top: 20px;
                text-align: center;
                font-size: 11px;
                color: #94a3b8;
                font-weight: 600;
            }}
            .footer-links {{
                margin-bottom: 8px;
            }}
            .footer-links a {{
                color: #78350f;
                text-decoration: none;
                margin: 0 8px;
            }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <span class="logo-text">Space<span class="logo-suffix">IO</span> CRM</span>
            </div>
            <h2>Password reset request</h2>
            <p>We received a request to reset the password for your SpaceIO CRM account. Please use the 6-digit verification code below to authorize the password reset:</p>
            <div class="code-card">
                <div class="code-title">Reset Code</div>
                <div class="otp-code">{otp_code}</div>
                <div class="validity">Expires in 5 minutes</div>
            </div>
            <p>If you did not request a password reset, you can safely ignore this email. Your password remains secure and will not change unless you finalize this verification step.</p>
            <div class="footer">
                <div class="footer-links">
                    <a href="#">Support</a> &bull; <a href="#">Privacy Policy</a> &bull; <a href="#">Terms of Service</a>
                </div>
                &copy; {1 + 2025} SpaceIO CRM. All rights reserved.
            </div>
        </div>
    </body>
    </html>
    """


def get_payment_confirmation_html(
    user_name: str,
    plan: str,
    amount: float,
    payment_id: str,
    order_id: str,
    access_end_str: str
) -> str:
    """
    Returns a beautifully styled HTML email template for subscription payment confirmation.
    """
    plan_title = "Yearly Plan (365 Days Access)" if plan.lower() == "yearly" else "Monthly Plan (30 Days Access)"
    formatted_amount = f"₹{amount:,.2f}"
    
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Payment Confirmation & Subscription Active</title>
        <style>
            body {{
                font-family: 'Outfit', 'Inter', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                background-color: #f8fafc;
                margin: 0;
                padding: 0;
                color: #1e293b;
            }}
            .container {{
                max-width: 580px;
                margin: 40px auto;
                background: #ffffff;
                border-radius: 24px;
                padding: 40px;
                box-shadow: 0 4px 20px rgba(0, 0, 0, 0.03), 0 10px 30px rgba(0, 0, 0, 0.02);
                border: 1px solid #f1f5f9;
            }}
            .header {{
                display: flex;
                align-items: center;
                gap: 10px;
                margin-bottom: 30px;
                border-bottom: 1px solid #f1f5f9;
                padding-bottom: 20px;
            }}
            .logo-text {{
                font-size: 24px;
                font-weight: 800;
                color: #0f172a;
                letter-spacing: -0.5px;
            }}
            .logo-suffix {{
                color: #ea580c;
            }}
            .badge {{
                display: inline-block;
                background-color: #ecfdf5;
                color: #059669;
                border: 1px solid #a7f3d0;
                padding: 6px 14px;
                border-radius: 9999px;
                font-size: 13px;
                font-weight: 700;
                margin-bottom: 20px;
            }}
            h2 {{
                font-size: 22px;
                font-weight: 700;
                color: #0f172a;
                margin-top: 0;
                margin-bottom: 12px;
            }}
            p {{
                font-size: 15px;
                line-height: 1.6;
                color: #475569;
                margin-bottom: 24px;
            }}
            .receipt-card {{
                background-color: #fafaf9;
                border: 1px solid #e7e5e4;
                border-radius: 16px;
                padding: 24px;
                margin-bottom: 28px;
            }}
            .receipt-row {{
                display: flex;
                justify-content: space-between;
                padding: 10px 0;
                border-bottom: 1px dashed #e7e5e4;
                font-size: 14px;
            }}
            .receipt-row:last-child {{
                border-bottom: none;
            }}
            .receipt-label {{
                color: #78716c;
                font-weight: 500;
            }}
            .receipt-value {{
                color: #1c1917;
                font-weight: 700;
                text-align: right;
            }}
            .total-row .receipt-value {{
                color: #ea580c;
                font-size: 18px;
            }}
            .features-list {{
                background-color: #fff7ed;
                border: 1px solid #ffedd5;
                border-radius: 16px;
                padding: 20px 24px;
                margin-bottom: 28px;
            }}
            .features-title {{
                font-size: 14px;
                font-weight: 700;
                color: #9a3412;
                margin-bottom: 12px;
            }}
            .features-list ul {{
                margin: 0;
                padding-left: 20px;
                color: #c2410c;
                font-size: 13px;
                line-height: 1.7;
            }}
            .cta-button {{
                display: block;
                width: 100%;
                text-align: center;
                background-color: #ea580c;
                color: #ffffff !important;
                font-size: 16px;
                font-weight: 700;
                padding: 14px 0;
                border-radius: 14px;
                text-decoration: none;
                box-shadow: 0 4px 12px rgba(234, 88, 12, 0.25);
                margin-bottom: 28px;
            }}
            .footer {{
                margin-top: 35px;
                border-top: 1px solid #f1f5f9;
                padding-top: 20px;
                text-align: center;
                font-size: 11px;
                color: #94a3b8;
                font-weight: 600;
            }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <span class="logo-text">Space<span class="logo-suffix">IO</span> CRM</span>
            </div>
            
            <div class="badge">✓ Payment Successful & Plan Activated</div>
            
            <h2>Thank you for your payment, {user_name}!</h2>
            <p>Your subscription to SpaceIO CRM has been successfully activated. Below are your payment details and plan breakdown:</p>
            
            <div class="receipt-card">
                <div class="receipt-row">
                    <span class="receipt-label">Selected Plan</span>
                    <span class="receipt-value">{plan_title}</span>
                </div>
                <div class="receipt-row">
                    <span class="receipt-label">Amount Paid</span>
                    <span class="receipt-value">{formatted_amount}</span>
                </div>
                <div class="receipt-row">
                    <span class="receipt-label">Payment ID</span>
                    <span class="receipt-value">{payment_id}</span>
                </div>
                <div class="receipt-row">
                    <span class="receipt-label">Order ID</span>
                    <span class="receipt-value">{order_id}</span>
                </div>
                <div class="receipt-row total-row">
                    <span class="receipt-label">Access Valid Until</span>
                    <span class="receipt-value">{access_end_str}</span>
                </div>
            </div>

            <div class="features-list">
                <div class="features-title">✨ What's included with your {plan.capitalize()} Plan:</div>
                <ul>
                    <li>Unlimited Interior Quotation & Proposal Building</li>
                    <li>Full Client & Project Lifecycle Management</li>
                    <li>Custom Branding, Company Logos & PDF Exporting</li>
                    <li>Payment Tracking & Invoice Generation</li>
                    <li>24/7 Priority Support</li>
                </ul>
            </div>

            <p>You can now log in to your account and continue managing your interior design projects seamlessly.</p>
            
            <a href="http://localhost:3000/login" class="cta-button">Log In to SpaceIO CRM</a>

            <div class="footer">
                &copy; {1 + 2025} SpaceIO CRM. All rights reserved.
            </div>
        </div>
    </body>
    </html>
    """


async def send_email(to_email: str, subject: str, body_html: str, attachments: list = None):
    """
    Sends an email using the configured SMTP server.
    attachments: optional list of (bytes, mime_type, filename), e.g. (data, "image/jpeg", "screenshot.jpg").
    If no SMTP_PASSWORD is set, it outputs the email content to stdout for testing.
    """
    if HOSTINGER_MAIL_API_KEY:
        try:
            await asyncio.to_thread(_send_via_hostinger_api, to_email, subject, body_html, attachments)
            logger.info(f"Successfully sent email to {to_email} via Hostinger Mail API.")
            return
        except Exception as e:
            logger.error(f"Hostinger Mail API send to {to_email} failed: {e}")
            if not SMTP_PASSWORD:
                return  # nothing else to fall back to; do not crash the request
            if not _definitely_not_sent(e):
                logger.warning(f"Skipping SMTP fallback for {to_email}: API outcome unknown, avoiding a duplicate email.")
                return

    if not SMTP_PASSWORD:
        msg_parts = [
            "=" * 70,
            "✉️ [SMTP SIMULATOR] Outgoing Email Triggered:",
            f"   To:      {to_email}",
            f"   From:    {SMTP_FROM}",
            f"   Subject: {subject}"
        ]
        msg_parts.append("=" * 70)
        logger.info("\n".join(msg_parts))
        return

    # Create message container
    msg = MIMEMultipart('mixed' if attachments else 'alternative')
    msg['Subject'] = subject
    msg['From'] = SMTP_FROM
    msg['To'] = to_email

    # Attach HTML content
    msg.attach(MIMEText(body_html, 'html'))
    for data, mime_type, filename in (attachments or []):
        maintype, _, subtype = mime_type.partition('/')
        part = MIMEBase(maintype or 'application', subtype or 'octet-stream')
        part.set_payload(data)
        encoders.encode_base64(part)
        part.add_header('Content-Disposition', 'attachment', filename=filename)
        msg.attach(part)

    try:
        # Check port to choose connection method (465 SSL vs 587 StartTLS)
        if SMTP_PORT == 465:
            server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=10)
        else:
            server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10)
            server.ehlo()
            server.starttls()
            server.ehlo()

        server.login(SMTP_USER, SMTP_PASSWORD)
        server.sendmail(SMTP_FROM, to_email, msg.as_string())
        server.quit()
        logger.info(f"Successfully sent email to {to_email} via SMTP.")
    except Exception as e:
        logger.error(f"Failed to send email to {to_email} via SMTP: {e}")
        # Fall back to printing to logs so system does not completely crash
        msg_parts = [
            "=" * 70,
            "✉️ [SMTP FALLBACK] Outgoing Email Details due to Send Error:",
            f"   To:      {to_email}",
            f"   Subject: {subject}"
        ]
        msg_parts.append("=" * 70)
        logger.warning("\n".join(msg_parts))


def get_welcome_html(user_name: str) -> str:
    """Welcome email sent once, after the user finishes or skips the company-setup popup."""
    first = (user_name or "there").strip().split(" ")[0] or "there"
    first = first.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    steps = [
        ("1", "Add your clients", "Save contact details once and reuse them on every estimate."),
        ("2", "Build an estimate", "Pick items from the catalogue and share a branded PDF."),
        ("3", "Send the bill", "Your logo, terms, signature and stamp print on every document."),
    ]
    rows = "".join(
        f'''<tr><td style="padding:12px 0;border-top:1px solid #e2e8f0;vertical-align:top;width:40px">
        <div style="width:30px;height:30px;border-radius:9px;background:#fef3c7;color:#b45309;font-weight:800;text-align:center;line-height:30px">{n}</div></td>
        <td style="padding:12px 0;border-top:1px solid #e2e8f0"><div style="font-weight:700;color:#0f172a;font-size:14px">{t}</div>
        <div style="color:#64748b;font-size:13px">{d}</div></td></tr>'''
        for n, t, d in steps
    )
    return f'''<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Welcome to SpaceIO</title></head>
<body style="margin:0;padding:0;background:#f8fafc;font-family:'Outfit','Inter',-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#1e293b">
<div style="max-width:550px;margin:40px auto;background:#ffffff;border-radius:24px;padding:36px;border:1px solid #f1f5f9">
  <div style="font-size:24px;font-weight:800;color:#0f172a;letter-spacing:-0.5px;margin-bottom:6px">SpaceIO</div>
  <h2 style="font-size:24px;color:#0f172a;margin:18px 0 8px">Welcome aboard, {first}!</h2>
  <p style="font-size:15px;line-height:1.6;color:#475569;margin:0 0 18px">Your SpaceIO workspace is ready. Here is how to get your first quotation out in minutes.</p>
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse">{rows}</table>
  <p style="font-size:13px;color:#64748b;margin:22px 0 0">You can update your logo, terms, signature and stamp any time from Profile. Need help? Reply to this email and we will get back to you.</p>
</div></body></html>'''
