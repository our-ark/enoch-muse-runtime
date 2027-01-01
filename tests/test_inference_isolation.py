import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "group"))
from inference_isolation import (  # noqa: E402
    append_audit,
    inject_marker_test,
    pending_requests,
    suffix_repairs,
    verify_marker_test,
)


def write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


class InferenceIsolationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mailboxes = {
            a: self.root / a / "mailbox" for a in ("alpha", "beta")
        }
        for mb in self.mailboxes.values():
            (mb / "inbox").mkdir(parents=True)
            (mb / "outbox").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pending_oldest_first_and_answered_excluded(self):
        mb = self.mailboxes["alpha"]
        write(mb / "inbox/conversation:b.json",
              {"request_id": "conversation:b", "attempt": "aa", "created_at": 2})
        write(mb / "inbox/conversation:a.json",
              {"request_id": "conversation:a", "attempt": "bb", "created_at": 1})
        write(mb / "inbox/conversation:done.json",
              {"request_id": "conversation:done", "attempt": "cc", "created_at": 0})
        write(mb / "outbox/conversation:done.json",
              {"request_id": "conversation:done", "attempt": "cc", "text": "ok"})
        write(mb / "inbox/task:selfcheck.json",
              {"request_id": "task:selfcheck", "attempt": "dd", "created_at": 0})
        pending = pending_requests(mb)
        self.assertEqual([p["request_id"] for p in pending],
                         ["conversation:a", "conversation:b"])

    def test_attempt_mismatch_is_pending_again(self):
        mb = self.mailboxes["alpha"]
        write(mb / "inbox/conversation:x.json",
              {"request_id": "conversation:x", "attempt": "new", "created_at": 1})
        write(mb / "outbox/conversation:x.json",
              {"request_id": "conversation:x", "attempt": "old", "text": "stale"})
        self.assertEqual(len(pending_requests(mb)), 1)

    def test_suffix_repair_detection(self):
        mb = self.mailboxes["alpha"]
        write(mb / "inbox/conversation:y.json",
              {"request_id": "conversation:y", "attempt": "ee", "created_at": 1})
        write(mb / "outbox/conversation:y.json",
              {"request_id": "conversation:y.json", "attempt": "ee", "text": "ok"})
        self.assertEqual(pending_requests(mb), [])
        self.assertEqual(len(suffix_repairs(mb)), 1)

    def test_audit_line(self):
        log = self.root / "audit.jsonl"
        entry = append_audit(log, agent_id="alpha",
                             request_id="conversation:a", attempt="bb",
                             job_id="job-alpha", message="hello",
                             output_chars=3)
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        saved = json.loads(lines[0])
        self.assertIsNone(saved["context_id"])
        self.assertTrue(saved["audit_id"])
        self.assertEqual(saved, entry)
        self.assertEqual(saved["input_chars"], 5)
        self.assertEqual(len(saved["input_sha256"]), 64)

    def test_audit_keeps_supplied_context_id(self):
        entry = append_audit(self.root / "audit.jsonl", agent_id="alpha",
                             request_id="conversation:a", attempt="bb",
                             job_id="job-alpha", message="hello",
                             output_chars=3, context_id="runtime-session")
        self.assertEqual(entry["context_id"], "runtime-session")
        self.assertNotEqual(entry["audit_id"], entry["context_id"])

    def reply(self, record, agent_id, **overrides):
        agent = record["agents"][agent_id]
        req = agent["request_id"]
        path = self.mailboxes[agent_id] / "outbox" / f"{req}.json"
        write(path, {"request_id": req, "attempt": agent["attempt"],
                     "text": "my marker is " + agent["marker"], **overrides})

    def test_marker_test_pass_and_fail(self):
        record = inject_marker_test(self.mailboxes)
        for agent_id in self.mailboxes:
            self.reply(record, agent_id)
        self.assertEqual(verify_marker_test(record, self.mailboxes)["verdict"],
                         "pass")
        # Leak: beta's output now also carries alpha's marker.
        markers = [agent["marker"] for agent in record["agents"].values()]
        self.reply(record, "beta", text=" ".join(markers))
        result = verify_marker_test(record, self.mailboxes)
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["agents"]["beta"]["other_markers_present"],
                         ["alpha"])

    def test_mismatched_replies_do_not_count(self):
        record = inject_marker_test(self.mailboxes)
        self.reply(record, "alpha")
        for key in ("attempt", "request_id"):
            with self.subTest(key=key):
                self.reply(record, "beta", **{key: "stale"})
                result = verify_marker_test(record, self.mailboxes)
                self.assertEqual(result["verdict"], "pending")
                self.assertEqual(result["agents"]["beta"]["reason"], key + "_mismatch")
                self.assertEqual(result["agents"]["beta"]["output"], "")
        self.reply(record, "beta")
        self.assertEqual(verify_marker_test(record, self.mailboxes)["verdict"], "pass")

    def test_incomplete_mailbox_set_cannot_pass(self):
        record = inject_marker_test(self.mailboxes)
        self.reply(record, "alpha")
        for subset in ({}, {"alpha": self.mailboxes["alpha"]}):
            result = verify_marker_test(record, subset)
            self.assertEqual(result["verdict"], "pending")
            self.assertEqual(result["agents"]["beta"]["reason"], "missing_mailbox")

    def test_leak_takes_precedence_over_missing_reply(self):
        record = inject_marker_test(self.mailboxes)
        self.reply(record, "alpha", text=record["agents"]["beta"]["marker"])
        reversed_record = dict(record, agents=dict(reversed(list(record["agents"].items()))))
        reversed_boxes = dict(reversed(list(self.mailboxes.items())))
        for batch, boxes in ((record, self.mailboxes), (reversed_record, reversed_boxes)):
            result = verify_marker_test(batch, boxes)
            self.assertEqual(result["verdict"], "fail")
            self.assertEqual(result["agents"]["beta"]["reason"], "missing_reply")

    def test_invalid_batch_cannot_pass(self):
        for boxes in ({}, {"alpha": self.mailboxes["alpha"]}):
            with self.assertRaises(ValueError):
                inject_marker_test(boxes)
        with self.assertRaises(ValueError):
            verify_marker_test({"test_id": "empty", "agents": {}}, {})

    def test_correlated_reply_must_contain_own_marker(self):
        record = inject_marker_test(self.mailboxes)
        self.reply(record, "alpha")
        self.reply(record, "beta", text="no marker")
        result = verify_marker_test(record, self.mailboxes)
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["agents"]["beta"]["reason"], "missing_own_marker")


if __name__ == "__main__":
    unittest.main()
