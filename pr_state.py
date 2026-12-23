#!/usr/bin/env python3
"""Read-only shared PR observations and private local coordination using GitHub CLI's HTTP cache."""

import argparse
from contextlib import contextmanager
import datetime as dt
import email.parser
import email.utils
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time


VERSION = "0.2.0"
TTL = 30
WATCH_TTL = 5
PRUNE_INTERVAL = 3600
RESPONSE_RETENTION = 3600
CLAIM_RETENTION = 7 * 86400
LEGACY_LOCK_RETENTION = 7 * 86400
STALE_TIMEOUT_GRACE = 15
TOKEN_VERSION = "v1"
FINGERPRINT_GROUPS = ("head", "target", "ci", "review", "merge", "queue", "turn", "claim")
PR_REF_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
ACTIONS_URL_RE = re.compile(r"/actions/runs/([0-9]+)(?:/job/([0-9]+))?")
ALLOWED_GRAPHQL_ERROR_TYPES = {
    "NOT_FOUND": ("PR_UNAVAILABLE", "Pull request or repository was not found", False),
    "FORBIDDEN": ("ACCESS_DENIED", "GitHub denied access to the pull request", False),
    "INSUFFICIENT_SCOPES": ("ACCESS_DENIED", "GitHub token lacks required scopes", False),
    "RATE_LIMITED": ("RATE_LIMITED", "GitHub API rate limit reached", True),
    "SERVICE_UNAVAILABLE": ("HTTP_ERROR", "GitHub API is temporarily unavailable", True),
}
IN_FLIGHT_CI_STATES = {"NO_CHECKS", "CHECKS_PENDING", "CHECKS_QUEUED", "CHECKS_RUNNING"}
TERMINAL_PR_STATES = {"MERGED", "CLOSED"}

QUERY = """query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      id number url state isDraft headRefOid headRefName baseRefOid baseRefName
      mergedAt mergeCommit { oid } potentialMergeCommit { oid }
      autoMergeRequest { mergeMethod }
      headRepository { nameWithOwner }
      mergeable mergeStateStatus reviewDecision
      isMergeQueueEnabled isInMergeQueue
      mergeQueueEntry {
        position state enqueuedAt
        baseCommit { oid }
        headCommit {
          oid
          statusCheckRollup {
            state
            contexts(first: 100) {
              totalCount pageInfo { hasNextPage }
              nodes {
                __typename
                ... on CheckRun { id databaseId name status conclusion detailsUrl startedAt completedAt checkSuite { createdAt app { slug } } }
                ... on StatusContext { id context state targetUrl description createdAt }
              }
            }
          }
        }
      }
      mergeQueue {
        entries(first: 100) {
          totalCount pageInfo { hasNextPage }
          nodes { position state pullRequest { number } headCommit { oid } }
        }
      }
      timelineItems(last: 1, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT]) {
        nodes { ... on RemovedFromMergeQueueEvent { createdAt reason beforeCommit { oid } } }
      }
      reviewThreads(first: 100) {
        totalCount pageInfo { hasNextPage }
        nodes { isResolved isOutdated }
      }
      baseRef { target { oid } }
      commits(last: 1) { nodes { commit {
        oid
        statusCheckRollup {
          state
          contexts(first: 100, after: $cursor) {
            totalCount pageInfo { hasNextPage endCursor }
            nodes {
              __typename
              ... on CheckRun { id databaseId name status conclusion detailsUrl startedAt completedAt isRequired(pullRequestNumber: $number) checkSuite { createdAt app { slug } } }
              ... on StatusContext { id context state targetUrl description createdAt isRequired(pullRequestNumber: $number) }
            }
          }
        }
      } } }
    }
  }
}"""


class StateError(Exception):
    """Structured observation or local coordination failure."""

    def __init__(self, message, *, code="ERROR", retryable=False, retry_after=None):
        """Initialize an error with a safe machine-readable code and retry hint."""
        super().__init__(message)
        self.code = code
        self.retryable = bool(retryable)
        self.retry_after = retry_after


def source_sha256():
    """Return the SHA-256 hex digest of this script file, or None if unavailable."""
    try:
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    except OSError:
        return None


def is_strict_int(value):
    """Return True only for integers that are not booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_finite_number(value):
    """Return True only for finite int/float values that are not booleans."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def private_directory(path):
    """Ensure a private user-owned non-symlink directory with mode 0700."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise StateError("Cache directory must be owned by the current user and not a symlink",
                         code="CACHE_UNAVAILABLE")
    if stat.S_IMODE(info.st_mode) != 0o700:
        path.chmod(0o700)
    return path


def cache_root():
    """Resolve the private pr-state cache root, honoring absolute XDG_CACHE_HOME only."""
    value = os.environ.get("XDG_CACHE_HOME")
    base = Path(value) if value and Path(value).is_absolute() else Path.home() / ".cache"
    return private_directory(base / "pr-state")


def parse_retry_after(headers):
    """Extract a bounded non-negative retry-after delay in seconds from HTTP headers."""
    retry_after = headers.get("Retry-After")
    if retry_after is not None:
        text = retry_after.strip()
        if text.isdigit():
            return min(int(text), 3600)
        try:
            when = email.utils.parsedate_to_datetime(text)
            if when.tzinfo is None:
                when = when.replace(tzinfo=dt.timezone.utc)
            return max(0, min(int(when.timestamp() - time.time()), 3600))
        except (TypeError, ValueError, OverflowError):
            pass
    reset = headers.get("X-RateLimit-Reset")
    if reset and reset.strip().isdigit():
        return max(0, min(int(reset.strip()) - int(time.time()), 3600))
    return None


def split_http_response(raw):
    """Strip any interim 1xx or proxy CONNECT header blocks and return (status, headers, body)."""
    rest = raw
    while True:
        parts = re.split(r"\r?\n\r?\n", rest, maxsplit=1)
        if len(parts) != 2:
            return None, None, None
        header_block, body = parts
        status_line, _, header_text = header_block.partition("\n")
        match = re.match(r"HTTP/\S+\s+(\d{3})\b(.*)$", status_line.strip())
        if not match:
            return None, None, None
        status = int(match.group(1))
        reason = match.group(2).strip().lower()
        if (100 <= status < 200 or (status == 200 and "connection established" in reason)) and body.lstrip().startswith("HTTP/"):
            rest = body.lstrip()
            continue
        headers = email.parser.Parser().parsestr(header_text)
        return status, headers, body


def classify_http_error(status, headers):
    """Map a non-200 HTTP status and safe response headers into a StateError."""
    retry_after = parse_retry_after(headers) if headers else None
    remaining = headers.get("X-RateLimit-Remaining") if headers else None
    if status == 401:
        return StateError("GitHub authentication is required; check gh auth status", code="AUTH_REQUIRED")
    if status == 429 or (status == 403 and (remaining == "0" or retry_after is not None)):
        return StateError("GitHub API rate limit reached", code="RATE_LIMITED",
                          retryable=True, retry_after=retry_after)
    if status == 403:
        return StateError("GitHub denied access to the pull request", code="ACCESS_DENIED")
    if status == 404:
        return StateError("Pull request or repository was not found", code="PR_UNAVAILABLE")
    if status >= 500:
        return StateError(f"GitHub returned HTTP {status}; no fresh state is available",
                          code="HTTP_ERROR", retryable=True, retry_after=retry_after)
    return StateError(f"GitHub returned HTTP {status}; no fresh state is available", code="HTTP_ERROR")


def classify_graphql_errors(errors, headers=None):
    """Map GraphQL error entries into a sanitized StateError without leaking sensitive text."""
    retry_after = parse_retry_after(headers) if headers else None
    if isinstance(errors, list):
        for entry in errors:
            if not isinstance(entry, dict):
                continue
            error_type = entry.get("type")
            if error_type in ALLOWED_GRAPHQL_ERROR_TYPES:
                code, message, retryable = ALLOWED_GRAPHQL_ERROR_TYPES[error_type]
                return StateError(message, code=code, retryable=retryable,
                                  retry_after=retry_after if code == "RATE_LIMITED" else None)
    return StateError("GitHub GraphQL returned errors; no fresh state is available", code="GRAPHQL_ERROR")


def parse_response(raw):
    """Parse an HTTP response from `gh api --include` into (data, observed_timestamp)."""
    status, headers, body = split_http_response(raw)
    if status is None:
        raise StateError("GitHub returned an invalid HTTP response", code="INVALID_RESPONSE")
    if status != 200:
        raise classify_http_error(status, headers)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as error:
        raise StateError("GitHub returned invalid JSON", code="INVALID_RESPONSE") from error
    if not isinstance(data, dict):
        raise StateError("GitHub returned an invalid GraphQL response", code="INVALID_RESPONSE")
    if data.get("errors"):
        raise classify_graphql_errors(data.get("errors"), headers)
    observed = None
    try:
        date = email.utils.parsedate_to_datetime(headers["Date"])
        if date.tzinfo is None:
            date = date.replace(tzinfo=dt.timezone.utc)
        if date.timestamp() <= time.time() + 5:
            observed = date.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    return data, observed


def parse_actions_ids(url):
    """Extract (run_id, job_id) integers from a GitHub Actions URL, or (None, None)."""
    if not isinstance(url, str):
        return None, None
    match = ACTIONS_URL_RE.search(url)
    if not match:
        return None, None
    return int(match.group(1)), (int(match.group(2)) if match.group(2) else None)


def check_page(data, expected_number=None):
    """Validate one GraphQL PR page and return (pr, commit, rollup, contexts)."""
    try:
        pr = data["data"]["repository"]["pullRequest"]
        if not isinstance(pr, dict):
            raise KeyError("pullRequest")
        if not is_strict_int(pr.get("number")) or pr["number"] <= 0:
            raise TypeError("Invalid PR number")
        if expected_number is not None and pr["number"] != expected_number:
            raise StateError("GitHub returned a mismatched PR number", code="INVALID_RESPONSE")
        for key in ("url", "state", "headRefOid", "baseRefName"):
            if not isinstance(pr.get(key), str) or not pr[key]:
                raise TypeError(f"Invalid {key}")
        if not isinstance(pr.get("isDraft"), bool):
            raise TypeError("Invalid isDraft")
        commit = pr["commits"]["nodes"][-1]["commit"]
        if not isinstance(commit, dict) or not isinstance(commit.get("oid"), str) or not commit["oid"]:
            raise TypeError("Invalid commit")
        if "statusCheckRollup" not in commit:
            raise TypeError("Missing statusCheckRollup")
        rollup = commit["statusCheckRollup"]
        if rollup is None:
            return pr, commit, None, None
        if not isinstance(rollup, dict):
            raise TypeError("Invalid statusCheckRollup")
        contexts = rollup.get("contexts")
        if not isinstance(contexts, dict):
            raise TypeError("Invalid contexts")
        total = contexts.get("totalCount")
        page_info = contexts.get("pageInfo")
        nodes = contexts.get("nodes")
        if (not is_strict_int(total) or total < 0 or not isinstance(page_info, dict)
                or not isinstance(page_info.get("hasNextPage"), bool) or not isinstance(nodes, list)):
            raise TypeError("Invalid contexts pagination metadata")
        return pr, commit, rollup, contexts
    except StateError:
        raise
    except (KeyError, IndexError, TypeError, AttributeError) as error:
        raise StateError("PR unavailable or GitHub returned incomplete PR data",
                         code="PR_UNAVAILABLE" if isinstance(error, KeyError) and str(error) == "'pullRequest'" else "INVALID_RESPONSE") from error


def evaluate_rollup(rollup, *, head_matches=True):
    """Normalize a statusCheckRollup object into counts, CI state, structured failures, and requirements."""
    counts = dict(passed=0, neutral=0, skipped=0, failed=0, queued=0, running=0, pending=0, unknown=0)
    requirements = {
        "scope": "observed_contexts",
        "required_passed": 0, "required_neutral": 0, "required_skipped": 0,
        "required_failed": 0, "required_pending": 0, "optional_failed": 0, "unknown": 0,
    }
    if rollup is None:
        incomplete = not head_matches
        ci = "CHECKS_INCOMPLETE" if incomplete else "NO_CHECKS"
        return ci, counts, [], [], requirements, incomplete

    contexts = rollup.get("contexts")
    if not isinstance(contexts, dict):
        raise StateError("GitHub returned invalid check contexts", code="INVALID_RESPONSE")
    nodes = contexts.get("nodes")
    total = contexts.get("totalCount")
    page_info = contexts.get("pageInfo")
    if (not isinstance(nodes, list) or not is_strict_int(total) or total < 0
            or not isinstance(page_info, dict) or not isinstance(page_info.get("hasNextPage"), bool)):
        raise StateError("GitHub returned invalid check pagination metadata", code="INVALID_RESPONSE")

    incomplete = (not head_matches or page_info["hasNextPage"] or total != len(nodes))
    failures = []
    check_failures = []
    latest_by_app_name = {}
    parsed_runs = []

    for item in nodes:
        if not isinstance(item, dict):
            counts["unknown"] += 1
            requirements["unknown"] += 1
            continue
        typename = item.get("__typename")
        required = item.get("isRequired")
        if not isinstance(required, bool):
            required = None
        if typename == "CheckRun":
            name = item.get("name") or "unnamed check"
            status = item.get("status")
            conclusion = item.get("conclusion")
            url = item.get("detailsUrl")
            suite = item.get("checkSuite") if isinstance(item.get("checkSuite"), dict) else {}
            app = (suite.get("app") or {}).get("slug") if isinstance(suite.get("app"), dict) else None
            suite_created = suite.get("createdAt") if isinstance(suite.get("createdAt"), str) else None
            started_at = item.get("startedAt") if isinstance(item.get("startedAt"), str) else None
            completed_at = item.get("completedAt") if isinstance(item.get("completedAt"), str) else None
            db_id = item.get("databaseId") if is_strict_int(item.get("databaseId")) else 0
            order_ts = suite_created or started_at or ""
            if status == "COMPLETED":
                bucket = {"SUCCESS": "passed", "NEUTRAL": "neutral", "SKIPPED": "skipped"}.get(
                    conclusion, "failed" if conclusion in {
                        "FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"
                    } else "unknown")
            else:
                bucket = {"IN_PROGRESS": "running", "QUEUED": "queued", "WAITING": "queued",
                          "REQUESTED": "queued", "PENDING": "pending"}.get(status, "unknown")
            if app and order_ts:
                rank = (order_ts, db_id)
                key = (app, name)
                prev = latest_by_app_name.get(key)
                if prev is None or rank > prev[0]:
                    latest_by_app_name[key] = (rank, {
                        "id": item.get("id"), "status": status, "conclusion": conclusion, "url": url,
                    })
            entry_meta = (app, name, order_ts, db_id, item, status, conclusion, url, required, started_at, completed_at)
        elif typename == "StatusContext":
            name = item.get("context") or "unnamed status"
            status = item.get("state")
            conclusion = status
            url = item.get("targetUrl")
            bucket = {"SUCCESS": "passed", "FAILURE": "failed", "ERROR": "failed",
                      "PENDING": "pending", "EXPECTED": "pending"}.get(status, "unknown")
            entry_meta = (None, name, "", 0, item, status, conclusion, url, required, item.get("createdAt"), None)
        else:
            name, bucket = "unknown context", "unknown"
            entry_meta = None

        counts[bucket] += 1
        if required is True:
            if bucket == "passed":
                requirements["required_passed"] += 1
            elif bucket == "neutral":
                requirements["required_neutral"] += 1
            elif bucket == "skipped":
                requirements["required_skipped"] += 1
            elif bucket == "failed":
                requirements["required_failed"] += 1
            elif bucket in {"queued", "running", "pending"}:
                requirements["required_pending"] += 1
            else:
                requirements["unknown"] += 1
        elif required is False:
            if bucket == "failed":
                requirements["optional_failed"] += 1
            elif bucket == "unknown":
                requirements["unknown"] += 1
        else:
            requirements["unknown"] += 1

        if bucket == "failed" and entry_meta is not None:
            failures.append(name)
            parsed_runs.append(entry_meta)

    for app, name, order_ts, db_id, item, status, conclusion, url, required, started_at, completed_at in parsed_runs:
        run_id, job_id = parse_actions_ids(url)
        later_attempt = None
        if item.get("__typename") == "CheckRun" and conclusion in {"CANCELLED", "STALE"} and app and order_ts:
            latest = latest_by_app_name.get((app, name))
            if latest and latest[0] > (order_ts, db_id) and latest[1].get("id") != item.get("id"):
                later_attempt = latest[1]
        failure_record = {
            "id": item.get("id"),
            "kind": item.get("__typename"),
            "name": name,
            "status": status,
            "conclusion": conclusion,
            "required": required,
            "app": app,
            "url": url,
            "run_id": run_id,
            "job_id": job_id,
            "started_at": started_at,
            "completed_at": completed_at,
            "later_attempt": later_attempt,
        }
        if item.get("__typename") == "StatusContext" and item.get("description"):
            failure_record["description"] = item.get("description")
        check_failures.append(failure_record)

    incomplete = bool(incomplete or counts["unknown"])
    aggregate = rollup.get("state")
    if incomplete:
        ci = "CHECKS_INCOMPLETE"
    elif counts["failed"] or aggregate in {"FAILURE", "ERROR"}:
        ci = "CHECKS_FAILED"
    elif counts["running"]:
        ci = "CHECKS_RUNNING"
    elif counts["queued"]:
        ci = "CHECKS_QUEUED"
    elif counts["pending"] or aggregate in {"PENDING", "EXPECTED"}:
        ci = "CHECKS_PENDING"
    elif nodes and aggregate == "SUCCESS":
        ci = "CHECKS_PASS"
    elif not nodes and aggregate is None:
        ci = "NO_CHECKS"
    else:
        ci = "CHECKS_UNKNOWN"
    return ci, counts, failures, check_failures, requirements, incomplete


def merge_queue(pr):
    """Normalize the target branch's merge queue, candidate checks, and latest removal event."""
    def oid(entry, key):
        """Extract a nested commit OID string if present."""
        return (entry.get(key) or {}).get("oid") if isinstance(entry.get(key), dict) else None

    own = pr.get("mergeQueueEntry") if isinstance(pr.get("mergeQueueEntry"), dict) else {}
    listed_container = pr.get("mergeQueue") if isinstance(pr.get("mergeQueue"), dict) else {}
    listed = listed_container.get("entries") if isinstance(listed_container.get("entries"), dict) else {}
    raw_nodes = listed.get("nodes") or []
    entries = []
    seen_prs = set()
    seen_positions = set()
    entries_complete = True

    for node in raw_nodes:
        if not isinstance(node, dict):
            entries_complete = False
            continue
        pos = node.get("position")
        if not is_strict_int(pos) or pos <= 0:
            raise StateError("GitHub returned an invalid merge queue position", code="INVALID_RESPONSE")
        node_pr = node.get("pullRequest")
        if not isinstance(node_pr, dict) or not is_strict_int(node_pr.get("number")):
            entries_complete = False
            continue
        pr_number = node_pr["number"]
        if pr_number in seen_prs or pos in seen_positions:
            entries_complete = False
            continue
        seen_prs.add(pr_number)
        seen_positions.add(pos)
        entries.append({
            "pr": pr_number, "position": pos,
            "state": node.get("state"), "candidate": oid(node, "headCommit"),
        })
    entries.sort(key=lambda entry: entry["position"])

    total = listed.get("totalCount", len(entries))
    if not is_strict_int(total) or total < 0:
        raise StateError("GitHub returned an invalid merge queue count", code="INVALID_RESPONSE")
    page_info = listed.get("pageInfo") if isinstance(listed.get("pageInfo"), dict) else {}
    if page_info.get("hasNextPage") or len(entries) != total:
        entries_complete = False
    if pr.get("isInMergeQueue") is True and not own:
        entries_complete = False

    candidate_head = own.get("headCommit") if isinstance(own.get("headCommit"), dict) else None
    candidate_oid = candidate_head.get("oid") if candidate_head else None
    candidate_ci = None
    candidate_checks = None
    candidate_failures = []
    candidate_incomplete = False
    if candidate_head and "statusCheckRollup" in candidate_head:
        cand_ci, cand_counts, _, cand_failures, _, cand_incomplete = evaluate_rollup(
            candidate_head.get("statusCheckRollup"), head_matches=True)
        candidate_ci = cand_ci
        candidate_checks = cand_counts
        candidate_failures = cand_failures
        candidate_incomplete = cand_incomplete

    last_removal = None
    timeline = pr.get("timelineItems") if isinstance(pr.get("timelineItems"), dict) else {}
    for item in timeline.get("nodes") or []:
        if isinstance(item, dict) and (item.get("reason") or item.get("createdAt")):
            before = item.get("beforeCommit") if isinstance(item.get("beforeCommit"), dict) else {}
            last_removal = {
                "at": item.get("createdAt"),
                "reason": item.get("reason"),
                "commit": before.get("oid"),
            }

    return {
        "enabled": bool(pr.get("isMergeQueueEnabled")),
        "position": own.get("position"),
        "state": own.get("state"),
        "candidate": candidate_oid,
        "candidate_base": oid(own, "baseCommit"),
        "enqueued_at": own.get("enqueuedAt"),
        "length": total,
        "entries": entries,
        "entries_complete": entries_complete,
        "candidate_ci": candidate_ci,
        "candidate_checks": candidate_checks,
        "candidate_failures": candidate_failures,
        "candidate_incomplete": candidate_incomplete,
        "last_removal": last_removal,
    }


def parse_review_threads(pr):
    """Normalize pullRequest.reviewThreads into unresolved counts and completeness, or None if absent."""
    if "reviewThreads" not in pr:
        return None
    threads = pr.get("reviewThreads")
    if not isinstance(threads, dict):
        return {"total": 0, "unresolved": 0, "outdated_unresolved": 0, "complete": False}
    total = threads.get("totalCount")
    nodes = threads.get("nodes")
    page_info = threads.get("pageInfo") if isinstance(threads.get("pageInfo"), dict) else {}
    if not is_strict_int(total) or total < 0 or not isinstance(nodes, list):
        return {"total": 0, "unresolved": 0, "outdated_unresolved": 0, "complete": False}
    unresolved = 0
    outdated_unresolved = 0
    complete = not bool(page_info.get("hasNextPage")) and len(nodes) == total
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("isResolved"), bool):
            complete = False
            continue
        if not node["isResolved"]:
            unresolved += 1
            if node.get("isOutdated") is True:
                outdated_unresolved += 1
    return {
        "total": total,
        "unresolved": unresolved,
        "outdated_unresolved": outdated_unresolved,
        "complete": complete,
    }


def normalize(data, observed, slug, *, expected_number=None):
    """Normalize a verified GraphQL PR response into the public pr-state dictionary."""
    try:
        pr, commit, rollup, _ = check_page(data, expected_number=expected_number)
        head_matches = commit["oid"] == pr["headRefOid"]
        ci, counts, failures, check_failures, requirements, incomplete = evaluate_rollup(
            rollup, head_matches=head_matches)
        raw_review = pr.get("reviewDecision")
        merge_commit = pr.get("mergeCommit") if isinstance(pr.get("mergeCommit"), dict) else {}
        potential_merge = pr.get("potentialMergeCommit") if isinstance(pr.get("potentialMergeCommit"), dict) else {}
        auto_merge = pr.get("autoMergeRequest") if isinstance(pr.get("autoMergeRequest"), dict) else {}
        return {
            "id": pr.get("id"),
            "pr": f"{slug}#{pr['number']}",
            "url": pr["url"],
            "tool_version": VERSION,
            "head": pr["headRefOid"],
            "recorded_base": pr.get("baseRefOid"),
            "head_branch": pr.get("headRefName"),
            "head_repository": (pr.get("headRepository") or {}).get("nameWithOwner"),
            "target_branch": pr["baseRefName"],
            "target_tip": ((pr.get("baseRef") or {}).get("target") or {}).get("oid"),
            "state": pr["state"],
            "draft": pr["isDraft"],
            "merged_at": pr.get("mergedAt"),
            "merge_commit": merge_commit.get("oid"),
            "potential_merge_commit": potential_merge.get("oid"),
            "auto_merge": auto_merge.get("mergeMethod"),
            "mergeable": pr.get("mergeable"),
            "merge_state": pr.get("mergeStateStatus"),
            "merge_queue": merge_queue(pr),
            "review": raw_review or "UNKNOWN",
            "review_decision": raw_review,
            "review_threads": parse_review_threads(pr),
            "ci": ci,
            "checks": counts,
            "failed_checks": failures,
            "check_failures": check_failures,
            "requirements": requirements,
            "incomplete": bool(incomplete),
            "observed_at": observed,
        }
    except StateError:
        raise
    except (KeyError, IndexError, TypeError, AttributeError) as error:
        raise StateError("PR unavailable or GitHub returned incomplete PR data", code="INVALID_RESPONSE") from error


def maybe_prune_cache(root, now=None):
    """Best-effort throttled maintenance for expired response cache files and stale legacy locks."""
    now = time.time() if now is None else now
    stamp = root / ".pruned_at"
    try:
        if now - stamp.lstat().st_mtime < PRUNE_INTERVAL:
            return
    except FileNotFoundError:
        pass
    except OSError:
        return
    try:
        fd = os.open(stamp, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        os.utime(stamp, (now, now))
    except OSError:
        return

    response_root = root / "responses"
    if response_root.is_dir() and not response_root.is_symlink():
        cutoff = now - RESPONSE_RETENTION
        dirs = []
        for dirpath, dirnames, filenames in os.walk(response_root, topdown=False, followlinks=False):
            current = Path(dirpath)
            for name in filenames:
                path = current / name
                try:
                    info = path.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                except OSError:
                    pass
            if current != response_root:
                dirs.append(current)
        for directory in dirs:
            try:
                directory.rmdir()
            except OSError:
                pass

    legacy_cutoff = now - LEGACY_LOCK_RETENTION
    for path in root.glob("*.lock"):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= legacy_cutoff:
                continue
            fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if path.lstat().st_ino == os.fstat(fd).st_ino and path.lstat().st_mtime < legacy_cutoff:
                    path.unlink(missing_ok=True)
            except BlockingIOError:
                pass
            finally:
                os.close(fd)
        except OSError:
            pass


def run_gh_page(command, payload, env, remaining):
    """Execute one `gh api graphql` page call and return (data, observed) or raise StateError."""
    try:
        result = subprocess.run(command, input=payload, capture_output=True, text=True,
                                env=env, timeout=remaining)
    except FileNotFoundError as error:
        raise StateError("GitHub CLI (gh) is not installed or not on PATH", code="GH_UNAVAILABLE") from error
    except subprocess.TimeoutExpired as error:
        raise StateError("GitHub request timed out; no fresh state is available",
                         code="REQUEST_TIMEOUT", retryable=True) from error
    except OSError as error:
        raise StateError("GitHub request could not complete; no fresh state is available",
                         code="HTTP_ERROR", retryable=True) from error
    if result.returncode:
        status, headers, body = split_http_response(result.stdout or "")
        if status is not None:
            if status != 200:
                raise classify_http_error(status, headers)
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get("errors"):
                    raise classify_graphql_errors(parsed.get("errors"), headers)
            except json.JSONDecodeError:
                pass
        stderr_lower = (result.stderr or "").lower()
        if "not logged" in stderr_lower or "authentication" in stderr_lower or "gh auth login" in stderr_lower:
            raise StateError("GitHub authentication is required; check gh auth status", code="AUTH_REQUIRED")
        raise StateError(f"GitHub request failed (exit {result.returncode}); no fresh state is available",
                         code="HTTP_ERROR", retryable=True)
    return parse_response(result.stdout)


def page_signature(pr, commit, rollup, total):
    """Build a cross-page consistency signature covering decision-relevant PR metadata."""
    target_tip = ((pr.get("baseRef") or {}).get("target") or {}).get("oid")
    own = pr.get("mergeQueueEntry") if isinstance(pr.get("mergeQueueEntry"), dict) else {}
    own_head = (own.get("headCommit") or {}).get("oid") if isinstance(own.get("headCommit"), dict) else None
    own_queue_sig = (bool(pr.get("isMergeQueueEnabled")), own.get("position"), own.get("state"), own_head)
    return (
        pr["number"], pr["headRefOid"], commit["oid"],
        pr["baseRefName"], pr.get("baseRefOid"), target_tip,
        pr["state"], pr["isDraft"], pr.get("reviewDecision"),
        pr.get("mergeable"), pr.get("mergeStateStatus"),
        own_queue_sig, rollup.get("state") if rollup else None, total,
    )


def fetch_pages(base_command, owner, repo, number, env, deadline, *, fresh, cache_ttl):
    """Fetch and validate all check-context pages under the shared deadline."""
    first, first_contexts, expected = None, None, None
    cursor = None
    all_nodes, dates, seen_cursors, seen_ids = [], [], set(), set()
    page_fresh = fresh
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StateError("GitHub pagination exceeded the request deadline",
                             code="REQUEST_TIMEOUT", retryable=True)
        command = [*base_command, "--cache", "1ns" if page_fresh else f"{cache_ttl}s"]
        payload = json.dumps({"query": QUERY, "variables": {
            "owner": owner, "repo": repo, "number": number, "cursor": cursor,
        }}, sort_keys=True)
        data, observed = run_gh_page(command, payload, env, remaining)
        pr, commit, rollup, contexts = check_page(data, expected_number=number)
        if pr["headRefOid"] != commit["oid"]:
            raise StateError("PR head or check state changed during pagination; refresh again",
                             code="PAGINATION_RACE", retryable=True)
        if rollup is None:
            return data, observed
        total = contexts["totalCount"]
        signature = page_signature(pr, commit, rollup, total)
        if expected is not None and signature != expected:
            raise StateError("PR head or check state changed during pagination; refresh again",
                             code="PAGINATION_RACE", retryable=True)
        if first is None:
            first, first_contexts, expected = data, contexts, signature
        elif (not page_fresh and dates and dates[0] is not None and observed is not None
              and dates[0] - observed > 2.0):
            # Page 1 came from a newer cache generation than this page; refresh this page once.
            page_fresh = True
            fresh_cmd = [*base_command, "--cache", "1ns"]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StateError("GitHub pagination exceeded the request deadline",
                                 code="REQUEST_TIMEOUT", retryable=True)
            data, observed = run_gh_page(fresh_cmd, payload, env, remaining)
            pr, commit, rollup, contexts = check_page(data, expected_number=number)
            if pr["headRefOid"] != commit["oid"] or rollup is None:
                raise StateError("PR head or check state changed during pagination; refresh again",
                                 code="PAGINATION_RACE", retryable=True)
            total = contexts["totalCount"]
            if page_signature(pr, commit, rollup, total) != expected:
                raise StateError("PR head or check state changed during pagination; refresh again",
                                 code="PAGINATION_RACE", retryable=True)
        nodes = contexts["nodes"]
        for item in nodes:
            identity = item.get("id") if isinstance(item, dict) else None
            if not isinstance(identity, str) or not identity or identity in seen_ids:
                raise StateError("GitHub returned missing or duplicate check identities", code="INVALID_RESPONSE")
            seen_ids.add(identity)
        all_nodes.extend(nodes)
        dates.append(observed)
        page_info = contexts["pageInfo"]
        if len(all_nodes) > total:
            raise StateError("GitHub returned inconsistent check pagination", code="INVALID_RESPONSE")
        if not page_info["hasNextPage"]:
            if len(all_nodes) != total:
                raise StateError("GitHub returned incomplete check pagination", code="INVALID_RESPONSE")
            first_contexts["nodes"] = all_nodes
            first_contexts["pageInfo"] = {"hasNextPage": False}
            oldest = min(dates) if all(date is not None for date in dates) else None
            return first, oldest
        next_cursor = page_info.get("endCursor")
        if (not nodes or len(all_nodes) >= total or not isinstance(next_cursor, str)
                or not next_cursor or next_cursor in seen_cursors):
            raise StateError("GitHub returned missing or repeated check cursor", code="INVALID_RESPONSE")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def observe(slug, number, *, fresh=False, timeout=45, cache_ttl=TTL, include_coordination=True):
    """Observe a pull request through the shared per-shard lock and GitHub CLI HTTP cache."""
    root = cache_root()
    response_root = private_directory(root / "responses")
    locks_root = private_directory(root / "locks")
    host = os.environ.get("GH_HOST", "github.com")
    slug = slug.lower()
    owner, repo = slug.split("/")
    key = hashlib.sha256(f"{host}/{slug}#{number}".encode()).hexdigest()
    env = os.environ.copy()
    env["XDG_CACHE_HOME"] = str(response_root)
    env["GH_PROMPT_DISABLED"] = "1"
    # gh keys cached responses by Authorization and request body, keeping profiles separate.
    base_command = ["gh", "api", "--hostname", host, "graphql", "--include", "--input", "-"]
    deadline = time.monotonic() + timeout
    lock_fd = os.open(locks_root / f"{key[:2]}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StateError("Timed out waiting for the shared refresh",
                                     code="REQUEST_TIMEOUT", retryable=True)
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        try:
            first, oldest = fetch_pages(base_command, owner, repo, number, env, deadline,
                                        fresh=fresh, cache_ttl=cache_ttl)
        except StateError as error:
            # Self-heal once with --cache 1ns if a cached read hit a force-push lag or multi-page phase skew.
            if not fresh and error.code == "PAGINATION_RACE" and deadline - time.monotonic() > 0.2:
                first, oldest = fetch_pages(base_command, owner, repo, number, env, deadline,
                                            fresh=True, cache_ttl=cache_ttl)
            else:
                raise
        state = normalize(first, oldest, slug, expected_number=number)
        if include_coordination:
            state["coordination"] = coordination(state, timeout=max(0.01, deadline - time.monotonic()))
            state["token"] = make_token(state)
    maybe_prune_cache(root)
    return state


def failure_identities(failures):
    """Return a sorted, order-independent comparison key for structured failures."""
    return sorted(
        (item.get("id") or "", item.get("kind") or "", item.get("name") or "",
         item.get("conclusion") or "", item.get("required"))
        for item in (failures or [])
    )


def fingerprint_groups(state, *, settled=False):
    """Compute actionable comparison groups, omitting progress counts and lease timestamps."""
    checks = state.get("checks") or {}
    active_checks = bool(checks.get("running", 0) + checks.get("queued", 0) + checks.get("pending", 0))
    ci_state = state.get("ci")
    failures = state.get("check_failures")
    if failures is None:
        failure_key = sorted(state.get("failed_checks") or [])
    else:
        failure_key = failure_identities(failures)
    if settled and ci_state in IN_FLIGHT_CI_STATES and not failure_key and not state.get("incomplete"):
        ci_key = "IN_FLIGHT"
        active_checks = True
    else:
        ci_key = ci_state
    reqs = state.get("requirements") or {}
    if settled and ci_key == "IN_FLIGHT":
        req_key = (0, 0, False)
    else:
        req_key = (
            reqs.get("required_failed", 0),
            reqs.get("optional_failed", 0),
            bool(reqs.get("unknown", 0)),
        )

    threads = state.get("review_threads")
    threads_key = (threads.get("unresolved"), threads.get("complete")) if isinstance(threads, dict) else None

    queue = state.get("merge_queue") or {}
    cand_checks = queue.get("candidate_checks") or {}
    cand_active = bool(cand_checks.get("running", 0) + cand_checks.get("queued", 0) + cand_checks.get("pending", 0))
    cand_ci = queue.get("candidate_ci")
    cand_failures = failure_identities(queue.get("candidate_failures") or [])
    if settled and cand_ci in IN_FLIGHT_CI_STATES and not cand_failures and not queue.get("candidate_incomplete"):
        cand_ci_key = "IN_FLIGHT"
        cand_active = True
    else:
        cand_ci_key = cand_ci
    removal = queue.get("last_removal") or {}
    removal_key = (removal.get("at"), removal.get("reason"), removal.get("commit")) if removal else None

    context = state.get("coordination") or {}
    claim = context.get("claim")
    claim_key = (
        claim["owner"], claim["intent"], claim["onto"], tuple(claim["after"]),
        bool(claim["expired"]), bool(claim["head_matches"]),
        bool(claim["target_matches"]), bool(claim["target_tip_matches"]),
    ) if isinstance(claim, dict) else None
    ahead = tuple((item["pr"], item["via"]) for item in (context.get("ahead") or []))

    return {
        "head": (state.get("head"), state.get("head_branch"), state.get("head_repository"),
                 state.get("state"), state.get("draft"), state.get("merge_commit")),
        "target": (state.get("target_branch"), state.get("recorded_base"), state.get("target_tip")),
        "ci": (ci_key, bool(state.get("incomplete")), active_checks, failure_key, req_key),
        "review": (state.get("review"), threads_key),
        "merge": (state.get("mergeable"), state.get("merge_state"), state.get("auto_merge")),
        "queue": (bool(queue.get("enabled")), queue.get("position"), queue.get("state"),
                  queue.get("candidate"), queue.get("candidate_base"),
                  cand_ci_key, cand_active, cand_failures, bool(queue.get("candidate_incomplete")), removal_key),
        "turn": (ahead, bool(context.get("ahead_complete", True)), context.get("unknown_queue_predecessors", 0)),
        "claim": (claim_key, bool(context.get("landing_conflict"))),
    }


def group_hashes(groups):
    """Hash each normalized fingerprint group into a compact 8-character hex digest."""
    return {
        name: hashlib.sha256(json.dumps(groups[name], separators=(",", ":"), sort_keys=True).encode()).hexdigest()[:8]
        for name in FINGERPRINT_GROUPS
    }


def pr_token_tag(slug, number):
    """Return an 8-character tag identifying a PR inside an observation token."""
    return hashlib.sha256(f"{slug.lower()}#{int(number)}".encode()).hexdigest()[:8]


def suppress_unknown_merge(baseline_merge, current_merge):
    """Carry known mergeability and merge_state components forward across transient UNKNOWN values."""
    if baseline_merge is None:
        return current_merge
    return (
        baseline_merge[0] if baseline_merge[0] not in {None, "UNKNOWN"} and current_merge[0] == "UNKNOWN" else current_merge[0],
        baseline_merge[1] if baseline_merge[1] not in {None, "UNKNOWN"} and current_merge[1] == "UNKNOWN" else current_merge[1],
        current_merge[2],
    )


def format_token(slug, number, hashes, merge_tuple, *, settled=False):
    """Serialize group hashes and effective merge components into an opaque comparison token."""
    version = f"{TOKEN_VERSION}s" if settled else TOKEN_VERSION
    merge_part = ",".join("-" if value is None else str(value) for value in merge_tuple)
    return (f"{version}:{pr_token_tag(slug, int(number))}:"
            f"{'.'.join(hashes[name] for name in FINGERPRINT_GROUPS)}:{merge_part}")


def make_token(state, *, settled=False):
    """Build an opaque resumable comparison token for --wait --since."""
    slug, number = state["pr"].rsplit("#", 1)
    groups = fingerprint_groups(state, settled=settled)
    return format_token(slug, int(number), group_hashes(groups), groups["merge"], settled=settled)


def parse_token(token, slug, number, *, settled=False):
    """Parse and validate a --since token, returning (hashes, merge_tuple) or None on mode/version change."""
    parts = token.split(":")
    if len(parts) not in {3, 4}:
        raise StateError("Invalid --since token format", code="INVALID_TOKEN")
    version, tag, digest_part = parts[:3]
    if not re.fullmatch(r"v[0-9]+s?", version):
        raise StateError("Invalid --since token version", code="INVALID_TOKEN")
    if tag != pr_token_tag(slug, number):
        raise StateError("The --since token belongs to a different pull request", code="INVALID_TOKEN")
    expected_version = f"{TOKEN_VERSION}s" if settled else TOKEN_VERSION
    if version != expected_version:
        return None
    digests = digest_part.split(".")
    if len(digests) != len(FINGERPRINT_GROUPS) or any(not re.fullmatch(r"[0-9a-f]{8}", item) for item in digests):
        raise StateError("Invalid --since token digest", code="INVALID_TOKEN")
    merge_tuple = None
    if len(parts) == 4:
        merge_fields = parts[3].split(",")
        if len(merge_fields) != 3 or any(not re.fullmatch(r"[A-Za-z0-9_-]+", item) for item in merge_fields):
            raise StateError("Invalid --since token merge state", code="INVALID_TOKEN")
        merge_tuple = tuple(None if item == "-" else item for item in merge_fields)
    return dict(zip(FINGERPRINT_GROUPS, digests)), merge_tuple


def diff_group_hashes(previous, current):
    """Return the ordered list of fingerprint group names whose digests changed."""
    if previous is None:
        return ["version"]
    return [name for name in FINGERPRINT_GROUPS if previous.get(name) != current.get(name)]


def fingerprint(state, *, settled=False):
    """Return the actionable fingerprint mapping for a PR state observation."""
    return fingerprint_groups(state, settled=settled)


@contextmanager
def coordination_files(slug, timeout=5):
    """Acquire the repository-scoped private coordination directory lock."""
    root = private_directory(cache_root() / "coordination")
    host = os.environ.get("GH_HOST", "github.com")
    key = hashlib.sha256(f"{host}/{slug.lower()}".encode()).hexdigest()
    directory = private_directory(root / key)
    descriptor = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a") as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StateError("Timed out reading private coordination records",
                                     code="REQUEST_TIMEOUT", retryable=True)
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        yield directory


def atomic_write_json(directory, path, record):
    """Atomically write a private JSON claim file inside the locked coordination directory."""
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, prefix=".claim-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(record, stream, ensure_ascii=True)
            stream.write("\n")
            stream.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def read_claim(path, *, expected_slug=None):
    """Read and strictly validate one private coordination JSON record."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            os.close(descriptor)
            raise ValueError("Invalid record file type or ownership")
        with os.fdopen(descriptor) as stream:
            record = json.load(stream)
        strings = ("pr", "owner", "contact", "head", "target_branch", "recorded_base",
                   "target_tip", "onto", "intent")
        if (not isinstance(record, dict)
                or any(not isinstance(record.get(key), str) or not record[key] for key in strings)
                or not PR_REF_RE.fullmatch(record["pr"])
                or record["intent"] not in {"working", "waiting", "landing"}
                or not isinstance(record.get("after"), list)
                or any(not isinstance(ref, str) or not PR_REF_RE.fullmatch(ref) for ref in record["after"])
                or any(not is_finite_number(record.get(key)) or record[key] <= 0 for key in ("updated_at", "expires_at"))
                or ("since" in record and (not is_finite_number(record["since"]) or record["since"] <= 0))):
            raise ValueError("Invalid record")
        rec_slug, rec_num = record["pr"].rsplit("#", 1)
        if path.stem.isdigit() and rec_num != path.stem:
            raise ValueError("Record PR number does not match filename")
        if expected_slug is not None and rec_slug.lower() != expected_slug.lower():
            raise ValueError("Record repository does not match directory")
        record.setdefault("since", record["updated_at"])  # records written before `since` existed
        return record
    except (ValueError, TypeError) as error:
        raise StateError(f"Invalid private coordination record {path.name!r}; repair or remove it locally",
                         code="COORDINATION_INVALID") from error


def coordination(state, *, claim=None, renew=None, contact=None, after=(), onto=None,
                 intent="working", lease=None, timeout=5):
    """Read, claim, or safely renew private local coordination records for a PR."""
    if claim is not None and renew is not None:
        raise StateError("Cannot combine --claim and --renew", code="CLAIM_INVALID")
    slug, number = state["pr"].rsplit("#", 1)
    pr_number = int(number)
    with coordination_files(slug, timeout) as directory:
        now = time.time()
        path = directory / f"{pr_number}.json"
        own = read_claim(path, expected_slug=slug)
        peers = []
        prunable = []
        for candidate in sorted(directory.glob("*.json")):
            if candidate == path:
                continue
            record = read_claim(candidate, expected_slug=slug)
            if not record:
                continue
            if record["expires_at"] <= now - CLAIM_RETENTION:
                prunable.append(candidate)
            elif record["expires_at"] > now and record["target_branch"] == state["target_branch"]:
                peers.append(record)

        proposed = None
        renewed = False
        if claim is not None:
            if state.get("state") == "MERGED":
                raise StateError("Cannot claim an already-merged pull request", code="CLAIM_INVALID")
            effective_lease = 900 if lease is None else lease
            if own and own["expires_at"] > now and own["owner"] != claim:
                raise StateError(
                    f"PR is already claimed by {json.dumps(own['owner'])} (contact {json.dumps(own['contact'])})",
                    code="CLAIM_CONFLICT")
            if (not claim or not contact or intent not in {"working", "waiting", "landing"}
                    or not is_strict_int(effective_lease) or not 30 <= effective_lease <= 3600):
                raise StateError("A claim needs owner, contact, valid intent, and a 30-3600 second lease",
                                 code="CLAIM_INVALID")
            if any(not isinstance(state.get(key), str) or not state[key]
                   for key in ("head", "target_branch", "recorded_base", "target_tip")):
                raise StateError("PR branch identity is incomplete; cannot register a plan", code="CLAIM_INVALID")
            # Keep landing priority only while the same owner renews the same intent on the same target branch.
            same_turn = (own and own["expires_at"] > now and own["owner"] == claim
                         and own["intent"] == intent and own["target_branch"] == state["target_branch"])
            since = own["since"] if same_turn else now
            deduped_after = list(dict.fromkeys(after))
            proposed = {
                "pr": state["pr"], "owner": claim, "contact": contact, "head": state["head"],
                "target_branch": state["target_branch"], "recorded_base": state["recorded_base"],
                "target_tip": state["target_tip"], "onto": onto or state["target_branch"],
                "after": deduped_after, "intent": intent, "updated_at": now, "since": since,
                "expires_at": now + min(effective_lease, 300 if intent == "landing" else 3600),
            }
        elif renew is not None:
            if state.get("state") == "MERGED":
                raise StateError("Cannot renew a claim on an already-merged pull request", code="CLAIM_INVALID")
            if own is None:
                raise StateError("Cannot renew: PR is not claimed", code="CLAIM_INVALID")
            if own["owner"] != renew:
                raise StateError(
                    f"Cannot renew: PR is claimed by {json.dumps(own['owner'])} (contact {json.dumps(own['contact'])})",
                    code="CLAIM_CONFLICT")
            if own["expires_at"] <= now:
                raise StateError("Cannot renew an expired claim; register a fresh plan with --claim",
                                 code="CLAIM_INVALID")
            prior_duration = max(30, min(3600, int(round(own["expires_at"] - own["updated_at"]))))
            effective_lease = prior_duration if lease is None else lease
            if not is_strict_int(effective_lease) or not 30 <= effective_lease <= 3600:
                raise StateError("Renewal lease must be between 30 and 3600 seconds", code="CLAIM_INVALID")
            cap = 300 if own["intent"] == "landing" else 3600
            proposed = dict(own, updated_at=now, expires_at=now + min(effective_lease, cap))
            renewed = True
        elif state.get("state") == "MERGED" and own and own["expires_at"] > now:
            # Automatically retire a live claim once the PR is observed as irreversibly merged.
            proposed = dict(own, expires_at=min(own["expires_at"], now))

        # Write only after all peer records have been validated so errors never leave partial mutations.
        if proposed is not None:
            atomic_write_json(directory, path, proposed)
            own = proposed

        for stale_path in prunable:
            try:
                stale_path.unlink(missing_ok=True)
            except OSError:
                pass

        active = [record for record in [own, *peers] if record and record["expires_at"] > now
                  and record["target_branch"] == state["target_branch"]]

        queue = state.get("merge_queue") or {}
        entries_complete = bool(queue.get("entries_complete", True))
        position = queue.get("position")
        entries = queue.get("entries") or []
        queued = {entry["pr"]: entry["position"] for entry in entries}

        ahead = []
        ahead_complete = True
        unknown_queue_predecessors = 0
        if state.get("state") == "OPEN":
            ahead = [{"pr": f"{slug}#{peer}", "via": "queue"} for peer, place in queued.items()
                     if peer != pr_number and (position is None or place < position)]
            if queue.get("enabled") and not entries_complete:
                if position is not None:
                    known_before = sum(1 for peer, place in queued.items() if peer != pr_number and place < position)
                    missing = max(0, (position - 1) - known_before)
                    if missing > 0:
                        ahead_complete = False
                        unknown_queue_predecessors = missing
                else:
                    ahead_complete = False
                    unknown_queue_predecessors = max(0, queue.get("length", len(entries)) - len(entries))
            if position is None:
                def turn(record):
                    """Order landing claims by start timestamp then PR number."""
                    return record["since"], int(record["pr"].rsplit("#", 1)[1])
                mine = turn(own) if own in active and own["intent"] == "landing" else (float("inf"), 0)
                ahead += [{"pr": record["pr"], "via": "claim"} for record in sorted(peers, key=turn)
                          if record["intent"] == "landing" and turn(record)[1] not in queued and turn(record) < mine]

        if own:
            own = dict(own, expired=own["expires_at"] <= now,
                       head_matches=own["head"] == state["head"],
                       target_matches=own["target_branch"] == state["target_branch"],
                       target_tip_matches=own["target_tip"] == state["target_tip"])
        result = {
            "claim": own,
            "peers": peers,
            "ahead": ahead,
            "ahead_complete": ahead_complete,
            "unknown_queue_predecessors": unknown_queue_predecessors,
            "landing_conflict": sum(record["intent"] == "landing" for record in active) > 1,
        }
        if renew is not None:
            result["renewed"] = renewed
        return result


def release_claim(slug, number, owner):
    """Release an existing local claim owned by `owner` without contacting GitHub."""
    with coordination_files(slug) as directory:
        path = directory / f"{number}.json"
        record = read_claim(path, expected_slug=slug)
        if record is None:
            return False
        if record["owner"] != owner:
            raise StateError("Only the recorded owner can release this claim", code="CLAIM_CONFLICT")
        path.unlink()
        return True


def wait_for_change(slug, number, initial, timeout, *, settled=False, since_state=None):
    """Wait silently for an actionable change or deadline, pacing polls with monotonic time."""
    deadline = time.monotonic() + timeout
    state = initial
    initial_groups = fingerprint_groups(initial, settled=settled)
    effective_merge = initial_groups["merge"]
    effective_groups = dict(initial_groups)

    if since_state is not None:
        if since_state == "unknown_version":
            prev_hashes, prev_merge = None, None
        else:
            prev_hashes, prev_merge = since_state
        effective_merge = suppress_unknown_merge(prev_merge, initial_groups["merge"])
        effective_groups = dict(initial_groups, merge=effective_merge)
        effective_hashes = group_hashes(effective_groups)
        changes = diff_group_hashes(prev_hashes, effective_hashes)
        if changes:
            state["token"] = format_token(slug, number, effective_hashes, effective_merge, settled=settled)
            state["changes"] = changes
            state["wait_result"] = "changed"
            return state, True
    else:
        effective_hashes = group_hashes(effective_groups)

    if state.get("state") in TERMINAL_PR_STATES:
        state["token"] = format_token(slug, number, effective_hashes, effective_merge, settled=settled)
        state["changes"] = []
        state["wait_result"] = "terminal"
        return state, False

    last_ok_mono = time.monotonic()
    last_poll_mono = last_ok_mono
    last_error = None
    polls = 0
    force_fresh_next = False
    baseline_merge = effective_merge
    baseline_hashes = dict(effective_hashes)
    prev_observed_at = state.get("observed_at")

    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if polls == 0:
            if state.get("observed_at") is not None:
                age = max(0.0, time.time() - state["observed_at"])
                if age >= WATCH_TTL:
                    delay = min(0.25, remaining)
                else:
                    delay = min(WATCH_TTL + 0.25, max(0.25, WATCH_TTL - age + 0.25), remaining)
            else:
                delay = min(WATCH_TTL, remaining)
        else:
            since_poll = time.monotonic() - last_poll_mono
            target_gap = 1.0 if force_fresh_next else WATCH_TTL
            delay = min(max(0.0, target_gap - since_poll), remaining)
        if delay > 0:
            time.sleep(delay)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        polls += 1
        last_poll_mono = time.monotonic()
        try:
            candidate = observe(slug, number, fresh=force_fresh_next,
                                timeout=max(0.01, remaining), cache_ttl=WATCH_TTL)
            force_fresh_next = False
            last_error = None
        except StateError as error:
            if error.code == "PAGINATION_RACE":
                force_fresh_next = True
            if error.retryable:
                last_error = error
                if time.monotonic() >= deadline:
                    if time.monotonic() - last_ok_mono <= STALE_TIMEOUT_GRACE:
                        break
                    raise
                if error.code == "RATE_LIMITED" and error.retry_after:
                    if time.monotonic() + error.retry_after >= deadline:
                        if time.monotonic() - last_ok_mono <= STALE_TIMEOUT_GRACE:
                            break
                        raise
                    time.sleep(min(error.retry_after, max(0.0, deadline - time.monotonic())))
                continue
            raise

        state = candidate
        last_ok_mono = time.monotonic()
        current_groups = fingerprint_groups(state, settled=settled)
        effective_merge = suppress_unknown_merge(baseline_merge, current_groups["merge"])
        effective_groups = dict(current_groups, merge=effective_merge)
        effective_hashes = group_hashes(effective_groups)

        changes = diff_group_hashes(baseline_hashes, effective_hashes)
        if changes:
            state["token"] = format_token(slug, number, effective_hashes, effective_merge, settled=settled)
            state["changes"] = changes
            state["wait_result"] = "changed"
            return state, True
        if state.get("state") in TERMINAL_PR_STATES:
            state["token"] = format_token(slug, number, effective_hashes, effective_merge, settled=settled)
            state["changes"] = []
            state["wait_result"] = "terminal"
            return state, False
        if state.get("observed_at") is not None and state.get("observed_at") == prev_observed_at:
            # Cache hit due to subsecond mtime offset; wait 1s rather than spinning.
            last_poll_mono = time.monotonic() - (WATCH_TTL - 1.0)
        prev_observed_at = state.get("observed_at")

    if last_error is not None and time.monotonic() - last_ok_mono > STALE_TIMEOUT_GRACE:
        raise last_error
    state["token"] = format_token(slug, number, effective_hashes, effective_merge, settled=settled)
    state["changes"] = []
    state["wait_result"] = "timeout"
    return state, False


def compact_state(state):
    """Project a normalized state into a smaller JSON payload without changing the cache query."""
    queue = state.get("merge_queue") or {}
    compact_queue = {key: value for key, value in queue.items() if key != "entries"}
    context = state.get("coordination") or {}
    compact_peers = [
        {"pr": peer["pr"], "owner": peer["owner"], "contact": peer["contact"], "intent": peer["intent"]}
        for peer in (context.get("peers") or [])
    ]
    compact_context = dict(context, peers=compact_peers)
    result = dict(state, merge_queue=compact_queue, coordination=compact_context)
    return result


def render(state):
    """Render one concise human-readable status line for a normalized PR observation."""
    def short(value):
        """Return a 10-character SHA prefix or 'unknown'."""
        return value[:10] if value else "unknown"

    age = max(0, int(time.time() - state["observed_at"])) if state["observed_at"] is not None else None
    flags = " draft" if state["draft"] else ""
    merged = f" merged={short(state['merge_commit'])}" if state.get("merge_commit") else ""
    req = state.get("requirements") or {}
    req_part = ""
    if req.get("required_failed") or req.get("optional_failed"):
        req_part = f" req_fail={req.get('required_failed', 0)} opt_fail={req.get('optional_failed', 0)}"
    failures = ""
    if state.get("check_failures"):
        labels = [
            f"{item['name']}:{item['conclusion']}" + ("*" if item.get("required") else "")
            for item in state["check_failures"]
        ]
        failures = " failed=" + json.dumps(labels, ensure_ascii=True)
    elif state.get("failed_checks"):
        failures = " failed=" + json.dumps(state["failed_checks"], ensure_ascii=True)

    threads = state.get("review_threads")
    threads_part = ""
    if isinstance(threads, dict) and (threads.get("unresolved") or not threads.get("complete", True)):
        suffix = "+" if not threads.get("complete", True) else ""
        threads_part = f" threads={threads.get('unresolved', 0)}{suffix}/{threads.get('total', 0)}"

    context = state.get("coordination") or {}
    claim = context.get("claim")
    owner = " owner=" + json.dumps(claim["owner"], ensure_ascii=True) if claim else " owner=unclaimed"
    if claim:
        if claim["expired"]:
            status = "expired"
        elif not all(claim[key] for key in ("head_matches", "target_matches", "target_tip_matches")):
            status = f"{claim['intent']}(stale)"
        else:
            status = claim["intent"]
        owner += " claim=" + status

    peers = " peers=" + json.dumps([record["pr"] for record in context.get("peers", [])]) if context.get("peers") else ""
    if context.get("landing_conflict"):
        peers += " landing=conflicting-intents"
    if context.get("ahead") or not context.get("ahead_complete", True):
        ahead_names = [item["pr"] for item in context.get("ahead", [])]
        unknown_pred = context.get("unknown_queue_predecessors", 0)
        ahead_suffix = f"+{unknown_pred}unknown" if unknown_pred else ("+unknown" if not context.get("ahead_complete", True) else "")
        peers += " ahead=" + json.dumps(ahead_names) + ahead_suffix

    queue = state.get("merge_queue") or {}
    if queue.get("enabled"):
        q_len = f"{queue['length']}+" if not queue.get("entries_complete", True) else str(queue["length"])
        q_str = f" queue={queue['position'] or '-'}/{q_len}"
        if queue.get("state"):
            q_str += ":" + queue["state"]
        if queue.get("candidate_ci"):
            q_str += f"({queue['candidate_ci']})"
        peers += q_str
    if state.get("state") == "OPEN" and not queue.get("position") and queue.get("last_removal"):
        reason = queue["last_removal"].get("reason")
        if reason:
            peers += f" dequeued={reason}"

    wait_part = ""
    if "wait_result" in state:
        if state["wait_result"] == "changed":
            wait_part = " changed=" + ",".join(state.get("changes") or ["yes"])
        else:
            wait_part = f" wait={state['wait_result']}"

    return (f"{state['pr']} head={short(state['head'])} base={short(state['recorded_base'])} "
            f"tip={short(state['target_tip'])} target={state['target_branch']} "
            f"branch={state.get('head_branch') or 'unknown'} {state['state']}{flags}{merged} ci={state['ci']}{req_part} "
            f"review={state['review']}{threads_part} merge={state['merge_state']} "
            f"checks={','.join(f'{key}:{value}' for key, value in state['checks'].items() if value)} "
            f"age={str(age) + 's' if age is not None else 'unknown'}{failures}{owner}{peers}{wait_part}")


def main():
    """Parse CLI arguments, execute observation/coordination/wait, and emit output."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", metavar="OWNER/REPO", nargs="?")
    parser.add_argument("number", type=int, nargs="?")
    parser.add_argument("-V", "--version", action="store_true",
                        help="Print the installed pr-state version and source checksum and exit")
    parser.add_argument("--wait", action="store_true",
                        help="Wait silently for an actionable state change, sharing 5-second refreshes")
    parser.add_argument("--timeout", type=float, default=None,
                        help="Maximum total seconds with --wait, including initial fetch (default: 50)")
    parser.add_argument("--since", metavar="TOKEN",
                        help="With --wait, compare against a previous observation token so changes between waits are never missed")
    parser.add_argument("--settled", action="store_true",
                        help="With --wait, ignore in-flight CI transitions (NO_CHECKS/PENDING/QUEUED/RUNNING) until pass, fail, or other PR changes")
    parser.add_argument("--fresh", action="store_true", help="Fetch now and replace the shared cached observation")
    parser.add_argument("--json", action="store_true", help="Print one normalized JSON object")
    parser.add_argument("--compact", action="store_true",
                        help="With --json, omit verbose merge-queue entry lists and trim peer details")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--claim", metavar="OWNER", help="Create or replace your private ownership and intent record")
    actions.add_argument("--renew", metavar="OWNER",
                         help="Extend an existing unexpired claim owned by OWNER without resetting its plan")
    actions.add_argument("--release", metavar="OWNER", help="Release your private claim without contacting GitHub")
    parser.add_argument("--contact", help="Private address or session locator for the claiming worker")
    parser.add_argument("--after", action="append", default=[], metavar="OWNER/REPO#PR",
                        help="Declared predecessor; repeat for multiple dependencies")
    parser.add_argument("--onto", help="Intended rebase destination; defaults to the PR target branch")
    parser.add_argument("--intent", choices=("working", "waiting", "landing"))
    parser.add_argument("--lease", type=int,
                        help="Claim lifetime, 30-3600 seconds (default: 900; landing capped at 300)")
    args = parser.parse_args()

    if args.version:
        if any((args.repository is not None, args.number is not None, args.wait,
                args.timeout is not None, args.since is not None, args.settled, args.fresh,
                args.compact, args.claim is not None, args.renew is not None,
                args.release is not None, args.contact is not None, bool(args.after),
                args.onto is not None, args.intent is not None, args.lease is not None)):
            parser.error("--version can only be combined with --json")
        digest = source_sha256()
        if args.json:
            print(json.dumps({"name": "pr-state", "version": VERSION, "sha256": digest},
                             separators=(",", ":"), ensure_ascii=True))
        else:
            suffix = f" ({digest[:12]})" if digest else ""
            print(f"pr-state {VERSION}{suffix}")
        return 0

    if args.timeout is None:
        args.timeout = 50
    if not args.repository or args.number is None or not REPO_RE.fullmatch(args.repository) or args.number <= 0:
        parser.error("Expected OWNER/REPO and a positive PR number")
    if not 0 < args.timeout <= 3600:
        parser.error("--timeout must be greater than 0 and at most 3600 seconds")
    if args.wait and (args.claim or args.release):
        parser.error("Register or release a claim separately from --wait (use --renew with --wait)")
    if (args.since or args.settled) and not args.wait:
        parser.error("--since and --settled require --wait")
    if args.compact and not args.json:
        parser.error("--compact requires --json")
    if not args.claim and any((args.contact, args.after, args.onto, args.intent)):
        parser.error("Coordination plan options require --claim")
    if args.lease is not None and not (args.claim or args.renew):
        parser.error("--lease requires --claim or --renew")
    if args.claim and not args.contact:
        parser.error("--claim requires --contact")
    if args.lease is not None and not 30 <= args.lease <= 3600:
        parser.error("--lease must be between 30 and 3600 seconds")
    for value in (args.claim, args.renew, args.release, args.contact, args.onto):
        if value is not None and (not value.strip() or len(value) > 512 or re.search(r"[\x00-\x1f\x7f]", value)):
            parser.error("Coordination labels must be nonempty single lines of at most 512 characters")
    for ref in args.after:
        if not PR_REF_RE.fullmatch(ref):
            parser.error("--after requires OWNER/REPO#PR")
        if ref.lower() == f"{args.repository.lower()}#{args.number}":
            parser.error("A PR cannot depend on itself")

    os.umask(0o077)
    slug = args.repository.lower()
    try:
        if args.release:
            released = release_claim(slug, args.number, args.release)
            result = {"pr": f"{slug}#{args.number}", "released": released}
            print(json.dumps(result) if args.json else f"{result['pr']} claim_released={str(released).lower()}")
            return 0
        since_state = None
        if args.since:
            parsed = parse_token(args.since, slug, args.number, settled=args.settled)
            since_state = "unknown_version" if parsed is None else parsed
        deadline = time.monotonic() + args.timeout
        wait_start = time.monotonic()
        state = observe(
            slug, args.number, fresh=args.fresh,
            timeout=min(45, args.timeout) if args.wait else 45,
            cache_ttl=WATCH_TTL if args.wait else TTL,
            include_coordination=not (args.claim or args.renew),
        )
        if args.claim:
            state["coordination"] = coordination(
                state, claim=args.claim, contact=args.contact,
                after=[ref.lower() for ref in args.after], onto=args.onto,
                intent=args.intent or "working", lease=args.lease if args.lease is not None else 900,
                timeout=max(0.01, deadline - time.monotonic()) if args.wait else 5,
            )
            state["token"] = make_token(state, settled=args.settled)
        elif args.renew:
            state["coordination"] = coordination(
                state, renew=args.renew, lease=args.lease,
                timeout=max(0.01, deadline - time.monotonic()) if args.wait else 5,
            )
            state["token"] = make_token(state, settled=args.settled)
        if args.wait:
            state, changed = wait_for_change(
                slug, args.number, state, max(0, deadline - time.monotonic()),
                settled=args.settled, since_state=since_state,
            )
            state["changed"] = changed
            if args.renew and state.get("state") == "OPEN" and time.monotonic() - wait_start >= 30:
                try:
                    state["coordination"] = coordination(state, renew=args.renew, lease=args.lease, timeout=2)
                except StateError:
                    pass
        if args.json:
            payload = compact_state(state) if args.compact else state
            print(json.dumps(payload, separators=(",", ":"), ensure_ascii=True))
        else:
            print(render(state))
        return 0
    except (StateError, OSError) as error:
        if isinstance(error, StateError):
            message, code, retryable, retry_after = str(error), error.code, error.retryable, error.retry_after
        else:
            message, code, retryable, retry_after = "Local cache is unavailable", "CACHE_UNAVAILABLE", False, None
        if args.json:
            err_payload = {
                "pr": f"{slug}#{args.number}", "state": "ERROR", "error": message,
                "error_code": code, "retryable": retryable,
            }
            if retry_after is not None:
                err_payload["retry_after"] = retry_after
            print(json.dumps(err_payload))
        else:
            print(f"{slug}#{args.number} ERROR [{code}]: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
