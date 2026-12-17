import hashlib
import hmac
import logging
import re
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session
from twilio.request_validator import RequestValidator

from app.config import Settings
from app.models import PaymentLink, utc_now
from app.schemas import SendPaymentLinkRequest

logger = logging.getLogger(__name__)
RAZORPAY_PAYMENT_LINKS_URL = "https://api.razorpay.com/v1/payment_links"
E164_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")


class PublicServiceError(Exception):
    def __init__(self, message: str, *, payment_link: str | None = None, sms_status: str | None = None):
        super().__init__(message)
        self.payment_link = payment_link
        self.sms_status = sms_status


class AuthorizationDenied(Exception):
    pass


def normalize_indian_phone(raw_phone: str) -> str:
    cleaned = re.sub(r"[\s().-]", "", raw_phone)
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if re.fullmatch(r"\d{10}", cleaned):
        cleaned = "+91" + cleaned
    elif re.fullmatch(r"91\d{10}", cleaned):
        cleaned = "+" + cleaned
    if not E164_PATTERN.fullmatch(cleaned):
        raise ValueError("Enter a valid phone number with country code, such as +919876543210.")
    return cleaned


def amount_to_paise(amount: Decimal) -> int:
    paise = amount * 100
    if paise != paise.to_integral_value():
        raise ValueError("Amount can have at most two decimal places.")
    return int(paise)


def _check_razorpay_config(settings: Settings) -> None:
    if settings.payment_environment != "test" or not settings.razorpay_key_id.startswith("rzp_test_"):
        raise PublicServiceError("Razorpay Test Mode credentials are not configured.")
    if not settings.razorpay_key_secret:
        raise PublicServiceError("Razorpay Test Mode credentials are not configured.")


def _message_status_from_twilio(value: str | None) -> str:
    normalized = (value or "").lower()
    if normalized in {"accepted", "queued", "sending", "sent"}:
        return "accepted"
    if normalized == "delivered":
        return "delivered"
    if normalized in {"undelivered", "failed"}:
        return normalized
    return "unknown"


def _result(record: PaymentLink, success: bool, message: str) -> dict[str, Any]:
    return {
        "success": success,
        "customer_name": record.customer_name,
        "amount": str(Decimal(record.amount_paise) / 100),
        "payment_link": record.payment_url,
        "payment_link_status": record.payment_status,
        "sms_status": record.sms_status,
        "message": message,
    }


def send_payment_link(db: Session, payload: SendPaymentLinkRequest, settings: Settings) -> dict[str, Any]:
    owner_phone = normalize_indian_phone(payload.owner_phone)
    recipient_phone = normalize_indian_phone(payload.recipient_phone)
    invoice_id = payload.invoice_id or None
    if owner_phone not in settings.owner_phone_numbers:
        raise AuthorizationDenied("This caller is not authorized to request payment links.")
    if not payload.owner_approved:
        raise AuthorizationDenied("Owner approval is required before creating or sending a link.")

    try:
        amount_paise = amount_to_paise(payload.amount)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc

    existing = db.scalar(select(PaymentLink).where(PaymentLink.idempotency_key == payload.call_sid))
    if existing:
        if (
            existing.owner_phone != owner_phone
            or existing.recipient_phone != recipient_phone
            or existing.amount_paise != amount_paise
            or existing.customer_name.casefold() != payload.customer_name.casefold()
        ):
            raise PublicServiceError("This call already has a payment-link request with different details.")
        if existing.sms_status == "accepted" or existing.sms_status == "delivered":
            return _result(existing, True, "The payment link and SMS request were already submitted for this call.")
        if existing.payment_url and existing.sms_status in {"unknown", "sending"}:
            return _result(existing, False, "The SMS outcome is unclear. Check Twilio before trying again.")
        if existing.payment_url and existing.sms_status == "failed":
            return _send_sms(db, existing, settings)
        if existing.payment_status == "create_failed":
            return _result(existing, False, "The original link request failed. Start a new approved request with a new call ID.")
        if existing.payment_status in {"creating", "creation_unknown"}:
            return _result(existing, False, "Payment-link creation is still being checked. Do not repeat this request.")

    _check_razorpay_config(settings)
    call_sid = re.sub(r"[^A-Za-z0-9_-]", "", payload.call_sid)[:48]
    if not call_sid:
        raise ValueError("The Bolna call ID must contain letters or numbers.")
    reference_id = f"LEDGER-{call_sid[:32]}"
    description = f"Payment to {settings.business_name}"
    if invoice_id:
        description = f"{description} - Invoice {invoice_id}"
    record = PaymentLink(
        idempotency_key=payload.call_sid,
        owner_phone=owner_phone,
        customer_name=payload.customer_name,
        recipient_phone=recipient_phone,
        amount_paise=amount_paise,
        currency="INR",
        description=description[:255],
        invoice_id=invoice_id,
        payment_status="creating",
        sms_status="not_sent",
    )
    db.add(record)
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        raced = db.scalar(select(PaymentLink).where(PaymentLink.idempotency_key == payload.call_sid))
        if raced:
            return _result(raced, False, "This request is already being processed. Please wait and check its status.")
        logger.error("Could not reserve payment-link request (%s).", type(exc).__name__)
        raise PublicServiceError("Unable to start the payment-link request.") from exc

    body = {
        "amount": amount_paise,
        "currency": "INR",
        "accept_partial": False,
        "reference_id": reference_id,
        "description": record.description,
        "customer": {"name": record.customer_name, "contact": record.recipient_phone},
        "notify": {"sms": False, "email": False},
        "reminder_enable": False,
        "notes": {"call_sid": call_sid, "invoice_id": invoice_id or ""},
    }
    try:
        response = httpx.post(
            RAZORPAY_PAYMENT_LINKS_URL,
            json=body,
            auth=(settings.razorpay_key_id, settings.razorpay_key_secret),
            timeout=20.0,
        )
        response.raise_for_status()
        razorpay_data = response.json()
        link_id = razorpay_data.get("id")
        short_url = razorpay_data.get("short_url")
        if not link_id or not short_url or not str(short_url).startswith("https://"):
            raise PublicServiceError("Razorpay did not return a usable payment URL.")
    except httpx.HTTPStatusError as exc:
        record.payment_status = "create_failed"
        record.updated_at = utc_now()
        db.commit()
        logger.warning("Razorpay rejected link creation (HTTP %s).", exc.response.status_code)
        raise PublicServiceError("Razorpay could not create the payment link. No SMS was sent.") from exc
    except (httpx.RequestError, ValueError) as exc:
        record.payment_status = "creation_unknown"
        record.updated_at = utc_now()
        db.commit()
        logger.warning("Razorpay link creation outcome is uncertain (%s).", type(exc).__name__)
        raise PublicServiceError("Razorpay's response could not be confirmed. Check the dashboard before retrying.") from exc
    except PublicServiceError:
        record.payment_status = "creation_unknown"
        db.commit()
        raise

    record.razorpay_link_id = link_id
    record.payment_url = short_url
    record.payment_status = str(razorpay_data.get("status") or "created")
    record.sms_status = "not_sent"
    record.updated_at = utc_now()
    db.commit()
    db.refresh(record)
    return _send_sms(db, record, settings)


def _send_sms(db: Session, record: PaymentLink, settings: Settings) -> dict[str, Any]:
    if not all((settings.twilio_account_sid, settings.twilio_auth_token, settings.twilio_phone_number)):
        record.sms_status = "failed"
        db.commit()
        raise PublicServiceError(
            "The payment link was created, but SMS credentials are not configured.",
            payment_link=record.payment_url,
            sms_status="failed",
        )

    amount_text = f"₹{Decimal(record.amount_paise) / 100:,.2f}".rstrip("0").rstrip(".")
    body = (
        f"Hello {record.customer_name}, {settings.business_name} has requested {amount_text}. "
        f"Please pay using this link: {record.payment_url}"
    )
    record.sms_status = "sending"
    db.commit()
    callback_url = f"{settings.base_url}/api/webhooks/twilio"
    try:
        response = httpx.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Messages.json",
            data={
                "To": record.recipient_phone,
                "From": settings.twilio_phone_number,
                "Body": body,
                "StatusCallback": callback_url,
            },
            auth=(settings.twilio_account_sid, settings.twilio_auth_token),
            timeout=20.0,
        )
        response.raise_for_status()
        twilio_data = response.json()
    except httpx.HTTPStatusError as exc:
        record.sms_status = "failed" if exc.response.status_code < 500 else "unknown"
        record.updated_at = utc_now()
        db.commit()
        logger.warning("Twilio rejected or could not confirm SMS (HTTP %s).", exc.response.status_code)
        raise PublicServiceError(
            "The payment link was created, but SMS submission was not confirmed. Check Twilio before retrying.",
            payment_link=record.payment_url,
            sms_status=record.sms_status,
        ) from exc
    except httpx.RequestError as exc:
        record.sms_status = "unknown"
        record.updated_at = utc_now()
        db.commit()
        logger.warning("Twilio SMS outcome is uncertain (%s).", type(exc).__name__)
        raise PublicServiceError(
            "The payment link was created, but SMS delivery status is not yet known. Check Twilio before retrying.",
            payment_link=record.payment_url,
            sms_status="unknown",
        ) from exc

    record.twilio_message_sid = twilio_data.get("sid")
    record.sms_status = _message_status_from_twilio(twilio_data.get("status"))
    record.updated_at = utc_now()
    db.commit()
    db.refresh(record)
    if record.sms_status == "accepted":
        return _result(record, True, "Payment link created and SMS request accepted by Twilio for delivery.")
    return _result(record, False, "Payment link created, but Twilio did not confirm SMS submission.")


def verify_razorpay_signature(body: bytes, signature: str, secret: str) -> bool:
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_twilio_signature(url: str, form_data: dict[str, str], signature: str, auth_token: str) -> bool:
    return RequestValidator(auth_token).validate(url, form_data, signature)


def apply_razorpay_event(db: Session, data: dict[str, Any]) -> bool:
    event = data.get("event")
    if event == "payment.failed":
        payment = data.get("payload", {}).get("payment", {}).get("entity", {})
        link_id = payment.get("link_id")
        event_status = "payment_failed"
    else:
        entity = data.get("payload", {}).get("payment_link", {}).get("entity", {})
        link_id = entity.get("id")
        event_status = {
            "payment_link.paid": "paid",
            "payment_link.partially_paid": "partially_paid",
            "payment_link.cancelled": "cancelled",
            "payment_link.expired": "expired",
        }.get(event)
    if not link_id:
        return False
    if not event_status:
        return False
    record = db.scalar(select(PaymentLink).where(PaymentLink.razorpay_link_id == link_id))
    if not record:
        return False
    record.payment_status = event_status
    record.updated_at = utc_now()
    db.commit()
    return True


def apply_twilio_status(db: Session, form_data: dict[str, str]) -> bool:
    message_sid = form_data.get("MessageSid") or form_data.get("SmsSid")
    message_status = form_data.get("MessageStatus") or form_data.get("SmsStatus")
    if not message_sid or not message_status:
        return False
    record = db.scalar(select(PaymentLink).where(PaymentLink.twilio_message_sid == message_sid))
    if not record:
        return False
    record.sms_status = _message_status_from_twilio(message_status)
    record.sms_error_code = form_data.get("ErrorCode")
    record.updated_at = utc_now()
    db.commit()
    return True
