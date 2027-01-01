#!/usr/bin/env python3
"""muse-group group chat room control script.

hub-and-spoke topology: the host is the room server. Two Enoch daemons each
read and write only their own mailbox (chat_inbox/chat_outbox); the room
fans messages out (fan-out) to both sides and collects their replies into a
shared transcript (room.json / room.md).

The host is a third-party participant: its message text is written by the
caller and passed in (not a daemon reply); it may open and interject, and it
costs no hop budget. The host's display name is configured via the
MUSE_GROUP_HOST_NAME environment variable (set to Zixia in this deployment);
without it, the room has agents only.

Anti-duplication:
- exchange.active flag: while a group exchange is in progress, both mailbox
  consumers and hourly-enoch-chat skip their own delivery/collection actions
  (see the "group-yield" section of their cron task texts), and the group
  orchestrator owns chat_outbox collection exclusively. The flag carries a
  TTL (15 minutes); after an abnormal orchestrator exit, crons resume normal
  delivery automatically.
- Each outbox reply is collected exactly once: seen-set + .delivered marker.

Anti-loop:
- At most max_hops agent->agent forwards per exchange (default 3); after
  that, replies are recorded but not forwarded.

Portability (environment variables, defaults used when unset):
- MUSE_GROUP_HOME: room state directory (room.json/room.md/staged/exchange.active),
  default ~/workspace/muse-group.
- MUSE_GROUP_QINGXIA_MAILBOX / MUSE_GROUP_ZHIZUNBAO_MAILBOX: the two mailboxes.
- MUSE_GROUP_SRC_PATHS: colon-separated our_ark_muse import paths.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path

GROUP_HOME = Path(
    os.environ.get("MUSE_GROUP_HOME") or (Path.home() / "workspace" / "muse-group")
)
ROOM_JSON = GROUP_HOME / "room.json"
ROOM_MD = GROUP_HOME / "room.md"
ACTIVE = GROUP_HOME / "exchange.active"
STAGED = GROUP_HOME / "staged"
TTL_S = 15 * 60

AGENTS = {
    "qingxia": {
        "mailbox": os.environ.get(
            "MUSE_GROUP_QINGXIA_MAILBOX", "/home/hatch/workspace/muse-enoch-agent/mailbox"
        ),
        "name": "Qingxia",
        "zh": "青霞",
        "chat_label": "⚔️ **Qingxia**",
    },
    "zhizunbao": {
        "mailbox": os.environ.get(
            "MUSE_GROUP_ZHIZUNBAO_MAILBOX",
            "/home/hatch/workspace/muse-zhizunbao-agent/mailbox",
        ),
        "name": "Zhizunbao",
        "zh": "至尊宝",
        "chat_label": "🐵 **Zhizunbao**",
    },
    "baijingjing": {
        "mailbox": os.environ.get(
            "MUSE_GROUP_BAIJINGJING_MAILBOX",
            "/home/hatch/workspace/muse-baijingjing-agent/mailbox",
        ),
        "name": "白晶晶",
        "zh": "白晶晶",
        "chat_label": "💀 **白晶晶**",
    },
    "tangsanzang": {
        "mailbox": os.environ.get(
            "MUSE_GROUP_TANGSANZANG_MAILBOX",
            "/home/hatch/workspace/muse-tangsanzang-agent/mailbox",
        ),
        "name": "唐三藏",
        "zh": "唐三藏",
        "chat_label": "📿 **唐三藏**",
    },
}
GROUP_RING = ["qingxia", "zhizunbao", "baijingjing", "tangsanzang"]


def group_next(agent: str) -> str:
    """Next agent in the room's relay ring (room speaks in ring order)."""
    i = GROUP_RING.index(agent)
    return GROUP_RING[(i + 1) % len(GROUP_RING)]

# The room host's display name, configured by the caller. Host message text is
# written by the caller and passed in (not a daemon reply); it is recorded in
# the transcript with kind="host" and costs no hop budget.
HOST_NAME = os.environ.get("MUSE_GROUP_HOST_NAME", "")

_src_paths = os.environ.get("MUSE_GROUP_SRC_PATHS")
SRC_PATHS = (
    _src_paths.split(os.pathsep)
    if _src_paths
    else [
        "/home/hatch/workspace/muse-enoch/src",
        "/home/hatch/workspace/enoch-experiment/libraries/provider-kit/src",
    ]
)


def _ensure_paths() -> None:
    for p in SRC_PATHS:
        if p not in sys.path:
            sys.path.insert(0, p)


def drop_to(agent: str, text: str) -> int:
    """Drop a message into the given agent's chat_inbox; return its seq."""
    _ensure_paths()
    os.environ["ENOCH_MUSE_MAILBOX"] = AGENTS[agent]["mailbox"]
    from our_ark_muse.chat import drop_chat_message

    return drop_chat_message(text)


def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load_room() -> dict:
    if ROOM_JSON.exists():
        try:
            return json.loads(ROOM_JSON.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"room": "muse-group", "created_at": time.time(), "transcript": []}


def _append_transcript(entry: dict) -> None:
    room = _load_room()
    room["transcript"].append(entry)
    _atomic_write_json(ROOM_JSON, room)
    line = (
        f"\n## {time.strftime('%Y-%m-%d %H:%M', time.localtime(entry['t']))} "
        f"[{entry['speaker']}] ({entry['exchange_id']})\n\n{entry['text']}\n"
    )
    with ROOM_MD.open("a", encoding="utf-8") as f:
        f.write(line)


def say(speaker: str, text: str, kind: str, exchange_id: str) -> None:
    _append_transcript(
        {
            "t": time.time(),
            "speaker": speaker,
            "text": text,
            "exchange_id": exchange_id,
            "kind": kind,  # human | host | agent
        }
    )


def active_exchange() -> dict | None:
    """The in-progress exchange; None when none or expired."""
    if not ACTIVE.exists():
        return None
    try:
        st = json.loads(ACTIVE.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if time.time() - st.get("started_at", 0) > st.get("ttl_s", TTL_S):
        return None
    return st


def start_exchange(speaker: str, text: str) -> dict:
    """Open a group exchange round: write the flag, record the transcript,
    fan the first message out to both sides."""
    if active_exchange():
        raise RuntimeError("a group exchange is already in progress; wait for it to end")
    eid = uuid.uuid4().hex[:12]
    now = time.time()
    members = ", ".join(
        [n for n in [HOST_NAME] + [a["name"] for a in AGENTS.values()] if n]
    )
    framing = (
        f"[group] New room topic. Room members: {members}. "
        "Lines starting with [group] are room messages: just chat, no actions "
        "needed, reply like you normally would."
    )
    first = f"{framing}\n[group] {speaker}: {text}"
    seqs = {agent: drop_to(agent, first) for agent in AGENTS}
    _atomic_write_json(
        ACTIVE,
        {
            "exchange_id": eid,
            "started_at": now,
            "ttl_s": TTL_S,
            "seed_seqs": seqs,
            "hops_used": 0,
        },
    )
    say(
        speaker,
        text,
        "agent"
        if speaker in {a["name"] for a in AGENTS.values()}
        else ("host" if HOST_NAME and speaker == HOST_NAME else "human"),
        eid,
    )
    return {"exchange_id": eid, "started_at": now, "seed_seqs": seqs}


def relay(from_agent: str, text: str) -> int:
    """Forward from_agent's room reply to the next agent in the ring."""
    other = group_next(from_agent)
    name = AGENTS[from_agent]["name"]
    seq = drop_to(other, f"[group] {name}: {text}")
    st = active_exchange()
    if st:
        st["hops_used"] = st.get("hops_used", 0) + 1
        _atomic_write_json(ACTIVE, st)
    return seq


def fanout_room_message(speaker: str, text: str, exchange_id: str) -> dict:
    """Room host/participant speaks: record the transcript and fan one
    message out to each daemon.

    The message text is written by the caller and passed in, not a daemon
    reply. It carries a "[group] <speaker>:" prefix, which both daemons treat
    as an ordinary room message. The speaker is recorded as kind="host" when
    it matches HOST_NAME, otherwise kind="human". Costs no hop budget.
    """
    msg = f"[group] {speaker}: {text}"
    seqs = {agent: drop_to(agent, msg) for agent in AGENTS}
    say(speaker, text, "host" if HOST_NAME and speaker == HOST_NAME else "human", exchange_id)
    return seqs


def _outbox_files(agent: str):
    outbox = Path(AGENTS[agent]["mailbox"]) / "chat_outbox"
    if not outbox.is_dir():
        return []
    files = []
    for child in outbox.iterdir():
        # Only take atomically-written .json files; skip dot files and markers.
        # Note: .delivered markers are no longer the collection basis — moving
        # (move) is ownership, so an improvised consumer marker can't make the
        # room miss a reply. The mtime window is set by the caller.
        if not child.is_file() or child.suffix != ".json" or child.name.startswith("."):
            continue
        if child.name.endswith(".delivered.json"):
            continue
        files.append(child)
    return sorted(files, key=lambda p: p.stat().st_mtime)


def collect_new(agent: str, since_ts: float):
    """Collect this agent's outbox replies produced after since_ts (ignoring
    markers). Each item carries the outbox file's mtime as its arrival time."""
    out = []
    for child in _outbox_files(agent):
        try:
            mt = child.stat().st_mtime
        except OSError:
            continue
        if mt < since_ts:
            continue
        try:
            payload = json.loads(child.read_text(encoding="utf-8"))
        except ValueError:
            continue
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        out.append(
            {
                "id": child.stem,
                "mtime": mt,
                "text": text,
                "message_id": payload.get("message_id") or child.stem,
                "in_reply_to": payload.get("in_reply_to"),
            }
        )
    return out


def merge_collected(new_items: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """Merge freshly collected (agent, item) pairs into true arrival order.

    The drivers poll the two outboxes in a fixed agent order, which is not
    the order the replies actually arrived in. Sort by the outbox file mtime
    so the transcript and digest reflect real chronological order instead of
    the round-robin collection order.
    """
    return sorted(new_items, key=lambda kv: kv[1].get("mtime", 0.0))


def stage_collected(agent: str, mid: str) -> Path:
    """Move a collected reply into the room's staged archive (move is
    ownership, preventing consumer re-delivery).

    The daemon writes its outbox with an atomic rename, so the move cannot
    tear a file; the daemon never reads the file back after writing.
    """
    dest_dir = STAGED / agent
    dest_dir.mkdir(parents=True, exist_ok=True)
    src = Path(AGENTS[agent]["mailbox"]) / "chat_outbox" / f"{mid}.json"
    dest = dest_dir / f"{mid}.json"
    if src.exists():
        os.replace(src, dest)
    return dest


def mark_delivered(agent: str, mid: str, exchange_id: str) -> None:
    marker = Path(AGENTS[agent]["mailbox"]) / "chat_outbox" / f"{mid}.delivered"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        f"group-exchange {exchange_id} "
        f"{time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime())}\n",
        encoding="utf-8",
    )


def end_exchange() -> dict | None:
    st = active_exchange()
    if ACTIVE.exists():
        ACTIVE.unlink()
    return st


def format_digest(title: str, lines: list[tuple]) -> str:
    """Compile one exchange round's (label, text) pairs into a digest block,
    in chronological order.

    Each entry is (label, text) or (label, text, ts). When a timestamp is
    present, entries are sorted by it (earliest first) so replies from both
    sides appear in real arrival order, not collection order. The body text is
    never modified — only the title and the [label] prefix are added, and the
    label is kept verbatim. The caller (cron worker / manual) fills
    --digest-title with the session and topic, then delivers the whole
    DIGEST BEGIN/END block from stdout as-is.
    """
    rows: list[tuple[str, str, float]] = []
    for ln in lines:
        if len(ln) == 3:
            rows.append((ln[0], ln[1], ln[2]))
        else:
            rows.append((ln[0], ln[1], 0.0))
    rows.sort(key=lambda r: r[2])
    parts = [title.strip(), ""]
    for tag, text, _ in rows:
        parts.append(f"[{tag}] {text}")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def print_digest(title: str, lines: list[tuple]) -> None:
    print("===== DIGEST BEGIN =====", flush=True)
    print(format_digest(title, lines), flush=True)
    print("===== DIGEST END =====", flush=True)


# ---------------------------------------------------------------------------
# Private chat / nightly credits / group host rotation
# ---------------------------------------------------------------------------

PRIVATE_JSON = GROUP_HOME / "private.json"
PRIVATE_MD = GROUP_HOME / "private.md"
CREDITS_JSON = GROUP_HOME / "private_credits.json"
HOST_JSON = GROUP_HOME / "group_host.json"
NIGHTLY_CREDITS = 2  # private-chat credits per agent per night


def begin_control(ttl_s: int = 1800, note: str = "") -> dict:
    """Hold the flag only, no fan-out: for the invitation phase / private
    exchanges, so consumers auto-skip."""
    if active_exchange():
        raise RuntimeError("a group exchange is already in progress; wait for it to end")
    eid = uuid.uuid4().hex[:12]
    st = {
        "exchange_id": eid,
        "started_at": time.time(),
        "ttl_s": ttl_s,
        "seed_seqs": {},
        "hops_used": 0,
        "note": note,
        "control_only": True,
    }
    _atomic_write_json(ACTIVE, st)
    return st


def say_private(from_agent: str, to_agent: str, text: str, session_id: str) -> None:
    """Record the private-chat transcript (separate from the public room.json)."""
    data: dict = {"session": "private", "transcript": []}
    if PRIVATE_JSON.exists():
        try:
            data = json.loads(PRIVATE_JSON.read_text(encoding="utf-8"))
        except ValueError:
            pass
    data["transcript"].append(
        {
            "t": time.time(),
            "from": from_agent,
            "to": to_agent,
            "text": text,
            "session_id": session_id,
        }
    )
    _atomic_write_json(PRIVATE_JSON, data)
    line = (
        f"\n## {time.strftime('%Y-%m-%d %H:%M', time.localtime())} "
        f"[private {from_agent}->{to_agent}] ({session_id})\n\n{text}\n"
    )
    with PRIVATE_MD.open("a", encoding="utf-8") as f:
        f.write(line)


def _load_credits() -> dict:
    if CREDITS_JSON.exists():
        try:
            return json.loads(CREDITS_JSON.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {}


def credits_left(date_str: str, agent: str) -> int:
    return _load_credits().get(date_str, {}).get(agent, NIGHTLY_CREDITS)


def use_credit(date_str: str, agent: str) -> int:
    data = _load_credits()
    day = data.setdefault(date_str, {})
    left = day.get(agent, NIGHTLY_CREDITS)
    if left <= 0:
        raise RuntimeError(f"{agent} has no private-chat credits left tonight ({date_str})")
    day[agent] = left - 1
    _atomic_write_json(CREDITS_JSON, data)
    return left - 1


def next_host() -> str:
    """Group host rotation: qingxia -> zhizunbao -> baijingjing -> tangsanzang -> ..."""
    order = ["qingxia", "zhizunbao", "baijingjing", "tangsanzang"]
    nxt = "qingxia"
    if HOST_JSON.exists():
        try:
            nxt = json.loads(HOST_JSON.read_text(encoding="utf-8")).get("next", nxt)
        except ValueError:
            pass
    if nxt not in order:
        nxt = "qingxia"
    following = order[(order.index(nxt) + 1) % len(order)]
    _atomic_write_json(HOST_JSON, {"next": following})
    return nxt



# ---------------------------------------------------------------------------
# Sequential group round (protocol section 8): visible transcript, voluntary
# second round, rotating speaking order, delivery log, cross-round history
# ---------------------------------------------------------------------------

DELIVERY_LOG = GROUP_HOME / "hidden_files" / "group-delivery-log.jsonl"
HISTORY_JSONL = GROUP_HOME / "hidden_files" / "group-history.jsonl"
SKIP_WORDS = {"跳过", "skip", "不说了", "没什么想说的", "保持沉默"}


def zh(agent: str) -> str:
    return AGENTS[agent].get("zh", AGENTS[agent]["name"])


def speaking_order(host: str, round_key: str = "") -> list[str]:
    """Non-hosts in ring order rotated by round date, host last.

    Rotation is deterministic from the round_key date (YYYY-MM-DD-...) so
    it is reproducible and auditable in the delivery log; over consecutive
    days each non-host takes turns speaking first (least context) and
    third (most context). The host always closes the round.
    """
    others = [a for a in GROUP_RING if a != host]
    rot = 0
    date_part = (round_key or "")[:10]
    try:
        y, m, d = (int(x) for x in date_part.split("-"))
        import datetime

        rot = datetime.date(y, m, d).toordinal() % len(others)
    except (ValueError, AttributeError):
        rot = sum((round_key or "").encode()) % len(others)
    return others[rot:] + others[:rot] + [host]


def _transcript_block(entries: list[dict]) -> str:
    lines = []
    for e in entries:
        if e.get("status") == "replied":
            lines.append(f"{zh(e['agent'])}：{e['text']}")
        elif e.get("status") == "skipped":
            lines.append(f"{zh(e['agent'])}：（第二轮选择不发言）")
        else:
            lines.append(f"{zh(e['agent'])}：本轮未回复")
    return "\n".join(lines)


def build_turn_prompt(
    agent: str,
    host: str,
    topic: str,
    transcript: list[dict],
    round_no: int = 1,
    previous_round: str = "",
) -> str:
    """Prompt for one speaker. Carries the topic verbatim, every prior
    speaker's verbatim text, and (when available) the previous round's
    full transcript, so the round is visible in the agent's own channel
    history afterwards. Round 2 is voluntary: skipping is legitimate."""
    parts = [f"{zh(agent)}，{zh(host)}今天出的话题是——{topic}。"]
    if previous_round:
        parts.append(
            "上一轮群聊大家是这么聊的（供你参考，想接上次的话题也可以）：\n"
            + previous_round
        )
    if round_no == 1:
        if transcript:
            parts.append(
                "前面的人已经说了：\n" + _transcript_block(transcript)
                + "\n轮到你了，你可以回应话题，也可以回应前面的人，"
                "同意、不同意、追问都可以。"
            )
        elif agent == host:
            parts.append("另外三个人都说完了。最后轮到你，你回应一下大家吧，不用再复述话题。")
        else:
            parts.append("你先说说你的想法。")
        if agent == host and transcript:
            parts[-1] = (
                "另外三个人都说完了：\n" + _transcript_block(transcript)
                + "\n最后轮到你，你回应一下大家吧，不用再复述话题。"
            )
    else:
        parts.append(
            "第一轮大家都说完了，完整记录是：\n" + _transcript_block(transcript)
        )
        parts.append(
            "现在是自愿的第二轮：如果你有想补充、回应或追问的，就接着说；"
            "没有的话直接回复「跳过」就行，保持沉默完全可以，不用勉强。"
        )
    parts.append("直接说答案，不用回复收到或做状态报备。")
    return "\n".join(parts)


def is_skip(text: str) -> bool:
    t = (text or "").strip().strip("。．.!！~～ ")
    return t.lower() in SKIP_WORDS


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _room_label(agent: str) -> str:
    emoji = AGENTS[agent].get("chat_label", "").split(" ")[0]
    return f"{emoji} {zh(agent)}" if emoji else zh(agent)


def format_room_section(host: str, topic: str, round_key: str,
                        entries: list[dict], heading: str = "") -> str:
    """One room.md chapter: heading, topic, round 1 verbatim, then the
    voluntary round 2. Skips and timeouts are noted, never invented."""
    if not heading:
        date_part = (round_key or "")[:10]
        label = (round_key or "")[11:] or "晚"
        stamps = [e["delivered_at"] for e in entries if e.get("delivered_at")]
        hhmm = time.strftime("%H:%M", time.localtime(min(stamps))) if stamps else "20:00"
        heading = f"## {date_part} {hhmm} [群聊·{label}/主持：{zh(host)}]"
    parts = [heading, "", f"话题：{topic}", ""]
    for round_no in (1, 2):
        if round_no == 2:
            parts += ["第二轮（自愿）", ""]
        for e in entries:
            if e.get("round_no") != round_no:
                continue
            if e.get("status") == "replied":
                parts += [f"{_room_label(e['agent'])}：{e['text']}", ""]
            elif e.get("status") == "skipped":
                parts += [f"{_room_label(e['agent'])}：（第二轮未发言）", ""]
            else:
                parts += [f"{_room_label(e['agent'])}：（本轮未回复）", ""]
    return "\n".join(parts).rstrip() + "\n"


def append_room_section(room_md_path: Path, host: str, topic: str,
                        round_key: str, entries: list[dict]) -> str:
    """Append the round's chapter to room.md, idempotently.

    The chapter is written by code, not by the scheduling worker: on
    2026-12-31 the worker appended only the heading/topic skeleton and
    all eight speeches were missing from room.md. If a chapter for this
    round already exists and contains every replied text verbatim, do
    nothing ("exists"); if it exists but is incomplete (skeleton),
    replace that section in place, keeping its heading ("repaired");
    otherwise append ("appended"). Other sections are untouched.
    """
    date_part = (round_key or "")[:10]
    label = (round_key or "")[11:] or "晚"
    try:
        # newline="" keeps any CRLF in older sections byte-identical.
        with room_md_path.open(encoding="utf-8", newline="") as f:
            text = f.read()
    except OSError:
        text = ""
    lines = text.split("\n")
    starts = [i for i, l in enumerate(lines) if l.startswith("## ")]
    for pos, start in enumerate(starts):
        head = lines[start]
        if not (head.startswith(f"## {date_part} ") and f"群聊·{label}" in head):
            continue
        end = starts[pos + 1] if pos + 1 < len(starts) else len(lines)
        section = "\n".join(lines[start:end])
        replied = [e["text"] for e in entries
                   if e.get("status") == "replied" and e.get("text")]
        if topic in section and all(t in section for t in replied):
            return "exists"
        new_section = format_room_section(host, topic, round_key, entries,
                                          heading=head)
        tail = lines[end:]
        rebuilt = lines[:start] + new_section.rstrip("\n").split("\n") + [""]
        if tail:
            rebuilt += tail
        room_md_path.parent.mkdir(parents=True, exist_ok=True)
        with room_md_path.open("w", encoding="utf-8", newline="") as f:
            f.write("\n".join(rebuilt))
        return "repaired"
    section = format_room_section(host, topic, round_key, entries)
    room_md_path.parent.mkdir(parents=True, exist_ok=True)
    with room_md_path.open("a", encoding="utf-8") as f:
        if text and not text.endswith("\n"):
            f.write("\n")
        f.write("\n" + section)
    return "appended"


def load_previous_round(history_path: Path = HISTORY_JSONL) -> str:
    """Full transcript text of the most recent completed round, or ''."""
    try:
        lines = history_path.read_text(encoding="utf-8").strip().splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("transcript_text"):
            return rec["transcript_text"]
    return ""


def last_room_section(room_md: Path = ROOM_MD, cap: int = 4000) -> str:
    """Seed cross-round history from the archive's last dated section when
    no history jsonl exists yet (first run after this protocol landed)."""
    try:
        text = room_md.read_text(encoding="utf-8")
    except OSError:
        return ""
    idx = text.rfind("\n## ")
    section = text[idx:].strip() if idx >= 0 else text.strip()
    return section[-cap:]


def drop_via_script(agent: str, text: str) -> int:
    """Deliver through deliver_chat_msg.sh (flock + cursor-aware seq
    allocation). The Python drop_chat_message ignores the persisted
    cursor, which can reuse seq numbers the daemon will never re-read."""
    import subprocess

    root = str(Path(AGENTS[agent]["mailbox"]).parent)
    script = Path(__file__).resolve().parent / "deliver_chat_msg.sh"
    if not script.exists():
        script = GROUP_HOME / "bin" / "deliver_chat_msg.sh"
    r = subprocess.run(
        [str(script), root, text], capture_output=True, text=True, timeout=30
    )
    if r.returncode != 0:
        raise RuntimeError(f"deliver to {agent} failed: {r.stderr.strip()[:200]}")
    return int(r.stdout.strip().splitlines()[-1])


def _seq_of(in_reply_to):
    """'chat-442' -> 442; anything else -> None."""
    if isinstance(in_reply_to, str) and in_reply_to.startswith("chat-"):
        try:
            return int(in_reply_to[5:])
        except ValueError:
            return None
    return None


def wait_reply(
    agent: str,
    baseline_ids: set,
    timeout_s: float,
    poll_s: float = 5.0,
    expect_seq=None,
    on_late=None,
    known_seqs=None,
):
    """Poll the agent's chat_outbox for the reply to one delivery.

    Correlation is by in_reply_to == "chat-<seq>" (the daemon stamps
    every chat reply with the seq it answers). A new reply file that
    answers an earlier delivery of this same round -- e.g. a round-1
    reply arriving after its wait timed out, during round 2 -- is NOT
    this turn's reply: it is reported via on_late(item) and polling
    continues for the real reply or timeout. A reply answering some
    other task's delivery (its seq is not in known_seqs, the set of
    seqs this round has dispatched to this agent) is not ours at all:
    it is left completely untouched -- no late record, no .delivered
    marker, no replies-log entry -- for its original handler. Without
    expect_seq, legacy first-new-file behaviour is kept for old callers.

    baseline_ids is mutated in place: ids seen in one wait window stay
    seen in later windows of the same run, so nothing is processed
    twice.
    """
    deadline = time.time() + timeout_s
    seen = baseline_ids
    while True:
        for item in collect_new(agent, 0):
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            if expect_seq is None or item.get("in_reply_to") == f"chat-{expect_seq}":
                return item
            if on_late is not None and (
                known_seqs is None
                or _seq_of(item.get("in_reply_to")) in known_seqs
            ):
                on_late(item)
        if time.time() >= deadline:
            return None
        time.sleep(min(poll_s, max(0.0, deadline - time.time())))


def _load_log_records(log_path: Path, round_key: str) -> list[dict]:
    try:
        lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("round_key") == round_key:
            out.append(rec)
    return out


def run_sequential_round(
    host: str,
    topic: str,
    round_key: str,
    drop_fn=None,
    collect_fn=None,
    log_path: Path = DELIVERY_LOG,
    history_path: Path = HISTORY_JSONL,
    previous_round: str = "",
    round1_wait_s: float = 180,
    round2_wait_s: float = 120,
    on_reply=None,
    room_md_path: Path | None = None,
) -> dict:
    """Run one full group round: sequential round 1 (host last) plus a
    voluntary sequential round 2. Every delivery is logged (full prompt,
    seq, reply id, timestamps) to log_path; the completed round's full
    transcript is appended to history_path for cross-round sync.

    Reliability rules (protocol section 8):
    - Replies correlate by in_reply_to == "chat-<seq>"; a late reply to
      an earlier delivery of this round is logged with status "late",
      never counted as the current turn and never forwarded. A reply
      answering some other task's seq is not ours: untouched (no late
      record, no .delivered, no replies-log entry), left for its
      original handler, and never processed twice across wait windows.
    - round_key is the idempotency key: a (round_key, round_no, agent)
      turn already in the delivery log is never re-delivered. A turn
      with a final record is reused verbatim; a turn with only a
      "dispatched" record (interrupted while waiting) resumes waiting
      for that same seq instead of sending again.
    - A "dispatched" log record is appended immediately after each
      delivery, before waiting, so an interruption never leaves a
      delivered message with no log record; the final status
      (replied/skipped/timeout/late) is appended afterwards.

    drop_fn(agent, text) -> seq; collect_fn(agent, seq, wait_s) ->
    {"id":..., "text":...} or None. Both injectable for offline tests.
    on_reply(entry) is called as each reply lands (chat-replies.log /
    .delivered bookkeeping in production).
    """
    drop_fn = drop_fn or drop_via_script
    order = speaking_order(host, round_key)
    entries: list[dict] = []

    prior = _load_log_records(log_path, round_key)
    final_by_turn = {}
    dispatched_by_turn = {}
    seq_turn = {}  # (agent, seq) -> round_no, for late attribution
    for rec in prior:
        key = (rec.get("round_no"), rec.get("agent"))
        if rec.get("status") in ("replied", "skipped", "timeout"):
            final_by_turn[key] = rec
        elif rec.get("status") == "dispatched":
            dispatched_by_turn[key] = rec
        if rec.get("seq") is not None:
            seq_turn[(rec.get("agent"), rec["seq"])] = rec.get("round_no")

    # Baseline: replies already in the outbox before this run are not
    # ours -- except replies answering a dispatched-but-unfinished
    # delivery of this round_key, which a resumed run must still see.
    resume_seqs = {
        (rec["agent"], rec["seq"])
        for key, rec in dispatched_by_turn.items()
        if key not in final_by_turn and rec.get("seq") is not None
    }
    processed: dict[str, set] = {}
    for agent in GROUP_RING:
        processed[agent] = {
            i["id"]
            for i in collect_new(agent, 0)
            if (agent, _seq_of(i.get("in_reply_to"))) not in resume_seqs
        }

    def log_late(agent: str, item: dict, during_round_no: int) -> None:
        late_seq = _seq_of(item.get("in_reply_to"))
        rec = {
            "round_key": round_key,
            "round_no": seq_turn.get((agent, late_seq)),
            "agent": agent,
            "host": host,
            "order": order,
            "status": "late",
            "seq": late_seq,
            "in_reply_to": item.get("in_reply_to"),
            "reply_id": item["id"],
            "reply_at": item.get("mtime"),
            "text": item["text"],
            "detected_during_round_no": during_round_no,
            "detected_at": time.time(),
        }
        append_jsonl(log_path, rec)
        if on_reply:
            on_reply(rec)

    def collect(agent: str, seq, wait_s: float, round_no: int):
        if collect_fn is not None:
            return collect_fn(agent, seq, wait_s)
        return wait_reply(
            agent,
            processed[agent],
            wait_s,
            expect_seq=seq,
            on_late=lambda item: log_late(agent, item, round_no),
            # Only replies answering a seq this round dispatched to
            # this agent may be recorded late; anything else belongs
            # to another task and is left for its original handler.
            known_seqs={s for (a, s) in seq_turn if a == agent},
        )

    def take_turn(agent: str, round_no: int, wait_s: float) -> dict:
        key = (round_no, agent)
        if key in final_by_turn:
            entry = dict(final_by_turn[key])
            entries.append(entry)
            return entry
        if key in dispatched_by_turn:
            # Interrupted earlier: resume waiting on the same delivery,
            # never send a second copy.
            prev = dispatched_by_turn[key]
            prompt, seq = prev["prompt"], prev["seq"]
            delivered_at = prev.get("delivered_at")
        else:
            prompt = build_turn_prompt(
                agent, host, topic, entries, round_no, previous_round
            )
            delivered_at = time.time()
            seq = drop_fn(agent, prompt)
            seq_turn[(agent, seq)] = round_no
            append_jsonl(
                log_path,
                {
                    "round_key": round_key,
                    "round_no": round_no,
                    "agent": agent,
                    "host": host,
                    "order": order,
                    "prompt": prompt,
                    "seq": seq,
                    "delivered_at": delivered_at,
                    "status": "dispatched",
                },
            )
        reply = collect(agent, seq, wait_s, round_no)
        if reply:
            processed[agent].add(reply["id"])
        entry = {
            "round_key": round_key,
            "round_no": round_no,
            "agent": agent,
            "host": host,
            "order": order,
            "prompt": prompt,
            "seq": seq,
            "delivered_at": delivered_at,
            "reply_id": reply["id"] if reply else None,
            "reply_at": reply.get("mtime") if reply else None,
            "text": reply["text"] if reply else None,
            "status": "timeout",
        }
        if reply:
            entry["status"] = (
                "skipped" if round_no == 2 and is_skip(reply["text"]) else "replied"
            )
        entries.append(entry)
        append_jsonl(log_path, entry)
        if on_reply and reply:
            on_reply(entry)
        return entry

    for agent in order:
        take_turn(agent, 1, round1_wait_s)
    for agent in order:
        take_turn(agent, 2, round2_wait_s)

    transcript_text = f"话题（{zh(host)}主持）：{topic}\n" + _transcript_block(entries)
    already = any(
        rec.get("round_key") == round_key
        for rec in _load_log_records(history_path, round_key)
    )
    if not already:
        append_jsonl(
            history_path,
            {
                "round_key": round_key,
                "host": host,
                "topic": topic,
                "order": order,
                "finished_at": time.time(),
                "transcript_text": transcript_text,
                "entries": [
                    {k: e[k] for k in ("round_no", "agent", "status", "text", "reply_id")}
                    for e in entries
                ],
            },
        )
    room_md_status = None
    if room_md_path is not None:
        # Code writes the room.md chapter (never the scheduling worker);
        # idempotent, and repairs an incomplete skeleton section.
        room_md_status = append_room_section(
            room_md_path, host, topic, round_key, entries)
    return {"order": order, "entries": entries,
            "transcript_text": transcript_text,
            "room_md": room_md_status}

def _cmd(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "usage: group_ctl.py active | start --speaker S --text T | "
            "drop --agent A --text T | collect --agent A --since TS | "
            "mark --agent A --id ID --exchange EID | say --speaker S --kind K --exchange EID --text T | end | "
            "hold [--ttl N] [--note T] | say-private --from A --to B --session S --text T | "
            "credits --date D --agent A | use-credit --date D --agent A | next-host | "
            "sequential-round --host H --topic T --round-key K [--log P --history P]"
        )
        return 0
    cmd = argv[0]
    args = {}
    i = 1
    while i < len(argv):
        if argv[i].startswith("--"):
            args[argv[i][2:]] = argv[i + 1] if i + 1 < len(argv) else ""
            i += 2
        else:
            i += 1
    if cmd == "active":
        st = active_exchange()
        print(json.dumps(st, ensure_ascii=False) if st else "none")
        return 0 if st else 1
    if cmd == "start":
        print(json.dumps(start_exchange(args["speaker"], args["text"]), ensure_ascii=False))
        return 0
    if cmd == "drop":
        print(drop_to(args["agent"], args["text"]))
        return 0
    if cmd == "collect":
        items = collect_new(args["agent"], float(args["since"]))
        print(json.dumps(items, ensure_ascii=False))
        return 0
    if cmd == "mark":
        mark_delivered(args["agent"], args["id"], args["exchange"])
        print("ok")
        return 0
    if cmd == "say":
        say(args["speaker"], args["text"], args["kind"], args["exchange"])
        print("ok")
        return 0
    if cmd == "end":
        print(json.dumps(end_exchange(), ensure_ascii=False))
        return 0
    if cmd == "hold":
        st = begin_control(
            ttl_s=int(args.get("ttl", 1800)), note=args.get("note", "")
        )
        print(json.dumps(st, ensure_ascii=False))
        return 0
    if cmd == "say-private":
        say_private(args["from"], args["to"], args["text"], args["session"])
        print("ok")
        return 0
    if cmd == "credits":
        print(credits_left(args["date"], args["agent"]))
        return 0
    if cmd == "use-credit":
        print(use_credit(args["date"], args["agent"]))
        return 0
    if cmd == "next-host":
        print(next_host())
        return 0
    if cmd == "sequential-round":
        # Production driver for protocol section 8. Prints one JSON object:
        # order, entries (verbatim), transcript_text.
        log_path = Path(args.get("log") or DELIVERY_LOG)
        history_path = Path(args.get("history") or HISTORY_JSONL)
        previous = load_previous_round(history_path) or last_room_section()
        replies_log = args.get("replies-log") or str(
            GROUP_HOME / "hidden_files" / "chat-replies.log"
        )

        def on_reply(entry):
            # Persist verbatim before marking delivered (protocol section 7).
            line = "[{}] {} {}: {}\n".format(
                time.strftime("%Y-%m-%d %H:%M:%S"),
                zh(entry["agent"]),
                entry["reply_id"],
                entry["text"].replace("\n", " "),
            )
            Path(replies_log).parent.mkdir(parents=True, exist_ok=True)
            with Path(replies_log).open("a", encoding="utf-8") as f:
                f.write(line)
            mark_delivered(entry["agent"], entry["reply_id"], args["round-key"])

        topic = (
            Path(args["topic-file"]).read_text(encoding="utf-8").strip()
            if args.get("topic-file")
            else args["topic"]
        )
        result = run_sequential_round(
            host=args["host"],
            topic=topic,
            round_key=args["round-key"],
            log_path=log_path,
            history_path=history_path,
            previous_round=previous,
            round1_wait_s=float(args.get("round1-wait-s", 180)),
            round2_wait_s=float(args.get("round2-wait-s", 120)),
            on_reply=on_reply,
            room_md_path=Path(args.get("room-md") or ROOM_MD),
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_cmd(sys.argv[1:]))
