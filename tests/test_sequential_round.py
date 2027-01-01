"""Offline tests for protocol section 8 sequential group rounds.

Proves with temporary mailboxes (no daemon, no network): later speakers
receive every prior speaker's verbatim text, round 2 is voluntary with
legitimate skips, speaking order rotates by date with host last, every
delivery is logged with prompt/seq/reply id/timestamps, and the completed
round's transcript is synced to history for the next round's prompts.
"""

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "group"))
import group_ctl as gc  # noqa: E402

REPLIES = {
    "qingxia": "青霞的话：一字不改，带标点！",
    "zhizunbao": "至尊宝反驳青霞——原话在此。",
    "baijingjing": "白晶晶支持至尊宝。",
    "tangsanzang": "唐三藏收尾。",
}


@pytest.fixture()
def mailboxes(tmp_path, monkeypatch):
    for agent in gc.GROUP_RING:
        mb = tmp_path / agent / "mailbox"
        (mb / "chat_inbox").mkdir(parents=True)
        (mb / "chat_outbox").mkdir(parents=True)
        monkeypatch.setitem(
            gc.AGENTS, agent, {**gc.AGENTS[agent], "mailbox": str(mb)}
        )
    return tmp_path


def test_order_rotates_host_last():
    orders = {
        tuple(gc.speaking_order("tangsanzang", f"2026-12-{d:02d}-晚"))
        for d in (28, 29, 30)
    }
    assert len(orders) == 3  # three distinct rotations over three days
    for order in orders:
        assert order[-1] == "tangsanzang"
        assert set(order) == set(gc.GROUP_RING)


def test_sequential_round_verbatim_visibility_and_skip(mailboxes, tmp_path):
    prompts = {}

    def drop(agent, text):
        prompts.setdefault(agent, []).append(text)
        return len(prompts[agent])

    def collect(agent, seq, wait_s):
        # round 2: baijingjing skips, everyone else adds a line
        if seq == 2:
            if agent == "baijingjing":
                return {"id": f"{agent}-r2", "text": "跳过", "mtime": time.time()}
            return {
                "id": f"{agent}-r2",
                "text": f"{gc.zh(agent)}第二轮补充。",
                "mtime": time.time(),
            }
        return {"id": f"{agent}-r1", "text": REPLIES[agent], "mtime": time.time()}

    result = gc.run_sequential_round(
        host="tangsanzang",
        topic="话题原文？",
        round_key="2026-12-28-晚",
        drop_fn=drop,
        collect_fn=collect,
        log_path=tmp_path / "log.jsonl",
        history_path=tmp_path / "history.jsonl",
        previous_round="上一轮完整记录：青霞说过灯。",
    )
    order = result["order"]
    # first speaker: topic + previous round, no current-round prior text
    first_prompt = prompts[order[0]][0]
    assert "话题原文？" in first_prompt
    assert "上一轮完整记录：青霞说过灯。" in first_prompt
    # every later round-1 speaker sees all prior speakers verbatim
    for i, agent in enumerate(order):
        prompt = prompts[agent][0]
        for prior in order[:i]:
            assert REPLIES[prior] in prompt, (agent, prior)
    # round 2: everyone sees the full round-1 transcript; skip is legitimate
    for agent in order:
        prompt2 = prompts[agent][1]
        for other in order:
            assert REPLIES[other] in prompt2
        assert "跳过" in prompt2 and "保持沉默完全可以" in prompt2
    statuses = {(e["agent"], e["round_no"]): e["status"] for e in result["entries"]}
    assert statuses[("baijingjing", 2)] == "skipped"
    assert all(s == "replied" for (a, r), s in statuses.items() if r == 1)
    # delivery log: a dispatched record at delivery time plus a final
    # record per turn (8 + 8), each with prompt/seq/timestamps
    records = [json.loads(l) for l in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert len(records) == 16
    dispatched = [r for r in records if r["status"] == "dispatched"]
    finals = [r for r in records if r["status"] != "dispatched"]
    assert len(dispatched) == 8 and len(finals) == 8
    for rec in dispatched:
        assert rec["prompt"] and rec["seq"] and rec["delivered_at"]
    for rec in finals:
        assert rec["prompt"] and rec["seq"] and rec["reply_id"]
        assert rec["delivered_at"] and rec["reply_at"]
    # history sync: next round can load this round's full transcript
    prev = gc.load_previous_round(tmp_path / "history.jsonl")
    for agent in order:
        assert REPLIES[agent] in prev


def test_timeout_recorded_not_fatal(mailboxes, tmp_path):
    result = gc.run_sequential_round(
        host="qingxia",
        topic="t",
        round_key="2026-12-28-晚",
        drop_fn=lambda a, t: 1,
        collect_fn=lambda a, s, w: None,
        log_path=tmp_path / "log.jsonl",
        history_path=tmp_path / "history.jsonl",
    )
    assert all(e["status"] == "timeout" for e in result["entries"])
    assert "本轮未回复" in result["transcript_text"]


def test_real_mailbox_roundtrip(mailboxes, tmp_path):
    """End-to-end offline: real deliver_chat_msg.sh drops into temp
    chat_inbox dirs; responder threads write chat_outbox replies."""
    stop = threading.Event()

    def responder(agent):
        inbox = Path(gc.AGENTS[agent]["mailbox"]) / "chat_inbox"
        outbox = Path(gc.AGENTS[agent]["mailbox"]) / "chat_outbox"
        seen = set()
        while not stop.is_set():
            for f in sorted(inbox.glob("[0-9]*.json")):
                if f.name in seen:
                    continue
                seen.add(f.name)
                payload = json.loads(f.read_text(encoding="utf-8"))
                seq = payload["seq"]
                text = "跳过" if "第二轮" in payload["text"] else REPLIES[agent]
                (outbox / f"reply-{agent}-{seq}.json").write_text(
                    json.dumps(
                        {"id": f"reply-{agent}-{seq}", "text": text,
                         "in_reply_to": f"chat-{seq}"},
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            time.sleep(0.05)

    threads = [
        threading.Thread(target=responder, args=(a,), daemon=True)
        for a in gc.GROUP_RING
    ]
    for t in threads:
        t.start()
    try:
        result = gc.run_sequential_round(
            host="baijingjing",
            topic="离线话题",
            round_key="2026-12-28-晚",
            log_path=tmp_path / "log.jsonl",
            history_path=tmp_path / "history.jsonl",
            round1_wait_s=10,
            round2_wait_s=10,
        )
    finally:
        stop.set()
    r1 = [e for e in result["entries"] if e["round_no"] == 1]
    assert all(e["status"] == "replied" for e in r1)
    # verbatim visibility through real inbox files
    for i, entry in enumerate(r1):
        for prior in r1[:i]:
            assert REPLIES[prior["agent"]] in entry["prompt"]
    assert all(
        e["status"] == "skipped"
        for e in result["entries"] if e["round_no"] == 2
    )


def test_late_round1_reply_not_counted_as_round2(mailboxes, tmp_path):
    """A round-1 reply arriving during round 2 (in_reply_to points at
    the round-1 seq) must be logged late, never counted as the
    voluntary round-2 speech and never forwarded to others."""
    target = "zhizunbao"
    stop = threading.Event()

    def responder(agent):
        inbox = Path(gc.AGENTS[agent]["mailbox"]) / "chat_inbox"
        outbox = Path(gc.AGENTS[agent]["mailbox"]) / "chat_outbox"
        seen, seqs = set(), []
        while not stop.is_set():
            for f in sorted(inbox.glob("[0-9]*.json")):
                if f.name in seen:
                    continue
                seen.add(f.name)
                payload = json.loads(f.read_text(encoding="utf-8"))
                seqs.append(payload["seq"])
                if agent == target and len(seqs) == 1:
                    continue  # round 1: stay silent past the timeout
                if agent == target and len(seqs) == 2:
                    # late round-1 reply lands first, then the real one
                    (outbox / "late-r1.json").write_text(json.dumps(
                        {"text": "迟到的第一轮发言", "in_reply_to": f"chat-{seqs[0]}"},
                        ensure_ascii=False), encoding="utf-8")
                    time.sleep(0.3)
                    (outbox / "real-r2.json").write_text(json.dumps(
                        {"text": "第二轮真回复", "in_reply_to": f"chat-{seqs[1]}"},
                        ensure_ascii=False), encoding="utf-8")
                    continue
                text = "跳过" if "第二轮" in payload["text"] else REPLIES[agent]
                (outbox / f"reply-{agent}-{payload['seq']}.json").write_text(
                    json.dumps({"text": text,
                                "in_reply_to": f"chat-{payload['seq']}"},
                               ensure_ascii=False), encoding="utf-8")
            time.sleep(0.05)

    threads = [threading.Thread(target=responder, args=(a,), daemon=True)
               for a in gc.GROUP_RING]
    for t in threads:
        t.start()
    try:
        result = gc.run_sequential_round(
            host="tangsanzang", topic="迟到测试", round_key="2026-12-28-晚",
            log_path=tmp_path / "log.jsonl",
            history_path=tmp_path / "history.jsonl",
            round1_wait_s=1.5, round2_wait_s=5,
        )
    finally:
        stop.set()
    by = {(e["agent"], e["round_no"]): e for e in result["entries"]}
    assert by[(target, 1)]["status"] == "timeout"
    assert by[(target, 2)]["status"] == "replied"
    assert by[(target, 2)]["text"] == "第二轮真回复"
    assert "迟到的第一轮发言" not in result["transcript_text"]
    for e in result["entries"]:
        assert "迟到的第一轮发言" not in e["prompt"]
    records = [json.loads(l) for l in (tmp_path / "log.jsonl").read_text().splitlines()]
    late = [r for r in records if r["status"] == "late"]
    assert len(late) == 1
    assert late[0]["agent"] == target and late[0]["round_no"] == 1
    assert late[0]["detected_during_round_no"] == 2
    assert late[0]["text"] == "迟到的第一轮发言"


def test_same_round_key_rerun_no_redelivery(mailboxes, tmp_path):
    drops = []

    def drop(agent, text):
        drops.append(agent)
        return len(drops)

    def collect(agent, seq, wait_s):
        return {"id": f"{agent}-{seq}", "text": REPLIES[agent], "mtime": time.time()}

    kw = dict(host="qingxia", topic="t", round_key="2026-12-28-晚",
              drop_fn=drop, collect_fn=collect,
              log_path=tmp_path / "log.jsonl",
              history_path=tmp_path / "history.jsonl")
    first = gc.run_sequential_round(**kw)
    assert len(drops) == 8
    second = gc.run_sequential_round(**kw)
    assert len(drops) == 8  # nothing re-delivered
    assert [e["text"] for e in second["entries"]] == \
        [e["text"] for e in first["entries"]]
    hist = (tmp_path / "history.jsonl").read_text().strip().splitlines()
    assert len(hist) == 1  # history not duplicated either


def test_interrupt_leaves_dispatched_and_resume_no_redrop(mailboxes, tmp_path):
    drops = []

    def drop(agent, text):
        drops.append((agent, text))
        return len(drops)

    def boom(agent, seq, wait_s):
        raise KeyboardInterrupt

    kw = dict(host="qingxia", topic="t", round_key="2026-12-28-晚",
              drop_fn=drop, log_path=tmp_path / "log.jsonl",
              history_path=tmp_path / "history.jsonl")
    with pytest.raises(KeyboardInterrupt):
        gc.run_sequential_round(collect_fn=boom, **kw)
    records = [json.loads(l) for l in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert len(records) == 1 and records[0]["status"] == "dispatched"
    assert records[0]["prompt"] and records[0]["seq"]
    first_agent = drops[0][0]

    def collect(agent, seq, wait_s):
        return {"id": f"{agent}-{seq}", "text": REPLIES[agent], "mtime": time.time()}

    result = gc.run_sequential_round(collect_fn=collect, **kw)
    # the interrupted turn resumed on its original seq: 7 new drops only
    assert len(drops) == 8
    assert [a for a, _ in drops].count(first_agent) == 2  # r1 once + r2 once
    assert all(e["status"] == "replied" for e in result["entries"])


def test_unrelated_reply_untouched_not_late(mailboxes, tmp_path):
    """A reply belonging to another task (in_reply_to seq this round
    never dispatched) must be left completely alone: no late record,
    no on_reply bookkeeping (.delivered / chat-replies.log in
    production), however many wait windows see it; the real replies
    still collect normally."""
    target = "zhizunbao"
    stop = threading.Event()
    handled = []

    def responder(agent):
        inbox = Path(gc.AGENTS[agent]["mailbox"]) / "chat_inbox"
        outbox = Path(gc.AGENTS[agent]["mailbox"]) / "chat_outbox"
        seen = set()
        while not stop.is_set():
            for f in sorted(inbox.glob("[0-9]*.json")):
                if f.name in seen:
                    continue
                seen.add(f.name)
                payload = json.loads(f.read_text(encoding="utf-8"))
                if agent == target and not (outbox / "unrelated.json").exists():
                    # Another task's reply lands during our wait window.
                    (outbox / "unrelated.json").write_text(json.dumps(
                        {"text": "无关任务的回复",
                         "in_reply_to": "chat-99999"},
                        ensure_ascii=False), encoding="utf-8")
                    time.sleep(0.3)
                text = "跳过" if "第二轮" in payload["text"] else REPLIES[agent]
                (outbox / f"reply-{agent}-{payload['seq']}.json").write_text(
                    json.dumps({"text": text,
                                "in_reply_to": f"chat-{payload['seq']}"},
                               ensure_ascii=False), encoding="utf-8")
            time.sleep(0.05)

    threads = [threading.Thread(target=responder, args=(a,), daemon=True)
               for a in gc.GROUP_RING]
    for t in threads:
        t.start()
    try:
        result = gc.run_sequential_round(
            host="tangsanzang", topic="无关回复测试", round_key="2026-12-28-晚",
            log_path=tmp_path / "log.jsonl",
            history_path=tmp_path / "history.jsonl",
            round1_wait_s=5, round2_wait_s=5,
            on_reply=lambda e: handled.append(e),
        )
    finally:
        stop.set()
    by = {(e["agent"], e["round_no"]): e for e in result["entries"]}
    assert by[(target, 1)]["text"] == REPLIES[target]
    assert "无关任务的回复" not in result["transcript_text"]
    records = [json.loads(l) for l in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert [r for r in records if r["status"] == "late"] == []
    assert all("无关任务的回复" not in (r.get("text") or "") for r in records)
    # on_reply is what writes chat-replies.log and .delivered in
    # production: the unrelated reply must never reach it, once or twice.
    assert all(e.get("text") != "无关任务的回复" for e in handled)
    outbox = Path(gc.AGENTS[target]["mailbox"]) / "chat_outbox"
    assert not list(outbox.glob("unrelated*.delivered*"))


def _room_entries():
    return [
        {"round_no": 1, "agent": "zhizunbao", "status": "replied",
         "text": "第一轮至尊宝原话。", "delivered_at": 1798776000},
        {"round_no": 1, "agent": "baijingjing", "status": "timeout",
         "text": None, "delivered_at": 1798776100},
        {"round_no": 2, "agent": "zhizunbao", "status": "replied",
         "text": "第二轮补充原话。", "delivered_at": 1798776200},
        {"round_no": 2, "agent": "baijingjing", "status": "skipped",
         "text": "跳过", "delivered_at": 1798776300},
    ]


def test_append_room_section_writes_full_chapter(tmp_path):
    room = tmp_path / "room.md"
    room.write_text("# 群聊记录\n", encoding="utf-8")
    status = gc.append_room_section(
        room, "baijingjing", "今晚聊放下", "2026-12-31-晚", _room_entries())
    assert status == "appended"
    text = room.read_text(encoding="utf-8")
    assert "## 2026-12-31" in text and "主持：白晶晶" in text
    assert "话题：今晚聊放下" in text
    assert "第一轮至尊宝原话。" in text
    assert "第二轮（自愿）" in text and "第二轮补充原话。" in text
    assert "（本轮未回复）" in text and "（第二轮未发言）" in text
    # Idempotent: second call changes nothing.
    assert gc.append_room_section(
        room, "baijingjing", "今晚聊放下", "2026-12-31-晚",
        _room_entries()) == "exists"
    assert room.read_text(encoding="utf-8") == text


def test_append_room_section_repairs_skeleton(tmp_path):
    # 2026-12-31 regression: worker appended heading + topic + round-2
    # marker only; all speeches missing. Code must repair in place.
    room = tmp_path / "room.md"
    room.write_text(
        "## 2026-12-30 20:00 [群聊·晚/主持：至尊宝]\n\n话题：昨晚的话题\n\n"
        "🐵 至尊宝：昨晚原话。\n\n"
        "## 2026-12-31 20:00 [群聊·晚/主持：白晶晶]\n\n"
        "话题：今晚聊放下\n\n第二轮（自愿）\n",
        encoding="utf-8")
    status = gc.append_room_section(
        room, "baijingjing", "今晚聊放下", "2026-12-31-晚", _room_entries())
    assert status == "repaired"
    text = room.read_text(encoding="utf-8")
    assert "昨晚原话。" in text  # earlier section untouched
    assert text.count("## 2026-12-31") == 1
    assert "## 2026-12-31 20:00 [群聊·晚/主持：白晶晶]" in text
    assert "第一轮至尊宝原话。" in text and "第二轮补充原话。" in text
