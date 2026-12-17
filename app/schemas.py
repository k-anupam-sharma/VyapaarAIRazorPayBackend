from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SendPaymentLinkRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    customer_name: str = Field(min_length=1, max_length=120)
    recipient_phone: str = Field(min_length=10, max_length=20)
    amount: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    invoice_id: str | None = Field(default=None, max_length=80)
    call_sid: str = Field(min_length=1, max_length=120)
    owner_phone: str = Field(min_length=10, max_length=20)
    owner_approved: bool

    @field_validator("customer_name", "call_sid", "owner_phone")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("This field cannot be empty.")
        return value.strip()


class PaymentLinkResult(BaseModel):
    success: bool
    customer_name: str | None = None
    amount: str | None = None
    payment_link: str | None = None
    payment_link_status: str | None = None
    sms_status: str | None = None
    message: str


class PaymentLinkRecord(BaseModel):
    id: int
    customer_name: str
    recipient_phone: str
    amount: str
    currency: str
    invoice_id: str | None
    razorpay_link_id: str | None
    payment_url: str | None
    payment_status: str
    sms_status: str
    twilio_message_sid: str | None
    created_at: str

