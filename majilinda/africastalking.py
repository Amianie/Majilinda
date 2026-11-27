"""Africa's Talking (AT) integration: outbound SMS, and parsing of the
inbound SMS, delivery-report and USSD callbacks.

Standard library only. Works against:
  * the live API          https://api.africastalking.com
  * the AT sandbox        https://api.sandbox.africastalking.com   (username "sandbox")
  * the MajiLinda simulator (python -m majilinda.simulator), via AT_API_BASE

AT callback reference (all POSTed as application/x-www-form-urlencoded):
  Incoming SMS     : from, to, text, date, id, linkId, networkCode
  Delivery report  : id, status, phoneNumber, networkCode, failureReason, retryCount
  USSD             : sessionId, serviceCode, phoneNumber, text, networkCode
                     -> reply text/plain starting "CON " (continue) or "END " (finish)
"""
import json
import re
import urllib.error
import urllib.parse
import urllib.request

LIVE_BASE = "https://api.africastalking.com"
SANDBOX_BASE = "https://api.sandbox.africastalking.com"

# Per-recipient statusCode values returned by POST /version1/messaging
STATUS_CODES = {
    100: "Processed", 101: "Sent", 102: "Queued", 401: "RiskHold", 402: "InvalidSenderId",
    403: "InvalidPhoneNumber", 404: "UnsupportedNumberType", 405: "InsufficientBalance",
    406: "UserInBlacklist", 407: "CouldNotRoute", 409: "DoNotDisturbRejection",
    500: "InternalServerError", 501: "GatewayError", 502: "RejectedByGateway",
}
ACCEPTED = {100, 101, 102}
# Retrying these will never succeed - mark the message failed straight away.
PERMANENT_FAILURES = {402, 403, 404, 406, 409}

# Delivery report "status" values that are final
DLR_FINAL = {"Success": "delivered", "Failed": "failed", "Rejected": "failed"}

NETWORKS = {"63902": "Safaricom", "63903": "Airtel", "63907": "Telkom", "99999": "Sandbox"}

USSD_MAX_CHARS = 182   # longest USSD page most Kenyan handsets display


class ATError(Exception):
    """The whole request failed (auth, network, malformed response)."""


def normalize_phone(phone, country_code="254"):
    """Return E.164 (+2547XXXXXXXX). AT rejects local formats like 0712..."""
    p = re.sub(r"[\s\-()]", "", str(phone or ""))
    if p.startswith("+"):
        return p
    if p.startswith("00"):
        return "+" + p[2:]
    if p.startswith(country_code):
        return "+" + p
    if p.startswith("0") and len(p) == 10:
        return "+" + country_code + p[1:]
    if len(p) == 9 and p[0] in "17":
        return "+" + country_code + p
    return p


def sms_segments(message):
    """Number of billable SMS parts (GSM-7: 160 / 153 per part; Unicode: 70 / 67)."""
    gsm = all(ord(c) < 128 for c in message)
    single, multi = (160, 153) if gsm else (70, 67)
    n = len(message)
    return 1 if n <= single else -(-n // multi)


class ATClient:
    def __init__(self, username, api_key, sandbox=True, base_url=None, sender_id=None, timeout=15):
        if not username or not api_key:
            raise ValueError("Africa's Talking username and API key are required")
        self.username = username
        self.api_key = api_key
        self.base_url = (base_url or (SANDBOX_BASE if sandbox else LIVE_BASE)).rstrip("/")
        self.sender_id = sender_id or None
        self.timeout = timeout

    def send_sms(self, recipients, message, enqueue=False):
        """Send one message to one or more numbers.

        Returns {"summary": str, "recipients": [{"number","status_code","status","message_id","cost","ok"}]}.
        Raises ATError if the request as a whole fails.
        """
        if isinstance(recipients, str):
            recipients = [recipients]
        recipients = [normalize_phone(r) for r in recipients]
        form = {"username": self.username, "to": ",".join(recipients), "message": message}
        if self.sender_id:
            form["from"] = self.sender_id
        if enqueue:
            form["enqueue"] = "1"
        req = urllib.request.Request(
            self.base_url + "/version1/messaging",
            data=urllib.parse.urlencode(form).encode(),
            headers={"apiKey": self.api_key, "Accept": "application/json",
                     "Content-Type": "application/x-www-form-urlencoded"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            # AT answers auth/validation errors with 4xx and a plain-text body
            raise ATError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ATError(f"network error: {e}") from None
        try:
            data = json.loads(body)["SMSMessageData"]
        except (ValueError, KeyError, TypeError):
            raise ATError(f"unexpected response: {body[:200]}") from None
        out = []
        for r in data.get("Recipients", []):
            code = int(r.get("statusCode", 0))
            out.append({"number": r.get("number"), "status_code": code,
                        "status": r.get("status") or STATUS_CODES.get(code, "Unknown"),
                        "message_id": r.get("messageId"), "cost": r.get("cost"),
                        "ok": code in ACCEPTED})
        return {"summary": data.get("Message", ""), "recipients": out}


# ------------------------------------------------------------ callbacks -----
def parse_incoming_sms(form):
    return {"phone": normalize_phone(form.get("from", "")), "to": form.get("to", ""),
            "text": form.get("text", ""), "at_id": form.get("id", ""),
            "link_id": form.get("linkId", ""), "network": form.get("networkCode", ""),
            "date": form.get("date", "")}


def parse_delivery_report(form):
    return {"message_id": form.get("id", ""), "status": form.get("status", ""),
            "phone": normalize_phone(form.get("phoneNumber", "")),
            "failure_reason": form.get("failureReason", ""), "network": form.get("networkCode", ""),
            "retry_count": form.get("retryCount", "")}


def parse_ussd(form):
    return {"session_id": form.get("sessionId", ""), "service_code": form.get("serviceCode", ""),
            "phone": normalize_phone(form.get("phoneNumber", "")), "text": form.get("text", ""),
            "network": form.get("networkCode", "")}


def client_from_config(cfg):
    """Build a client from majilinda.config, or None when SMS should only be logged."""
    if not (cfg.AT_USERNAME and cfg.AT_API_KEY):
        return None
    return ATClient(cfg.AT_USERNAME, cfg.AT_API_KEY, sandbox=cfg.AT_SANDBOX,
                    base_url=cfg.AT_API_BASE or None, sender_id=cfg.AT_SENDER_ID)
