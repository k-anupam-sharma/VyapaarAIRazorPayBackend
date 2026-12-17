# VyapaarAIRazorPayBackend

## Ledger Agent payment-link backend

Small FastAPI service for Priya's `send_payment_link` function. It validates an approved owner request, creates a Razorpay **Test Mode** Payment Link, sends the actual Razorpay URL through the existing Twilio account, and stores link/SMS/payment state in PostgreSQL.

## Request flow

1. Priya gathers the customer name, E.164 phone number, amount in INR, and optional invoice ID.
2. Priya repeats the details and asks the registered owner for explicit approval.
3. After approval, Bolna calls `POST /api/bolna/send-payment-link` with a Bearer token.
4. The backend checks the owner phone allowlist and approval flag, converts rupees to paise, and reserves a per-call idempotency record.
5. The backend creates a Razorpay Payment Link using a `rzp_test_` key, stores the returned ID and URL, then sends that exact URL through Twilio.
6. Twilio's initial response is recorded as accepted/queued; a signed Twilio callback can later update delivery state. Razorpay signed webhooks update payment state.

This backend never sends before owner authorization. A generated link, accepted SMS request, delivered SMS, and paid link are separate states. The endpoint returns no provider credentials or stack traces.

## Local run

Python 3.11+ is recommended.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` with **Razorpay Test Mode** credentials, your existing Twilio credentials, the registered owner's E.164 number, a long random `BOLNA_SHARED_SECRET`, and your business name. Do not put secrets in Git or the Bolna prompt. `.env` is ignored by Git.

```powershell
uvicorn app.main:app --reload
```

Health: `http://localhost:8000/health`

## Render setup

The root `render.yaml` defines one Render Web Service and one Render Postgres database in Singapore. It uses the database's internal connection string. The service plan is `starter` and the database plan is `basic_256mb`; review Render's current pricing before applying the Blueprint. Render's internal Postgres URL is intended for services in the same region. [Render Postgres connection guide](https://render.com/docs/postgresql-creating-connecting)

1. Put this project in a GitHub, GitLab, or Bitbucket repository and push it.
2. In Render, create a new **Blueprint** from that repository and review the listed service/database plans before applying. The Blueprint can't deploy until the repository is connected.
3. In the service's Environment settings, fill the variables marked `sync: false`:
   - `PUBLIC_BASE_URL`: the service's public HTTPS URL, e.g. `https://ledger-payment-links.onrender.com`
   - `BUSINESS_NAME`
   - `OWNER_PHONE_ALLOWLIST`: registered owner phone(s), comma-separated E.164
   - `RAZORPAY_KEY_ID`: Test Mode key only; it must start with `rzp_test_`
   - `RAZORPAY_KEY_SECRET`
   - `RAZORPAY_WEBHOOK_SECRET`
   - `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER`
4. Keep `PAYMENT_ENVIRONMENT=test`. The service rejects a non-test setting and a non-test Razorpay key ID.
5. Check `https://<your-service>.onrender.com/health` after deployment.
6. Copy the generated `BOLNA_SHARED_SECRET` from Render's service environment into Bolna's function API token field, prefixed with `Bearer `.

Render Blueprints keep secret values out of `render.yaml`; populate them in the Dashboard environment settings. [Render environment variables and secrets](https://render.com/docs/configure-environment-variables)

## Bolna function setup

Add one custom HTTP function to the existing Priya conversation task. Do not create another agent. Point the function to:

```text
POST https://<your-service>.onrender.com/api/bolna/send-payment-link
Authorization: Bearer <BOLNA_SHARED_SECRET>
Content-Type: application/json
```

Function JSON schema:

```json
{
  "name": "send_payment_link",
  "description": "Create a Razorpay Test Mode payment link and send it by SMS through Twilio. Call only after collecting the customer's name, phone, INR amount and optional invoice ID, repeating all details to the registered business owner, and receiving clear approval. Never call on refusal, ambiguity, or missing details.",
  "pre_call_message": "Ji, ek pal, main payment link bana kar SMS request bhej rahi hoon.",
  "parameters": {
    "type": "object",
    "properties": {
      "customer_name": {"type": "string"},
      "recipient_phone": {"type": "string", "description": "Customer phone in E.164 format, for example +919876543210"},
      "amount": {"type": "number", "description": "Amount in INR, not paise"},
      "invoice_id": {"type": "string", "description": "Invoice/reference ID, or an empty string when unavailable"},
      "call_sid": {"type": "string", "description": "Stable unique Bolna call ID from call context"},
      "owner_phone": {"type": "string", "description": "Registered owner's caller number in E.164"},
      "owner_approved": {"type": "boolean", "description": "True only after explicit spoken approval of the confirmed recipient and amount"}
    },
    "required": ["customer_name", "recipient_phone", "amount", "invoice_id", "call_sid", "owner_phone", "owner_approved"]
  },
  "key": "custom_task",
  "value": {
    "method": "POST",
    "url": "https://<your-service>.onrender.com/api/bolna/send-payment-link",
    "api_token": "Bearer <BOLNA_SHARED_SECRET>",
    "headers": {"Content-Type": "application/json"},
    "param": {
      "customer_name": "%(customer_name)s",
      "recipient_phone": "%(recipient_phone)s",
      "amount": "%(amount)s",
      "invoice_id": "%(invoice_id)s",
      "call_sid": "%(call_sid)s",
      "owner_phone": "%(owner_phone)s",
      "owner_approved": "%(owner_approved)s"
    }
  }
}
```

Add `{call_sid}` and `{from_number}` to the existing prompt's payment-link section so Bolna supplies those call-context values as `call_sid` and `owner_phone`; never ask the owner to speak either value. Bolna's exact UI labels can change; its custom HTTP tool schema and API mapping are documented in [Bolna's function-tool guide](https://github.com/bolna-ai/skills/blob/main/setup-tools/SKILL.md).

Append prompt rules to Priya's existing system prompt:

- Speak Hinglish by default and keep turns concise.
- For payment links, ask for missing customer name, phone, amount, and invoice reference.
- Read back customer name, full number, and amount; ask one explicit yes/no approval question.
- Call `send_payment_link` only after a clear yes to those exact details. A refusal or ambiguous reply means no tool call.
- Say SMS was accepted for delivery only when the function response says `sms_status: accepted`. Say delivered only when a verified callback reports `delivered`.
- Never imply payment was received unless the verified payment status is `paid`.
- This permission only authorizes a payment request; it never permits sharing balances, debts, or other ledger information.

Use Bolna's caller-ID allowlist or equivalent inbound caller verification as well as the backend owner allowlist. The backend checks the caller number and the explicit approval flag, but the conversation prompt is still responsible for ensuring Priya asked for consent before invoking the function.

## Razorpay and Twilio callbacks

In Razorpay Test Mode, add a webhook at:

```text
https://<your-service>.onrender.com/api/webhooks/razorpay
```

Subscribe to `payment_link.paid`, `payment_link.partially_paid`, `payment_link.cancelled`, and `payment_link.expired`. Copy the webhook signing secret into `RAZORPAY_WEBHOOK_SECRET` in Render. The endpoint verifies `X-Razorpay-Signature` against the raw request body before updating the database.

Twilio receives the callback URL on each message request:

```text
https://<your-service>.onrender.com/api/webhooks/twilio
```

It verifies `X-Twilio-Signature` with the Twilio Auth Token before updating SMS delivery state. Twilio's immediate API response is not proof of delivery; delivery arrives asynchronously. [Twilio outbound status callbacks](https://www.twilio.com/docs/usage/webhooks/messaging-webhooks)

## Status and safety notes

- Amounts are accepted in rupees and converted to paise using decimal arithmetic.
- The backend never sends Razorpay's own SMS; it sends the exact returned URL with Twilio.
- Razorpay links are in Test Mode, but Twilio SMS is real and may incur messaging charges. Use the owner's own phone number for initial end-to-end checks.
- An idempotency key based on Bolna's call SID avoids creating or sending duplicate links when the same function is retried.
- If Razorpay or Twilio times out with an unknown outcome, the backend avoids an automatic repeat that could make a duplicate link or SMS. Check the provider dashboard first.
- `GET /api/payment-links` returns recent records and requires the same Bearer token.
- This is a demonstration backend, not a production payments system. Test only; never use a live Razorpay key with this service.
