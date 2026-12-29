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
    # delivery log: 8 records with prompt, seq, reply id, timestamps
    records = [json.loads(l) for l in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert len(records) == 8
    for rec in records:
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
