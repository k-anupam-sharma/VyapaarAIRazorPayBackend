from functools import lru_cache
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "sqlite:///./ledger_payments.db"
    payment_environment: str = "test"
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_phone_number: str = ""
    owner_phone_allowlist: str = ""
    bolna_shared_secret: str = ""
    business_name: str = "Your Business"
    public_base_url: str = "http://localhost:8000"

    @field_validator("payment_environment")
    @classmethod
    def test_mode_only(cls, value: str) -> str:
        if value.strip().lower() != "test":
            raise ValueError("This demo backend only supports Razorpay Test Mode.")
        return "test"

    @field_validator("database_url")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        # Use psycopg 3 explicitly; SQLAlchemy's bare postgresql:// defaults to psycopg2.
        if value.startswith("postgres://"):
            return "postgresql+psycopg://" + value[len("postgres://") :]
        if value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value[len("postgresql://") :]
        return value

    @property
    def owner_phone_numbers(self) -> set[str]:
        return {number.strip() for number in self.owner_phone_allowlist.split(",") if number.strip()}

    @property
    def base_url(self) -> str:
        return self.public_base_url.rstrip("/")


@lru_cache
def get_settings() -> Settings:
    return Settings()
