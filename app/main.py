import hmac
import logging
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database import Base, engine, get_db
from app.models import PaymentLink
from app.schemas import PaymentLinkRecord, PaymentLinkResult, SendPaymentLinkRequest
from app.services import (
    AuthorizationDenied,
    PublicServiceError,
    apply_razorpay_event,
    apply_twilio_status,
    normalize_indian_phone,
    send_payment_link,
    verify_razorpay_signature,
    verify_twilio_signature,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)
app = FastAPI(title="Ledger Agent Payment Links", version="1.0.0")
security = HTTPBearer(auto_error=False)


@app.on_event("startup")
def create_tables() -> None:
    Base.metadata.create_all(bind=engine)


def require_bolna_auth(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    if not settings.bolna_shared_secret or not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
    if not hmac.compare_digest(credentials.credentials, settings.bolna_shared_secret):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "payment_environment": "test"}


@app.post(
    "/api/bolna/send-payment-link",
    response_model=PaymentLinkResult,
    dependencies=[Depends(require_bolna_auth)],
)
def create_and_send_payment_link(
    payload: SendPaymentLinkRequest,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict:
    try:
        return send_payment_link(db, payload, settings)
    except AuthorizationDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PublicServiceError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": str(exc),
                "payment_link": exc.payment_link,
                "sms_status": exc.sms_status,
            },
        ) from exc
    except Exception as exc:
        logger.exception("Unexpected payment-link request error (%s).", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Unable to complete the payment-link request.") from exc


@app.get("/api/payment-links", response_model=list[PaymentLinkRecord])
def list_payment_links(
    db: Annotated[Session, Depends(get_db)],
    _auth: Annotated[None, Depends(require_bolna_auth)],
    limit: int = 50,
) -> list[dict]:
    safe_limit = max(1, min(limit, 100))
    records = db.scalars(select(PaymentLink).order_by(PaymentLink.created_at.desc()).limit(safe_limit)).all()
    return [
        {
            "id": row.id,
            "customer_name": row.customer_name,
            "recipient_phone": row.recipient_phone,
            "amount": str(Decimal(row.amount_paise) / 100),
            "currency": row.currency,
            "invoice_id": row.invoice_id,
            "razorpay_link_id": row.razorpay_link_id,
            "payment_url": row.payment_url,
            "payment_status": row.payment_status,
            "sms_status": row.sms_status,
            "twilio_message_sid": row.twilio_message_sid,
            "created_at": row.created_at.isoformat(),
        }
        for row in records
    ]


@app.post("/api/webhooks/razorpay")
async def razorpay_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    signature: Annotated[str | None, Header(alias="X-Razorpay-Signature")] = None,
) -> dict[str, str]:
    if not settings.razorpay_webhook_secret:
        raise HTTPException(status_code=503, detail="Razorpay webhook is not configured.")
    body = await request.body()
    if not signature or not verify_razorpay_signature(body, signature, settings.razorpay_webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook payload.") from exc
    apply_razorpay_event(db, payload)
    return {"status": "received"}


@app.post("/api/webhooks/twilio")
async def twilio_status_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    signature: Annotated[str | None, Header(alias="X-Twilio-Signature")] = None,
) -> dict[str, str]:
    if not settings.twilio_auth_token:
        raise HTTPException(status_code=503, detail="Twilio callback is not configured.")
    form = await request.form()
    values = {str(key): str(value) for key, value in form.items()}
    callback_url = f"{settings.base_url}{request.url.path}"
    if not signature or not verify_twilio_signature(callback_url, values, signature, settings.twilio_auth_token):
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")
    apply_twilio_status(db, values)
    return {"status": "received"}

