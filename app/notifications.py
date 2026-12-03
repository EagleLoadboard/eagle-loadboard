"""Notification service with pluggable SMS / email providers.

DEFAULT AND ONLY SHIPPED PROVIDER: `outbox`. It writes the message to the `outbox` table (viewer: /staff/outbox) and to
data/outbox.log. NOTHING IS SENT to anyone. There is no Twilio / SendGrid / SMTP code in this project.

To plug in a real provider later, subclass `Provider`, implement `send()`, call `register_provider("name", Class)` and
select it with EAGLE_SMS_PROVIDER / EAGLE_EMAIL_PROVIDER. Unknown or failing providers fall back to / are recorded in the
outbox, and `notify()` never raises into business code (a notification problem can't break a quote or a dispatch).
"""
import os
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import config
from .db import now_iso, row, rows

BASE_URL = config.PUBLIC_BASE_URL
EXPIRING_WITHIN_HOURS = 6

# event -> {audience: [channels]}
DEFAULT_RULES = {
    "quote_ready": {"shipper": ["EMAIL", "SMS"]},
    "booked": {"shipper": ["EMAIL"]},
    "dispatched": {"shipper": ["EMAIL"], "driver": ["SMS"]},
    "picked_up": {"shipper": ["EMAIL", "SMS"]},
    "delivered": {"shipper": ["EMAIL", "SMS"]},
    "approval_needed": {"jeremy": ["EMAIL", "SMS"]},
    "approval_expiring": {"jeremy": ["EMAIL", "SMS"]},
    "dvir_defect": {"jeremy": ["EMAIL", "SMS"]},
    "test": {"jeremy": ["EMAIL", "SMS"]},
}
EVENT_LABELS = {"quote_ready": "Quote ready", "booked": "Booked", "dispatched": "Dispatched", "picked_up": "Picked up",
                "delivered": "Delivered", "approval_needed": "Approval needed", "approval_expiring": "Approval expiring",
                "dvir_defect": "DVIR defect", "test": "Test message",
                "listing_posted": "Listing posted", "carrier_welcome": "Carrier welcome", "shipper_welcome": "Shipper welcome"}


@dataclass
class Message:
    event: str
    channel: str            # "SMS" | "EMAIL"
    to_addr: str
    to_name: str
    subject: str
    body: str
    load_id: int | None = None


class Provider:
    name = "base"

    def send(self, msg: Message) -> tuple[str, str]:
        """Return (status, detail). Raise to signal failure (recorded as FAILED)."""
        raise NotImplementedError


class OutboxProvider(Provider):
    """Local log only. Never contacts anything."""
    name = "outbox"

    def send(self, msg):
        return "LOGGED", "local outbox - not sent"


class ResendProvider(Provider):
    """Real email via Resend's HTTP API. OFF unless EAGLE_EMAIL_PROVIDER=resend AND RESEND_API_KEY + EMAIL_FROM are set.
    Needs Jeremy's OK before it is switched on in production (it contacts real people)."""
    name = "resend"

    def send(self, msg):
        import json as _json
        import urllib.request
        key, sender = os.environ.get("RESEND_API_KEY", ""), os.environ.get("EMAIL_FROM", "")
        if msg.channel != "EMAIL":
            raise ValueError("resend only sends email")
        if not key or not sender:
            raise RuntimeError("RESEND_API_KEY / EMAIL_FROM not configured")
        req = urllib.request.Request("https://api.resend.com/emails", method="POST",
                                     data=_json.dumps({"from": sender, "to": [msg.to_addr], "subject": msg.subject,
                                                       "text": msg.body}).encode(),
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return "SENT", f"resend {r.status}"


class SMTPProvider(Provider):
    """Real email over SMTP (STARTTLS). OFF unless EAGLE_EMAIL_PROVIDER=smtp and SMTP_HOST + EMAIL_FROM are set."""
    name = "smtp"

    def send(self, msg):
        import smtplib
        from email.message import EmailMessage
        host, sender = os.environ.get("SMTP_HOST", ""), os.environ.get("EMAIL_FROM", "")
        if msg.channel != "EMAIL":
            raise ValueError("smtp only sends email")
        if not host or not sender:
            raise RuntimeError("SMTP_HOST / EMAIL_FROM not configured")
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = sender, msg.to_addr, msg.subject
        m.set_content(msg.body)
        with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=10) as s:
            s.starttls()
            if os.environ.get("SMTP_USER"):
                s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            s.send_message(m)
        return "SENT", f"smtp {host}"


PROVIDERS: dict[str, type] = {"outbox": OutboxProvider, "resend": ResendProvider, "smtp": SMTPProvider}


def register_provider(name: str, cls: type):
    PROVIDERS[name] = cls


def provider_name_for(channel: str) -> str:
    name = os.environ.get("EAGLE_SMS_PROVIDER" if channel == "SMS" else "EAGLE_EMAIL_PROVIDER", "outbox").strip().lower()
    return name if name in PROVIDERS else "outbox"


def provider_for(channel: str) -> Provider:
    return PROVIDERS[provider_name_for(channel)]()


def provider_status() -> dict:
    out = {}
    for ch in ("SMS", "EMAIL"):
        want = os.environ.get("EAGLE_SMS_PROVIDER" if ch == "SMS" else "EAGLE_EMAIL_PROVIDER", "outbox")
        out[ch] = {"active": provider_name_for(ch), "requested": want, "fell_back": want.strip().lower() not in PROVIDERS}
    return out


# ---------------------------------------------------------------- content
def _money(c):
    return f"${(c or 0) / 100:,.2f}"


def _render(event, load, ctx):
    ln = load["load_number"] if load else ""
    route = f"{load['origin_city']} -> {load['dest_city']}" if load else ""
    link = ctx.get("link", BASE_URL)
    t = {
        "quote_ready": (f"Your quote for {ln} is ready", f"Eagle: quote for {ln} ({route}) is ready: {_money(ctx.get('amount_cents'))}. Review/accept: {link}"),
        "booked": (f"{ln} is booked", f"Eagle: {ln} ({route}) is booked. Rate confirmation {ctx.get('rc_number', '')}: {link}"),
        "dispatched": (f"{ln} has a truck assigned", f"Eagle: truck {ctx.get('unit_no', '')} is assigned to {ln} ({route}). Pickup {ctx.get('pickup', '')}."),
        "picked_up": (f"{ln} picked up", f"Eagle: {ln} was picked up in {load['origin_city'] if load else ''} and is on its way to {load['dest_city'] if load else ''}."),
        "delivered": (f"{ln} delivered", f"Eagle: {ln} was delivered to {load['dest_city'] if load else ''}. POD is on file; invoice to follow: {link}"),
        "approval_needed": (f"Approval needed: {ctx.get('kind', '')} {_money(ctx.get('amount_cents'))}",
                            f"Jeremy: approval needed ({ctx.get('kind', '')} {_money(ctx.get('amount_cents'))}): {ctx.get('summary', '')}. {BASE_URL}/staff/approvals"),
        "approval_expiring": (f"Approval expiring soon: {ctx.get('kind', '')} {_money(ctx.get('amount_cents'))}",
                              f"Jeremy: this approval expires {ctx.get('expires_at', '')} and will be REJECTED if untouched: {ctx.get('summary', '')}. {BASE_URL}/staff/approvals"),
        "dvir_defect": (f"DVIR defect reported on {ctx.get('unit_no', '')}", f"Jeremy: driver reported {ctx.get('defects', 0)} defect(s) on {ctx.get('unit_no', '')}: {ctx.get('detail', '')}. {BASE_URL}/staff/fleet"),
        "test": ("Test notification", "Eagle: this is a test message from the local outbox. Nothing was sent."),
    }[event]
    return t


def _recipients(c, audience, load, ctx):
    if audience == "jeremy":
        return rows(c, "SELECT name, email, phone FROM users WHERE role='staff'")
    if audience == "shipper" and load:
        return rows(c, "SELECT name, email, phone FROM users WHERE role='shipper' AND shipper_id=?", (load["shipper_id"],))
    if audience == "driver":
        did = ctx.get("driver_id")
        return rows(c, "SELECT name, email, phone FROM users WHERE role='driver' AND driver_id=?", (did,)) if did else []
    return []


def _log_file(line):
    try:
        path = os.path.join(os.path.dirname(config.DB_PATH), "outbox.log")
        with open(path, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def notify(c, event: str, load_id: int | None = None, **ctx) -> int:
    """Queue/send notifications for an event. Returns the number of outbox rows written. Never raises."""
    try:
        from .db import get_setting
        rules = (get_setting(c, "notify_rules", None) or DEFAULT_RULES).get(event) or DEFAULT_RULES.get(event, {})
        load = row(c, "SELECT * FROM loads WHERE id=?", (load_id,)) if load_id else None
        if load and "link" not in ctx:
            ctx["link"] = f"{BASE_URL}/shipper/loads/{load['id']}"
        subject, body = _render(event, load, ctx)
        n = 0
        for audience, channels in rules.items():
            for r in _recipients(c, audience, load, ctx):
                for ch in channels:
                    addr = r["phone"] if ch == "SMS" else r["email"]
                    pname = provider_name_for(ch)
                    if not addr:
                        status, detail = "SKIPPED", f"no {'phone' if ch == 'SMS' else 'email'} on file"
                    else:
                        try:
                            status, detail = provider_for(ch).send(Message(event, ch, addr, r["name"], subject, body, load_id))
                        except Exception as e:                     # provider trouble must never break the workflow
                            status, detail = "FAILED", f"{type(e).__name__}: {e}"
                    c.execute("""INSERT INTO outbox(ts,event,channel,provider,to_addr,to_name,subject,body,load_id,status,detail)
                                 VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                              (now_iso(), event, ch, pname, addr, r["name"], subject, body, load_id, status, detail))
                    _log_file(f"{now_iso()} [{pname}/{ch}] {event} -> {addr or '-'} :: {subject} :: {status}")
                    n += 1
        return n
    except Exception as e:           # last-resort guard
        _log_file(f"{now_iso()} notify({event}) failed: {type(e).__name__}: {e}")
        return 0


def check_expiring(c, within_hours: float = EXPIRING_WITHIN_HOURS) -> int:
    """Warn Jeremy once about pending approvals that will expire (and be auto-REJECTED) soon."""
    horizon = (datetime.now().astimezone() + timedelta(hours=within_hours)).isoformat(timespec="seconds")
    n = 0
    for r in rows(c, "SELECT * FROM approval_requests WHERE status='PENDING' AND expiry_notified=0 AND expires_at<=? AND expires_at>?",
                  (horizon, now_iso())):
        c.execute("UPDATE approval_requests SET expiry_notified=1 WHERE id=?", (r["id"],))
        notify(c, "approval_expiring", None, kind=r["kind"], amount_cents=r["amount_cents"], summary=r["summary"],
               expires_at=r["expires_at"][:16].replace("T", " "), request_id=r["id"])
        n += 1
    return n


def notify_direct(c, event: str, to_email: str, to_name: str, subject: str, body: str) -> bool:
    """One email to one address (listing-board events). Same outbox/provider rules as notify(). Never raises."""
    try:
        pname = provider_name_for("EMAIL")
        try:
            status, detail = provider_for("EMAIL").send(Message(event, "EMAIL", to_email, to_name, subject, body))
        except Exception as e:
            status, detail = "FAILED", f"{type(e).__name__}: {e}"
        c.execute("""INSERT INTO outbox(ts,event,channel,provider,to_addr,to_name,subject,body,load_id,status,detail)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                  (now_iso(), event, "EMAIL", pname, to_email, to_name, subject, body, None, status, detail))
        _log_file(f"{now_iso()} [{pname}/EMAIL] {event} -> {to_email} :: {subject} :: {status}")
        return status in ("LOGGED", "SENT")
    except Exception as e:
        _log_file(f"{now_iso()} notify_direct({event}) failed: {type(e).__name__}: {e}")
        return False
