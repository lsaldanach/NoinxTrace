import copy
import json
import unittest

from verify import (
    MAX_BODY_BYTES,
    MAX_DEPTH,
    MAX_SAFE_NUMBER,
    V1,
    FixtureIngest,
    conforms,
    validate_batch,
)


FIXTURES = V1 / "fixtures"
CASES = json.loads((FIXTURES / "cases.json").read_text(encoding="utf-8"))
NESTED = json.loads((FIXTURES / "valid-nested.json").read_text(encoding="utf-8"))
REQUEST_ID = CASES["request_id"]


def wire(batch):
    return json.dumps(batch, ensure_ascii=True).encode("utf-8")


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.ingest = FixtureIngest()
        self.batch = copy.deepcopy(NESTED)
        self.span = self.batch["spans"][0]

    def submit(self, raw=None, project="project-a", **headers):
        return self.ingest.submit(wire(self.batch) if raw is None else raw, project, REQUEST_ID, **headers)

    def assert_rejected(self, status, code, raw=None):
        before = dict(self.ingest.stored)
        actual_status, body = self.submit(raw)
        self.assertEqual(actual_status, status)
        self.assertEqual(body["code"], code)
        self.assertTrue(conforms(body, "error"))
        self.assertEqual(before, self.ingest.stored)
        return body

    def test_published_outcomes(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["name"]):
                before = dict(self.ingest.stored)
                status, body = self.submit((FIXTURES / case["request"]).read_bytes())
                self.assertEqual({"status": status, "body": body}, case["expected"])
                self.assertTrue(conforms(body, "ack" if status == 200 else "error"))
                self.assertEqual(len(self.ingest.stored), case["stored"])
                if status != 200:
                    self.assertEqual(self.ingest.stored, before)

    def test_round_trip_keeps_graph_event_order_and_nested_values(self):
        raw = (FIXTURES / "valid-nested.json").read_bytes()
        batch = validate_batch(raw)
        self.assertEqual(batch, validate_batch(wire(batch)))
        self.assertEqual(self.submit(raw)[0], 200)
        restored = {
            span_id: json.loads(content)
            for (_, span_id), content in self.ingest.stored.items()
        }
        child, root = batch["spans"]
        self.assertEqual(restored[child["parent_span_id"]], root)
        self.assertEqual(restored[child["span_id"]], child)
        self.assertIsNone(root["parent_span_id"])
        self.assertEqual(child["trace_id"], root["trace_id"])
        self.assertEqual([event["name"] for event in child["events"]], ["Queued", "Started", "Finished"])

    def test_repeated_items_batch_id_and_project_have_distinct_roles(self):
        self.batch["spans"].append(copy.deepcopy(self.span))
        self.assertEqual(self.submit()[1]["duplicates"], 1)
        self.batch["batch_id"] = "00000000-0000-4000-8000-000000000088"
        self.assertEqual(self.submit()[1]["duplicates"], 3)
        self.span["attributes"]["sample"] = {"ratios": [0.0, 0.5, 1], "mode": "dry-run"}
        self.assertEqual(self.submit()[1]["duplicates"], 3)
        self.span["name"] = "A different project's span"
        self.batch["spans"].pop()
        self.assertEqual(self.submit(project="project-b")[1]["accepted"], 2)
        self.assert_rejected(409, "span_conflict")

    def test_conflicting_items_in_one_batch_have_no_partial_write(self):
        changed = {**self.span, "name": "Conflicting span in one batch"}
        self.batch["spans"].append(changed)
        self.assertEqual(self.assert_rejected(409, "span_conflict")["pointer"], "/spans/2")
        self.assertFalse(self.ingest.stored)

    def test_child_can_arrive_before_parent_in_another_batch(self):
        child, parent = self.batch["spans"]
        self.batch["spans"] = [child]
        self.assertEqual(self.submit()[1]["accepted"], 1)
        self.assertNotIn(("project-a", child["parent_span_id"]), self.ingest.stored)
        self.batch["spans"] = [parent]
        self.assertEqual(self.submit()[1]["accepted"], 1)
        self.assertIn(("project-a", child["parent_span_id"]), self.ingest.stored)

    def test_malformed_wire_rejects_duplicate_keys_and_non_json_tokens(self):
        for raw in (
            b'{"schema_version":1,"schema_version":2}',
            b'{"spans":[{"attributes":{"x":0,"\\u0078":1}}]}',
            b'{"schema_version":NaN}',
            b'{"schema_version":Infinity}',
            b'{"value":"\xff"}',
            b'{} trailing bytes',
        ):
            with self.subTest(raw=raw):
                self.assert_rejected(400, "malformed_json", raw)

    def test_major_and_integer_types_fail_closed(self):
        for value in (None, False, True, "1", 1.0):
            with self.subTest(version=value):
                self.batch["schema_version"] = value
                self.assertEqual(self.assert_rejected(422, "invalid_batch")["pointer"], "/schema_version")
        self.batch["schema_version"] = 2
        self.batch["project_id"] = "forged-project"
        self.assert_rejected(422, "unsupported_schema_version")
        del self.batch["project_id"]
        self.batch["schema_version"] = 1
        for duration in (True, 1.0, -1, 86_400_000_000_001):
            with self.subTest(duration=duration):
                self.span["duration_ns"] = duration
                self.assert_rejected(422, "invalid_batch")

    def test_numeric_capture_range_and_boolean_identity(self):
        self.span["attributes"] = {"number": MAX_SAFE_NUMBER}
        self.assertEqual(self.submit()[0], 200)
        self.span["attributes"]["number"] += 1
        self.assert_rejected(422, "invalid_batch")
        self.span["attributes"]["number"] = float("inf")
        self.assert_rejected(422, "invalid_batch", wire(self.batch).replace(b"Infinity", b"1e999"))
        self.span["span_id"] = "00000000-0000-4000-8000-000000000098"
        self.span["attributes"]["number"] = True
        self.assertEqual(self.submit()[0], 200)
        self.span["attributes"]["number"] = 1
        self.assert_rejected(409, "span_conflict")

    def test_privileged_fields_and_suppressed_capture_values_are_rejected(self):
        for key in ("project_id", "actor_id", "permissions", "is_admin", "price", "budget", "job_state"):
            with self.subTest(key=key):
                self.span["attributes"] = {"nested": [{key: "untrusted"}]}
                self.assert_rejected(422, "invalid_batch")
        self.span.pop("attributes")
        self.span["input"] = {"state": "masked", "value": "synthetic marker"}
        body = self.assert_rejected(422, "invalid_batch")
        self.assertNotIn("synthetic marker", json.dumps(body))
        self.span["input"] = {"state": "captured"}
        self.assert_rejected(422, "invalid_batch")
        self.span["input"]["value"] = None
        self.assertEqual(self.submit()[0], 200)

    def test_surrogate_and_nul_fail_before_storage(self):
        for invalid_text in ("\x00", "\ud800", "\udfff"):
            with self.subTest(text=repr(invalid_text)):
                self.span["attributes"] = {"data": invalid_text}
                self.assert_rejected(422, "invalid_batch")
                self.span["attributes"] = {invalid_text: "data"}
                self.assert_rejected(422, "invalid_batch")
        self.span["attributes"] = {"data": "synthetic \U0001f680"}
        self.assertEqual(self.submit()[0], 200)

    def test_calendar_events_and_self_parent(self):
        original_start = self.span["started_at"]
        self.span["started_at"] = "2026-02-30T17:32:01.124456Z"
        self.assertEqual(self.assert_rejected(422, "invalid_batch")["pointer"], "/spans/0/started_at")
        for timestamp in ("2026-01-05T17:32:01.124456+00:00", "2026-01-05T17:32:01Z"):
            self.span["started_at"] = timestamp
            self.assert_rejected(422, "invalid_batch")
        self.span["started_at"] = original_start
        self.span["parent_span_id"] = self.span["span_id"]
        self.assertEqual(self.assert_rejected(422, "invalid_batch")["pointer"], "/spans/0/parent_span_id")
        self.span["parent_span_id"] = self.batch["spans"][1]["span_id"]
        for offset in (1, self.span["duration_ns"] + 1):
            self.span["events"][0]["offset_ns"] = offset
            pointer = self.assert_rejected(422, "invalid_batch")["pointer"]
            self.assertEqual(pointer, "/spans/0/events/1/offset_ns" if offset == 1 else "/spans/0/events/0/offset_ns")

    def test_bounds_include_raw_bytes_decoded_utf8_depth_and_collection_lengths(self):
        encoded = wire(self.batch)
        exact_body = encoded.ljust(MAX_BODY_BYTES, b" ")
        self.assertEqual(self.submit(exact_body)[0], 200)
        self.assert_rejected(413, "payload_too_large", exact_body + b" ")
        self.span["attributes"] = {"nested": "[" * 200 + '{escaped"\\}'}
        self.span["span_id"] = "00000000-0000-4000-8000-000000000098"
        self.assertEqual(self.submit()[0], 200)
        nested = b"[" * (MAX_DEPTH + 1) + b"]" * (MAX_DEPTH + 1)
        self.assert_rejected(413, "payload_too_large", nested)
        self.span["attributes"] = {"wide": ["é" * 4096] * 64}
        self.assert_rejected(413, "payload_too_large", json.dumps(self.batch, ensure_ascii=False).encode("utf-8"))
        self.span["attributes"] = {"wide": ["x"] * 65}
        self.assert_rejected(422, "invalid_batch")
        self.span["attributes"] = {}
        self.span["events"] *= 11
        self.assert_rejected(422, "invalid_batch")
        self.span["events"] = []
        self.batch["spans"] = [self.span] * 101
        self.assert_rejected(422, "invalid_batch")

    def test_unsupported_representation(self):
        for headers in ({"content_type": "text/plain"}, {"content_encoding": "gzip"}):
            with self.subTest(headers=headers):
                status, body = self.submit(**headers)
                self.assertEqual(status, 415)
                self.assertEqual(body, {"code": "unsupported_media_type", "request_id": REQUEST_ID})
                self.assertFalse(self.ingest.stored)


if __name__ == "__main__":
    unittest.main()
