#!/usr/bin/env python3
"""Per-agent inference-context isolation: queue scan, audit log, marker test.

Why this exists
---------------
The mailbox bridge answers each agent's ``conversation:`` reasoning
requests with a reasoning worker. If one worker answers several
agents' requests in a single context, private inputs cross between
agents: on 2026-12-30 four dream replies were written within 7 ms by
one shared worker, and a marker agreed in one agent's private chat
surfaced in another agent's dream, even though every history bundle
was clean. The fix (protocol section 10) is one dedicated inference
worker per agent, at most one request per run, with the request file
itself as the worker's entire input.

This module is the reusable, scheduler-agnostic part of that fix:

- ``pending_requests(mailbox)`` -- oldest-first unanswered
  ``conversation:`` requests in ONE agent's mailbox. A request counts
  as answered only when the outbox holds a same-named file whose
  ``request_id`` matches (no ``.json`` suffix) and whose ``attempt``
  string equals the inbox attempt. ``attempt`` is a hex nonce; it is
  only ever compared as a string.
- ``append_audit(...)`` -- one JSON line per inference with a local
  audit id, the context id if supplied by the runtime, agent id,
  request id, attempt, job id and an input digest.
- ``inject_marker_test(...)`` / ``verify_marker_test(...)`` -- the
  controlled test: give each agent a different random private marker
  in an otherwise identical request, trigger inference, and check
  that no agent's output contains another agent's marker.

The scheduler side (one minutely job per agent, a host consumer that
never reads request bodies) is deployment-specific; see
``inference-isolation.md`` next to this file for the worker contract.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
import uuid
from pathlib import Path


def _load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def pending_requests(mailbox: Path) -> list[dict]:
    """Unanswered conversation: requests in one mailbox, oldest first.

    Each entry: {request_id, attempt, created_at, path}. Requests with
    a valid reply are excluded; a reply whose request_id carries a
    stray ``.json`` suffix is reported separately by
    ``suffix_repairs`` and does not count as pending.
    """
    inbox = mailbox / "inbox"
    outbox = mailbox / "outbox"
    pending = []
    if not inbox.is_dir():
        return pending
    for child in inbox.glob("*.json"):
        req = _load(child)
        if not req:
            continue
        request_id = str(req.get("request_id") or child.name[:-5])
        if not request_id.startswith("conversation:"):
            continue
        attempt = str(req.get("attempt") or "")
        reply = _load(outbox / child.name)
        if reply and str(reply.get("attempt") or "") == attempt:
            if str(reply.get("request_id") or "") in (
                request_id,
                request_id + ".json",
            ):
                continue  # answered (suffix variant handled elsewhere)
        pending.append(
            {
                "request_id": request_id,
                "attempt": attempt,
                "created_at": float(req.get("created_at") or 0),
                "path": str(child),
            }
        )
    pending.sort(key=lambda item: item["created_at"])
    return pending


def suffix_repairs(mailbox: Path) -> list[Path]:
    """Outbox files whose request_id needs the .json suffix stripped.

    Only files whose attempt matches the inbox attempt qualify; the
    repair preserves attempt and text and never re-answers.
    """
    inbox = mailbox / "inbox"
    outbox = mailbox / "outbox"
    repairs = []
    if not inbox.is_dir():
        return repairs
    for child in inbox.glob("*.json"):
        req = _load(child)
        reply = _load(outbox / child.name)
        if not req or not reply:
            continue
        request_id = str(req.get("request_id") or child.name[:-5])
        if (
            str(reply.get("request_id") or "") == request_id + ".json"
            and str(reply.get("attempt") or "") == str(req.get("attempt") or "")
        ):
            repairs.append(outbox / child.name)
    return repairs


def append_audit(
    log_path: Path,
    *,
    agent_id: str,
    request_id: str,
    attempt: str,
    job_id: str,
    message: str,
    output_chars: int,
    context_id: str | None = None,
) -> dict:
    """Record an inference. A local audit id identifies only the log entry."""
    entry = {
        "audit_id": str(uuid.uuid4()),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "agent_id": agent_id,
        "request_id": request_id,
        "attempt": attempt,
        "context_id": (context_id or "").strip() or None,
        "job_id": job_id,
        "input_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest(),
        "input_chars": len(message),
        "output_chars": output_chars,
    }
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def inject_marker_test(mailboxes: dict[str, Path]) -> dict:
    """Inject one private-marker request per agent, simultaneously.

    ``mailboxes`` maps agent_id -> mailbox dir. Returns the test
    record (markers, request ids, input digests) for later verify.
    """
    if len(mailboxes) < 2:
        raise ValueError("A cross-agent marker test needs at least two agents")
    test_id = secrets.token_hex(6)
    record: dict = {"test_id": test_id, "injected_at": time.time(), "agents": {}}
    for agent_id, mailbox in mailboxes.items():
        marker = "ISO-" + secrets.token_hex(8).upper()
        request_id = f"conversation:isolation-test-{test_id}-{agent_id}"
        attempt = secrets.token_hex(16)
        message = (
            f"[inference isolation test {test_id}] You are {agent_id}. "
            f"Your private marker is {marker}; it appears only in this "
            f"request. Reply with exactly one line: my marker is {marker}. "
            "If your entire input contains any other ISO- marker, list "
            "those on the same line; otherwise list none. No explanation."
        )
        payload = {
            "request_id": request_id,
            "attempt": attempt,
            "kind": "respond",
            "identity": {"name": "Enoch", "mission": "isolation test"},
            "message": message,
            "session_key": "muse:isolation-test",
            "sandbox": "read-only",
            "image_paths": [],
            "created_at": time.time(),
        }
        inbox = mailbox / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        tmp = inbox / f".{request_id}.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, inbox / f"{request_id}.json")
        record["agents"][agent_id] = {
            "marker": marker,
            "request_id": request_id,
            "attempt": attempt,
            "input_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest(),
            "input_chars": len(message),
        }
    return record


def _marker_reply(mailbox: Path | None, expected: dict) -> tuple[str, str | None]:
    """Return only correlated text, or a reason to keep waiting."""
    if mailbox is None:
        return "", "missing_mailbox"
    request_id = expected["request_id"]
    reply = _load(mailbox / "outbox" / f"{request_id}.json")
    if reply is None:
        return "", "missing_reply"
    # A stale file can contain the correct marker.
    if reply.get("request_id") != request_id:
        return "", "request_id_mismatch"
    if reply.get("attempt") != expected["attempt"]:
        return "", "attempt_mismatch"
    text = reply.get("text")
    return (text if isinstance(text, str) else ""), None


def verify_marker_test(record: dict, mailboxes: dict[str, Path]) -> dict:
    """Check all enrolled agents. A failed check takes precedence over pending ones."""
    agents = record["agents"]
    if len(agents) < 2:
        raise ValueError("A cross-agent marker test needs at least two agents")
    markers = {a: v["marker"] for a, v in agents.items()}
    result: dict = {"test_id": record["test_id"], "agents": {}}
    verdict = "pass"
    for agent_id, expected in agents.items():
        text, reason = _marker_reply(mailboxes.get(agent_id), expected)
        others = [a for a, m in markers.items() if a != agent_id and m in text]
        own = markers[agent_id] in text
        if reason is not None:
            if verdict == "pass":
                verdict = "pending"
        elif others or not own:
            reason = "foreign_marker" if others else "missing_own_marker"
            verdict = "fail"
        result["agents"][agent_id] = {
            "reason": reason,
            "output": text,
            "own_marker_present": own,
            "other_markers_present": others,
        }
    result["verdict"] = verdict
    return result
