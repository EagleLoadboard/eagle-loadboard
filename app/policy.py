"""$1,000 approval policy.

Rule: amount_cents >= threshold  -> HITL (Jeremy must approve; nothing executes)
      amount_cents <  threshold  -> AUTO_RUN (executes immediately, audit entry auto_approved=true)
Non-monetary "always human" reasons force HITL regardless of amount.
The dispatch/agent code never calls set_threshold(); only the staff UI does.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import audit, config
from .db import now_iso

SCOPES = ("QUOTE", "RATECON", "PAYMENT", "ASSIGNMENT", "INVOICE")


@dataclass
class Decision:
    path: str                       # "HITL_REQUIRED" | "AUTO_RUN"
    amount_cents: int
    threshold_cents: int
    policy_id: int | None = None
    reasons: list = field(default_factory=list)

    @property
    def needs_approval(self):
        return self.path == "HITL_REQUIRED"


def decide(amount_cents: int, threshold_cents: int = config.APPROVAL_THRESHOLD_CENTS, always_hitl=()) -> Decision:
    """Pure decision function (boundary: exactly the threshold needs approval)."""
    reasons = list(always_hitl)
    if abs(int(amount_cents)) >= threshold_cents:
        reasons.insert(0, f"amount >= ${threshold_cents/100:,.0f}")
    return Decision("HITL_REQUIRED" if reasons else "AUTO_RUN", int(amount_cents), threshold_cents, None, reasons)


def current_policy(c, scope):
    r = c.execute("SELECT * FROM approval_policy WHERE scope=? ORDER BY id DESC LIMIT 1", (scope,)).fetchone()
    return dict(r) if r else None


def ensure_policies(c, set_by="system-seed"):
    for s in SCOPES:
        if not current_policy(c, s):
            c.execute("INSERT INTO approval_policy(scope,threshold_cents,comparator,effective_from,set_by) VALUES(?,?,?,?,?)",
                      (s, config.APPROVAL_THRESHOLD_CENTS, ">=", now_iso(), set_by))


def set_threshold(c, scope, threshold_cents, set_by):
    c.execute("INSERT INTO approval_policy(scope,threshold_cents,comparator,effective_from,set_by) VALUES(?,?,?,?,?)",
              (scope, int(threshold_cents), ">=", now_iso(), set_by))
    audit.log(c, set_by, "policy.threshold_changed", "policy", None, int(threshold_cents), payload={"scope": scope})


def evaluate(c, scope, amount_cents, always_hitl=()) -> Decision:
    p = current_policy(c, scope)
    thr = p["threshold_cents"] if p else config.APPROVAL_THRESHOLD_CENTS
    d = decide(amount_cents, thr, always_hitl)
    d.policy_id = p["id"] if p else None
    return d


def create_request(c, kind, subject_type, subject_id, decision: Decision, summary, proposed_by):
    exp = (datetime.now(timezone.utc) + timedelta(hours=config.APPROVAL_EXPIRY_HOURS)).astimezone().isoformat(timespec="seconds")
    cur = c.execute("""INSERT INTO approval_requests(kind,subject_type,subject_id,amount_cents,policy_id,
        policy_threshold_snapshot,decision_path,hitl_reasons,summary,proposed_by,status,expires_at,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (kind, subject_type, subject_id, decision.amount_cents, decision.policy_id,
                     decision.threshold_cents, decision.path, "; ".join(decision.reasons), summary, proposed_by,
                     "PENDING", exp, now_iso()))
    rid = cur.lastrowid
    audit.log(c, proposed_by, f"approval.requested.{kind.lower()}", subject_type, subject_id,
              decision.amount_cents, decision.path, False, {"approval_request_id": rid, "reasons": decision.reasons})
    from . import notifications
    notifications.notify(c, "approval_needed", None, kind=kind, amount_cents=decision.amount_cents, summary=summary,
                         request_id=rid, reasons="; ".join(decision.reasons))
    return rid
