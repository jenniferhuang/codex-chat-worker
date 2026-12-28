"""Conservative durable reservations. Caller owns the claim transaction."""

import json
import math

from .models import WorkerError
from .work_window import local_day

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_executions (
 batch_id TEXT PRIMARY KEY, local_day TEXT NOT NULL, created_at REAL NOT NULL,
 reserved_tokens INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'reserved',
 input_tokens INTEGER, output_tokens INTEGER, error TEXT NOT NULL DEFAULT '',
 review_json TEXT NOT NULL DEFAULT '{}');
"""


def totals(db, now):
    row = db.execute("SELECT COUNT(*),COALESCE(SUM(reserved_tokens),0),"
                     "COALESCE(SUM(input_tokens),0),COALESCE(SUM(output_tokens),0) "
                     "FROM session_executions WHERE local_day=?", (local_day(now),)).fetchone()
    hourly = db.execute("SELECT COUNT(*) FROM session_executions WHERE created_at>?", (now - 3600,)).fetchone()[0]
    return dict(requests_today=row[0], reserved_tokens_today=row[1], input_tokens_today=row[2],
                output_tokens_today=row[3], requests_last_hour=hourly)


def reserve(db, cfg, batch_id, now):
    if blocked(db):
        return False
    previous = db.execute("SELECT value FROM meta WHERE key='session_budget_clock'").fetchone()
    if not math.isfinite(now) or (previous is not None and now < float(previous[0]) - 1):
        block(db, "clock_moved_backwards")
        return False
    db.execute("INSERT INTO meta VALUES ('session_budget_clock',?) ON CONFLICT(key) "
               "DO UPDATE SET value=excluded.value", (str(max(now, float(previous[0]) if previous else now)),))
    if db.execute("SELECT 1 FROM session_executions WHERE batch_id=?", (batch_id,)).fetchone():
        return False
    usage = totals(db, now)
    amount = cfg.session_input_tokens + cfg.session_output_tokens
    if (usage['requests_today'] >= cfg.session_requests_per_day
            or (cfg.session_requests_per_hour > 0
                and usage['requests_last_hour'] >= cfg.session_requests_per_hour)
            or usage['reserved_tokens_today'] + amount > cfg.session_tokens_per_day):
        return False
    db.execute("INSERT INTO session_executions(batch_id,local_day,created_at,reserved_tokens) VALUES (?,?,?,?)",
               (batch_id, local_day(now), now, amount))
    return True


def blocked(db):
    row = db.execute("SELECT value FROM meta WHERE key='session_budget_blocked'").fetchone()
    return row[0] if row else ""


def block(db, reason):
    # Persistent across days and restarts. Clearing requires an operator audit.
    db.execute("INSERT OR IGNORE INTO meta VALUES ('session_budget_blocked',?)", (reason,))


def finish(db, cfg, batch_id, result, error="", uncertain=False):
    row = db.execute("SELECT * FROM session_executions WHERE batch_id=?", (batch_id,)).fetchone()
    if row is None:
        raise WorkerError("session_execution_not_reserved")
    if row["status"] != "reserved":
        return False
    result = result if isinstance(result, dict) else {}
    incoming, outgoing = result.get("input_tokens"), result.get("output_tokens")
    incoming = incoming if type(incoming) is int and incoming >= 0 else None
    outgoing = outgoing if type(outgoing) is int and outgoing >= 0 else None
    valid = incoming is not None and outgoing is not None
    if not error and not valid:
        error, uncertain = "isolated_usage_missing", True
    if ((incoming is not None and incoming > cfg.session_input_tokens)
            or (outgoing is not None and outgoing > cfg.session_output_tokens)):
        error, uncertain = "isolated_usage_exceeded", True
    if uncertain:
        block(db, "accounting_uncertain")
    db.execute("UPDATE session_executions SET status=?,input_tokens=?,output_tokens=?,error=?,review_json=? "
               "WHERE batch_id=? AND status='reserved'",
               ("failed" if error else "drafted", incoming, outgoing,
                error, json.dumps(result, ensure_ascii=False), batch_id))
    return True


def reviews(db, batch_id=None):
    if batch_id is not None:
        row = db.execute("SELECT * FROM session_executions WHERE batch_id=?", (batch_id,)).fetchone()
        if row is None:
            raise WorkerError("session_review_not_found")
        return dict(row, review_json=json.loads(row['review_json']))
    return [dict(row) for row in db.execute(
        "SELECT batch_id,local_day,created_at,reserved_tokens,status,input_tokens,output_tokens,error "
        "FROM session_executions ORDER BY created_at DESC LIMIT 20")]
