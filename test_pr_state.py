import email.utils
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch


ROOT = Path(__file__).parent
spec = importlib.util.spec_from_file_location("pr_state", ROOT / "pr_state.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def fixture(*, status="COMPLETED", conclusion="SUCCESS", rollup="SUCCESS"):
    head = "a" * 40
    return {"data": {"repository": {"pullRequest": {
        "number": 123, "url": "https://github.com/example/api/pull/123", "state": "OPEN",
        "isDraft": False, "headRefOid": head, "baseRefOid": "b" * 40,
        "headRefName": "feature/read-state", "headRepository": {"nameWithOwner": "example/api"},
        "baseRefName": "dev", "baseRef": {"target": {"oid": "c" * 40}},
        "mergeable": "MERGEABLE", "mergeStateStatus": "BEHIND", "reviewDecision": "APPROVED",
        "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": {
            "state": rollup, "contexts": {"totalCount": 1, "pageInfo": {"hasNextPage": False},
                "nodes": [{"__typename": "CheckRun", "id": "check-0", "name": "CI", "status": status,
                           "conclusion": conclusion, "detailsUrl": "https://github.com/example/api/actions/runs/1"}]}
        }}}]}
    }}}}


def pull(data):
    return data["data"]["repository"]["pullRequest"]


class NormalizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"XDG_CACHE_HOME": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_ci_states_and_behind_are_distinct(self):
        for status, conclusion, rollup, expected in [
            ("COMPLETED", "SUCCESS", "SUCCESS", "CHECKS_PASS"),
            ("COMPLETED", "FAILURE", "FAILURE", "CHECKS_FAILED"),
            ("COMPLETED", "ACTION_REQUIRED", "FAILURE", "CHECKS_FAILED"),
            ("IN_PROGRESS", None, "PENDING", "CHECKS_RUNNING"),
            ("QUEUED", None, "PENDING", "CHECKS_QUEUED"),
            ("PENDING", None, "PENDING", "CHECKS_PENDING"),
            ("UNKNOWN", None, "PENDING", "CHECKS_INCOMPLETE"),
        ]:
            with self.subTest(expected=expected):
                result = module.normalize(fixture(status=status, conclusion=conclusion, rollup=rollup), 0, "example/api")
                self.assertEqual(result["ci"], expected)
                self.assertEqual(result["merge_state"], "BEHIND")
                self.assertEqual(result["recorded_base"], "b" * 40)
                self.assertEqual(result["target_tip"], "c" * 40)
                self.assertEqual(result["head_branch"], "feature/read-state")
                self.assertEqual(result["head_repository"], "example/api")

    def test_unknown_truncated_raced_and_absent_checks(self):
        for kind in ["truncated", "count", "raced", "unknown"]:
            data = fixture()
            pr = pull(data)
            commit = pr["commits"]["nodes"][0]["commit"]
            contexts = commit["statusCheckRollup"]["contexts"]
            if kind == "truncated": contexts["pageInfo"]["hasNextPage"] = True
            if kind == "count": contexts["totalCount"] = 101
            if kind == "raced": commit["oid"] = "d" * 40
            if kind == "unknown": contexts["nodes"][0]["conclusion"] = None
            self.assertEqual(module.normalize(data, None, "example/api")["ci"], "CHECKS_INCOMPLETE")
        data = fixture()
        pull(data)["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
        self.assertEqual(module.normalize(data, None, "example/api")["ci"], "NO_CHECKS")

    def test_skipped_and_neutral_checks_are_not_reported_as_passed(self):
        for conclusion, field in [("SKIPPED", "skipped"), ("NEUTRAL", "neutral")]:
            result = module.normalize(fixture(conclusion=conclusion), None, "example/api")
            self.assertEqual(result["checks"]["passed"], 0)
            self.assertEqual(result["checks"][field], 1)
            self.assertEqual(result["ci"], "CHECKS_PASS")
            self.assertIn(field + ":1", module.render(result))

    def test_merge_queue_position_candidate_and_branch_entries(self):
        result = module.normalize(fixture(), None, "example/api")
        self.assertEqual(result["merge_queue"], {
            "enabled": False, "position": None, "state": None, "candidate": None,
            "candidate_base": None, "enqueued_at": None, "length": 0, "entries": [],
            "entries_complete": True, "candidate_ci": None, "candidate_checks": None,
            "candidate_failures": [], "candidate_incomplete": False, "last_removal": None})
        self.assertNotIn("queue=", module.render(result))
        data = fixture()
        pull(data).update(isMergeQueueEnabled=True, mergeQueueEntry=None, mergeQueue={"entries": {"totalCount": 0, "nodes": []}})
        self.assertIn(" queue=-/0", module.render(module.normalize(data, None, "example/api")))
        pull(data).update(
            mergeQueueEntry={
                "position": 1, "state": "AWAITING_CHECKS", "enqueuedAt": "2026-11-05T12:00:00Z",
                "headCommit": {
                    "oid": "e" * 40,
                    "statusCheckRollup": {
                        "state": "PENDING",
                        "contexts": {"totalCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": [
                            {"__typename": "CheckRun", "id": "cand-1", "name": "queue-ci",
                             "status": "IN_PROGRESS", "conclusion": None,
                             "detailsUrl": "https://github.com/example/api/actions/runs/9/job/10"}
                        ]},
                    },
                },
                "baseCommit": {"oid": "c" * 40},
            },
            mergeQueue={"entries": {"totalCount": 2, "pageInfo": {"hasNextPage": False}, "nodes": [
                {"position": 2, "state": "QUEUED", "pullRequest": {"number": 124}, "headCommit": None},
                {"position": 1, "state": "AWAITING_CHECKS", "pullRequest": {"number": 123}, "headCommit": {"oid": "e" * 40}}]}})
        result = module.normalize(data, None, "example/api")
        self.assertEqual(result["merge_queue"], {
            "enabled": True, "position": 1, "state": "AWAITING_CHECKS", "candidate": "e" * 40,
            "candidate_base": "c" * 40, "enqueued_at": "2026-11-05T12:00:00Z", "length": 2, "entries": [
                {"pr": 123, "position": 1, "state": "AWAITING_CHECKS", "candidate": "e" * 40},
                {"pr": 124, "position": 2, "state": "QUEUED", "candidate": None}],
            "entries_complete": True, "candidate_ci": "CHECKS_RUNNING",
            "candidate_checks": dict(passed=0, neutral=0, skipped=0, failed=0, queued=0, running=1, pending=0, unknown=0),
            "candidate_failures": [], "candidate_incomplete": False, "last_removal": None})
        self.assertIn(" queue=1/2:AWAITING_CHECKS(CHECKS_RUNNING)", module.render(result))
        # Nullable pullRequest marks queue incomplete without crashing; removal event renders when unqueued.
        pull(data)["mergeQueueEntry"] = None
        pull(data)["mergeQueue"]["entries"]["nodes"][0]["pullRequest"] = None
        pull(data)["timelineItems"] = {"nodes": [
            {"createdAt": "2026-11-05T12:05:00Z", "reason": "FAILED_CHECKS", "beforeCommit": {"oid": "e" * 40}}
        ]}
        dequeued = module.normalize(data, None, "example/api")
        self.assertFalse(dequeued["merge_queue"]["entries_complete"])
        self.assertEqual(dequeued["merge_queue"]["last_removal"]["reason"], "FAILED_CHECKS")
        self.assertIn(" dequeued=FAILED_CHECKS", module.render(dequeued))
        self.assertIn(" queue=-/2+", module.render(dequeued))
        del pull(data)["mergeQueue"]["entries"]["nodes"][0]["position"]
        with self.assertRaises(module.StateError): module.normalize(data, None, "example/api")

    def test_check_failures_requirements_and_later_attempt(self):
        data = fixture(rollup="FAILURE")
        contexts = pull(data)["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
        contexts["totalCount"] = 4
        contexts["nodes"] = [
            {"__typename": "CheckRun", "id": "cr-1", "databaseId": 100, "name": "unit", "status": "COMPLETED",
             "conclusion": "CANCELLED", "isRequired": True,
             "detailsUrl": "https://github.com/example/api/actions/runs/55/job/100",
             "startedAt": "2026-11-05T12:00:00Z", "completedAt": "2026-11-05T12:01:00Z",
             "checkSuite": {"createdAt": "2026-11-05T12:00:00Z", "app": {"slug": "github-actions"}}},
            {"__typename": "CheckRun", "id": "cr-2", "databaseId": 101, "name": "unit", "status": "COMPLETED",
             "conclusion": "SUCCESS", "isRequired": True,
             "detailsUrl": "https://github.com/example/api/actions/runs/56/job/101",
             "startedAt": "2026-11-05T12:02:00Z", "completedAt": "2026-11-05T12:03:00Z",
             "checkSuite": {"createdAt": "2026-11-05T12:02:00Z", "app": {"slug": "github-actions"}}},
            {"__typename": "CheckRun", "id": "cr-3", "databaseId": 102, "name": None, "status": "COMPLETED",
             "conclusion": "TIMED_OUT", "isRequired": False,
             "detailsUrl": "https://github.com/example/api/actions/runs/57/job/102",
             "checkSuite": {"createdAt": "2026-11-05T12:02:00Z", "app": {"slug": "github-actions"}}},
            {"__typename": "StatusContext", "id": "sc-1", "context": "deploy-gate", "state": "FAILURE",
             "targetUrl": "https://status.example.test/1", "description": "gate failed", "isRequired": True},
        ]
        result = module.normalize(data, None, "example/api")
        self.assertEqual(result["ci"], "CHECKS_FAILED")
        self.assertEqual(result["requirements"]["scope"], "observed_contexts")
        self.assertEqual(result["requirements"]["required_failed"], 2)
        self.assertEqual(result["requirements"]["required_passed"], 1)
        self.assertEqual(result["requirements"]["optional_failed"], 1)
        self.assertEqual(result["requirements"]["unknown"], 0)
        by_id = {item["id"]: item for item in result["check_failures"]}
        self.assertEqual(by_id["cr-1"]["conclusion"], "CANCELLED")
        self.assertEqual(by_id["cr-1"]["run_id"], 55)
        self.assertEqual(by_id["cr-1"]["job_id"], 100)
        self.assertEqual(by_id["cr-1"]["later_attempt"]["id"], "cr-2")
        self.assertEqual(by_id["cr-1"]["later_attempt"]["conclusion"], "SUCCESS")
        self.assertEqual(by_id["cr-3"]["name"], "unnamed check")
        self.assertFalse(by_id["cr-3"]["required"])
        self.assertEqual(by_id["sc-1"]["description"], "gate failed")
        rendered = module.render(result)
        self.assertIn("req_fail=2 opt_fail=1", rendered)
        self.assertIn("unit:CANCELLED*", rendered)

    def test_review_threads_and_lifecycle_anchors(self):
        data = fixture()
        pull(data).update(
            id="PR_kwDO_example", state="MERGED", mergedAt="2026-11-05T12:10:00Z",
            mergeCommit={"oid": "f" * 40}, potentialMergeCommit={"oid": "9" * 40},
            autoMergeRequest={"mergeMethod": "REBASE"}, reviewDecision=None,
            reviewThreads={"totalCount": 3, "pageInfo": {"hasNextPage": False}, "nodes": [
                {"isResolved": False, "isOutdated": False},
                {"isResolved": False, "isOutdated": True},
                {"isResolved": True, "isOutdated": False},
            ]},
        )
        result = module.normalize(data, None, "example/api")
        self.assertEqual(result["id"], "PR_kwDO_example")
        self.assertEqual(result["merge_commit"], "f" * 40)
        self.assertEqual(result["potential_merge_commit"], "9" * 40)
        self.assertEqual(result["auto_merge"], "REBASE")
        self.assertEqual(result["review"], "UNKNOWN")
        self.assertIsNone(result["review_decision"])
        self.assertEqual(result["review_threads"], {
            "total": 3, "unresolved": 2, "outdated_unresolved": 1, "complete": True,
            "unresolved_items": [
                {"id": "idx:0", "path": None, "line": None, "outdated": False, "url": None},
                {"id": "idx:1", "path": None, "line": None, "outdated": True, "url": None},
            ]})
        # Replacing an outdated unresolved thread with a current unresolved thread changes the fingerprint.
        pull(data)["reviewThreads"]["nodes"] = [
            {"id": "t-1", "isResolved": False, "isOutdated": True, "path": "a.py", "line": 10},
        ]
        old_thread_state = module.normalize(data, None, "example/api")
        pull(data)["reviewThreads"]["nodes"] = [
            {"id": "t-2", "isResolved": False, "isOutdated": False, "path": "b.py", "line": 20},
        ]
        new_thread_state = module.normalize(data, None, "example/api")
        self.assertNotEqual(module.fingerprint(old_thread_state), module.fingerprint(new_thread_state))
        pull(data)["reviewThreads"]["nodes"] = [
            {"isResolved": False, "isOutdated": False},
            {"isResolved": False, "isOutdated": True},
            {"isResolved": True, "isOutdated": False},
        ]
        rendered = module.render(result)
        self.assertIn("merged=" + "f" * 10, rendered)
        self.assertIn("threads=2/3", rendered)
        pull(data)["reviewThreads"]["pageInfo"]["hasNextPage"] = True
        incomplete = module.normalize(data, None, "example/api")
        self.assertFalse(incomplete["review_threads"]["complete"])
        self.assertIn("threads=2+/3", module.render(incomplete))

    def test_strict_validation_and_http_error_classification(self):
        for kind in ["missing-rollup", "bool-count", "missing-page-info", "mismatched-number", "empty-head"]:
            with self.subTest(kind=kind):
                data = fixture()
                pr = pull(data)
                commit = pr["commits"]["nodes"][0]["commit"]
                if kind == "missing-rollup": del commit["statusCheckRollup"]
                if kind == "bool-count": commit["statusCheckRollup"]["contexts"]["totalCount"] = True
                if kind == "missing-page-info": del commit["statusCheckRollup"]["contexts"]["pageInfo"]
                if kind == "mismatched-number": pr["number"] = 999
                if kind == "empty-head": pr["headRefOid"] = commit["oid"] = ""
                with self.assertRaises(module.StateError):
                    module.normalize(data, None, "example/api", expected_number=123)
        # Unknown check conclusion must also mark incomplete=True.
        unknown_data = fixture(conclusion=None)
        unknown_state = module.normalize(unknown_data, None, "example/api")
        self.assertEqual(unknown_state["ci"], "CHECKS_INCOMPLETE")
        self.assertTrue(unknown_state["incomplete"])
        # Interim 100 Continue and proxy CONNECT headers are stripped cleanly.
        raw_100 = (
            "HTTP/1.1 100 Continue\r\n\r\n"
            "HTTP/1.1 200 Connection established\r\n\r\n"
            "HTTP/2 200\r\nDate: Thu, 05 Nov 2026 12:00:00 GMT\r\n\r\n"
            + json.dumps(fixture())
        )
        parsed, observed = module.parse_response(raw_100)
        self.assertEqual(pull(parsed)["number"], 123)
        self.assertIsNotNone(observed)
        # HTTP & GraphQL errors map to safe structured error codes.
        for raw, code, retryable in [
            ("HTTP/2 401 Unauthorized\r\n\r\n{}", "AUTH_REQUIRED", False),
            ("HTTP/2 403 Forbidden\r\nX-RateLimit-Remaining: 0\r\nRetry-After: 42\r\n\r\n{}", "RATE_LIMITED", True),
            ("HTTP/2 403 Forbidden\r\n\r\n{}", "ACCESS_DENIED", False),
            ("HTTP/2 404 Not Found\r\n\r\n{}", "PR_UNAVAILABLE", False),
            ("HTTP/2 503 Service Unavailable\r\n\r\n{}", "HTTP_ERROR", True),
            ("HTTP/2 200\r\n\r\n" + json.dumps({"errors": [{"type": "NOT_FOUND", "message": "secret"}]}), "PR_UNAVAILABLE", False),
        ]:
            with self.subTest(code=code):
                with self.assertRaises(module.StateError) as raised:
                    module.parse_response(raw)
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(raised.exception.retryable, retryable)
                self.assertNotIn("secret", str(raised.exception))

    def test_actionable_fingerprint_since_token_settled_and_clock_skew(self):
        def make_state(*, status="IN_PROGRESS", conclusion=None, rollup="PENDING", extra_nodes=(),
                       pr_state="OPEN", mergeable="MERGEABLE", merge_state="BEHIND", peer_updated=100):
            data = fixture(status=status, conclusion=conclusion, rollup=rollup)
            pr = pull(data)
            pr["state"] = pr_state
            pr["mergeable"] = mergeable
            pr["mergeStateStatus"] = merge_state
            contexts = pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
            contexts["nodes"].extend(extra_nodes)
            contexts["totalCount"] = len(contexts["nodes"])
            state = module.normalize(data, time.time() - 10, "example/api")
            state["coordination"] = {
                "claim": None, "peers": [{"pr": "example/api#999", "owner": "w2", "contact": "c2",
                                           "intent": "working", "updated_at": peer_updated, "expires_at": peer_updated + 900}],
                "ahead": [], "ahead_complete": True, "unknown_queue_predecessors": 0, "landing_conflict": False,
            }
            return state

        running_two = make_state(extra_nodes=[
            {"__typename": "CheckRun", "id": "check-1", "name": "CI 2", "status": "IN_PROGRESS", "conclusion": None}
        ])
        running_one_passed = make_state(extra_nodes=[
            {"__typename": "CheckRun", "id": "check-1", "name": "CI 2", "status": "COMPLETED", "conclusion": "SUCCESS"}
        ], peer_updated=200)
        # Passing-job progress and peer lease renewal do not change the actionable fingerprint.
        self.assertEqual(module.fingerprint(running_two), module.fingerprint(running_one_passed))

        # Additional failure during CHECKS_FAILED changes the fingerprint; finishing last active job does too.
        fail_plus_running = make_state(status="COMPLETED", conclusion="FAILURE", rollup="FAILURE", extra_nodes=[
            {"__typename": "CheckRun", "id": "check-1", "name": "CI 2", "status": "IN_PROGRESS", "conclusion": None}
        ])
        fail_plus_passed = make_state(status="COMPLETED", conclusion="FAILURE", rollup="FAILURE", extra_nodes=[
            {"__typename": "CheckRun", "id": "check-1", "name": "CI 2", "status": "COMPLETED", "conclusion": "SUCCESS"}
        ])
        two_failures = make_state(status="COMPLETED", conclusion="FAILURE", rollup="FAILURE", extra_nodes=[
            {"__typename": "CheckRun", "id": "check-1", "name": "CI 2", "status": "COMPLETED", "conclusion": "TIMED_OUT"}
        ])
        self.assertNotEqual(module.fingerprint(fail_plus_running), module.fingerprint(fail_plus_passed))
        self.assertNotEqual(module.fingerprint(fail_plus_passed), module.fingerprint(two_failures))

        # --settled ignores NO_CHECKS -> QUEUED -> RUNNING transitions until pass or failure.
        no_checks_data = fixture()
        pull(no_checks_data)["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
        no_checks = module.normalize(no_checks_data, time.time() - 10, "example/api")
        no_checks["coordination"] = running_two["coordination"]
        queued = make_state(status="QUEUED")
        self.assertNotEqual(module.fingerprint(queued), module.fingerprint(running_two))
        self.assertEqual(module.fingerprint(no_checks, settled=True), module.fingerprint(queued, settled=True))
        self.assertEqual(module.fingerprint(queued, settled=True), module.fingerprint(running_two, settled=True))

        # Passing required-check progress while an optional check keeps running stays quiet.
        req_running = make_state(extra_nodes=[
            {"__typename": "CheckRun", "id": "check-req", "name": "req", "status": "IN_PROGRESS",
             "conclusion": None, "isRequired": True}
        ])
        req_passed = make_state(extra_nodes=[
            {"__typename": "CheckRun", "id": "check-req", "name": "req", "status": "COMPLETED",
             "conclusion": "SUCCESS", "isRequired": True}
        ])
        self.assertEqual(module.fingerprint(req_running), module.fingerprint(req_passed))

        # --since token detects changes between waits immediately without polling.
        token = module.make_token(queued)
        parsed = module.parse_token(token, "example/api", 123)
        with patch.object(module, "observe", side_effect=AssertionError("should not poll when --since already differs")):
            state, did_change = module.wait_for_change("example/api", 123, fail_plus_passed, 1, since_state=parsed)
            self.assertTrue(did_change)
            self.assertEqual(state["wait_result"], "changed")
            self.assertIn("ci", state["changes"])
        with self.assertRaises(module.StateError):
            module.parse_token(token, "example/api", 999)

        # --since carries UNKNOWN mergeability suppression across resumed waits without hiding real conflicts.
        known_token = module.make_token(running_two)
        known_parsed = module.parse_token(known_token, "example/api", 123)
        flapped = make_state(mergeable="UNKNOWN", merge_state="UNKNOWN")
        with patch.object(module, "observe", return_value=flapped), patch.object(module.time, "sleep"):
            resumed, did_change = module.wait_for_change("example/api", 123, flapped, 0.01, since_state=known_parsed)
            self.assertFalse(did_change)
            self.assertEqual(resumed["token"], known_token)
        partial_conflict = make_state(mergeable="CONFLICTING", merge_state="UNKNOWN")
        with patch.object(module, "observe", side_effect=[partial_conflict]), patch.object(module.time, "sleep"):
            state, did_change = module.wait_for_change("example/api", 123, running_two, 15)
            self.assertTrue(did_change)
            self.assertIn("merge", state["changes"])

        # Terminal PRs return immediately instead of waiting for timeout.
        merged = make_state(status="COMPLETED", conclusion="SUCCESS", rollup="SUCCESS", pr_state="MERGED")
        with patch.object(module, "observe", side_effect=AssertionError("should not poll merged PR")):
            state, did_change = module.wait_for_change("example/api", 123, merged, 5)
            self.assertFalse(did_change)
            self.assertEqual(state["wait_result"], "terminal")

        # Transient mergeable UNKNOWN flap stays quiet; real CONFLICTING wakes.
        conflicted = make_state(mergeable="CONFLICTING", merge_state="DIRTY")
        with patch.object(module, "observe", side_effect=[flapped, conflicted]), \
             patch.object(module.time, "sleep"):
            state, did_change = module.wait_for_change("example/api", 123, running_two, 15)
            self.assertTrue(did_change)
            self.assertEqual(state["mergeable"], "CONFLICTING")
            self.assertIn("merge", state["changes"])

        # Deadline cutoff during a subsequent refresh returns the last recent good state as timeout,
        # while sustained retryable failures past STALE_TIMEOUT_GRACE raise the error.
        def timeout_on_refresh(*args, **kwargs):
            raise module.StateError("timed out", code="REQUEST_TIMEOUT", retryable=True)
        with patch.object(module, "observe", side_effect=timeout_on_refresh):
            state, did_change = module.wait_for_change("example/api", 123, running_two, 0.35)
            self.assertFalse(did_change)
            self.assertEqual(state["wait_result"], "timeout")
        fake_clock = [100.0]
        def fake_monotonic():
            return fake_clock[0]
        def fake_sleep(seconds):
            fake_clock[0] += seconds
        def failing_503(*args, **kwargs):
            fake_clock[0] += 0.1
            raise module.StateError("service unavailable", code="HTTP_ERROR", retryable=True)
        with patch.object(module.time, "monotonic", side_effect=fake_monotonic), \
             patch.object(module.time, "sleep", side_effect=fake_sleep), \
             patch.object(module, "observe", side_effect=failing_503):
            with self.assertRaises(module.StateError) as raised:
                module.wait_for_change("example/api", 123, running_two, 25.0)
            self.assertEqual(raised.exception.code, "HTTP_ERROR")

        # Stale HTTP Date (clock skew) must not spin observe() at 4 Hz.
        calls = 0
        def same_stale(*args, **kwargs):
            nonlocal calls
            calls += 1
            return make_state()
        with patch.object(module, "observe", side_effect=same_stale):
            state, did_change = module.wait_for_change("example/api", 123, make_state(), 0.9)
            self.assertFalse(did_change)
            self.assertLessEqual(calls, 2)

    def test_graphql_and_incomplete_data_are_errors(self):
        raw = "HTTP/2.0 200 OK\r\nDate: Thu, 05 Nov 2026 12:00:00 GMT\r\n\r\n" + json.dumps({"errors": [{"message": "fixture"}]})
        with self.assertRaises(module.StateError): module.parse_response(raw)
        with self.assertRaises(module.StateError): module.parse_response("HTTP/2.0 200 OK\n\n[]")
        with self.assertRaises(module.StateError): module.normalize({"data": {"repository": None}}, None, "example/api")

    def test_wait_returns_on_change_and_times_out_silently(self):
        initial = module.normalize(fixture(status="QUEUED", conclusion=None, rollup="PENDING"), time.time() - 30, "example/api")
        changed = module.normalize(fixture(), time.time(), "example/api")
        with patch.object(module, "observe", return_value=changed):
            state, did_change = module.wait_for_change("example/api", 123, initial, 1)
            self.assertTrue(did_change)
            self.assertEqual(state["ci"], "CHECKS_PASS")
        initial["observed_at"] = time.time()
        clock = [100.0]
        sleeps = []
        def fake_monotonic():
            return clock[0]
        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
        with patch.object(module.time, "monotonic", side_effect=fake_monotonic), \
             patch.object(module.time, "sleep", side_effect=fake_sleep), \
             patch.object(module, "observe") as observe:
            state, did_change = module.wait_for_change("example/api", 123, initial, 0.05)
            self.assertFalse(did_change)
            self.assertEqual(state["wait_result"], "timeout")
            self.assertLessEqual(sum(sleeps), 0.0501)
            observe.assert_not_called()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        request_body = bytearray()
        if self.headers.get("Transfer-Encoding") == "chunked":
            while True:
                size = int(self.rfile.readline().split(b";", 1)[0], 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    break
                request_body.extend(self.rfile.read(size))
                self.rfile.readline()
        else:
            request_body.extend(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        self.cursor = json.loads(request_body)["variables"].get("cursor")
        with self.server.guard:
            self.server.requests += 1
            payload = self.server.pages.get(self.cursor, self.server.payload)
            body = json.dumps(payload).encode()
            error = self.server.error
        time.sleep(self.server.delay)
        self.send_response(error or 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):
        pass

    def date_time_string(self, timestamp=None):
        return email.utils.formatdate(time.time() - self.server.date_offsets.get(self.cursor, 0), usegmt=True)


class NativeCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.real_gh = shutil.which("gh")
        if not cls.real_gh: raise unittest.SkipTest("GitHub CLI is required")

    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="pr-state-test-")
        self.root = Path(self.scratch.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.requests = 0
        self.server.payload = fixture()
        self.server.pages = {}
        self.server.date_offsets = {}
        self.server.error = None
        self.server.delay = 0.1
        self.server.guard = threading.Lock()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        bindir = self.root / "bin"
        bindir.mkdir()
        wrapper = bindir / "gh"
        wrapper.write_text(f'''#!{sys.executable}
import os, sys
args = sys.argv[1:]
i = args.index("--hostname")
del args[i:i+2]
args[1] = os.environ["PR_STATE_FIXTURE_URL"]
args += ["-H", "Authorization: token " + os.environ["GH_TOKEN"]]
os.execv({self.real_gh!r}, [{self.real_gh!r}, *args])
''')
        wrapper.chmod(0o700)
        self.env = os.environ.copy()
        self.env.update({"PATH": str(bindir) + os.pathsep + self.env["PATH"],
                         "XDG_CACHE_HOME": str(self.root / "cache"), "GH_TOKEN": "synthetic-account-a",
                         "PR_STATE_FIXTURE_URL": f"http://127.0.0.1:{self.server.server_port}/graphql"})
        self.env.pop("GH_HOST", None)
        self.command = [sys.executable, str(ROOT / "pr_state.py"), "example/api", "123", "--json"]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.scratch.cleanup()

    def call(self, *args, env=None, expected=0):
        result = subprocess.run([*self.command, *args], env=env or self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expected, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def test_concurrent_readers_share_one_native_response(self):
        processes = [subprocess.Popen(self.command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(6)]
        for process in processes:
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stderr or stdout)
            self.assertEqual(json.loads(stdout)["ci"], "CHECKS_PASS")
        self.assertEqual(self.server.requests, 1)
        cache = self.root / "cache/pr-state"
        self.assertEqual(cache.stat().st_mode & 0o777, 0o700)
        for path in cache.rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o077, 0, str(path))

    def test_native_ttl_expiry_and_auth_isolation(self):
        self.call()
        self.call()
        self.assertEqual(self.server.requests, 1)
        with patch.dict(os.environ, self.env):
            module.observe("Example/API", 123)
        self.assertEqual(self.server.requests, 1)
        native_cache = self.root / "cache/pr-state/responses/gh"
        for path in native_cache.rglob("*"):
            if path.is_file(): os.utime(path, (time.time() - 31, time.time() - 31))
        self.call()
        self.assertEqual(self.server.requests, 2)
        other = dict(self.env, GH_TOKEN="synthetic-account-b", GH_CONFIG_DIR=str(self.root / "other-gh-profile"))
        self.call(env=other)
        self.assertEqual(self.server.requests, 3)
        self.call()
        self.assertEqual(self.server.requests, 3)

    def test_fresh_observes_changed_head_and_updates_shared_cache(self):
        self.call()
        new = fixture()
        pull(new)["headRefOid"] = "d" * 40
        pull(new)["commits"]["nodes"][0]["commit"]["oid"] = "d" * 40
        self.server.payload = new
        self.assertEqual(self.call()["head"], "a" * 40)
        self.assertEqual(self.call("--fresh")["head"], "d" * 40)
        self.assertEqual(self.call()["head"], "d" * 40)
        self.assertEqual(self.server.requests, 2)

    def test_three_watchers_share_fast_refresh_and_update_passive_reader(self):
        self.server.payload = fixture(status="QUEUED", conclusion=None, rollup="PENDING")
        processes = [subprocess.Popen([*self.command, "--wait", "--timeout", "9"],
                     env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(3)]
        def cleanup():
            for process in processes:
                if process.poll() is None: process.kill()
                process.communicate()
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 3
        while self.server.requests == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.server.requests, 1)
        with self.server.guard:
            self.server.payload = fixture()
        start = time.monotonic()
        for process in processes:
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stderr or stdout)
            state = json.loads(stdout)
            self.assertTrue(state["changed"])
            self.assertEqual(state["ci"], "CHECKS_PASS")
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(self.server.requests, 2)
        self.assertEqual(self.call()["ci"], "CHECKS_PASS")
        self.assertEqual(self.server.requests, 2)

    def test_concurrent_claims_have_one_owner_and_release_is_offline(self):
        processes = [subprocess.Popen([*self.command, "--claim", f"worker-{i}",
                      "--contact", f"local:worker-{i}", "--after", "example/api#124",
                      "--intent", "waiting", "--onto", "feature/dependency"],
                     env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for i in range(3)]
        def cleanup():
            for process in processes:
                if process.poll() is None: process.kill()
                process.communicate()
        self.addCleanup(cleanup)
        successes = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=10)
            state = json.loads(stdout)
            if process.returncode == 0:
                successes.append(state)
            else:
                self.assertEqual(process.returncode, 1, stderr or stdout)
                self.assertEqual(state["state"], "ERROR")
        self.assertEqual(len(successes), 1)
        claim = successes[0]["coordination"]["claim"]
        self.assertEqual(claim["after"], ["example/api#124"])
        self.assertEqual(claim["onto"], "feature/dependency")
        self.assertEqual(claim["intent"], "waiting")
        self.assertEqual(self.call()["coordination"]["claim"]["owner"], claim["owner"])
        self.assertEqual(self.server.requests, 1)
        self.assertTrue(self.call("--release", claim["owner"])["released"])
        self.assertEqual(self.server.requests, 1)
        self.assertIsNone(self.call()["coordination"]["claim"])
        self.assertEqual(self.server.requests, 1)

    def test_api_and_cached_graphql_errors_are_never_fresh_success(self):
        self.server.error = 400
        result = self.call(expected=1)
        self.assertEqual(result["state"], "ERROR")
        self.server.error = None
        self.server.payload = {"errors": [{"message": "synthetic error"}]}
        result = self.call("--fresh", expected=1)
        self.assertEqual(result["state"], "ERROR")
        self.assertNotIn("synthetic-account", json.dumps(result))

    def test_wait_cli_has_one_output_and_bounded_timeout(self):
        start = time.monotonic()
        state = self.call("--wait", "--timeout", "0.8")
        self.assertFalse(state["changed"])
        self.assertLess(time.monotonic() - start, 1.5)

    def test_wait_timeout_bounds_initial_request(self):
        self.server.delay = 1
        start = time.monotonic()
        state = self.call("--wait", "--timeout", "0.2", expected=1)
        self.assertEqual(state["state"], "ERROR")
        self.assertLess(time.monotonic() - start, 0.8)

    def test_bad_cache_location_reports_json_error(self):
        invalid = self.root / "not-a-directory"
        invalid.write_text("fixture")
        state = self.call(env=dict(self.env, XDG_CACHE_HOME=str(invalid)), expected=1)
        self.assertEqual(state["state"], "ERROR")
        self.assertEqual(state["error"], "Local cache is unavailable")
        self.assertEqual(self.server.requests, 0)

    def test_malformed_success_response_returns_json_error(self):
        for kind in ["missing-head", "missing-commit", "bad-contexts", "bad-page-info"]:
            with self.subTest(kind=kind):
                data = fixture()
                pr = pull(data)
                commit = pr["commits"]["nodes"][0]["commit"]
                if kind == "missing-head": del pr["headRefOid"]
                if kind == "missing-commit": del commit["oid"]
                if kind == "bad-contexts": commit["statusCheckRollup"]["contexts"] = ["invalid"]
                if kind == "bad-page-info": commit["statusCheckRollup"]["contexts"]["pageInfo"] = ["invalid"]
                self.server.payload = data
                result = self.call("--fresh", expected=1)
                self.assertEqual(result["state"], "ERROR")
                self.assertNotIn("ci", result)

    def paged_fixture(self):
        first, second = fixture(rollup="FAILURE"), fixture(conclusion="FAILURE", rollup="FAILURE")
        first_contexts = pull(first)["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
        prototype = first_contexts["nodes"][0]
        first_contexts["nodes"] = [dict(prototype, id=f"check-{i}", name=f"CI {i}") for i in range(100)]
        first_contexts.update(totalCount=101, pageInfo={"hasNextPage": True, "endCursor": "cursor-100"})
        second_contexts = pull(second)["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
        second_contexts["nodes"][0].update(id="check-100", name="CI 100")
        second_contexts.update(totalCount=101, pageInfo={"hasNextPage": False, "endCursor": "cursor-101"})
        return first, second

    def test_all_pages_include_late_failure_and_oldest_age(self):
        first, second = self.paged_fixture()
        self.server.payload, self.server.pages = first, {"cursor-100": second}
        self.server.date_offsets = {None: 12, "cursor-100": 1}
        state = self.call()
        self.assertFalse(state["incomplete"])
        self.assertEqual(state["ci"], "CHECKS_FAILED")
        self.assertEqual(state["checks"]["passed"], 100)
        self.assertEqual(state["checks"]["failed"], 1)
        self.assertEqual(state["failed_checks"], ["CI 100"])
        self.assertGreaterEqual(time.time() - state["observed_at"], 11)
        self.assertEqual(self.server.requests, 2)
        self.call("--fresh")
        self.assertEqual(self.server.requests, 4)
        self.call()
        self.assertEqual(self.server.requests, 4)

    def test_bad_pagination_or_head_race_never_returns_mixed_success(self):
        for kind in ["missing-cursor", "repeated-cursor", "head-race", "page-error", "count-change"]:
            with self.subTest(kind=kind):
                first, second = self.paged_fixture()
                a = pull(first)["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
                b = pull(second)["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
                if kind == "missing-cursor": a["pageInfo"]["endCursor"] = None
                if kind == "repeated-cursor":
                    a["totalCount"] = b["totalCount"] = 102
                    b["pageInfo"] = {"hasNextPage": True, "endCursor": "cursor-100"}
                if kind == "head-race": pull(second)["headRefOid"] = "d" * 40
                if kind == "page-error": second = {"errors": [{"message": "fixture page error"}]}
                if kind == "count-change": b["totalCount"] = 102
                self.server.payload, self.server.pages = first, {"cursor-100": second}
                state = self.call("--fresh", expected=1)
                self.assertEqual(state["state"], "ERROR")
                self.assertNotIn("ci", state)

    def test_cross_page_metadata_change_rejected_and_cached_race_self_heals(self):
        first, second = self.paged_fixture()
        pull(second)["reviewDecision"] = "CHANGES_REQUESTED"
        self.server.payload, self.server.pages = first, {"cursor-100": second}
        state = self.call("--fresh", expected=1)
        self.assertEqual(state["state"], "ERROR")
        self.assertEqual(state["error_code"], "PAGINATION_RACE")
        # Clear cached paged responses before exercising force-push lag self-healing on a clean read.
        shutil.rmtree(self.root / "cache" / "pr-state" / "responses", ignore_errors=True)
        lagged = fixture()
        pull(lagged)["headRefOid"] = "d" * 40
        self.server.pages = {}
        self.server.payload = lagged
        converged = fixture()
        pull(converged)["headRefOid"] = "d" * 40
        pull(converged)["commits"]["nodes"][0]["commit"]["oid"] = "d" * 40
        original_do_post = Handler.do_POST
        seen = {"count": 0}
        def swap_after_first(handler_self):
            seen["count"] += 1
            if seen["count"] >= 2:
                handler_self.server.payload = converged
            return original_do_post(handler_self)
        with patch.object(Handler, "do_POST", swap_after_first):
            healed = self.call()
        self.assertEqual(healed["head"], "d" * 40)
        self.assertEqual(healed["ci"], "CHECKS_PASS")
        self.assertEqual(seen["count"], 2)

    def test_compact_json_shares_cache_and_renew_works_with_wait(self):
        data = fixture()
        pull(data).update(
            isMergeQueueEnabled=True,
            mergeQueue={"entries": {"totalCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": [
                {"position": 1, "state": "QUEUED", "pullRequest": {"number": 124}, "headCommit": None}
            ]}},
        )
        self.server.payload = data
        full = self.call("--claim", "worker-a", "--contact", "local:worker-a", "--intent", "landing")
        self.assertIn("entries", full["merge_queue"])
        compact = self.call("--compact")
        self.assertNotIn("entries", compact["merge_queue"])
        self.assertEqual(compact["coordination"]["claim"]["intent"], "landing")
        self.assertEqual(self.server.requests, 1)
        # --renew composes with --wait and preserves landing intent without resetting the plan.
        waited = self.call("--renew", "worker-a", "--wait", "--timeout", "0.8")
        self.assertFalse(waited["changed"])
        self.assertEqual(waited["wait_result"], "timeout")
        self.assertEqual(waited["coordination"]["claim"]["intent"], "landing")
        self.assertTrue(waited["coordination"]["renewed"])

    def test_relative_xdg_cache_home_and_cache_pruning(self):
        with patch.dict(os.environ, {"XDG_CACHE_HOME": ""}, clear=False):
            self.assertEqual(module.cache_root(), Path.home() / ".cache" / "pr-state")
        with patch.dict(os.environ, {"XDG_CACHE_HOME": "relative/cache"}, clear=False):
            self.assertEqual(module.cache_root(), Path.home() / ".cache" / "pr-state")
        self.call()
        cache_dir = self.root / "cache" / "pr-state"
        self.assertTrue((cache_dir / "locks").is_dir())
        old_resp = cache_dir / "responses" / "gh" / "stale-response"
        old_resp.parent.mkdir(parents=True, exist_ok=True)
        old_resp.write_text("stale")
        old_time = time.time() - 7200
        os.utime(old_resp, (old_time, old_time))
        stamp = cache_dir / ".pruned_at"
        if stamp.exists():
            os.utime(stamp, (old_time, old_time))
        module.maybe_prune_cache(cache_dir)
        self.assertFalse(old_resp.exists())

    def test_version_flag_text_json_and_observation_tool_version(self):
        expected_sha = hashlib.sha256((ROOT / "pr_state.py").read_bytes()).hexdigest()
        text = subprocess.run([sys.executable, str(ROOT / "pr_state.py"), "--version"],
                              env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertEqual(text.stdout.strip(), f"pr-state {module.VERSION} ({expected_sha[:12]})")
        payload = subprocess.run([sys.executable, str(ROOT / "pr_state.py"), "--version", "--json"],
                                 env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(payload.returncode, 0, payload.stderr)
        parsed = json.loads(payload.stdout)
        self.assertEqual(parsed, {"name": "pr-state", "version": module.VERSION, "sha256": expected_sha})
        for bad_args in (["example/api", "123", "--version"], ["--version", "--timeout", "5"], ["--version", "--claim", ""]):
            bad = subprocess.run([sys.executable, str(ROOT / "pr_state.py"), *bad_args],
                                 env=self.env, capture_output=True, text=True, timeout=10)
            self.assertEqual(bad.returncode, 2, bad_args)
        self.assertEqual(self.server.requests, 0)
        state = self.call()
        self.assertEqual(state["tool_version"], module.VERSION)

    def test_v030_sanitization_url_host_validation_commit_branch_claims_and_stats(self):
        # Host/repo validation in parse_actions_ids blocks spoofed third-party URLs.
        self.assertEqual(
            module.parse_actions_ids("https://github.com/example/api/actions/runs/55/job/100", slug="example/api"),
            (55, 100),
        )
        self.assertEqual(
            module.parse_actions_ids("https://evil.example/example/api/actions/runs/55/job/100", slug="example/api"),
            (None, None),
        )
        self.assertEqual(
            module.parse_actions_ids("https://github.com/other/repo/actions/runs/55/job/100", slug="example/api"),
            (None, None),
        )
        # Missing enabled mergeQueue marks entries_complete=False.
        mq_missing = fixture()
        pull(mq_missing).update(isMergeQueueEnabled=True, mergeQueue=None)
        self.assertFalse(module.normalize(mq_missing, None, "example/api")["merge_queue"]["entries_complete"])
        # Control characters and overly long descriptions/titles are sanitized and truncated.
        self.assertEqual(module.sanitize_text("hello\x00\n  world\x1b[31m"), "hello world [31m")
        self.assertLessEqual(len(module.sanitize_text("x" * 400)), module.MAX_TEXT_LEN)
        # Commit observation via CLI --commit works through the shared cache.
        commit_oid = "a" * 40
        commit_payload = {"data": {"repository": {"object": {
            "__typename": "Commit", "oid": commit_oid,
            "url": f"https://github.com/example/api/commit/{commit_oid}",
            "committedDate": "2026-12-24T12:00:00Z",
            "statusCheckRollup": {"state": "SUCCESS", "contexts": {
                "totalCount": 1, "pageInfo": {"hasNextPage": False},
                "nodes": [{"__typename": "CheckRun", "id": "c-1", "name": "build", "title": "All green",
                           "status": "COMPLETED", "conclusion": "SUCCESS",
                           "detailsUrl": "https://github.com/example/api/actions/runs/7/job/8"}],
            }},
        }}}}
        self.server.payload = commit_payload
        res = subprocess.run(
            [sys.executable, str(ROOT / "pr_state.py"), "example/api", "--commit", commit_oid, "--json"],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        parsed_commit = json.loads(res.stdout)
        self.assertEqual(parsed_commit["kind"], "commit")
        self.assertEqual(parsed_commit["ci"], "CHECKS_PASS")
        # Branch observation via CLI --branch works and reports merge queue + coordination.
        branch_payload = {"data": {"repository": {
            "ref": {"name": "dev", "target": commit_payload["data"]["repository"]["object"]},
            "mergeQueue": {"entries": {"totalCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": [
                {"position": 1, "state": "QUEUED", "pullRequest": {"number": 124}, "headCommit": None}
            ]}},
        }}}
        self.server.payload = branch_payload
        res_b = subprocess.run(
            [sys.executable, str(ROOT / "pr_state.py"), "example/api", "--branch", "dev", "--json", "--compact"],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(res_b.returncode, 0, res_b.stderr or res_b.stdout)
        parsed_branch = json.loads(res_b.stdout)
        self.assertEqual(parsed_branch["kind"], "branch")
        self.assertEqual(parsed_branch["tip"], commit_oid)
        self.assertEqual(parsed_branch["merge_queue"]["length"], 1)
        # Offline --stats reports recorded reads and --reset clears them.
        stats_res = subprocess.run(
            [sys.executable, str(ROOT / "pr_state.py"), "--stats", "--json"],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(stats_res.returncode, 0, stats_res.stderr)
        stats = json.loads(stats_res.stdout)
        self.assertGreaterEqual(stats["commit_reads"], 1)
        self.assertGreaterEqual(stats["branch_reads"], 1)
        reset_res = subprocess.run(
            [sys.executable, str(ROOT / "pr_state.py"), "--stats", "--reset", "--json"],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(json.loads(reset_res.stdout)["commit_reads"], 0)
        # Corrupt peer claim degrades cleanly in observe() instead of hiding GitHub state.
        self.server.payload = fixture()
        self.call("--claim", "worker-a", "--contact", "local:worker-a")
        coord_dir = next((self.root / "cache" / "pr-state" / "coordination").iterdir())
        (coord_dir / "999.json").write_text("{corrupt")
        degraded = self.call()
        self.assertEqual(degraded["ci"], "CHECKS_PASS")
        self.assertEqual(degraded["coordination"]["error_code"], "COORDINATION_INVALID")
        self.assertFalse(degraded["coordination"]["ahead_complete"])


if __name__ == "__main__":
    unittest.main()
