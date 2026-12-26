#!/usr/bin/env python3
"""Read an existing SQLite inbox and export a private-content-free batch check."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo


def verify(database, interval=600, timezone="Asia/Shanghai"):
    zone = ZoneInfo(timezone)
    def local(value):
        return datetime.fromtimestamp(value, zone).isoformat(timespec="microseconds")
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        batches = db.execute("SELECT * FROM session_batches WHERE delivered_at IS NOT NULL "
                             "ORDER BY delivered_at").fetchall()
        previous = {}
        for second in batches:
            first = previous.get(second["conversation"])
            previous[second["conversation"]] = second
            if first is None:
                continue
            def members(batch):
                return db.execute("SELECT i.* FROM session_batch_members m JOIN session_inbox i "
                                  "ON i.id=m.event_id WHERE m.batch_id=? ORDER BY m.position",
                                  (batch["id"],)).fetchall()
            earlier, later = members(first), members(second)
            if not earlier or len(later) < 2:
                continue
            rows = earlier + later
            sources = [json.loads(row["source"]) for row in rows]
            if any(source.get("transport") != "websocket" for source in sources):
                continue
            deadline = first["delivered_at"] + interval
            arrivals = [db.execute("SELECT MIN(timestamp) FROM events WHERE kind='session.accepted' "
                                   "AND entity_id=?", (row["id"],)).fetchone()[0] for row in later]
            if any(arrival is None for arrival in arrivals):
                continue
            checks = {
                "distinct_source_ids": len({row["source_id"] for row in rows}) == len(rows),
                "source_ids_match_inbox": all(row["source_id"] == source.get("message_id")
                                              for row, source in zip(rows, sources)),
                "all_later_arrivals_within_window": all(first["delivered_at"] < t < deadline for t in arrivals),
                "second_batch_created_after_deadline": second["created_at"] >= deadline,
                "second_queue_after_deadline": second["delivered_at"] >= deadline,
                "first_batch_completed_before_second_created": all(
                    row["drafted_at"] is not None and row["drafted_at"] <= second["created_at"] for row in earlier),
                "later_arrival_did_not_reset_deadline": second["delivered_at"] < max(arrivals) + interval,
            }
            return {
                "observed_at": local(datetime.now().timestamp()), "timezone": timezone,
                "database_access": "SQLite read-only URI with query_only and snapshot transaction",
                "origin": "existing live websocket records, no injected events", "chat": "Chat A",
                "interval_seconds": interval,
                "first_batch": {"queue_accepted_at": local(first["delivered_at"]), "message_count": len(earlier)},
                "next_deadline": local(deadline),
                "later_arrivals": [{"message_created_at": local(json.loads(row["source"])["created_at"]),
                                    "inbox_accepted_at": local(arrival)} for row, arrival in zip(later, arrivals)],
                "second_batch": {"created_at": local(second["created_at"]),
                                 "queue_accepted_at": local(second["delivered_at"]), "message_count": len(later)},
                "queue_interval_seconds": round(second["delivered_at"] - first["delivered_at"], 6),
                "checks": checks, "passed": all(checks.values()),
                "privacy": "No message bodies, names, source IDs, conversation IDs, event IDs or batch IDs exported",
            }
    raise ValueError("no_existing_live_same_chat_merged_batch_pair")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = verify(args.database)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({key: report[key] for key in ("passed", "queue_interval_seconds", "checks")}, indent=2))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
