"""Hash-chained, append-only audit log (SQLite triggers also block UPDATE/DELETE)."""
import hashlib
import json

from .db import now_iso

GENESIS = "0" * 64


def _canon(d: dict) -> str:
    return json.dumps(d, sort_keys=True, separators=(",", ":"), default=str)


def compute_hash(prev_hash: str, body: dict) -> str:
    return hashlib.sha256((prev_hash + _canon(body)).encode()).hexdigest()


def _body(r) -> dict:
    return {"ts": r["ts"], "actor": r["actor"], "action": r["action"], "subject_type": r["subject_type"],
            "subject_id": r["subject_id"], "amount_cents": r["amount_cents"],
            "policy_decision": r["policy_decision"], "auto_approved": r["auto_approved"],
            "payload_json": r["payload_json"], "model": r["model"]}


def log(c, actor, action, subject_type=None, subject_id=None, amount_cents=None,
        policy_decision=None, auto_approved=False, payload=None, model=None):
    """Append an entry. Uses BEGIN IMMEDIATE only when not already inside a transaction."""
    own_tx = not c.in_transaction
    if own_tx:
        c.execute("BEGIN IMMEDIATE")
    try:
        last = c.execute("SELECT entry_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        prev = last["entry_hash"] if last else GENESIS
        body = {"ts": now_iso(), "actor": actor, "action": action, "subject_type": subject_type,
                "subject_id": subject_id, "amount_cents": amount_cents, "policy_decision": policy_decision,
                "auto_approved": int(bool(auto_approved)),
                "payload_json": _canon(payload) if payload is not None else None, "model": model}
        h = compute_hash(prev, body)
        c.execute("""INSERT INTO audit_log(ts,actor,action,subject_type,subject_id,amount_cents,policy_decision,
                     auto_approved,payload_json,model,prev_hash,entry_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (body["ts"], actor, action, subject_type, subject_id, amount_cents, policy_decision,
                   body["auto_approved"], body["payload_json"], model, prev, h))
        if own_tx:
            c.execute("COMMIT")
    except Exception:
        if own_tx and c.in_transaction:
            c.execute("ROLLBACK")
        raise
    return h


def verify(c):
    """Return (ok, n_entries, first_bad_id)."""
    prev = GENESIS
    n = 0
    for r in c.execute("SELECT * FROM audit_log ORDER BY id"):
        n += 1
        if r["prev_hash"] != prev or compute_hash(prev, _body(r)) != r["entry_hash"]:
            return False, n, r["id"]
        prev = r["entry_hash"]
    return True, n, None
