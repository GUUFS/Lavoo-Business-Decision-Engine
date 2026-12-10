"""
Lavoo Email Service
Transactional email service using Resend (primary) with an SMTP/log fallback.
"""

import requests
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, EmailStr
from typing import List, Optional, Dict
from datetime import datetime, timezone
import os
from dotenv import load_dotenv
import logging

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class EmailService:
    def __init__(self):
        self.support_email = os.getenv("SUPPORT_EMAIL", "support@lavoo.io")
        self.from_email = os.getenv("FROM_EMAIL", self.support_email)
        self.from_name = os.getenv("FROM_NAME", "Lavoo. The Business Doctor")
        self.frontend_url = os.getenv("FRONTEND_URL", "https://lavoo.io")

        # SMTP configuration (fallback transport when Resend isn't configured
        # or a send fails)
        self.smtp_host = os.getenv("SMTP_HOST")
        self.smtp_port = int(os.getenv("SMTP_PORT", "587")) if os.getenv("SMTP_PORT") else 587
        self.smtp_user = os.getenv("SMTP_USER")
        self.smtp_password = os.getenv("SMTP_PASSWORD")
        self.smtp_tls = os.getenv("SMTP_TLS", "true").lower() == "true"
        self.smtp_ssl = os.getenv("SMTP_SSL", "false").lower() == "true"

        # Resend — the primary transport for every email this service sends
        # (see _send_email and send_verification_code below).
        self.resend_api_key = os.getenv("RESEND_API_KEY")
        self.resend_base_url = "https://api.resend.com"
        if not self.resend_api_key:
            logger.warning("⚠️ RESEND_API_KEY is not set - emails will fall back to SMTP/log")

        if not self.resend_api_key and not self.smtp_host:
            logger.warning("⚠️ Neither RESEND_API_KEY nor SMTP_HOST is set - emails will be logged only")

    def _send_email(
        self,
        to_email: str,
        to_name: str,
        subject: str,
        html_content: str,
        text_content: Optional[str] = None,
        reply_to: Optional[str] = None
    ):
        """
        Send email via Resend, falling back to SMTP, then a log-only no-op.
        Ensures delivery does not raise unhandled exceptions.
        """
        # 1. Try Resend if configured
        if self.resend_api_key:
            try:
                headers = {
                    "Authorization": f"Bearer {self.resend_api_key}",
                    "Content-Type": "application/json",
                }
                payload = {
                    "from": formataddr((self.from_name, self.from_email)),  # quotes the name (it has a full stop)
                    "to": [to_email],
                    "subject": subject,
                    "html": html_content,
                    "text": text_content or subject,
                }
                if reply_to:
                    payload["reply_to"] = [reply_to]

                response = requests.post(
                    f"{self.resend_base_url}/emails",
                    headers=headers,
                    json=payload,
                    timeout=10,
                )

                if response.status_code in (200, 201, 202):
                    logger.info(f"✅ Email sent via Resend to {to_email}: {subject}")
                    return {
                        "success": True,
                        "message_id": response.json().get("id", ""),
                        "status": "sent"
                    }
                else:
                    logger.warning(f"⚠️ Resend delivery returned {response.status_code}: {response.text[:200]}")
            except Exception as e:
                logger.warning(f"⚠️ Resend send failed: {str(e)}")

        # 2. Try SMTP if configured
        if self.smtp_host and self.smtp_user and self.smtp_password:
            try:
                msg = MIMEMultipart("alternative")
                msg["Subject"] = subject
                msg["From"] = formataddr((self.from_name, self.from_email))
                msg["To"] = formataddr((to_name, to_email))
                if reply_to:
                    msg["Reply-To"] = reply_to

                part_text = MIMEText(text_content or subject, "plain", "utf-8")
                part_html = MIMEText(html_content, "html", "utf-8")
                msg.attach(part_text)
                msg.attach(part_html)

                if self.smtp_ssl:
                    with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=10) as server:
                        server.login(self.smtp_user, self.smtp_password)
                        server.sendmail(self.from_email, [to_email], msg.as_string())
                else:
                    with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=10) as server:
                        if self.smtp_tls:
                            server.starttls()
                        server.login(self.smtp_user, self.smtp_password)
                        server.sendmail(self.from_email, [to_email], msg.as_string())

                logger.info(f"✅ Email sent via SMTP to {to_email}: {subject}")
                return {
                    "success": True,
                    "message_id": f"smtp_{datetime.now(timezone.utc).timestamp()}",
                    "status": "sent"
                }
            except Exception as e:
                logger.warning(f"⚠️ SMTP send failed: {str(e)}")

        # 3. Fallback: Log email in non-configured / local environments
        logger.info(f"📧 [LOGGED] TO: {to_email} | REPLY-TO: {reply_to or 'N/A'} | SUBJECT: {subject}")
        return {
            "success": True,
            "message_id": f"logged_{datetime.now(timezone.utc).timestamp()}",
            "status": "logged"
        }

    def send_welcome_email(self, user_email: str, name: str):
        """Send welcome email on signup"""
        subject = "Welcome to Lavoo. The Business Doctor"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .button {{
                    display: inline-block; padding: 12px 30px; background: #e87a02;
                    color: white; text-decoration: none; border-radius: 5px; margin: 20px 0;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
                ul {{ padding-left: 20px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">Welcome to Lavoo!</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>We're thrilled to have you on board! Your account has been successfully created.</p>
                    <p><strong>With Lavoo. The Business Doctor, you can:</strong></p>
                    <ul>
                        <li>Run a check-up: tell Lavoo what is going on in your business</li>
                        <li>See the main problem holding your business back, and the ones behind it</li>
                        <li>Get a ranked action plan and daily Missions to fix it</li>
                        <li>Earn a 50% Builder Bonus when people you refer pay</li>
                    </ul>
                    <p style="text-align: center;">
                        <a href="{self.frontend_url}/l/decision-engine" class="button">Run your first check-up</a>
                    </p>
                    <p>If you have any questions, feel free to reach out to our support team at {self.support_email}.</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = (f"Welcome to Lavoo. The Business Doctor\n\nHi {name},\n\nWe're thrilled to have you on board! "
                        f"Run your first check-up: {self.frontend_url}/l/decision-engine")

        return self._send_email(user_email, name, subject, html_content, text_content)


    def send_verification_code(self, user_email: str, name: str, code: str):
        """
        Send the signup email-verification code. Guards against fake/typo'd
        signup emails: nothing creates a real account until the code sent
        here is submitted back (see api/routes/auth/signup.py). Delegates to
        _send_email's Resend/SMTP/log chain, so signup keeps working even in
        an environment with neither Resend nor SMTP configured (e.g. local
        dev — the code still reaches the log either way).
        """
        subject = f"{code} is your Lavoo verification code"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; text-align: center; }}
                .code {{
                    display: inline-block; margin: 20px 0; padding: 16px 28px;
                    background: white; border: 2px solid #f97316; border-radius: 8px;
                    font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #ea580c;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">Verify your email</h1>
                </div>
                <div class="content">
                    <p>Hi {name},</p>
                    <p>Enter this code to finish creating your Lavoo account:</p>
                    <div class="code">{code}</div>
                    <p style="color: #666; font-size: 13px;">This code expires in 15 minutes. If you didn't try to sign up for Lavoo, you can ignore this email.</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Your Lavoo verification code is {code}. It expires in 15 minutes."

        return self._send_email(user_email, name, subject, html_content, text_content)


    def send_password_reset_email(self, user_email: str, name: str, reset_token: str):
        """Send password reset email with token link"""
        subject = "Reset Your Lavoo Password"
        reset_link = f"{self.frontend_url}/reset-password/{reset_token}"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .button {{
                    display: inline-block; padding: 12px 30px; background: #e87a02;
                    color: white; text-decoration: none; border-radius: 5px; margin: 20px 0;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
                .warning {{ background: #fef3c7; border-left: 4px solid #e87a02; padding: 15px; margin: 20px 0; border-radius: 4px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">Password Reset Request</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>We received a request to reset your Lavoo account password.</p>
                    <p>Click the button below to create a new password:</p>
                    <p style="text-align: center;">
                        <a href="{reset_link}" class="button">Reset Password</a>
                    </p>
                    <div class="warning">
                        <strong>⚠️ Security Notice:</strong><br>
                        • This link expires in 30 minutes<br>
                        • If you didn't request this reset, please ignore this email<br>
                        • Your password won't change until you create a new one
                    </div>
                    <p>If the button doesn't work, copy and paste this link into your browser:</p>
                    <p style="word-break: break-all; color: #666; font-size: 12px;">{reset_link}</p>
                    <p>If you need assistance, contact us at {self.support_email}.</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Password Reset Request\n\nHi {name},\n\nClick this link to reset your password:\n{reset_link}\n\nThis link expires in 30 minutes."

        return self._send_email(user_email, name, subject, html_content, text_content)


    def send_subscription_confirmation(self, user_email: str, name: str, plan_type: str,
                                      amount: float, currency: str, next_billing_date: str):
        """Send subscription confirmation"""
        subject = f"Subscription Confirmed - {self._plan_name(plan_type)} Plan"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .info-box {{ background: white; border-left: 4px solid #e87a02; padding: 20px; margin: 20px 0; }}
                .button {{
                    display: inline-block; padding: 12px 30px; background: #e87a02;
                    color: white; text-decoration: none; border-radius: 5px; margin: 20px 0;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">✓ Subscription Confirmed!</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>Your subscription has been successfully activated!</p>

                    <div class="info-box">
                        <h3 style="margin-top: 0;">Subscription Details</h3>
                        <p><strong>Plan:</strong> {self._plan_name(plan_type)}</p>
                        <p><strong>Amount:</strong> {currency}{amount:.2f}</p>
                        <p><strong>Next Billing Date:</strong> {next_billing_date}</p>
                    </div>

                    <p>You now have full access to Lavoo Premium!</p>

                    <p style="text-align: center;">
                        <a href="{self.frontend_url}/l/home-feed" class="button">Go to Dashboard</a>
                    </p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Subscription Confirmed!\n\nPlan: {self._plan_name(plan_type)}\nAmount: {currency}{amount:.2f}\nNext Billing: {next_billing_date}"

        return self._send_email(user_email, name, subject, html_content, text_content)

    @staticmethod
    def _plan_name(plan_type: str | None) -> str:
        """The plan as the app names it: "monthly" -> "Premium (Monthly)"."""
        # 1. No plan given: the app's paid plan is Premium.
        label = (plan_type or "").replace("_", " ").strip().title()
        if not label:
            return "Premium"
        # 2. Already says Premium (or Pro): keep it as it is.
        if "Premium" in label or "Pro" in label:
            return label
        # 3. Just the billing period: put Premium in front of it.
        return f"Premium ({label})"

    @staticmethod
    def currency_prefix(code: str | None) -> str:
        """What goes in front of an amount: "USD" -> "$", "GBP" -> "£", "NGN" -> "NGN "."""
        # 1. The two with a symbol everyone knows; no code means dollars.
        code = (code or "USD").upper().strip()
        symbols = {"USD": "$", "GBP": "£"}
        # 2. Anything else: the code and a space.
        return symbols.get(code, f"{code} ")

    def send_payment_success_email(self, user_email: str, name: str, amount: float, plan_type: str,
                                   next_billing_date: str, currency: str = "$"):
        """Wrapper for subscription confirmation used in stripe.py and flutterwave.py.
        currency is what goes in front of the amount ("$", or "NGN " for Naira)."""
        return self.send_subscription_confirmation(user_email, name, plan_type, amount, currency, next_billing_date)

    def send_beta_card_saved_email(self, user_email: str, name: str, card_last4: str, card_brand: str, grace_period_days: int):
        """Send confirmation when card is saved in beta mode"""
        subject = "Card Saved - Welcome to Lavoo Beta!"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .info-box {{ background: white; border-left: 4px solid #e87a02; padding: 20px; margin: 20px 0; }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">💳 Card Saved Successfully!</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>Your card has been securely saved for the Lavoo Beta.</p>

                    <div class="info-box">
                        <p><strong>Card:</strong> {card_brand.upper()} ending in {card_last4}</p>
                        <p><strong>Grace Period:</strong> {grace_period_days} days after launch</p>
                    </div>

                    <p>You won't be charged today. We'll notify you before your first official billing begins at launch.</p>
                    
                    <p>Thank you for being an early supporter!</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Card Saved!\n\nHi {name},\n\nYour {card_brand} card ending in {card_last4} has been saved. You have a {grace_period_days} day grace period after launch before billing begins."

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_payment_receipt(self, user_email: str, name: str, amount: float,
                            currency: str, payment_date: str, transaction_id: str,
                            plan_type: str):
        """Send payment receipt"""
        subject = "Payment Receipt - Lavoo Subscription"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .receipt-box {{ background: white; border: 1px solid #e5e7eb; padding: 20px; margin: 20px 0; }}
                .receipt-row {{ display: flex; justify-content: space-between; padding: 10px 0; border-bottom: 1px solid #e5e7eb; }}
                .total {{ font-size: 18px; font-weight: bold; color: #b25d00; }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">Payment Receipt</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>Thank you for your payment!</p>

                    <div class="receipt-box">
                        <h3 style="margin-top: 0;">Receipt Details</h3>
                        <div class="receipt-row">
                            <span>Plan</span>
                            <span>{self._plan_name(plan_type)}</span>
                        </div>
                        <div class="receipt-row">
                            <span>Date</span>
                            <span>{payment_date}</span>
                        </div>
                        <div class="receipt-row">
                            <span>Transaction ID</span>
                            <span>{transaction_id}</span>
                        </div>
                        <div class="receipt-row total">
                            <span>Total Paid</span>
                            <span>{currency}{amount:.2f}</span>
                        </div>
                    </div>

                    <p>If you have any questions, contact us at {self.support_email}.</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Payment Receipt\n\nAmount: {currency}{amount:.2f}\nDate: {payment_date}\nTransaction ID: {transaction_id}"

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_subscription_renewal(self, user_email: str, name: str, plan_type: str,
                                 amount: float, currency: str, renewal_date: str):
        """Send subscription renewal notice"""
        subject = "Your Subscription Has Been Renewed"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .info-box {{ background: white; border-left: 4px solid #e87a02; padding: 20px; margin: 20px 0; }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">Subscription Renewed</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>Your subscription has been successfully renewed!</p>

                    <div class="info-box">
                        <p><strong>Plan:</strong> {self._plan_name(plan_type)}</p>
                        <p><strong>Amount Charged:</strong> {currency}{amount:.2f}</p>
                        <p><strong>Next Renewal:</strong> {renewal_date}</p>
                    </div>

                    <p>You still have full access to Lavoo Premium.</p>
                    <p>Thank you for being a valued member!</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Subscription Renewed\n\nPlan: {self._plan_name(plan_type)}\nAmount: {currency}{amount:.2f}\nNext Renewal: {renewal_date}"

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_payment_failed(self, user_email: str, name: str, plan_type: str,
                           amount: float, currency: str, retry_date: str, reason: str):
        """Send payment failure notification"""
        subject = "Payment Failed - Action Required"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .warning-box {{ background: #fef2f2; border-left: 4px solid #ef4444; padding: 20px; margin: 20px 0; }}
                .button {{
                    display: inline-block; padding: 12px 30px; background: #e87a02;
                    color: white; text-decoration: none; border-radius: 5px; margin: 20px 0;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">⚠️ Payment Failed</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>We were unable to process your payment for your {self._plan_name(plan_type)} subscription.</p>

                    <div class="warning-box">
                        <p><strong>Amount:</strong> {currency}{amount:.2f}</p>
                        <p><strong>Reason:</strong> {reason}</p>
                        {f'<p><strong>Retry Date:</strong> {retry_date}</p>' if retry_date else ''}
                    </div>

                    <p>Please update your payment method to continue your subscription.</p>

                    <p style="text-align: center;">
                        <a href="{self.frontend_url}/l/upgrade" class="button">Update Payment Method</a>
                    </p>

                    <p>If you need help, contact us at {self.support_email}.</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Payment Failed\n\nAmount: {currency}{amount:.2f}\nReason: {reason}\nPlease update your payment method."

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_payment_failed_email(self, user_email: str, name: str, amount: float, reason: str,
                                  currency: str = ""):
        """The short form flutterwave.py calls when a payment fails. It had no
        method behind it, so a failed payment crashed instead of emailing."""
        # Same email as send_payment_failed, with no plan or retry date to show.
        return self.send_payment_failed(user_email, name, "", amount, currency, "", reason)

    def send_subscription_cancelled(self, user_email: str, name: str, plan_type: str,
                                   end_date: str, cancellation_reason: Optional[str] = None):
        """Send subscription cancellation confirmation"""
        subject = "Subscription Cancelled"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .info-box {{ background: white; border-left: 4px solid #e87a02; padding: 20px; margin: 20px 0; }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">Subscription Cancelled</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>Your {self._plan_name(plan_type)} subscription has been cancelled.</p>

                    <div class="info-box">
                        <p><strong>Access Until:</strong> {end_date}</p>
                        {f'<p><strong>Reason:</strong> {cancellation_reason}</p>' if cancellation_reason else ''}
                    </div>

                    <p>You'll keep Lavoo Premium until {end_date}.</p>
                    <p>We're sorry to see you go! If you change your mind, you can subscribe again anytime from the Upgrade page.</p>
                    <p>Contact us at {self.support_email} if you have questions.</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Subscription Cancelled\n\nYour subscription has been cancelled. Access until: {end_date}"

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_commission_notification(self, user_email: str, name: str,
                                    amount: float, currency: str, referred_user_name: str,
                                    commission_date: str):
        """Tell a referrer they earned a Builder Bonus (the app's name for a referral commission)."""
        subject = f"You've earned a {currency}{amount:.2f} Builder Bonus!"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .bonus-box {{
                    background: #fffaf0;
                    border-left: 4px solid #e87a02;
                    padding: 20px;
                    margin: 20px 0;
                    text-align: center;
                }}
                .amount {{ font-size: 32px; font-weight: bold; color: #b25d00; }}
                .button {{
                    display: inline-block; padding: 12px 30px; background: #e87a02;
                    color: white; text-decoration: none; border-radius: 5px; margin: 20px 0;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">🎉 Builder Bonus Earned!</h1>
                </div>
                <div class="content">
                    <h2>Congratulations {name}!</h2>
                    <p>You've earned a Builder Bonus from your referral!</p>

                    <div class="bonus-box">
                        <div class="amount">{currency}{amount:.2f}</div>
                        <p>Earned from {referred_user_name}'s subscription</p>
                        <p><small>Date: {commission_date}</small></p>
                    </div>

                    <p>Keep sharing your referral link to earn more!</p>

                    <p style="text-align: center;">
                        <a href="{self.frontend_url}/l/earnings" class="button">View Earnings</a>
                    </p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Builder Bonus Earned!\n\nAmount: {currency}{amount:.2f}\nFrom: {referred_user_name}\nDate: {commission_date}"

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_payout_processed(self, user_email: str, name: str, amount: float,
                             currency: str, payment_method: str, transaction_id: str,
                             processing_date: str):
        """Send payout processed notification"""
        subject = "Payout Processed Successfully"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .payout-box {{ background: white; border-left: 4px solid #e87a02; padding: 20px; margin: 20px 0; }}
                .amount {{ font-size: 24px; font-weight: bold; color: #b25d00; }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">✓ Payout Processed</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>Your payout has been processed successfully!</p>

                    <div class="payout-box">
                        <div class="amount">{currency}{amount:.2f}</div>
                        <p><strong>Payment Method:</strong> {payment_method}</p>
                        <p><strong>Transaction ID:</strong> {transaction_id}</p>
                        <p><strong>Date:</strong> {processing_date}</p>
                    </div>

                    <p>The funds should arrive in your account within 2-5 business days.</p>
                    <p>Thank you for being part of Lavoo!</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Payout Processed\n\nAmount: {currency}{amount:.2f}\nMethod: {payment_method}\nTransaction ID: {transaction_id}"

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_payout_failed(self, user_email: str, name: str, amount: float,
                          currency: str, failure_reason: str):
        """Send payout failure notification"""
        subject = "Payout Failed - Action Required"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .warning-box {{ background: #fef2f2; border-left: 4px solid #ef4444; padding: 20px; margin: 20px 0; }}
                .button {{
                    display: inline-block; padding: 12px 30px; background: #e87a02;
                    color: white; text-decoration: none; border-radius: 5px; margin: 20px 0;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">⚠️ Payout Failed</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>We encountered an issue processing your payout.</p>

                    <div class="warning-box">
                        <p><strong>Amount:</strong> {currency}{amount:.2f}</p>
                        <p><strong>Reason:</strong> {failure_reason}</p>
                    </div>

                    <p>Please verify your payout account details and try again.</p>

                    <p style="text-align: center;">
                        <a href="{self.frontend_url}/l/earnings" class="button">Update Payout Details</a>
                    </p>

                    <p>Contact us at {self.support_email} if you need assistance.</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Payout Failed\n\nAmount: {currency}{amount:.2f}\nReason: {failure_reason}"

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_beta_reminder(self, user_email: str, name: str, days_until_billing: int):
        """Send beta user reminder to save payment method"""
        subject = f"Save Your Payment Method - {days_until_billing} Days Remaining"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .reminder-box {{ background: #fffbeb; border-left: 4px solid #e87a02; padding: 20px; margin: 20px 0; }}
                .button {{
                    display: inline-block; padding: 12px 30px; background: #e87a02;
                    color: white; text-decoration: none; border-radius: 5px; margin: 20px 0;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">⏰ Reminder: Save Your Card</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>Your beta access has been amazing! To ensure uninterrupted service, please save your payment method.</p>

                    <div class="reminder-box">
                        <p><strong>Time Remaining:</strong> {days_until_billing} days</p>
                        <p>Save your card now to avoid service interruption.</p>
                    </div>

                    <p>Billing will begin automatically once saved.</p>

                    <p style="text-align: center;">
                        <a href="{self.frontend_url}/l/upgrade" class="button">Save Payment Method</a>
                    </p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Reminder: Save your payment method. Time remaining: {days_until_billing} days."

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_grace_period_warning(self, user_email: str, name: str, days_remaining: int):
        """Send grace period warning"""
        subject = f"Urgent: Save Your Payment Method - {days_remaining} Days Left"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .urgent-box {{ background: #fef2f2; border-left: 4px solid #ef4444; padding: 20px; margin: 20px 0; }}
                .button {{
                    display: inline-block; padding: 12px 30px; background: #e87a02;
                    color: white; text-decoration: none; border-radius: 5px; margin: 20px 0;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">⚠️ Urgent: Action Required</h1>
                </div>
                <div class="content">
                    <h2>Hi {name},</h2>
                    <p>Your grace period is ending soon!</p>

                    <div class="urgent-box">
                        <p><strong>Days Remaining:</strong> {days_remaining}</p>
                        <p>Save your payment method NOW to avoid losing access.</p>
                    </div>

                    <p>Without a payment method on file, your account will be suspended in {days_remaining} days.</p>

                    <p style="text-align: center;">
                        <a href="{self.frontend_url}/l/upgrade" class="button">Save Payment Method Now</a>
                    </p>

                    <p>Questions? Contact {self.support_email}</p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"Urgent: Save your payment method. Only {days_remaining} days left before account suspension."

        return self._send_email(user_email, name, subject, html_content, text_content)

    def _simple_layout(self, title: str, body_html: str, button_text: str | None = None,
                       button_link: str | None = None) -> str:
        """The plain Lavoo email layout: a black header with the orange line, the body, an
        optional button and the footer. body_html must already be safe HTML."""
        # 1. The optional button.
        button = (f'<p style="text-align: center;"><a href="{button_link}" style="display: inline-block; '
                  f'padding: 12px 30px; background: #e87a02; color: white; text-decoration: none; '
                  f'border-radius: 5px; margin: 20px 0;">{button_text}</a></p>') if button_text and button_link else ""
        # 2. The page.
        return f"""
        <!DOCTYPE html>
        <html><head><meta charset="UTF-8"></head>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0;">
          <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
            <div style="background: #18181b; border-bottom: 3px solid #e87a02; color: white; padding: 30px;
                        text-align: center; border-radius: 10px 10px 0 0;">
              <h1 style="margin: 0;">{title}</h1>
            </div>
            <div style="background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px;">
              {body_html}
              {button}
            </div>
            <div style="text-align: center; padding: 20px; color: #666; font-size: 12px;">
              <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
            </div>
          </div>
        </body></html>
        """

    def send_partner_welcome(self, user_email: str, name: str, premium_until: str | None):
        """Sent when an admin makes someone a Partner (api/routes/admin/permissions.py)."""
        import html as _html
        # 1. What being a partner gives them.
        safe_name = _html.escape(name or "there")
        until = f" until <strong>{_html.escape(premium_until)}</strong>" if premium_until else ""
        body = f"""
            <h2>Welcome aboard, {safe_name}!</h2>
            <p>You are now a <strong>Lavoo Partner</strong>. Here is what that gives you:</p>
            <ul>
              <li><strong>Premium, free</strong>{until}. Nothing to pay, and you won't be charged during that time.</li>
              <li><strong>A 50% Builder Bonus</strong> on every payment made by the people you refer.</li>
            </ul>
            <p>Share your referral link from your dashboard to start earning.</p>
        """
        # 2. Send it.
        text = (f"Welcome aboard, {name or 'there'}! You are now a Lavoo Partner: Premium free"
                f"{' until ' + premium_until if premium_until else ''}, and a 50% Builder Bonus on your referrals' payments.")
        return self._send_email(user_email, name, "You're now a Lavoo Partner",
                                self._simple_layout("You're a Lavoo Partner", body, "Open your dashboard",
                                                    f"{self.frontend_url}/l/earnings"), text)

    def send_checkup_summary(self, user_email: str, teaser: dict, resume_link: str):
        """
        "Email me my check-up" on the ad check-up's result (UX review,
        5 December 2026: a visitor whose sign-up failed left with nothing).
        It holds what the page showed: the problems, each plan's title and
        first step, and a button back to the check-up to see the full plan.
        Everything from the analysis is escaped.
        """
        import html as _html
        esc = lambda value: _html.escape(str(value or ""))  # noqa: E731
        # 1. The Primary and Secondary Problems.
        primary = teaser.get("primary_problem") or {}
        secondary = teaser.get("secondary_problems") or []
        body = (f"<p>Here is your Lavoo check-up, so you don't lose it.</p>"
                f"<h2 style=\"font-size: 18px;\">Your main problem: {esc(primary.get('title'))}</h2>"
                f"<p>{esc(primary.get('description'))}</p>"
                f"<p><strong>If you leave it:</strong> {esc(primary.get('consequence'))}</p>")
        if secondary:
            body += "<h3>Also holding you back</h3><ul>" + "".join(
                f"<li><strong>{esc(item.get('title'))}</strong>: {esc(item.get('description'))}</li>"
                for item in secondary) + "</ul>"
        # 2. Each plan's title and first step.
        previews = teaser.get("action_plan_previews") or [{"title": t} for t in teaser.get("action_plan_titles") or []]
        if previews:
            body += "<h3>Your plan, in order</h3><ol>" + "".join(
                f"<li><strong>{esc(p.get('title'))}</strong>"
                + (f"<br>First step: {esc(p.get('first_step'))}" if p.get("first_step") else "") + "</li>"
                for p in previews) + "</ol>"
        if teaser.get("based_on"):
            body += f"<p style=\"color: #666; font-size: 13px;\">{esc(teaser['based_on'])}</p>"
        body += "<p>Create your free account to see every step, what to stop doing and your daily Missions.</p>"
        # 3. The plain-text copy and the send.
        text = (f"Your Lavoo check-up\n\nYour main problem: {primary.get('title') or ''}\n"
                f"{primary.get('description') or ''}\n\n"
                + "\n".join(f"{i}. {p.get('title') or ''}" + (f"\n   First step: {p['first_step']}" if p.get("first_step") else "")
                            for i, p in enumerate(previews, 1))
                + f"\n\nSee your full plan: {resume_link}")
        return self._send_email(user_email, "", "Your Lavoo check-up",
                                self._simple_layout("Your Lavoo check-up", body, "See my full plan", resume_link), text)

    def send_admin_message(self, user_email: str, name: str, subject: str, message: str):
        """An admin's own message to a user (admin "Email a user" page). The
        text is escaped, so whatever the admin types can't break the email;
        line breaks are kept. Replies go to the support address."""
        import html as _html
        # 1. The admin's words, made safe, with line breaks kept.
        safe_message = _html.escape(message).replace("\n", "<br>")
        body = f"<p>Hi {_html.escape(name or 'there')},</p><p>{safe_message}</p><p>The Lavoo team</p>"
        # 2. Send it.
        text = f"Hi {name or 'there'},\n\n{message}\n\nThe Lavoo team"
        return self._send_email(user_email, name, subject, self._simple_layout(_html.escape(subject), body),
                                text, reply_to=self.support_email)

    def send_referral_notification(self, user_email: str, name: str, referred_user_name: str):
        """Send referral notification"""
        subject = f"{referred_user_name} Joined Using Your Referral!"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{
                    background: #18181b; border-bottom: 3px solid #e87a02;
                    color: white; padding: 30px; text-align: center;
                    border-radius: 10px 10px 0 0;
                }}
                .content {{ background: #f9f9f9; padding: 30px; border-radius: 0 0 10px 10px; }}
                .success-box {{ background: #fffaf0; border-left: 4px solid #e87a02; padding: 20px; margin: 20px 0; }}
                .button {{
                    display: inline-block; padding: 12px 30px; background: #e87a02;
                    color: white; text-decoration: none; border-radius: 5px; margin: 20px 0;
                }}
                .footer {{ text-align: center; padding: 20px; color: #666; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">🎉 New Referral!</h1>
                </div>
                <div class="content">
                    <h2>Great news {name}!</h2>
                    <p>{referred_user_name} just signed up using your referral link!</p>

                    <div class="success-box">
                        <p>You'll earn a 50% Builder Bonus on every payment they make.</p>
                        <p>Keep sharing your link to earn more!</p>
                    </div>

                    <p style="text-align: center;">
                        <a href="{self.frontend_url}/l/earnings" class="button">View Referrals</a>
                    </p>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"New Referral!\n\n{referred_user_name} signed up using your referral link!"

        return self._send_email(user_email, name, subject, html_content, text_content)

    def send_contact_inquiry_to_admin(
        self,
        name: str,
        email: str,
        company: Optional[str],
        reason: str,
        subject: Optional[str],
        message: str
    ):
        """Send contact form submission to Lavoo team inbox (support@lavoo.io)"""
        recipient_email = os.getenv("CONTACT_RECIPIENT_EMAIL", os.getenv("SUPPORT_EMAIL", "support@lavoo.io"))
        clean_reason = (reason or "general").replace("_", " ").title()
        email_subject = f"[Lavoo Contact] {clean_reason}: {name}" if not subject else f"[Lavoo Contact] {clean_reason}: {subject}"

        formatted_date = datetime.now(timezone.utc).strftime("%B %d, %Y at %I:%M %p UTC")

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; line-height: 1.6; color: #1f2937; margin: 0; padding: 0; background-color: #f9fafb; }}
                .container {{ max-width: 600px; margin: 20px auto; background: #ffffff; border-radius: 12px; border: 1px solid #e5e7eb; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05); }}
                .header {{ background: #18181b; color: #ffffff; padding: 24px 30px; border-bottom: 3px solid #e87a02; }}
                .header h1 {{ margin: 0; font-size: 20px; font-weight: 700; }}
                .badge {{ display: inline-block; background: #e87a02; color: #ffffff; font-size: 12px; font-weight: 600; padding: 3px 10px; border-radius: 9999px; margin-top: 8px; }}
                .content {{ padding: 30px; }}
                .meta-table {{ width: 100%; border-collapse: collapse; margin-bottom: 24px; }}
                .meta-table td {{ padding: 8px 0; font-size: 14px; border-bottom: 1px solid #f3f4f6; }}
                .meta-label {{ color: #6b7280; font-weight: 600; width: 110px; }}
                .meta-value {{ color: #111827; font-weight: 500; }}
                .message-box {{ background: #fffaf0; border-left: 4px solid #e87a02; border-radius: 6px; padding: 20px; margin: 20px 0; font-size: 15px; color: #374151; white-space: pre-wrap; line-height: 1.6; }}
                .action-wrap {{ text-align: center; margin: 30px 0 10px; }}
                .reply-btn {{ display: inline-block; background: #e87a02; color: #ffffff !important; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-weight: 600; font-size: 14px; }}
                .footer {{ background: #f9fafb; padding: 20px 30px; text-align: center; color: #9ca3af; font-size: 12px; border-top: 1px solid #f3f4f6; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1>📩 New Contact Form Submission</h1>
                    <span class="badge">{clean_reason}</span>
                </div>
                <div class="content">
                    <table class="meta-table">
                        <tr>
                            <td class="meta-label">From:</td>
                            <td class="meta-value"><strong>{name}</strong> (&lt;a href="mailto:{email}" style="color: #e87a02;"&gt;{email}&lt;/a&gt;)</td>
                        </tr>
                        {f'<tr><td class="meta-label">Company:</td><td class="meta-value">{company}</td></tr>' if company else ''}
                        <tr>
                            <td class="meta-label">Category:</td>
                            <td class="meta-value">{clean_reason}</td>
                        </tr>
                        <tr>
                            <td class="meta-label">Submitted:</td>
                            <td class="meta-value">{formatted_date}</td>
                        </tr>
                    </table>

                    <div style="font-size: 13px; font-weight: 700; color: #4b5563; text-transform: uppercase; letter-spacing: 0.05em; margin-top: 20px;">
                        Message:
                    </div>
                    <div class="message-box">{message}</div>

                    <div class="action-wrap">
                        <a href="mailto:{email}?subject=Re:%20{clean_reason}%20Inquiry%20-%20Lavoo" class="reply-btn">Reply to {name}</a>
                    </div>
                </div>
                <div class="footer">
                    <p>This message was sent via the Lavoo contact form (https://lavoo.io/contact).</p>
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"""New Contact Form Submission on Lavoo
From: {name} ({email})
Company: {company or 'N/A'}
Category: {clean_reason}
Date: {formatted_date}

Message:
{message}
"""
        return self._send_email(
            to_email=recipient_email,
            to_name="Lavoo Team",
            subject=email_subject,
            html_content=html_content,
            text_content=text_content,
            reply_to=email
        )

    def send_contact_reply_via_resend(
        self,
        user_email: str,
        name: str,
        reply_message: str,
        original_message: Optional[str] = None,
        subject: Optional[str] = None,
        reason: Optional[str] = None,
        admin_name: Optional[str] = None,
    ) -> Dict:
        """
        Send an admin reply directly to the user's email inbox using Resend API.
        Sender: "Lavoo. The Business Doctor" <hello@lavoo.io>
        Reply-To: hello@lavoo.io
        """
        contact_sender = os.getenv("CONTACT_FROM_EMAIL", "hello@lavoo.io")
        from_display = formataddr((self.from_name, contact_sender))  # quotes the name (it has a full stop)
        clean_reason = (reason or "general").replace("_", " ").title()
        email_subject = subject or f"Re: Your Lavoo {clean_reason} Inquiry"
        if not email_subject.startswith("Re:"):
            email_subject = f"Re: {email_subject}"

        formatted_reply = reply_message.replace("\n", "<br />")
        formatted_original = (original_message or "").replace("\n", "<br />")
        signoff_name = admin_name or "The Lavoo Team"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; line-height: 1.6; color: #1f2937; margin: 0; padding: 0; background-color: #f9fafb; }}
                .container {{ max-width: 600px; margin: 20px auto; background: #ffffff; border-radius: 12px; border: 1px solid #e5e7eb; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05); }}
                .header {{ background: #18181b; color: #ffffff; padding: 24px 30px; border-bottom: 3px solid #e87a02; }}
                .header h1 {{ margin: 0; font-size: 20px; font-weight: 700; }}
                .content {{ padding: 32px 30px; }}
                .reply-body {{ font-size: 15px; color: #111827; line-height: 1.7; margin-bottom: 25px; }}
                .quote-box {{ background: #f9fafb; border-left: 3px solid #d1d5db; padding: 14px 16px; margin: 25px 0 15px; border-radius: 0 6px 6px 0; }}
                .quote-title {{ font-size: 11px; font-weight: 700; color: #6b7280; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 6px; }}
                .quote-text {{ font-size: 13.5px; color: #4b5563; line-height: 1.5; }}
                .footer {{ background: #f9fafb; padding: 20px 30px; text-align: center; color: #9ca3af; font-size: 12px; border-top: 1px solid #f3f4f6; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1>Lavoo</h1>
                </div>
                <div class="content">
                    <p style="margin-top: 0; font-size: 16px; font-weight: 600; color: #111827;">Hi {name},</p>
                    
                    <div class="reply-body">
                        {formatted_reply}
                    </div>

                    <p style="margin: 25px 0 0; font-size: 14px; color: #4b5563;">
                        Best regards,<br />
                        <strong>{signoff_name}</strong><br />
                        <span style="color: #e87a02; font-size: 13px;">Lavoo. The Business Doctor</span>
                    </p>

                    {f'''
                    <div class="quote-box">
                        <div class="quote-title">In reply to your message:</div>
                        <div class="quote-text">{formatted_original}</div>
                    </div>
                    ''' if original_message else ''}
                </div>
                <div class="footer">
                    <p>Have further questions? Simply reply to this email or reach us at <a href="mailto:{contact_sender}" style="color: #e87a02;">{contact_sender}</a>.</p>
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"""Hi {name},

{reply_message}

Best regards,
{signoff_name}
Lavoo. The Business Doctor
{contact_sender}

{"--- Original Message ---" if original_message else ""}
{original_message if original_message else ""}
"""

        # Priority 1: Send via Resend API
        if self.resend_api_key:
            try:
                headers = {
                    "Authorization": f"Bearer {self.resend_api_key}",
                    "Content-Type": "application/json",
                }
                payload = {
                    "from": from_display,
                    "to": [user_email],
                    "reply_to": contact_sender,
                    "subject": email_subject,
                    "html": html_content,
                    "text": text_content,
                }
                response = requests.post(
                    f"{self.resend_base_url}/emails",
                    headers=headers,
                    json=payload,
                    timeout=10,
                )
                if response.status_code in (200, 201, 202):
                    res_json = response.json()
                    logger.info(f"✅ Contact reply sent via Resend to {user_email} (id: {res_json.get('id')})")
                    return {"success": True, "message_id": res_json.get("id", ""), "status": "sent"}
                logger.warning(f"⚠️ Resend delivery returned {response.status_code}: {response.text[:200]}")
            except Exception as e:
                logger.warning(f"⚠️ Resend send failed for contact reply: {str(e)}")

        # Fallback to general _send_email
        return self._send_email(
            to_email=user_email,
            to_name=name,
            subject=email_subject,
            html_content=html_content,
            text_content=text_content,
            reply_to=contact_sender
        )

    def send_contact_confirmation_to_user(self, user_email: str, name: str):
        """Send immediate confirmation receipt to the user who submitted the contact form"""
        contact_sender = os.getenv("CONTACT_FROM_EMAIL", "hello@lavoo.io")
        from_display = formataddr((self.from_name, contact_sender))  # quotes the name (it has a full stop)
        subject = "We've received your message — Lavoo"

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <style>
                body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; line-height: 1.6; color: #1f2937; margin: 0; padding: 0; background-color: #f9fafb; }}
                .container {{ max-width: 600px; margin: 20px auto; background: #ffffff; border-radius: 12px; border: 1px solid #e5e7eb; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05); }}
                .header {{ background: #18181b; color: #ffffff; padding: 30px; text-align: center; border-bottom: 3px solid #e87a02; }}
                .header h1 {{ margin: 0; font-size: 24px; font-weight: 700; }}
                .content {{ padding: 32px; }}
                .highlight-box {{ background: #fffaf0; border-left: 4px solid #e87a02; border-radius: 6px; padding: 18px 20px; margin: 24px 0; font-size: 15px; color: #374151; }}
                .btn {{ display: inline-block; background: #e87a02; color: #ffffff !important; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-weight: 600; font-size: 14px; margin-top: 15px; }}
                .footer {{ background: #f9fafb; padding: 20px 30px; text-align: center; color: #9ca3af; font-size: 12px; border-top: 1px solid #f3f4f6; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1>Lavoo</h1>
                </div>
                <div class="content">
                    <h2 style="margin-top: 0; color: #111827; font-size: 20px;">Hi {name},</h2>
                    <p style="font-size: 16px; color: #4b5563;">
                        Thanks for reaching out! We've received your message and will respond within 24 hours.
                    </p>
                    
                    <div class="highlight-box">
                        <strong>What's next?</strong><br />
                        Our team is reviewing your inquiry and will follow up with you directly at this email address (<strong>{user_email}</strong>).
                    </div>

                    <p style="color: #6b7280; font-size: 14px;">
                        In the meantime, feel free to explore our platform or learn more about how Lavoo acts as your business doctor.
                    </p>

                    <div style="text-align: center; margin-top: 25px;">
                        <a href="{self.frontend_url}" class="btn">Explore Lavoo</a>
                    </div>
                </div>
                <div class="footer">
                    <p>&copy; {datetime.now().year} Lavoo. The Business Doctor. All rights reserved.</p>
                </div>
            </div>
        </body>
        </html>
        """

        text_content = f"""Hi {name},

Thanks for reaching out! We've received your message and will respond within 24 hours.

Our team is reviewing your note and will follow up directly at this email address ({user_email}).

Best regards,
The Lavoo Team
https://lavoo.io
"""
        if self.resend_api_key:
            try:
                headers = {
                    "Authorization": f"Bearer {self.resend_api_key}",
                    "Content-Type": "application/json",
                }
                payload = {
                    "from": from_display,
                    "to": [user_email],
                    "reply_to": contact_sender,
                    "subject": subject,
                    "html": html_content,
                    "text": text_content,
                }
                response = requests.post(
                    f"{self.resend_base_url}/emails",
                    headers=headers,
                    json=payload,
                    timeout=10,
                )
                if response.status_code in (200, 201, 202):
                    logger.info(f"✅ Contact confirmation sent via Resend to {user_email}")
                    return {"success": True, "message_id": response.json().get("id", ""), "status": "sent"}
            except Exception as e:
                logger.warning(f"⚠️ Resend send failed for confirmation: {str(e)}")

        return self._send_email(
            to_email=user_email,
            to_name=name,
            subject=subject,
            html_content=html_content,
            text_content=text_content,
            reply_to=contact_sender
        )


email_service = EmailService()

router = APIRouter(prefix="/api/email", tags=["email"])


@router.post("/test")
async def test_email(background_tasks: BackgroundTasks):
    """Test email endpoint"""
    return {
        "success": True,
        "message": "Resend email service is active" if email_service.resend_api_key else "RESEND_API_KEY not configured - emails will fall back to SMTP/log"
    }

