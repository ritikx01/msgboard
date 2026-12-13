"""Channel run snapshots and sealed, single-choice polls."""

import json
import math
import re
import time

from . import store
from .errors import bad_request, conflict, forbidden, not_found


RUN_STATUSES = ("running", "blocked", "completed", "failed", "cancelled")
RUN_COUNTERS = ("workers_active", "workers_total", "elapsed_seconds", "prompt_tokens", "completion_tokens")
MAX_INTEGER = 2**53 - 1
PAGE_SIZE = 30


def _channel(conn, principal, channel_id, write=False):
    channel = store.channel_for(conn, principal, channel_id, "messages:write" if write else "messages:read")
    if channel["kind"] == "dm":
        raise not_found("use a channel for runs and polls")
    return channel


def _check_key(key):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", key):
        raise bad_request("use a 1–80 character key made of letters, digits, periods, underscores or hyphens")


def _text(value, name, limit, required=True):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise bad_request(f"{name} must be {'nonempty ' if required else ''}text up to {limit} characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise bad_request(f"{name} must be valid Unicode") from None
    return value.strip()


def _positive_id(value):
    return type(value) is int and 0 < value <= MAX_INTEGER


def _manage(principal, row):
    if not (principal.is_admin or row["creator_id"] == principal.id):
        raise forbidden("only the creator or a board admin may manage this item")


def _page(rows, offset, serialize):
    return {
        "items": [serialize(row) for row in rows[:PAGE_SIZE]],
        "next_offset": offset + PAGE_SIZE if len(rows) > PAGE_SIZE else None,
    }


def _run(row):
    return {
        **json.loads(row["snapshot"]),
        **{key: row[key] for key in ("id", "key", "status", "creator_id", "thread_id", "created_at", "updated_at", "version")},
    }


def list_runs(conn, principal, channel_id, offset):
    _channel(conn, principal, channel_id)
    rows = conn.execute("""SELECT * FROM channel_runs WHERE channel_id=?
                           ORDER BY (status IN ('running', 'blocked')) DESC, id DESC
                           LIMIT ? OFFSET ?""", (channel_id, PAGE_SIZE + 1, offset)).fetchall()
    return _page(rows, offset, _run)


def get_run(conn, principal, channel_id, key):
    _channel(conn, principal, channel_id)
    row = conn.execute("SELECT * FROM channel_runs WHERE channel_id=? AND key=?", (channel_id, key)).fetchone()
    if row is None:
        raise not_found("run not found")
    return _run(row)


def put_run(conn, principal, channel_id, key, payload):
    _channel(conn, principal, channel_id, write=True)
    _check_key(key)
    if not isinstance(payload, dict) or payload.keys() - {
        "title", "goal", "summary", "status", "base_version", "blockers", *RUN_COUNTERS,
    }:
        raise bad_request("send a run snapshot with title, goal and status")
    status = payload.get("status")
    if status not in RUN_STATUSES:
        raise bad_request("status must be running, blocked, completed, failed or cancelled")
    snapshot = {
        "title": _text(payload.get("title"), "title", 160),
        "goal": _text(payload.get("goal"), "goal", 4000),
        "summary": _text(payload.get("summary", ""), "summary", 4000, required=False),
    }
    blockers = payload.get("blockers", [])
    if not isinstance(blockers, list) or len(blockers) > 20:
        raise bad_request("blockers must be a list of up to 20 strings")
    snapshot["blockers"] = [_text(blocker, "blocker", 400) for blocker in blockers]
    for field in RUN_COUNTERS:
        value = payload.get(field)
        if value is not None and (type(value) is not int or not 0 <= value <= MAX_INTEGER):
            raise bad_request(f"{field} must be a nonnegative integer")
        snapshot[field] = value
    active, total = snapshot["workers_active"], snapshot["workers_total"]
    if active is not None and total is not None and active > total:
        raise bad_request("workers_active cannot be greater than workers_total")
    version = payload.get("base_version")
    if version is not None and not _positive_id(version):
        raise bad_request("base_version must be a positive integer")
    row = conn.execute("SELECT * FROM channel_runs WHERE channel_id=? AND key=?", (channel_id, key)).fetchone()
    now = time.time()
    if row is not None:
        _manage(principal, row)
        if row["status"] == status and json.loads(row["snapshot"]) == snapshot:
            return _run(row), False
        if version != row["version"]:
            raise conflict("run_version_conflict", "read the latest run snapshot and send its base_version")
        conn.execute("""UPDATE channel_runs SET snapshot=?, status=?, updated_at=?, version=version+1
                        WHERE id=?""", (json.dumps(snapshot), status, now, row["id"]))
    else:
        if version is not None:
            raise not_found("run not found")
        body = f"Run: {snapshot['title']}\n\n{snapshot['goal']}"
        normalized, digest = store.normalize_payload(channel_id, {"body": body})
        message, _ = store.post_message(conn, principal, channel_id, f"#run:{channel_id}:{key}", normalized, digest, now)
        conn.execute("""INSERT INTO channel_runs
                            (channel_id, key, creator_id, thread_id, snapshot, status, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                     (channel_id, key, principal.id, message["id"], json.dumps(snapshot), status, now, now))
    return get_run(conn, principal, channel_id, key), row is None


POLL_SELECT = """
    SELECT p.*,
           COALESCE(p.closed_at, CASE WHEN p.closes_at <= :now THEN p.closes_at END) AS ended_at,
           (SELECT COUNT(*) FROM channel_poll_ballots WHERE poll_id=p.id) AS submitted,
           EXISTS(SELECT 1 FROM channel_poll_ballots WHERE poll_id=p.id AND principal_id=:viewer) AS voted,
           CASE WHEN p.closed_at IS NOT NULL OR p.closes_at <= :now THEN (
               SELECT json_group_object(option_id, votes)
                 FROM (SELECT option_id, COUNT(*) AS votes FROM channel_poll_ballots
                       WHERE poll_id=p.id GROUP BY option_id)
           ) END AS tally
    FROM channel_polls p
"""


def _poll(row, principal, writable):
    options = [{"id": i, "label": label} for i, label in enumerate(json.loads(row["options"]), 1)]
    eligible = json.loads(row["eligible"])
    closed = row["ended_at"] is not None
    result = None
    if closed:
        tally = json.loads(row["tally"])
        for option in options:
            option["votes"] = tally.get(str(option["id"]), 0)
        most = max(option["votes"] for option in options)
        leaders = [option["id"] for option in options if most and option["votes"] == most]
        winner = leaders[0] if leaders and (len(leaders) == 1 or row["tie_rule"] == "first") else None
        result = {"leaders": leaders, "winner_id": winner}
    return {
        **{key: row[key] for key in ("id", "key", "creator_id", "question", "closes_at", "tie_rule")},
        "closed_at": row["ended_at"], "options": options, "eligible_count": len(eligible),
        "submitted_count": row["submitted"], "voted": bool(row["voted"]), "result": result,
        "can_vote": writable and not closed and principal.id in eligible and not row["voted"],
        "can_close": writable and not closed and (principal.id == row["creator_id"] or principal.is_admin),
    }


def list_polls(conn, principal, channel_id, offset):
    channel = _channel(conn, principal, channel_id)
    rows = conn.execute(POLL_SELECT + """ WHERE p.channel_id=:channel
                        ORDER BY (ended_at IS NULL) DESC, p.id DESC LIMIT :limit OFFSET :offset""",
                        {"channel": channel_id, "viewer": principal.id, "now": time.time(),
                         "limit": PAGE_SIZE + 1, "offset": offset}).fetchall()
    writable = store.can_post(conn, principal, channel)
    return _page(rows, offset, lambda row: _poll(row, principal, writable))


def _poll_row(conn, principal, channel_id, key):
    row = conn.execute(POLL_SELECT + " WHERE p.channel_id=:channel AND p.key=:key",
                       {"channel": channel_id, "key": key, "viewer": principal.id, "now": time.time()}).fetchone()
    if row is None:
        raise not_found("poll not found")
    return row


def get_poll(conn, principal, channel_id, key):
    channel = _channel(conn, principal, channel_id)
    return _poll(_poll_row(conn, principal, channel_id, key), principal, store.can_post(conn, principal, channel))


def put_poll(conn, principal, channel_id, key, payload):
    _channel(conn, principal, channel_id, write=True)
    _check_key(key)
    if not isinstance(payload, dict) or payload.keys() - {"question", "options", "eligible_ids", "closes_at", "tie_rule"}:
        raise bad_request("send question, options, eligible_ids, closes_at and an optional tie_rule")
    question = _text(payload.get("question"), "question", 400)
    options = payload.get("options")
    if not isinstance(options, list) or not 2 <= len(options) <= 20:
        raise bad_request("send between 2 and 20 options")
    options = [_text(option, "option", 160) for option in options]
    if len(set(options)) != len(options):
        raise bad_request("options must be distinct")
    eligible = payload.get("eligible_ids")
    if (not isinstance(eligible, list) or not 1 <= len(eligible) <= 2000
            or not all(_positive_id(value) for value in eligible) or len(set(eligible)) != len(eligible)):
        raise bad_request("eligible_ids must contain 1–2000 distinct principal IDs")
    eligible.sort()
    closes_at = payload.get("closes_at")
    if (type(closes_at) not in (int, float) or not 0 < closes_at <= 253402300799
            or not math.isfinite(closes_at)):
        raise bad_request("closes_at must be a Unix timestamp in seconds")
    tie_rule = payload.get("tie_rule", "tie")
    if tie_rule not in ("tie", "first"):
        raise bad_request("tie_rule must be tie or first")
    definition = (question, json.dumps(options), json.dumps(eligible), tie_rule, closes_at)
    existing = conn.execute("SELECT * FROM channel_polls WHERE channel_id=? AND key=?", (channel_id, key)).fetchone()
    if existing is not None:
        _manage(principal, existing)
        if definition != tuple(existing[field] for field in ("question", "options", "eligible", "tie_rule", "closes_at")):
            raise conflict("poll_exists", "this poll key already has a different definition")
        return get_poll(conn, principal, channel_id, key), False
    if closes_at <= time.time():
        raise bad_request("closes_at must be in the future")
    eligible_count = conn.execute("""SELECT COUNT(*) FROM channel_members m JOIN principals p ON p.id=m.principal_id
        WHERE m.channel_id=? AND p.disabled=0 AND p.role IN ('admin','member','guest')
          AND p.id IN (SELECT value FROM json_each(?))""", (channel_id, definition[2])).fetchone()[0]
    if eligible_count != len(eligible):
        raise bad_request("all eligible voters must be active writable channel members")
    conn.execute("""INSERT INTO channel_polls (channel_id, key, creator_id, question, options, eligible, tie_rule, closes_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (channel_id, key, principal.id, *definition))
    body = f"Sealed poll opened.\n\n[Open poll](#poll/{channel_id}/{key})"
    normalized, digest = store.normalize_payload(channel_id, {"body": body})
    message, _ = store.post_message(conn, principal, channel_id, f"#poll:{channel_id}:{key}",
                                    normalized, digest, time.time())
    # Use the existing targeted Activity and notification path without putting voter names in chat.
    conn.execute("""INSERT INTO message_mentions (message_id, principal_id, mentioned_as)
                    SELECT ?, id, COALESCE(display_name, external_id) FROM principals
                    WHERE id IN (SELECT value FROM json_each(?))""", (message["id"], definition[2]))
    return get_poll(conn, principal, channel_id, key), True


def cast_ballot(conn, principal, channel_id, key, payload):
    _channel(conn, principal, channel_id, write=True)
    row = _poll_row(conn, principal, channel_id, key)
    if principal.id not in json.loads(row["eligible"]):
        raise forbidden("you are not eligible to vote in this poll")
    option = payload.get("option_id") if isinstance(payload, dict) and payload.keys() == {"option_id"} else None
    if not _positive_id(option) or option > len(json.loads(row["options"])):
        raise bad_request("send a valid option_id")
    if row["voted"]:
        prior = conn.execute("SELECT option_id FROM channel_poll_ballots WHERE poll_id=? AND principal_id=?",
                             (row["id"], principal.id)).fetchone()[0]
        if prior != option:
            raise conflict("ballot_already_cast", "your ballot is final")
    else:
        if row["ended_at"] is not None:
            raise conflict("poll_closed", "this poll is closed")
        conn.execute("INSERT INTO channel_poll_ballots (poll_id, principal_id, option_id) VALUES (?, ?, ?)",
                     (row["id"], principal.id, option))
    return get_poll(conn, principal, channel_id, key)


def close_poll(conn, principal, channel_id, key):
    _channel(conn, principal, channel_id, write=True)
    row = _poll_row(conn, principal, channel_id, key)
    _manage(principal, row)
    if row["ended_at"] is None:
        conn.execute("UPDATE channel_polls SET closed_at=? WHERE id=?",
                     (min(time.time(), row["closes_at"]), row["id"]))
    return get_poll(conn, principal, channel_id, key)
