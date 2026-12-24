# pr-state

## Install or update

```sh
python3 -c 'from urllib.request import urlopen; exec(urlopen("https://github.com/EndurantDevs/pr-state/releases/latest/download/install.py", timeout=30).read())' && export PATH="$HOME/.local/bin:$PATH"
```

Requires macOS or Linux, Python 3.10+, and [GitHub CLI](https://cli.github.com/).
It reuses your existing `gh` authentication. If you have not signed in, run `gh auth login` once.
No repository configuration is needed.

The same command updates an existing installation from the latest immutable GitHub Release,
verifies the downloaded `pr_state.py` against `pr_state.py.sha256`, runs a staged
`--version --json` self-check, verifies Sigstore build-provenance attestations via
`gh attestation verify` when `gh` is authenticated, keeps one backup copy (`pr_state.py.prev`),
and atomically replaces the managed source and launcher. Download `install.py` directly if you
want flags such as `--version v0.3.0`, `--ref main`, `--sha256 <HEX>`, or `--require-attestation`.
Check the currently installed version at any time with:

```sh
pr-state --version
pr-state --version --json
```

Review [install.py](install.py) before running it if preferred.

Files go in `~/.local/share/pr-state/` with a launcher at `~/.local/bin/pr-state`.
The command adds that directory to the current shell's `PATH`. To keep it available in
new shells, add `export PATH="$HOME/.local/bin:$PATH"` to your shell profile once.
The installer leaves credentials, shell profiles, and unrelated files untouched.

## Use

Replace `OWNER/REPO` and `123` with your repository and PR number:

```sh
pr-state OWNER/REPO 123
pr-state OWNER/REPO 123 --json
pr-state OWNER/REPO 123 --json --compact
pr-state OWNER/REPO 123 --wait --timeout 50 --json
pr-state OWNER/REPO 123 --wait --settled --since TOKEN --timeout 50 --json
pr-state OWNER/REPO 123 --fresh
pr-state OWNER/REPO --commit FULL_SHA --wait --settled --json
pr-state OWNER/REPO --branch main --json --compact
pr-state --claims [OWNER/REPO] --json
pr-state --stats --json
```

One line reports the head branch/SHA, recorded base, current target branch/tip, check counts,
required/optional failure counts, review decision, unresolved review threads, merge state, and
observation age. `--json` returns the same information as one JSON object; `--compact` omits
verbose queue entry lists and trims peer/thread details while reusing the exact same cached
observation. `--fresh` fetches now and replaces the shared cached observation.

- `--commit SHA`: observes an exact commit's status check rollup (for post-merge push/release
  validation) using the same shared HTTP cache, lock shards, tokens, and `--wait --settled`.
- `--branch BRANCH`: observes a target branch tip's rollup, merge queue entries, active local
  claims, landing order, and declared dependency cycles in one bounded query.
- `--claims [OWNER/REPO]`: lists active local private claims offline (add `--include-expired`
  to include recently expired records).
- `--stats [--reset]`: prints (or resets) local private read, wait, wake-group, cache-hit, and
  error counters without storing repository names or credentials.

### Actionable waiting and resumable tokens

`--wait` stays silent until an actionable state change or the timeout expires. It ignores
passing-job count ticks, lease-renewal timestamps, unrelated queue entries behind the PR, and
transient `mergeable: UNKNOWN` flaps, while waking on aggregate CI transitions, new or changed
failures (including conclusion or required status), the final active check finishing after an
earlier failure, head/target/review/thread/merge/queue/turn changes, or lost evidence.

Every observation emits an opaque `token` and `rate_limit` (when returned by GitHub). Pass
`--since TOKEN` with `--wait` so changes that happen between consecutive waits are reported
immediately on the first read. Add `--settled` with `--wait` to stay quiet through in-flight
`NO_CHECKS`/`PENDING`/`QUEUED`/`RUNNING` transitions and back off polling to 15 seconds while
checks are in flight. `--wait` returns immediately with `wait_result: "terminal"` on
already-merged or closed PRs. JSON output includes `changed`, `changes` (changed logical groups),
and `wait_result` (`"changed"`, `"timeout"`, or `"terminal"`).

### Check diagnostics, review threads, and merge queue

Observations include:

- `check_failures`: structured failure records (`id`, `kind`, `name`, `title`, `status`,
  `conclusion`, `required`, `app`, `url`, Actions `run_id`/`job_id`, timestamps, and
  `later_attempt` evidence when a cancelled/stale check run has a strictly newer same-app,
  same-name attempt). Untrusted external text (`title`, `description`) is sanitized and truncated.
- `requirements`: observed required/optional counts (`scope: "observed_contexts"`). Zero observed
  required failures never proves that all required checks have reported or that a PR can merge.
- `review_threads`: unresolved and outdated-unresolved thread counts, bounded `unresolved_items`
  (`id`, `path`, `line`, `outdated`, `url`), and a `complete` flag (first 100 threads), plus raw
  `review_decision`, `id`, `merged_at`, `merge_commit`, `potential_merge_commit`, and `auto_merge`.
- `merge_queue`: where the target branch uses a GitHub merge queue, reports `position`, `state`,
  enqueue time, temporary `candidate` commit on `candidate_base`, paginated `candidate_ci`,
  `candidate_checks`, `candidate_failures`, `last_removal`, and the branch's `entries` in queue
  order (`entries_complete` indicates whether all `length` entries were returned). The line shows
  `queue=POSITION/LENGTH:STATE(CANDIDATE_CI)`, `queue=-/LENGTH` outside the queue, and
  `dequeued=REASON` after a removal. Passing PR checks do not show that a queue candidate passed.

Active `--wait` readers share a 5-second refresh interval. Ordinary reads use a
30-second cache and also benefit from any watcher's newer response. There are no
push notifications: a watcher sees a GitHub change within about 5 seconds plus
request time. Two watchers share each refresh instead of sending two requests.

## Private coordination

Explicitly register a task you own, using a unique worker ID and a contact locator
that other local workers understand:

```sh
pr-state OWNER/REPO 123 --claim worker-a --contact local:worker-a --json
pr-state OWNER/REPO 124 --claim worker-b --contact local:worker-b --after OWNER/REPO#123 --onto main --intent waiting --json
pr-state OWNER/REPO 123 --claim worker-a --contact local:worker-a --intent landing --json
pr-state OWNER/REPO 123 --renew worker-a --wait --timeout 50 --json
pr-state OWNER/REPO 123 --release worker-a --json
```

Ordinary reads and waits now include `coordination`:

- `claim`: owner/contact, planned head and target, intended rebase destination
  (`onto`), declared predecessors (`after`), intent, and expiry.
- `peers`: unexpired claims on other PRs in the same repository targeting the same
  branch. Each includes its owner/contact and plan, so workers can contact the right owner.
- `landing_conflict`: more than one active record declares `landing`. Owners need
  to agree on an order; the tool does not impose one or block a branch.
- `ahead`: the PRs expected to land on the target branch before this one, each with
  `via`. `queue` entries come from GitHub's merge queue and are ahead of every PR outside
  it. For a PR outside the queue, `claim` entries are live `landing` claims that began
  earlier. A renewed claim keeps its place on the same target branch; one that lapses,
  retargets, or changes intent rejoins at the end. `ahead_complete` and
  `unknown_queue_predecessors` report when a queue longer than 100 entries omits
  predecessors. An empty `ahead` with `ahead_complete: true` means nothing known lands
  first. It is advice for choosing when to prepare a final head, not a lock: another
  worker or a direct push can still move the branch.

For the observed PR, `expired`, `head_matches`, `target_matches`, and
`target_tip_matches` identify an old plan. Peer records are declared snapshots;
their current GitHub heads and dependency merge states have **not** been verified.
`after` and `onto` record intent, not proof that a rebase is valid or authorized.

Claims last 15 minutes by default. Use `--renew OWNER` (standalone or with `--wait`) to
extend an unexpired claim without resetting its intent, dependencies, rebase destination,
or landing priority. Repeat `--claim` with the complete current plan to replace it;
omitted predecessors are cleared and omitted intent becomes `working`.
`--lease` accepts 30–3600 seconds; `landing` is capped at 5 minutes. A different owner
cannot replace or renew a live claim. Observing a `MERGED` PR automatically retires its
live claim so sibling PRs are not blocked behind it. Expired claims can be replaced, and
the recorded owner can release a claim without GitHub access. Reading a PR never claims it
automatically.

Records are atomic private files under the same local cache root, separate from
the HTTP response cache. They are shared by this OS user and host/repository,
including across `gh` authentication profiles. They are not posted to GitHub and
do not send messages. Owner IDs are coordination labels, not authenticated identities.
These records help negotiate order without reserving a target branch during development.

## Why share PR observations?

![Independent readers each request PR state; pr-state readers share a local cache with one GitHub refresh per page and cache window.](docs/shared-state.svg)

*Illustration of one machine and authentication context. Motion and request timing
are conceptual, not a performance benchmark.*

Parallel workers often watch the same PR. Each can ask GitHub for the same information,
parse the same checks, and report the same unchanged status. `pr-state` gives them
one reusable observation:

- **Fewer duplicate requests.** Readers share GitHub CLI's HTTP cache (30 seconds
  for ordinary reads, 5 seconds while waiting). A
  per-PR file lock lets one reader populate it while the others reuse the response.
- **Less polling chatter.** One normalized line is easier to consume than repeated
  check listings. `--wait` avoids a stream of unchanged output.
- **Clearer state.** Queued, running, failed, skipped, neutral, and unknown checks
  remain distinct. The recorded comparison base and current target tip are separate.

The integration tests start six concurrent ordinary readers for the same one-page PR
and authentication context, and assert exactly one HTTP request. Three concurrent
watchers also share one refresh when the state changes, and an ordinary reader then
reuses their new response. Multi-page check lists
require one request per page. Readers on different machines or using different
credentials do not share responses. This verifies request reuse, not a delivery-time
or CI-runtime speedup.

It is a small Python program using the standard library and the existing
[`gh api --cache`](https://cli.github.com/manual/gh_api) implementation: no daemon,
database, extra service, or Python packages.

For one person watching checks, [`gh pr checks --watch --interval 5`](https://cli.github.com/manual/gh_pr_checks)
is already a good fit. `pr-state` adds shared refreshes across independent local
workers, a bounded wait that returns one observation on change, and normalized
head/base/review information alongside checks. Waiting itself is not new, and any
model-token or delivery-time saving still needs measurement in your workflow.

## Observations and safety

Observations may be up to 30 seconds old. `CHECKS_PASS` describes the check rollup;
it is **not permission to merge**. Required-check policy, approvals, unresolved review
threads, deployment gates, and authorization still need their normal authoritative
checks. Refresh the relevant live state before any PR or CI mutation.
`BEHIND` is information, not an instruction to rebase. A rewritten head needs its own
validation.

All check pages are read, with a shared deadline and consistency checks. Missing,
unknown, incomplete, or changing data is not reported as success. An API, authentication,
pagination, or local-cache error exits nonzero; JSON mode returns `state: "ERROR"` along
with sanitized `error_code`, `retryable`, and optional `retry_after` fields.
A failed CI check itself is an observation and does not make the command fail.

The cache is private to the local OS user, under an absolute `$XDG_CACHE_HOME/pr-state`
or `~/.cache/pr-state` (empty or relative `XDG_CACHE_HOME` values are ignored). Lock files
use a fixed set of 256 shards under `locks/`, and expired HTTP cache entries and
seven-day-expired valid claims are pruned automatically. GitHub CLI's response keys include
authentication, separating responses for different credentials. Existing `GH_HOST`,
`GH_CONFIG_DIR`, and token environment variables are honored. Private repository
observations stay in the local cache; avoid copying them into public logs. The tool does
not edit GitHub PRs, dispatch CI, perform rebases, or merge anything.

## Adopt it in a workflow

Installation makes the command available; agents also need persistent instructions.
Add this short rule to your agent's existing instruction file:

```text
For routine per-PR observation, use pr-state OWNER/REPO NUMBER --json (or --compact).
Wait with --wait --timeout 50 --since TOKEN (add --settled after a push). Claim only
work you own, using a unique worker ID and a usable private contact locator. Read
coordination.claim, peers, and ahead before negotiating rebase/landing order; extend
active leases with --renew OWNER and release with --release OWNER when done.
Claims and cached checks never replace live checks, review policy, or authorization.
```

For Codex, use a project `AGENTS.md` or global `~/.codex/AGENTS.md` as described in the
[official instructions guide](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide).
For Claude Code, an existing project or user-level `CLAUDE.md` works; see its
[instruction-loading documentation](https://code.claude.com/docs/en/memory).
Restart/reload existing sessions or explicitly ask them to read the new rule.
The installer does not silently rewrite agent policies.

Use `pr-state` for routine per-PR observation and `--wait --timeout 50` for bounded
waiting. Preserve efficient batched queries when watching many different PRs.
If the helper fails, make a direct read when needed; an error is never acceptance.

To reduce metadata churn as well, prepare PR titles and descriptions before validation.
Batch optional later edits before the next source push or after the full run ends.
Keep generated summaries in review comments where your review tool supports that.
Make necessary public-content corrections immediately. These habits can avoid
metadata-triggered workflow runs; their effect depends on your workflows.

## Development

With Python and `gh` installed:

```sh
python3 -m unittest -v
```

Tests use synthetic responses and a local HTTP server, including the installed `gh`
client's real cache. They do not need a GitHub token or a live repository. Coverage
includes concurrent readers, credential separation, forced refresh, pagination races,
timeouts, error states, and installer updates that preserve unrelated files.

After changing `pr_state.py`, bump `VERSION` when shipping a release and refresh its checksum before running the tests:

```sh
python3 -c 'import hashlib, pathlib; p = pathlib.Path("pr_state.py"); pathlib.Path("pr_state.py.sha256").write_text(hashlib.sha256(p.read_bytes()).hexdigest() + "  pr_state.py\n")'
```

Pushing a `vX.Y.Z` tag matching `VERSION` on `main` triggers the release workflow, which verifies the tag and checksum, runs the test suite, and publishes a GitHub Release with `pr_state.py`, `pr_state.py.sha256`, and `install.py`.

MIT licensed. See [LICENSE](LICENSE).
