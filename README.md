# Burst Harness

A contained Strands task runner. Point it at a repo, give it a task, and it works
on a correct branch, records what it did in a committed document, and stops in a
defined state. Work in bursts; a fresh session picks up from the document instead
of re-reading the codebase.

## Install

With [uv](https://docs.astral.sh/uv/), from a checkout:

```bash
uv sync                    # Python 3.13 and exactly what uv.lock says, in .venv
uv sync --extra openai --extra gemini  # the SDKs for provider = "openai" and "gemini"
uv run harness --help      # or: source .venv/bin/activate; harness --help
uv run orchestrator        # http://127.0.0.1:8700/
```

Or as tools on your PATH, from anywhere: `uv tool install --editable .`. Below,
`python -m harness` and `harness` are the same thing (likewise the
orchestrator).

### On a Mac, with docker (OrbStack or Docker Desktop)

The harness and the orchestrator run on the Mac itself; sandboxes and their
gateways are docker containers.

```bash
brew install uv gh                # git comes with the Xcode command line tools
uv tool install --editable .      # harness and orchestrator on your PATH
export HARNESS_TARGET=docker      # or target = "docker" in ~/.config/burst-harness/config.toml
orchestrator                      # tasks, jobs and sessions, all in docker
```

What is different from podman:

- **No transparent redirect.** A sandbox's only way out is its gateway's proxy.
  Software that ignores `HTTPS_PROXY` gets nowhere, instead of being caught and
  recorded by the gateway.
- **No `--root`.** Root in a docker container is root on docker's VM, so the
  harness refuses it.
The orchestrator is not packaged as a container. It would need docker's socket,
which is root on the docker host. It also checks sessions' UIs on the host's
loopback, which a container doesn't share.

## Usage

```bash
python -m harness --repo /path/to/repo start my-slug --task "What to do"
python -m harness --repo /path/to/repo resume my-slug              # headless burst
python -m harness --repo /path/to/repo run my-slug --task "..."    # start or resume, whichever applies
python -m harness --repo /path/to/repo chat my-slug                # interactive, starts if new
python -m harness --target podman ask my-q --task "A question"     # no repo: ends in an answer
python -m harness list                                             # claims and Jobs in flight
python -m harness session start my-box                             # a long-lived sandbox with a web UI
```

`run` is idempotent — it starts the task if its branch does not exist yet and
resumes it otherwise — so a CronJob or a button can fire the same command every
time. A branch that doesn't exist yet while the task's document is already in the
base branch is the task's **next round**: its earlier work was merged (and its
branch deleted, or `--branch` names a new one), so the run carries on from the
document, with `--message` as what to do next, rather than starting over, in a
fresh conversation (below, "Every burst starts from the repo"). Exit status: `0` for any terminal state (a PR, a pause, an abandon), `3` when
a headless run stopped on a question for the user, `1` otherwise. The last line of
output is `HARNESS_RESULT {json}` with the slug, branch, state, PR URL, and claim.

**Codex tasks.** Choose Codex in the orchestrator's New task form, or run
`harness --engine codex --repo /path/to/repo run SLUG --task "…"`. Use a
sandbox image that includes the Codex CLI, or install it on a local or SSH
target. Each burst reads its task record and git state. Codex writes the
outcome, and Burst applies it through the same checks and terminal states as
other engines. A fixup retry resumes the same Codex thread, so it keeps the
earlier context. The transcript includes Codex stream events and the usage
reported per turn. The wall-time budget and sandbox deadline apply.
Per-model-call and dollar budgets require an engine that reports those
counters, so leave them at zero for Codex. Nobody is there to approve a
command, so Codex runs with `approval_policy="never"`: a command its sandbox
refuses fails rather than waiting. The repo's git directory is writable in
every mode, so the agent may commit as it goes. Leave the model empty for
Codex's own default; `HARNESS_RESULT`'s `model` then names the one Codex
used.

Use `harness --engine codex chat SLUG` for an interactive task in the
terminal. If you ask Codex to record a task outcome, Burst applies it when
you exit the terminal UI. For jobs, set `engine = "codex"` above `[job]` in
`job.toml`; `harness --engine codex ask SLUG --task "…"` asks a one-off
question. All four use the same authentication and keep Burst's report-mode
network rules.

Codex has two authentication modes:

- `codex_auth = "api-key"` (or `auto`, the default, with `OPENAI_API_KEY`
  set): put the key in the orchestrator's Settings or the driver's
  `OPENAI_API_KEY` environment variable. It is passed only to the Codex
  process, not to the shell Codex starts.
- `codex_auth = "chatgpt"` (or `auto` with no API key): use a ChatGPT Plus/Pro
  subscription. On the machine driving the harness, run `harness codex login`
  once and open the device URL it prints. In the orchestrator, use Settings →
  Codex with ChatGPT instead. `harness codex status` shows the account, and
  `harness codex logout` removes it. No API key or browser token is pasted
  into a task, job, image or shell. Subscription runs require Codex CLI
  0.174.0 or newer; API-key runs do not make this check.

The login is saved by the harness in `state_dir/codex/auth.json` (mode 0600),
not in a repo. For each run the harness writes a private temporary Codex home
in the target and removes it afterwards; `CODEX_HOME` and API-key variables
are kept out of the environment of commands Codex starts. Codex's shell is
also given a permissions profile that denies reading that home (on the
driver's own machine, the saved login too), with workspace write access, the
repo's git directory, and network. In a container or cluster target the
container's home and `build_cache` are writable as well, for tools' caches;
the rest of its filesystem stays read-only, so Codex's shell does not run with full access.
Codex refreshes the access token in that home, and the refreshed file is
copied back before the run finishes. Codex rotates the refresh token, so runs using
one ChatGPT login are serialized (tasks, jobs, `ask` and chat, including
burst pods sharing the state volume); API-key runs remain concurrent. In the
orchestrator, a task, review or job that needs the login waits for it in the queue,
without holding a task slot or using up its own time. A
login belongs to one driver or orchestrator: sign in separately on another
one rather than copying `auth.json`.

**Run metrics.** `HARNESS_RESULT` (and a job's `HARNESS_JOB`) carries the
burst's numbers in `metrics`, for whatever launched it to read rather than
scrape from the log:

- `seconds`: the wall time.
- `model_seconds` and `tool_seconds`: time waiting on the model, and time
  running tools.
- `model_calls`, `tool_calls` and `tool_errors`.
- `tokens`: the lead's own `input`, `output`, `cache_read` and `cache_write`.
  `input` is counted the way the provider counts it, so llama.cpp's includes
  the cached part.
- `peak_prompt_tokens`: the largest single prompt, which shows how close the
  run got to the context limit.
- `cut_off`: replies that hit the output limit.
- `window_drops`: messages the sliding window dropped, and `window_cuts` how
  many times it cut. Where it cut, the model is told so (below).
- `repeats`: replies that restated what recent ones said, the model told so
  (`repeat_notice`, below).
- `cycles`: times the same tool calls went round in a cycle, the model told
  so (`cycle_window`, below).
- `model_retries` and `lost_server`: model calls that were retried.
- `cost_usd`: approximate. It is 0 for a local llama.cpp model, and null if
  the price of any model used, the lead's or a delegate's, isn't known.
- `fixups`: re-prompts for work left uncommitted.
- `handoffs`: questions to the user.
- `sandbox`: what the run used of its sandbox, to tell whether its limits fit
  and whether the machine keeps up:
  - `memory_limit` and `memory_peak`, in bytes. The peak is what its processes
    held, without the file cache, sampled every 5 seconds, so a shorter spike
    can be missed.
  - `out_of_memory`: whether something in it was killed for memory;
    `memory_peak` is then the limit. If the sandbox restarted, the numbers
    below are null, since the counters went with it.
  - `cpu_seconds`, and `cpu_throttled_seconds` held back by the CPU limit.
  - `memory_wait_seconds` and `io_wait_seconds`: time in which everything it
    ran was stalled on memory, or on disk.
  - `disk_read_bytes` and `disk_written_bytes`: a network filesystem's aren't
    counted.

  It is read from the sandbox's cgroup (v2), and is null on this machine and
  on a plain host.

Each entry in `delegated` has a delegate's own `metrics`. A number an engine
doesn't report is null. Claude Code, for example, gives no tool time.

With Codex on a ChatGPT login, `metrics.plan` has each limit window
(`five_hour`, `seven_day`, or its length, such as `60_minutes`): its use in percent
at `start` (after the run's first model call) and `end`, and when it `resets`.
It comes from Codex's own session record, and is null on an API key.

With Claude Code as the lead, `metrics` also includes what Claude Code reports
about its own usage, read from its stream:

- `model_usage`: tokens, web searches, cost and context window, broken down
  per model. This includes the models it calls on its own.
- `peak_prompt_tokens`, taken from each call's usage, and `context_window`.
- `plan`: on a subscription, each limit window (`five_hour`, `seven_day`, …)
  with its utilization in percent at the burst's `start` and `end`, plus its
  `status` and when it `resets`. It also says whether overage is in use. On an
  API key, `plan` is null.
- `terminal_reason`, `api_errors` and `subagents` (how many subagents it
  spawned).
- `unreported`: Claude Code gives its totals when a run ends, so one that was
  killed first (its sandbox out of memory, say) gives none. This has what its
  messages said until then: `model_calls`, and per model in `models` its
  calls and their `input`, `cache_read` and `cache_write` tokens. The totals
  above leave them out. Their output tokens and cost aren't known. It is null when
  nothing is missing.

Claude Code's cost is at API list prices. On a subscription that's what the
same tokens would cost on the API, not what you spend, but it's still a fixed
yardstick. Plan utilization is what measures your limits, so the same kind of
work can be compared over time on both. The Tasks tab shows each burst's plan
change, such as `plan 5h 51→53%, 7d 73→74%`.
`metrics.schema` goes up only when a field changes meaning or is removed;
adding a field doesn't change it.

`config` says which variant of the harness ran: `layers` gives the
`--config` files by name, and `hash` is a hash of the settings that shape the
agent's work. Two runs under the same layer names but with different settings
therefore have different hashes. The hash leaves out the target, the repo and
credentials.

The orchestrator keeps both with each burst. The Tasks tab shows each burst's
time, model calls and cost, plus the total across a task's bursts.

**Transcripts.** Each burst also writes its whole run as one JSON file, in
the driver's state directory beside the session snapshots
(`STATE_DIR/KEY/transcripts/TIME-SLUG.json`). `HARNESS_RESULT`'s `transcript`
gives its path. It holds:

- every message of the lead and of each delegate (and a `review_with`
  review), with the system prompt and each delegate's brief;
- every tool call and model call, with when it started and how long it took;
- the burst's `metrics` and `config`.

The session snapshot only keeps what the context window kept, never a
delegate's conversation, and Claude Code has none. The transcript is recorded
as the burst runs, so it has everything, on either engine. Each message keeps
its engine's own shape, named by `format`: `strands` for the snapshot's
content blocks, `claude-code` for the Anthropic API's. The newest
`transcripts_kept` (default 20) are kept for each task, and 0 turns them off.

**Falling back when the local model is down.** `fallback_to` is off by
default. When it's set and a burst's lead is on llama.cpp, the harness checks
the server as the burst starts. If it can't be reached (tried twice, so a
blip doesn't count), that burst runs on something else:

- **`fallback_to = "claude-code"`** runs it on Claude Code, with the same
  credentials as any Claude Code run (a subscription's
  `CLAUDE_CODE_OAUTH_TOKEN`, or a key). `fallback_model` picks the model;
  left empty, Claude Code uses its own default. In a sandbox, it may run any
  command, as the orchestrator's Claude Code tasks do. On this machine, the
  permission mode stays as you set it.
- **`fallback_to = "NAME"`** has the profile `[agents.NAME]` lead the burst
  instead, such as an Anthropic profile with an API key, or another server.

A server that answers at all, even "loading model", counts as up. The
fallback lasts one burst: the task's next burst tries its own model again.
`HARNESS_RESULT`'s `fallback` gives `{from, to}`, and the Tasks tab shows it
beside the burst. It applies to bursts that start (`start`, `resume`, `run`).
A server that goes down mid-burst is still the burst's to find out.

On the orchestrator, the Settings tab's Tasks panel sets `review_with`,
`fallback_to` and `fallback_model` for every task, over its configuration's.
That includes turning a review or a fallback off.

**Budgets.** These limits apply to one burst, and 0 means no limit:

- `max_model_calls`: model calls, the delegates' included.
- `max_cost_usd`: approximate dollars, the delegates' included. A model whose
  price isn't known counts nothing toward it, and llama.cpp costs nothing.
- `max_burst_minutes`: wall time.

A sandbox with a deadline (a cluster sandbox, deleted at `claim_ttl`, 4 hours
by default) also pauses the burst `deadline_margin_minutes` (default 15)
before it, whatever the limits above. That leaves time to commit and push
while the sandbox still exists.

When a burst reaches one, it **pauses for review**: everything is committed
and pushed, and the limit it reached becomes the task document's next step
and appears in `HARNESS_RESULT`'s `said.budget`. Continuing starts the next
burst's budget from zero. A job stops instead, with the limit as its reason.

On the Strands engine, the limits are checked after each round of tool calls,
for the lead and for a delegate while it runs. A model call already in
progress isn't cut short, so a burst can go over a limit by one call. Claude
Code gets the remaining calls and dollars as its own `--max-turns` and
`--max-budget-usd`. For minutes and the deadline, a timer ends `claude` in the
sandbox, and the burst pauses. Separately, once Claude Code has recorded its
outcome and finished its turn, the harness ends it. Otherwise a background
job, or a wake-up it scheduled, could keep the burst waiting.

The budgets are driver settings: they go in the config file or in
`HARNESS_MAX_COST_USD` and the like, never in the repo's `.harness.toml`. An
orchestrator's bursts inherit them from its environment.

**Loops.** A stuck model tends to repeat itself: the same command and the
same error, sometimes a few edits apart. The harness remembers each failed
tool call by what it was (the tool and its input) and how it failed (its
result). Durations and timestamps are ignored, so two runs of the same
failing test match.

- **At `loop_warn` (default 3)**, the model is told in that tool result to
  change its approach.
- **At `loop_stop` (default 5) with nothing new working in between**, the
  agent is stopped once its current tools have run. "Something new worked"
  means a call succeeded that hadn't succeeded before (another tool, or other
  input), and it sets the count toward the stop back to 0. So a model that
  retries a service that's down now and then, between other work, isn't
  stopped. One that pads its retries with the same successful call (`ls`)
  still is. A lead's burst then pauses for review, with the loop as the next
  step and in `HARNESS_RESULT`'s `said.loop`. A delegate's report says it was
  stopped, and its lead carries on. A job stops.

A call counts as failed when the tool raised an error or returned one, or
when a shell exited non-zero. A call that succeeds is never counted, however
often it's repeated. Setting either value to 0 turns it off. This applies to
the Strands engine; Claude Code runs its own loop.

**A check before a PR.** `check_command` names a command that must pass
before a PR is opened, such as the repo's tests (`uv run pytest -q`). It can
go in the repo's `.harness.toml`. The lead is told about it up front so it
can run it first. On either engine, when the model finishes, the harness first
commits and pushes the work as a `wip` commit, so a long check or review
strands nothing. Then it runs the command in the repo:

- **If it passes**, the PR is opened as usual.
- **If it fails**, no PR is opened. The model gets the end of the output (up to
  4,000 characters) to fix. After `max_fixup_attempts` (default 3) failures,
  it's told to pause for review instead. A model that finishes again anyway is
  paused by the harness, with "Make `COMMAND` pass" as the next step.

**Keeping up with the base branch.** Other PRs are merged while a task works.
So that the agent deals with a conflict, rather than you finding it when you
come to merge, the harness merges the base branch into the task's:

- **As a burst resumes the branch.** The first prompt says what came in, such as
  a change to the plan. If the two conflict, the merge is undone and doing it is
  the burst's first job.
- **When it finishes**, before `check_command`, which so runs on the work as it
  would be merged. A conflict refuses the PR, as a failed check does, and after
  `max_fixup_attempts` of them the task pauses.

A merge is never committed with files still in conflict: a burst that ends in
the middle of one has it undone, and the next starts it again. The base is
merged in, never rebased onto, so nothing needs a forced push. If the base can't
be fetched, nothing is held up. `merge_base = false` (in the repo's
`.harness.toml`, say) turns this off. For a PR that comes to conflict while it
waits for you, see `fix_conflicts` under [Orchestrator](#orchestrator).

**A review before the PR.** `review_with = "NAME"` names a profile
(`[agents.NAME]`) that reviews the change before a PR opens. When the lead
finishes and any `check_command` passes, the profile runs read-only on the
task document and the branch's diff, new files included. It can read the
repo and run its tests.

- **If it reports findings**, no PR opens. The findings go back to the lead,
  which addresses the ones it agrees with and explains the rest in the PR
  body. The next finish opens the PR, with the review in its body. A burst
  is reviewed only once.
- **If it replies NO FINDINGS**, the first finish goes through.
- **If the reviewer fails** (its model can't be reached), or is stopped with
  nothing to say, nothing is held up, and the PR body says so.

The review has limits of its own: `review_max_minutes` (default 20) and
`review_max_calls` (default 30), and the sandbox's deadline too. Its brief
says the check has already passed. It also tells the reviewer not to build
the project, run long commands or write scratch programs, and to read the
diff and the code around it instead. Near a limit, it's told to report what
it has. At the limit it's stopped, and whatever findings it gave still go
back to the lead. Its usage appears in `delegated`.
`metrics.review` records who reviewed and what came of it. It works with
either engine as the lead. It's set in your config or the orchestrator's, not
the repo's, because it decides where requests go. A local model costs nothing
to review with.

**A review of an open PR.** `harness review SLUG --pr URL` reviews a task's
open PR with a fresh context, read-only, on its branch, and posts it on the PR
from the driver. Nothing is committed or pushed. The reviewer is Claude Code
or Codex (`--engine claude-code` or `codex`, with `--model` or its default), or a
profile (`--by NAME`). It gets the same brief as the review before a PR, about the PR,
plus what was said on the PR before (its own earlier reviews and the author's
answers, to check first). Each finding is **blocking** (an Accept item unmet or
untested, a bug, a broken rule of the plan, work from a later milestone) or a
**nit**, and the review ends with a verdict: approve when nothing is blocking,
request changes when something is. Its limits are `pr_review_max_minutes`
(default 30) and `pr_review_max_calls` (default 60). A profile whose model
call fails (unreachable, out of credit) fails the review and posts nothing.

**A repo's own review rules.** A repo can say itself what is blocking and what
is a nit, in `.harness/review-rules.md` (at most 20,000 characters). It takes
the place of the harness's own definition above, in every review of an open PR
(asked for, or the review loop's) and in a replay without `--instructions`,
whoever the reviewer is. It's read from the base branch, never from the PR's, so
a change can't loosen its own review: a PR that edits the file is reviewed by
the rules it would replace. The rest stays the harness's: read-only, the
findings marked **blocking** or **nit**, what was said before, **still
blocking**, and the verdict. `said.rules` has the file's `path` and a `hash` of
its text, to tell reviews by different rules apart. If the file can't be read, or
is too long, the review fails and posts nothing. An example:

```markdown
A request for changes costs another round of work, so block only on what is
worth one. A finding is blocking when the change:
- leaves an Accept item of the current milestone unmet, or ticked without a test
  or check that backs it;
- has a bug someone would realistically hit. Say how it would be reached;
- weakens or removes a test, or breaks a rule of PLAN.md or AGENTS.md.

Everything else is a nit, among them a bug that needs absurd input, and mistakes
in logs or records that nobody would build the wrong thing from.
```

**Codex as the reviewer** uses the Codex tasks' API key or ChatGPT login, on a
permissions profile that starts from Codex's own `:read-only`: its commands can
read the repo and use the sandbox's network, but can't write anywhere (`/tmp`
included) or read the login. `--effort` sets its reasoning effort. Its last
message is the review; a run that fails or is stopped at its time limit posts
nothing. Codex reports no count of its model calls, so `pr_review_max_calls`
doesn't apply and `--max-calls` is refused. Its metrics are a Codex task's.

It's posted as a review by the forge's **reviewer**, another user than the one
opening PRs (a forge doesn't let a PR's author approve it):
`<NAME>_REVIEWER_TOKEN` (`FORGEJO_REVIEWER_TOKEN`; GitHub's is
`GITHUB_REVIEWER_TOKEN`), granted to review runs alone. With branch protection
asking for an approval from that user, its approval is what lets the PR merge.
With no reviewer token, or if the forge refuses the review, it's a comment from
the token's user, its verdict written in it. Either way the task's next burst
reads it as review, to address or answer. `HARNESS_RESULT` has
`state: "reviewed"` and `said` with `review`, `by`, `verdict` (`approve`,
`request_changes`, or `comment` when it gave none), and `posted` (the review) or
`comment`. In the orchestrator, a task with an open PR has a **Review**
control (`POST /api/tasks/SLUG/review`, with `{"model": ...}`,
`{"engine": "codex", "model": ...}` or `{"profile": ...}`). The review runs in a fresh sandbox, shows as a burst of
its own with its findings, verdict and a link to the review, and leaves the task's
state as it was. A Claude Code or Codex reviewer can also be given `"effort"` (`low`,
`medium`, `high`, `xhigh` or `max`), passed on as `claude --effort` or Codex's
`model_reasoning_effort`. This works
in a review, in `auto_review` and in a replay. It doesn't use the task's own
effort, and with no `effort`, the engine uses its default. `effort` is refused
with `"profile"`, because a profile has its own settings. The burst's `review`
records it, and `said.by` names it, e.g. `Claude Code (claude-sonnet-5-6,
effort high)`.

**Replaying a review.** To compare reviewers on changes whose review is
already known, `harness review SLUG --replay --base SHA --head SHA [--pr URL]
[--by PROFILE]` reviews a change as it stood: the repo's `--head` commit,
against `--base` (the PR's merge base), even after the PR was merged and its
branch deleted (a forge keeps a PR's head as `refs/pull/N/head`). The base
stands in for the remote's base branch in that clone alone, so the reviewer
gets the brief a PR's review gets, word for word, but none of what was said on
the PR (which would include the review being replayed). In a clone the run made
itself, as in the orchestrator, every other branch, tag and PR head is then
removed, so the reviewer can't read the fix that came later. (It could still
fetch them again where its sandbox can reach the repo.) A checkout that was
already there keeps its branches, and the run warns about it. Nothing is posted:
`said` has the findings, the verdict, and `replay` (`base`, `head`, `pr`), and
a profile's numbers are in `delegated`, as for any review. In the orchestrator,
`POST /api/tasks/SLUG/replay` with `{"base", "head"}`, `{"profile": ...}`,
`{"model": ...}` or `{"engine": "codex", "model": ...}`, and `"pr"` if you want it named, replays one in the task's
repo, with its credentials and pool, for any task that isn't running, its PR
merged or not. A replay gets no reviewer token, takes no part in the review
loop, isn't told in Slack, and leaves the task as it was. It shows as a burst
of its own.

A replay can also review to a form of its own, such as a whole repo scored
against criteria, rather than a PR's findings and verdict.
- `--instructions TEXT` (`"instructions"` in the API, at most 20,000
  characters) replaces what the brief asks the reviewer to look for and the form
  of its reply. Its system prompt then says only that it is read-only and that
  its last reply is the review. The brief keeps its head, the task's record, the
  changed files and the diff.
- `--exclude PATHSPEC`, repeatable (`"exclude"`, a list), leaves paths out of
  the brief's file list and diff. These are git glob pathspecs: `Cargo.lock` is
  only the top one, `**/Cargo.lock` every one, and `docs/vendor/` a directory.
  The reviewer can still read them.
- `--max-minutes` and `--max-calls` (`"max_minutes"` up to 240, `"max_calls"` up
  to 500) take the place of `pr_review_max_minutes` and `pr_review_max_calls`.

A review's text in `said` is kept up to 16,000 characters; other `said` texts
are kept up to 2,000. A profile's report is cut at 12,000 characters.

On Forgejo, the reviewer is a user of its own (say `review-bot`) with **write**
access to the repo: an approval from a user who can only read is shown but
doesn't count for the branch rules. Its token needs the `write:repository`
scope to post reviews. The token opening PRs (`FORGEJO_TOKEN`, another user,
say `coding-bot`) needs `write:repository` and `write:issue`: comments on a PR
are issue comments. In the branch's protection, ask for one approval, limited
to an allowlist with the reviewer (and you) on it; block merging on a review
asking for changes; and dismiss stale approvals when commits are pushed.

**The review loop.** A task with `auto_review` (`{"model": ...}`,
`{"engine": "codex", "model": ...}` or `{"profile": ...}`, and `max_cycles`, default 3; the task form's "Review each
PR", or `POST /api/tasks/SLUG/auto-review` with `{"on": true, ...}`) has each
PR it opens or updates reviewed, as the Review control does. When the reviewer
asks for changes, the task carries on by itself: the next burst gets the
review, and the body it finishes with is posted on the PR as its answer (what
it changed, or why not), which the next review reads. When the reviewer
approves, the merge is yours: nothing is merged for you, so each milestone
waits for you. The loop stops, for you to look, when the reviewer still asks
for changes after `max_cycles` fixes, marks a point it raised before **still
blocking** (the author and the reviewer disagree), gives no verdict, or fails.
Where it stands (`review_status`) is on the task's card and in Slack.
Continuing the task yourself starts the count again, and so does a new round.

**What a task needs from you.** `GET /api/tasks/SLUG` (and each task in
`GET /api/tasks`) has `attention`: null while it runs, is queued, or needs
nobody, else `{"why", "text"}`. `why` is one of: `question` (it asked),
`review_stopped`, `conflict` (its PR can't be merged), `failed`, `abandoned`, `push_failed`, `plan_limit` (with the
reset time), `paused`, `roadmap_changed`, `checkpoint` (its PR's milestone asks
a question: answer it, don't just merge), `approved` (yours to merge), `pr` (no
review loop: yours to review), `merged` (the next round waits for you), or
`pushed_no_pr`. The task's card shows it, and the list does too.

**Setup before the model.** `setup_command` names a command the harness runs in
the repo before each burst's model starts, such as installing dependencies
(`uv sync`, `npm ci`). It can go in the repo's `.harness.toml`. Its result and
the last 4,000 characters of its output go into the burst's first prompt, so
the model doesn't spend turns finding out. A failure doesn't end the burst:
the model is told and decides what to do. `setup_timeout` (default 1,800
seconds) stops it, and `metrics.setup` records its exit code and time.

`check_timeout` (default 900 seconds) stops a check that hangs, and a check
that times out counts as failed. `HARNESS_RESULT`'s `metrics.checks` counts the
runs and the failures. The command runs where the agent's own shell does, so
it can do nothing the agent couldn't.

Useful flags: `--draft-pr`, `--no-push`, `--model`, `--effort`, `--base-branch`,
`--offload-max-tokens`.

**Questions: tasks with no repo.** `ask SLUG --task QUESTION` is for work
that needs no checkout: a question, a summary, some research. It runs as a
one-off [job](#jobs) does: a fresh sandbox behind a gateway in report mode, so
its network only reads; the model routed afresh unless the run names one (see
[Other agents](#other-agents-routing-and-delegation---router---delegate-to---agent));
and it ends with `finish_report`, whose report is the answer. The answer is
printed, and kept with the run in `asks/SLUG/runs/` under the state directory.
`ask SLUG --message FOLLOW-UP` asks a follow-up: the run is given the earlier
questions and answers (the newest that fit in 60,000 characters) and the
follow-up. Nothing else carries over, because each run's sandbox goes when it
ends. `ask SLUG` alone, after a run that gave no answer, asks the same
question again. Exit status `0` when it was answered; the last line is
`HARNESS_JOB {json}`.

## What is enforced, not prompted

- **The branch.** `start` runs `git fetch` and branches from `<remote>/<base>`
  itself, before the model runs. There is no path by which it branches from a
  stale local ref.
- **Guardrails.** `git_policy.py` refuses commits on protected branches, branch
  creation, force-pushes to protected branches, and `reset --hard` on them.
  Denials return to the model as correctable errors — through a Strands
  intervention, or as a Claude Code `PreToolUse` hook (the same file, uploaded).
- **Pushes without force.** The harness never force-pushes. When the agent has rebased or amended commits already
  pushed, it joins the old ones with a merge commit that keeps the branch's files as they are, and pushes that. It
  does so only when everything on the remote branch was in the sandbox before the rewrite. If someone else has pushed
  since, the run ends `push_failed`, with its sandbox kept, for you to settle. To bring a task's branch up to date
  yourself, ask it to merge the base rather than rebase.
- **No stranded work.** A run that ends with a dirty tree and no terminal state
  is re-prompted (up to `max_fixup_attempts`) to commit or pause.

## Terminal states

| Tool | Use when | Result |
|---|---|---|
| `finish_with_pr` | the work is reviewable | commit, push, PR |
| `pause_for_review` | mid-flight, or a decision is needed | commit, push, no PR |
| `abandon` | it should not continue | commit, push, reason recorded |

`handoff_to_user` asks a question mid-task; the run pauses and resumes with the
answer.

## State

- **A project's `PLAN.md`, `PROGRESS.md`, `DECISIONS.md` and `BACKLOG.md`** —
  committed, at the repo root, in place of a task document when `PLAN.md` has a
  `## Roadmap` of milestones (`### M3 — Title`) with numbered Accept items
  (`- M3.1 ...`). See `docs/project-layout.md`. A burst starts from the current
  milestone: its Accept items with their ticks, blockers, `FEEDBACK.md` and the
  last log entry, not the whole plan. The agent keeps the record through tools
  that write each file's format: `current_milestone`, `read_plan`,
  `record_progress` (a finished step, the next step, a blocker, a blocker
  resolved, a measurement), `record_decision` (the next `D-NNN`) and
  `add_backlog`, `tick_criterion` (an Accept item met, with its evidence) and
  `amend_plan` (PLAN.md changed in its layout, ids kept, each change recorded
  as a decision). `finish_with_pr` is refused once while the milestone's items
  aren't all ticked; the next finish goes through, and the PR body is written
  from the record: the milestone, its items met and not, plan changes first,
  this round's decisions, and whether docs changed. A milestone's `Checkpoint:`
  goes first, as "Needs your answer, not just a merge". It is also in the
  burst's `project.checkpoint`, in Slack, and in the task's `attention`.
  Once that PR is merged, the next round takes up the next milestone.
  `HARNESS_RESULT`'s `project` says the milestone, whether it is complete, and
  whether the plan changed (`roadmap` or `item`, seen from git against the
  base however it was changed); `metrics.criteria` and `metrics.records` count
  the ticks and what was recorded. A pause adds this burst's summary to its log
  entry.
  `harness plan check` (from the repo, or `--repo`) says whether the files are
  laid out as the harness reads them. **The setup round** makes them:
  `run --setup` (or "Set up this repo as a project" on a task in the
  orchestrator) turns a foundation document found in the repo (`PRD.md`,
  `docs/000-foundation.md`, a brief or a vision), or the prompt, into `PLAN.md`
  from the template (`harness/plan_template.md`; `docs/plan-template.md` is the
  same, to paste into a chat), with `PROGRESS.md`, `DECISIONS.md`,
  `BACKLOG.md`, `AGENTS.md` and `.harness.toml`, and a "superseded" line at the
  top of the foundation. It writes no product code, and finishing is refused
  until the plan check passes. Merging its PR approves the plan; the
  orchestrator passes `--setup` until then, and the next round starts M0.
  **A side task** (`run --side`, or "A side task" in the orchestrator's form, `"side": true` in its API) is for a
  fix or a small change while another task works through the plan. It keeps a
  task document of its own and is told to leave the record files (those four and
  `FEEDBACK.md`) alone, so its PR doesn't conflict with the other task's there.
  If it changed one anyway, `finish_with_pr` is refused once, so what matters can
  go in the PR's body. After that the harness puts the files back itself. In a
  repo without a plan it is a task like any other.
- **`docs/tasks/<slug>.md`** — committed, for a repo without a plan, or a side task. Goal,
  constraints, done, decisions, open questions, next step. `record_progress`
  and `record_decision` add to Done and Decisions without rewriting them, and a
  pause adds its summary to Done (it used to replace it). **Size-capped**: an oversized write is rejected, not
  truncated, so the handoff document cannot grow into the token problem it exists
  to solve.
- **`~/.burst-harness/<repo>/`** — not in the repo. Strands snapshots (the
  conversation, for `chat` and `resume_from = "snapshot"`), transcripts, and
  offloaded tool results. `<repo>` comes from the
  remote (`github.com_owner_repo`), so every sandbox's `/workspace/repo` does not
  collapse into one directory, and a fresh clone of the same repo finds its
  snapshots again.

**Every burst starts from the repo.** A headless burst (`run`, `resume`, a next
round) starts a fresh conversation, not the last burst's. Its first prompt
carries the task document as it is now, the branch's commits since the base, and
anything uncommitted, and an answer comes with the question the last burst asked.
A next round is also told that the document's Done and Decisions are from earlier
rounds. Carrying a conversation on brought stale goals back with it: a next round
began under all of round one's messages, and the window, cutting them back, kept
round one's prompt pinned at the top. So the task document is the record, kept
current by the agent, and a fresh clone anywhere works from it alone, which is
what makes a sandbox disposable between bursts. The last burst's snapshot is set
aside (`session/<slug>.previous`), and its transcript has every message.
`resume_from = "snapshot"` (or `HARNESS_RESUME_FROM`, or "Carry each burst's
conversation into the next" on a task in the orchestrator) restores it instead,
as before. `chat` always restores it.

**A note where the window was cut.** Past `window_size` messages, the window
cuts the conversation back to half. Where it cut, a note on the first message it
kept says how many messages went, that their work is in the repo, and to carry
on rather than start over or restate the situation. A task's lead also gets the
task document and git as they are now, since any copy read earlier may be out
of date. Only the latest cut's note is kept. The transcript's `cuts` lists each
one: when, for which agent, and how many messages it dropped.

**Replies that repeat themselves.** Besides the same failing tool call
(`loop_warn`, `loop_stop`), a model can loop with every call working: each reply
restates the same summary ("the picture is now clear: X is done, this session's
job is Y"), and each restatement primes the next. When two replies close together
each share most of their opening content words with two of the six replies
before them, the next tool result tells the model the summary is settled and to
take the next step. `repeat_notice = false` turns it off. Checked against 350
earlier runs, it fired in 11, nearly all of them stuck that way.

**Calls that go round in a cycle.** A model can also loop with every call
working and every reply different: the same few calls over and over (a
browser's snapshot, click and fill form, 400 times in a run that went on for
2.5 hours). A call repeats when the same tool had the same input before,
whatever came of it, a browser's element references aside (each snapshot
renumbers them), and every number in it aside: writing and running the same
probe program as `/tmp/probe5.rs`, `probe6.rs`, on to `probe990.rs`, is going
round too. The harness's own record tools don't count, so obeying a nudge to
record doesn't hide a cycle. When at least `cycle_ratio` (0.6) of the
last `cycle_window` (50) calls repeat, the next tool result tells the model to
step back, and the window starts afresh; the `cycle_stop`-th time (3; 0 for
never), the agent stops as for a loop. `cycle_window = 0` turns it off. It's a
window rather than "since anything new" so that one call differing each time
(a CAPTCHA answer guessed afresh) doesn't hide a cycle, while reading a long
file a chunk at a time only counts as one past 31 chunks in 50 calls. Replayed
over 422 earlier runs, it stopped 6, all stuck (the 2.5-hour one at call 204),
and no good run; one notch looser stopped good runs. Numbers aside, replayed
over 769 runs, it stopped 3 more, all failed ones, and no good run more.

**What each tool call was, in the log.** Under Strands' `Tool #N: name` line,
the harness prints what the call was (a shell's command, a file tool's path,
anything else as JSON) and how it went (exit code and output size, or the
error's first line), newlines collapsed and cut at `tool_log_chars` (160):

```
Tool #57: sandbox_shell
  #57 > cd /workspace && pytest -x tests/test_db.py  (same as #50, 8th time)
  #57 < exit 1, 2.3 kB
```

A call made before with the same input, as the cycle check counts it, says
which and how often, so a loop shows while the run goes. Tokens the harness
sends and a URL's credentials are masked; a secret written into a command is
not, beyond the cut. `tool_log_chars = 0` turns both lines off.

**The shell's timeout, and outwait.** `shell_timeout` (120) is how long a shell
call may run when the model gives no timeout of its own: the Strands shell's
default, and Claude Code's Bash tool's. Left at 120, Claude Code keeps the
Bash default its environment gives it (`BASH_DEFAULT_TIMEOUT_MS`: the sandbox
images' is 30 minutes), and the prompt and the `ow_hook` check go by that. The
prompt says the number. `shell_timeout_max` (0: none) is the most a call may run,
whatever timeout the model gives it: a longer one is cut to it, the prompt says
so, and `metrics.shell_timeout_capped` has how many were cut and the seconds
each asked for. A `timeout 1200 make` in the command itself isn't seen. Claude
Code moves a command that reaches its limit to the background, where the
Strands shell stops it. The sandbox
images carry outwait (`ow`), which runs a long command as a job that keeps its
exit code and all its output. `ow_hook` is for measuring whether agents do
better with it:

- `off` (the default): nothing; `ow` is there, but nothing mentions it.
- `prompt`: a paragraph about `ow` in the system prompt.
- `advise`: the paragraph, and when `ow suggest` flags a shell command (a build
  piped into a filter, which hides its exit code; a loop polling a file), its
  suggestion is added to the command's result.
- `refuse`: the paragraph, and a command `ow` can replace exactly isn't run:
  the model is told why and what to run instead. The same command a third
  time goes through, so a model that can't comply isn't stuck.
- `run` (Strands only): the paragraph, and such a command runs as `ow`'s
  replacement for it instead (`ow suggest`'s `line`): the build as a job, up to
  100 s per build, with the model's own filters over all its output and the
  build's exit code; the result says what ran. A command `ow` can't replace
  with certainty (`if make | grep x`) is refused as in `refuse`, and counted
  (`no_line`).

In every mode but `off`, the harness tells `ow` how long a shell call may run
(`OUTWAIT_SHELL_TIMEOUT`), over any value the sandbox has: from 0.5.0 on, `ow`'s
waits end before that when they give no `--timeout`. On Strands it is each
call's own timeout, after `shell_timeout_max`. On Claude Code it is one value for
all calls, the Bash default, at most 10 minutes. Codex is not told.

`advise`, `refuse` and `run` also add up the line's own `ow` waits (each
`ow wait`, and each `ow run` that waits, by its `--timeout`; when none is given,
9 minutes, or from 0.5.0 on what `ow` makes of the limit it was told). Waits as long as the shell call's timeout or longer would
be cut off before `ow` reports, so `advise` and `refuse` treat that as one more
suggestion (`wait_over_timeout`), and `run` gives the call the time instead, up
to 30 minutes (`lengthened`). On Claude Code a call run in the background is
left out of this, since it returns at once, and `ow` is told it runs there
(`ow suggest --background`): a wait loop or a sleep passes, while a filtered
build is still caught.

A line whose `ow run` starts a command already running as an `ow` job in the
same directory would have two runs of it compete for the machine
(`already_running`): `advise` says so, `refuse` refuses it, and `run` waits on
the running job instead (`rewaited`), so the rest of the line works as it was.
`ow`'s own replacement line is checked the same way. The third try of the same
line goes through.

A shell call the model gave a timeout of its own, 160 s or longer, has `ow`'s
suggestions set aside (counted as `set_aside`): the model has chosen to wait
the command out, which works, and what `ow` mostly adds is not being cut off.
The check of the line's own `ow` waits still applies to it.

`ow_note` replaces the paragraph about `ow` with your own text, used as it is, in
every mode but `off`; an empty one leaves the paragraph out.

**Recipes that use `ow` themselves.** A repo with slow builds or tests can have
its recipes run them through `ow`, so the agent needn't think of it.
`ow_tell_limit = true`, in the repo's `.harness.toml` or your own settings, has
the harness tell `ow` how long each shell call may run (as above) with `ow_hook`
off too, and stop the `ow` jobs the run leaves running. The recipes go by that
variable, so people and CI run the plain command. outwait's guide has the
[recipes for `just` and `make`, and what to tell the
agent](https://github.com/brianporeilly/outwait/blob/main/docs/how-to/use-in-project-recipes.md).

It needs `ow` 0.5.0 or later in the sandbox: without it the harness says so and
sets nothing, and the recipes run the plain command. `check_command` and
`setup_command` are never told a limit, so they always run the plain command and
see its own exit code. Codex isn't told either.

Both engines: Strands through an intervention next to the git guardrails,
Claude Code through a Bash hook (`harness/ow_policy.py`). HARNESS_RESULT's
`metrics.ow` has each decision and what the model's next shell call did (ran
`ow`, ran the same command again, something else), and the `ow` jobs left
running, which are stopped before the harness commits. `metrics.shell_timeouts`
counts the shell calls that ran out of time, in every mode (Strands only). Such a
call is killed in the sandbox with everything it started, except what has a
session of its own (an `ow` job).

**Rust without rustup.** The sandbox image's Rust is Fedora's, updated with the
image, with the wasm32-unknown-unknown target. There is no rustup, since it would
fetch toolchains into every fresh sandbox. In a sandbox with Rust and no rustup,
the agent is told the version and the targets, that a `rust-toolchain.toml` is
not applied, and to record a different pin rather than work around it. The
image links Rust with mold, set in `/.cargo/config.toml` outside the repo (a Bevy
relink measured about a quarter faster); the agent is told so, and not to add a
linker setting to the repo for it.

**Flutter and Android.** The Flutter sandbox (`burst-harness-sandbox-flutter`,
amd64 only) has the Flutter SDK, with its Android engine artifacts, and a JDK 21
for Gradle. It doesn't have the Android SDK, because that SDK's license doesn't
allow handing it on in an image. `android-sdk-install` fetches the command-line
tools (pinned and checked) and the packages that version of Flutter builds with
into `$ANDROID_HOME`, accepting the SDK's licenses as it goes. When the packages
are already there it returns at once, and two sandboxes sharing them take turns.
In a sandbox with Flutter and the installer, the agent is told to run it before
an Android build, and that iOS builds can't run there. Gradle runs on Java,
which ignores `HTTPS_PROXY`, so `burst-sandbox-init` writes the proxy into
`$GRADLE_USER_HOME/gradle.properties` wherever there is a `java`. For a pool,
point `ANDROID_HOME`, `PUB_CACHE` and `GRADLE_USER_HOME` at its cache volume in
the template, so the SDK and each app's packages are downloaded once per pool.
An Android build reaches these hosts:
- `dl.google.com`: the SDK, and Google's Maven repository.
- `repo.maven.apache.org`, `plugins.gradle.org`, `plugins-artifacts.gradle.org`
  and `services.gradle.org`: Gradle, its plugins and Maven Central. Gradle's
  own download is served from `*.githubusercontent.com`, which is already
  allowed.
- `pub.dev` and `storage.googleapis.com`: Dart packages and Flutter's engine
  jars.

Allow them for the pool's tasks or the task.

**Screenshots.** The sandbox image has two tools for seeing what a program
draws. `web-shot` loads a page, or serves a built web app's directory, in headless
Chromium (WebGL on SwiftShader) and prints WebGL2's renderer, the console and
uncaught errors. `window-shot -- COMMAND` runs a native program on Xvfb; with
`--until-exit` it waits for a program that saves its own screenshot and exits,
and exits with its status. Both
send input steps first (`tap:X,Y`, `key:NAME`, `wait:SECONDS`, `shot:FILE`) and
save PNGs. In a sandbox that has them the agent is told so, and that frame rates
measured on software rendering mean nothing. Claude Code is told to open the
PNGs with Read. The Strands engine has a `view_image` tool (PNG, JPEG, GIF or
WebP, up to 4 MiB) when its model takes images. The `vision` setting decides
that: `"auto"` by default, under which Anthropic's models do and a llama-server
is asked (its `/props` says so when a vision projector, `--mmproj`, is loaded),
and other providers are taken not to; `"yes"` or `"no"` overrides it. For
llama.cpp the image goes in a user message right after the tool results, as
Strands does for OpenAI, since a chat template renders a tool message's text.
Without it, the agent goes by what the tools print. A transcript records an
image by its size.

**Keeping the record and the docs current.** The record (a project's
`PROGRESS.md` and `DECISIONS.md`, or the task document) is all the next session
has, so after `record_nudge_calls` tool calls (40; 0 for never) with nothing
recorded, the next tool result says to record. A burst that pauses or finishes
after 10 or more tool calls without recording anything is sent back once to do
it (`record_send_back = false` turns that off). Documentation is steered, not checked hard: `docs_style` puts guidance in
the prompt, `diataxis` (the default: tutorials, how-to guides, reference and
explanation under `docs/`, and a README that says how to start), `none`, or the
path of a file in the repo describing the project's own style. A finish whose
change touches code (tests aside) but no documentation gets one reminder, which
finishing again passes; a project's PR says which docs changed, and the review is
asked about ticked items the change doesn't back up and behaviour no doc
describes.

**The repo's instructions for agents.** On the Strands engine, the agent's
prompt includes the repo's `AGENTS.md`, or its `CLAUDE.md` if there is no
`AGENTS.md`. Delegates get it too. This is where repos usually keep their test
command, conventions and commit rules, and it saves the agent from learning
them by failing CI. (Claude Code reads its `CLAUDE.md` itself.)

- **When it's read:** at the root, on the task's branch, as each burst starts.
- **Size:** cut at `repo_instructions_max_bytes`, 16 KiB by default.
- **Priority:** the prompt presents it as the repo's conventions, beneath the
  harness's own rules. It changes neither the terminal states nor the task
  document.
- **Which files:** `repo_instructions` lists the candidates, and only the first
  one found is read. Nested ones, a directory's own `AGENTS.md`, aren't read,
  but the agent is told they may exist.
- **Turning it off:** set `repo_instructions = []`, or
  `HARNESS_REPO_INSTRUCTIONS=""`.
- **Safety:** a path outside the repo, including a link out of a local
  checkout, is never read.
- **In the result:** what was read is listed in `HARNESS_RESULT`'s
  `context_files` (path, bytes, sha256, cut), so a run that had it can be
  told apart from one that didn't.

## Configuration

Defaults → `~/.config/burst-harness/config.toml` → `.harness.toml` in the repo →
`HARNESS_*` environment variables → CLI flags, in increasing order of
specificity. Unknown keys and unparseable values are errors, so typos surface
rather than being silently ignored. `HarnessConfig.env_var_names()` lists them all.

The repo's `.harness.toml` is read from the checkout — after cloning, for remote
targets — and may only set how work on that repo is done (`REPO_SETTABLE` in
`config.py`: model, effort, branches, PR style, doc limits). Driver settings —
provider, `base_url`, token sources, target, `kubectl`, `state_dir` — are refused
there: whoever controls a repo must not be able to run commands on, or redirect
credentials from, the machine driving it. Those go in the user file:

```toml
# ~/.config/burst-harness/config.toml
target = "agent-sandbox"
namespace = "agent-sandbox-system"
pool = "coding-agent"
root_pool = "coding-agent-root"                 # for --root: a hostUsers: false template
task_pools = ["coding-agent-dotnet"]            # pools an orchestrator's task may choose instead of pool
```

A repo's own file:

```toml
pr_draft = true
base_branch = "develop"
branch_prefix = "agent/"
protected_branches = ["main", "master", "develop"]
effort = "medium"
doc_max_bytes = 4096
```

## Where work happens

`--target` decides the filesystem the agent and the harness both operate on. This
is one setting, not two, on purpose: if the agent edited files in a pod while
`git commit` ran on your laptop, the harness would commit an unchanged local
directory and the real work would never be recorded.

| Target | Flags | Use |
|---|---|---|
| `local` | — | Work on this machine. |
| `podman` / `docker` | `--image`, `--egress`, or `--docker-container` | Start a fresh container for the run and remove it after, or attach to a running one. |
| `kubectl` | `--pod`, `--namespace`, `--container`, `--kube-context` | Work in an existing pod. |
| `agent-sandbox` | `--pool` or `--claim`, `--repo-url`, `--claim-ttl`, `--keep-claim` | Claim a kubernetes-sigs/agent-sandbox sandbox, work in it, release it. |
| `ssh` (a runner) | `--runner`, `--repo-url`, `--runner-workdir` | Work in a directory of its own on a host of yours, over SSH. |

`--repo-url` clones into the target first (to `--repo`, default
`/workspace/repo` for remote targets); without it the target must already hold a
checkout. For the remote targets `--repo` is the path **inside** the container or
pod, and the agent's tools become `sandbox_shell`, `sandbox_read`,
`sandbox_write` and `sandbox_edit`, bound to it (`shell`, `read`, `write` and
`edit` on the local target). The file tools take absolute paths, and their
descriptions say where the repository is. `read` describes images and
documents in text instead of returning them, which a local model's server
would refuse. The conversation snapshot stays harness-side under `state_dir` — a pod is
disposable and the snapshot has to outlive it.

### Local containers (`--target podman` or `docker`)

```bash
python -m harness --target podman --repo-url https://github.com/me/scratch.git \
  run my-slug --task "..."
```

Starts a container from `--image` (default
`ghcr.io/brianporeilly/burst-harness-sandbox:main`) with no host mounts, no
capabilities, and `no-new-privileges`, clones into it, works, and removes it —
the local twin of an agent-sandbox claim. `container_args` adds `run` flags
(`--memory 4g`, ...).

`--root` runs the container as root so the agent can `dnf install` what a task
needs, with only the capabilities that takes (changing file ownership and
switching user; nothing over the network stack or the system) and
`no-new-privileges` still set. It is refused unless podman is rootless, where
root in the container is your own unprivileged user outside it (for sessions
on a cluster, see `root_pool` below). What is
installed lasts as long as the container. For a session, `--root` is fixed when
it is created, since its volumes' files are owned accordingly. A container with uncommitted work, or commits not
pushed, and no terminal state is kept; `harness list` shows it and `harness --target podman --docker-container
NAME release` removes it.

**Optional gateway** (`--egress log` or `--egress allowlist`; default `open`).
The container is attached only to its own `--internal` network — no route out —
and a gateway sidecar (`--gateway-image`, built from `gateway/`) is the only way
out. Its proxy variables and its resolver point at the sidecar. On podman the
sidecar is also the network's default route, so software that ignores the proxy
variables lands there all the same. On docker the container has no route at
all, so such software fails.

| `--egress` | Passes | Use |
|---|---|---|
| `open` | everything, unrecorded | the container's normal network |
| `log` | every TCP connection | see what an agent reaches for before writing an allowlist |
| `allowlist` | TLS to listed hosts on port 443 | hold it to that list |

In `allowlist` the default list is `api.anthropic.com`, GitHub (with its source archives,
`codeload.github.com`), PyPI, npm, crates.io and docs.rs;
`--egress-allow a.com,*.b.com` replaces it, and the repo's host (and
`ANTHROPIC_BASE_URL`'s) are always added. A refusal is an immediate 403 with a
JSON body naming the host, where the protocol allows one. Repos must be cloned
over HTTP(S) in either mode.

Every decision is a JSON event on the sidecar's stdout — `podman logs
<name>-egress` while it runs — and the events are saved to
`<state_dir>/egress/<name>.jsonl` when the container is removed:

```json
{"ts": "2026-10-07T05:23:10Z", "sandbox": "burst-my-slug-b94222", "kind": "connect", "verdict": "allow", "id": "a449cc-3", "peer": "10.89.1.2", "host": "github.com", "port": 443}
{"ts": "2026-10-07T05:23:10Z", "sandbox": "burst-my-slug-b94222", "kind": "connect", "verdict": "close", "id": "a449cc-3", "bytes_up": 1911, "bytes_down": 587427, "ms": 469, "peer": "10.89.1.2", "host": "github.com", "port": 443}
{"ts": "2026-10-07T05:23:12Z", "sandbox": "burst-my-slug-b94222", "kind": "dns", "verdict": "deny", "id": "a449cc-5", "peer": "10.89.1.2", "host": "example.net", "qtype": "A", "detail": "no DNS in the sandbox; this lookup did not go through the proxy"}
```

`kind` is `connect` (an HTTPS tunnel through the proxy: the host is seen, the
contents are not), `http` (plain HTTP, with method and path; the query string is
not recorded), `tls` or `tcp` (see below), or `dns`.

**Software that ignores the proxy** (podman). The sandbox's network routes
everything to the gateway, which redirects it into itself; the sandbox needs no
privileges for this. Such a connection is recorded with `"via": "redirect"`,
identified by its TLS server name or HTTP `Host`, and held to the same policy:

- The gateway is the sandbox's only resolver, and resolves nothing for it. A name
  the policy could allow is answered with the gateway's own address; any other
  does not resolve. So there is no DNS channel out, and every lookup is a `dns`
  event — software that honours the proxy never makes one.
- The gateway connects to the *name* the client gave, never to the address it
  dialled. Claiming an allowed name while dialling some other address reaches
  the real host of that name (the address is recorded as `dialled`).
- A connection to a bare IP address is `tcp`, or `http`/`tls` if it speaks one;
  `log` lets it through, `allowlist` refuses it unless the address is listed.
- UDP other than DNS, and anything that is not TCP, goes nowhere and leaves no
  event.

If the redirect rules are missing, nothing is forwarded: the sandbox fails
closed. The sidecar holds `NET_ADMIN` for those rules, in its own network
namespace; they are installed from outside by `burst-gateway-netinit`, and the
gateway process itself runs unprivileged. On docker there is no way to give the
network a route, so software that ignores the proxy simply has no route: its
lookups are recorded and refused, and a connection to a bare IP leaves no trace.

**Approving what was refused** (`allowlist`). A refusal is immediate — nothing
is held open — and carries an id, in its event and in the 403 the agent sees,
which tells it not to retry and how you can approve it.

```bash
python -m harness egress pending                  # what running gateways have refused
python -m harness egress approve a1b2c3-7         # let that destination through
python -m harness egress approve a1b2c3-7 --scope once | session | 2h | permanent
python -m harness egress allow llm.lan:8080       # for good, without an id
python -m harness egress revoke llm.lan:8080
python -m harness egress list                     # what is allowed for good
```

An approval takes effect on the next request, with nothing restarted, and only
ever adds to the allowlist. `once` is one connection; `session` (the default)
lasts until that gateway stops — for a `harness session`, until you next stop
it; a duration expires; `permanent` is also kept in
`<state_dir>/egress/approved.json`, which every allowlist includes from then on.
When a task's container is removed, the hosts it was refused are listed, since
by then there is no gateway left to approve them on.

`--egress-webhook URL` (or `egress_webhook` in your config) has the gateway POST
each refusal to a URL as JSON — the event, plus the command that approves it. A
destination is reported once every few minutes however often it is retried.

**Credentials the container never holds** (`--egress-inject git,model`, with
`log` or `allowlist`). The gateway terminates TLS to the host a credential is
for and adds it there.

- `git`: the driver's git token, on requests for the repo —
  `/<owner>/<repo>.git/...` and nothing else on the host. `git clone`, `fetch`
  and `push` in the container then just work, the harness's and the agent's
  alike, and the token is in neither the container's environment, its git
  config, nor any command line there.
- `model` (with `--engine claude-code`): `ANTHROPIC_API_KEY`,
  `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_AUTH_TOKEN`. The container is given a
  placeholder for each one set on the driver; on requests to the API's host
  (`api.anthropic.com`, or `ANTHROPIC_BASE_URL`'s) the gateway swaps the real
  credential in for whichever placeholder Claude Code sent, in the header it
  belongs in and nowhere else. A request carrying some other credential is left
  alone.

How it is done:

- The gateway makes a CA when it starts; its key stays in the gateway. The
  harness has the container trust the certificate (`burst-sandbox-trust`, run as
  root from outside) and points `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`,
  `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO` and `NODE_EXTRA_CA_CERTS` at it.
- Only hosts with a credential to add are terminated. Everything else is
  tunnelled untouched, exactly as without `--egress-inject`.
- Each request to a terminated host is a `request` event: method, path, status,
  and the *names* of the headers added.
- A request whose `Host` header names a different host is refused, and a path
  with `..` or encoded separators gets no credential.

This changes what the agent can do: its own `git push` now authenticates, where
without injection only the harness's terminal-state tools could push. The
protected-branch guardrails still apply to what the agent runs, but they are a
guardrail; what bounds a push is the token's scope and the repo's branch
protection.

`log` is for observing, not containing: through the proxy the sandbox can reach
anything the host can, your LAN included — the same reach as `open`.

### The driver holds every secret

The harness process is the *driver*; the target is compute. Model credentials
normally never leave the driver. Git credentials don't either — or, with
`--egress-inject git` (above), go no further than the gateway. Otherwise: set `HARNESS_GIT_TOKEN`
(or `GH_TOKEN` / `GITHUB_TOKEN`) on the driver and the harness passes it only on
its own clone, fetch, and push (`git -c http.extraHeader=...`, never written to
the repo's config, and scrubbed from any error the model sees). Pull requests are
opened from the driver with `gh pr create --repo`. The target needs no token and
no `gh`; the agent's own `git push` simply has nothing to authenticate with, and
pushes happen through the terminal-state tools.

The external Codex CLI is the one deliberate exception to "the target never
sees a model credential": Codex reads its own `auth.json` or API key inside
the target. Subscription runs receive the ChatGPT file only in a private
temporary Codex home, and the harness removes it after the run; API-key runs
receive only the key. Neither is put in the shell environment Codex creates.
Subscription runs also use a Codex permissions profile that denies their
shell tool reading the temporary home. This is not an absolute boundary
against another process running as the same target user (or with its
privileges), so a container or cluster boundary remains part of the
protection for a hostile workload.

One residual exposure without `--egress-inject git`: the token is in the argv of
the harness's git command while it runs inside the target, so a process the
agent left running in the background could read it from `/proc`. Scope the token
to the repos the harness works on.

### Forgejo (`--forges NAME=URL`)

github.com is built in. A Forgejo (or Gitea, which has the same API) is listed
in `forges`, as `NAME=https://host`:

```toml
forges = ["forgejo=https://forgejo.example.com"]
```

Or `HARNESS_FORGES`, comma-separated. A repo on that host then works like one on
GitHub, for tasks, sessions and jobs alike:

- **The token** is the credential `<NAME>_TOKEN` (`FORGEJO_TOKEN`), in the
  driver's environment or the orchestrator's Settings. It's sent the same way as
  GitHub's (HTTP Basic on the harness's own git commands, or added by the gateway
  with `--egress-inject git`), and only to its own host. A token needs
  repository read and write, and issue read and write for pull requests (the
  scopes `write:repository` and `write:issue`).
- **Pull requests** are opened through the forge's API from the driver
  (`POST /api/v1/repos/OWNER/REPO/pulls`), and a task's PR is followed there to
  see it merged (task rounds). Forgejo has no draft PRs: a draft's title
  starts `WIP: `, which Forgejo shows as work in progress.
- **The orchestrator** takes the repo's full URL in the task form and the API
  (`owner/repo` alone still means GitHub). Its Settings list `FORGEJO_TOKEN`
  among the credentials to set, and `FORGEJO_REVIEWER_TOKEN` for reviews of
  PRs (above): a second user's, with read access to the repo. A job repo on the forge (Settings, Job repos)
  names the credential it's read with, which may be `FORGEJO_TOKEN` or a
  read-only token of its own.

Each token goes to its own forge alone. A repo on a host that is neither
github.com nor listed gets no token, so it can be cloned only if it is public,
and a PR can't be opened there.

**A token for one task's repo.** An orchestrator's task on a repo is given its
own forge's token and no other forge's: a task on Forgejo doesn't get the
GitHub token. A question still gets them all, unless a limited API token
asked it. A task can also name the
credentials that hold its tokens, in place of its forge's own:

- `git_credential` is used as the forge's token (`FORGEJO_TOKEN`, or
  `HARNESS_GIT_TOKEN` on GitHub) for the task's bursts, and for the
  orchestrator's own calls about the task: reading its default branch and
  following its PR. `reviewer_credential` is used as the reviewer's token
  for reviews of its PRs.
- The value is a credential's name, such as `PROJ_A_TOKEN`, set in Settings.
  The task form has a field for each, and `POST /api/tasks` takes both. A
  name with no value is refused when the task is made, and so is a model's
  key, the gateway's token or Slack's.
- If the credential is cleared later, the task's bursts get no token at all.
  They don't fall back to the forge's own token.

Give each a token from a user who can reach only that repo, and two tasks
can't read each other's repos, even though they share a forge. The agent never
holds the token, but it can still reach it (through the gateway with
`--egress-inject git`, or from `/proc` without it, as described above). So the
token is the limit on what it can read.

### Runners: hosts of your own (`--runners NAME=URL`, `--runner NAME`)

```toml
runners = [
  "vm1=ssh://agent@vm1.example.com",                                         # a plain host
  "box=podman+ssh://agent@box.example.com/run/user/1000/podman/podman.sock",  # its podman
  "big=docker+ssh://agent@big.example.com",                                   # its docker
]
```

`--runner NAME` runs there, and decides the target.

- **A podman or docker runner** is the container target with the engine on that host. The harness forwards
  the engine's socket over SSH for the run, so the container and its gateway sidecar run there, isolated as
  they are on this machine.
- **A plain host** (`ssh://`) gets a directory per run under the URL's path (`~/burst` without one). The repo
  is cloned there, and the directory is removed afterwards, or kept while it holds unpushed work
  (`--runner-workdir` attaches to it). It has no gateway, and the agent's credentials are written there for
  the run, so give it a machine of its own that you reset; the harness refuses `--egress log`/`allowlist` for it.
- **SSH** runs with BatchMode and a checked host key. The credential `<NAME>_SSH_KEY` (a private key) and
  `<NAME>_SSH_KNOWN_HOSTS` are used when set; otherwise your own SSH setup applies. Details in
  `harness/runner.py`. Sessions don't run on a runner yet.
- **In the orchestrator**, runners are saved in Settings (Runners), with the configuration's listed beside
  them, and the key and known_hosts go in as credentials there (several lines each). A task picks one in its
  form, or gets the default runner, and keeps it for every burst; only that runner's key is granted to it.
  A job names one in its job.toml (`runner = "NAME"`). A plain host can't take a question or a task asking
  for a recorded network, since it has no gateway. The image has ssh, podman-remote and the docker CLI for this.

### agent-sandbox (`--target agent-sandbox`)

```bash
python -m harness --target agent-sandbox --namespace agent-sandbox-system \
  --pool coding-agent --repo-url https://github.com/me/scratch.git \
  run my-slug --task "..."
```

Each run:

1. creates a SandboxClaim against the pool, labelled `burst-harness/task=<slug>`
   and annotated with the repo and branch, with a hard deadline
   (`lifecycle.shutdownTime` = now + `--claim-ttl`, default 4h, and
   `shutdownPolicy: Delete`) so a claim whose driver died is reaped by the
   controller rather than lingering with its PVC;
2. waits for it to be Ready (at most `claim_ready_timeout`, 15 minutes by
   default, not counting the time its node spends pulling the image; at most
   `claim_pull_timeout`, 45 minutes, in all) and resolves its pod. While it waits it says what the sandbox is
   doing (not scheduled yet, pulling its image on a node, a container that
   can't start) when that changes, and every minute regardless. A node's first
   pull of a new sandbox image, after a release, can take many minutes. If
   it gives up, the burst ends saying what the sandbox was doing then;
3. checks the image provides the sandbox contract (see below);
4. clones, branches or syncs, and runs the burst over `kubectl exec`;
5. deletes the claim — unless the tree is dirty with no terminal state, in which
   case it keeps it and prints `--claim <name>` to resume in the same sandbox.

Nothing is passed into the claim that forces a cold start (`env`,
`additionalPodMetadata`), so claims are served straight from the warm pool.

Exec rather than agent-sandbox's router/`sandboxd` runtime API: exec works under
runc and gVisor alike, needs no daemon in the image, and adds no client SDK.
The driver needs `kubectl` and, per namespace, permission to create/get/list/watch/
delete `sandboxclaims` and to `create` `pods/exec`; to `list` `events`, to say what
a sandbox slow to start is doing (without it, the wait says less). In a pod, kubectl uses the
in-cluster ServiceAccount on its own.

**The sandbox contract.** A POSIX `sh`, `git`, and coreutils (`base64`, `mkdir`,
`dirname`, `ls`, `rm`, `cat`, `env`), a writable parent of `--repo`, and a process
that keeps the pod up. `images/sandbox/Containerfile` is a Fedora image meeting
it, plus Python, Node, a C toolchain, and Rust (with the `wasm32-unknown-unknown`
standard library, clippy and rustfmt) for tasks. For Rust it also has clang, lld
and mold, `wasm-opt`, `just`, and `cargo-binstall` (for a project's own
`wasm-bindgen-cli` version, from its release downloads). For Bevy and other
games it has the system libraries their default features need (alsa, udev,
wayland, xkbcommon, X11, Vulkan), plus Mesa's software drivers and Xvfb to run a
windowed build headless, and Chromium, Playwright, xdotool and ImageMagick
for the screenshot tools (`web-shot`, `window-shot`). Claude Code's telemetry and error reports are off, and
its commands may run for up to an hour. No credentials, no `gh`.
`--egress-inject` additionally needs `burst-sandbox-trust` (see that script for
what an image of your own has to provide).

**Through the cluster's gateway.** With `gateway_control` set (the URL of a
shared gateway's control API, `EGRESS_CONTROL`; its token in
`HARNESS_GATEWAY_TOKEN` or `gateway_token_file`), each claimed sandbox is
registered with the gateway before anything runs in it: the pod's IP, with what
a podman gateway would be given -- the allowlist (`--egress allowlist`; `open`
and `log` are both recorded), `--egress-inject` credentials, read-only for a
report job, upstream CAs -- and a ttl ending at the claim's deadline. Release
unregisters it and saves its events to `$HARNESS_STATE_DIR/egress/<claim>.jsonl`.
The gateway refuses any address not registered, so Calico must let sandbox pods
reach only its proxy port (and no DNS). The pod template sets `HTTPS_PROXY` and
`HTTP_PROXY` to the gateway, mounts its CA and points `BURST_GATEWAY_CA` at it,
and points `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` and
`GIT_SSL_CAINFO` at `/tmp/burst-harness/ca-bundle.crt` (`NODE_EXTRA_CA_CERTS` at
the CA itself), which `burst-sandbox-init` writes at start-up from the system's
CAs and that one. Nothing per claim, so the warm pool still serves claims.

## Sessions

Choose Codex in the orchestrator or run
`harness session start NAME --agent codex` to open Codex in the browser
terminal. Use the device-code option at sign-in, or exit to the terminal
and run `codex login --device-auth`. The session keeps the Codex home with
the workspace, so you can reopen conversations from the terminal.


A task runs and ends; a session stays. `harness session` starts a sandbox behind
a gateway with an agent you reach from the browser — opencode's web UI, or
(`--agent claude-code`) Claude Code in a terminal in the browser. No branch, no
task document, no terminal state: what happens in it is up to you.

```bash
python -m harness --repo-url https://github.com/me/scratch.git session start my-box
python -m harness session list
python -m harness session stop my-box      # containers go; the workspace stays
python -m harness session start my-box     # ...and comes back where it was
python -m harness session rm my-box        # delete the workspace too
```

`start` prints the UI's address and a password (user `opencode`), and prints them
again if the session is already running. `--repo-url` is optional: without it the
workspace starts empty. On podman, on docker (`--target docker`, with the differences
above), or on a cluster (below).

The address opens on an opencode session in the workspace (the repo's checkout,
with `--repo-url`): the latest one there, or one `start` creates, titled after
the session. Creating it calls no model. Without that, opencode's UI starts
with no project and you add the directory yourself. If opencode will not
answer, `start` says so and prints the plain address.

- **What persists** is two volumes: `/workspace` and the agent's home (opencode's
  conversations and settings). Stopping, or a crash, loses neither; `start`
  brings up new containers on the same volumes, on the same port with the same
  password. Anything installed outside those two directories does not persist.
- **How you reach it.** The sandbox publishes nothing: it has no way in or out but
  its gateway. The gateway listens on the host and passes connections in, each an
  `inbound` event. It listens on `127.0.0.1` unless you say otherwise:
  `--bind 0.0.0.0` (or a LAN address) to reach it from other machines, `--port`
  to choose the port. The connection is plain HTTP behind a password; keep it to
  a network you trust.
- **A terminal in the browser** (`session start my-box --terminal`): zellij's web
  client, on its own port, behind a login token that `start` prints. Optional
  because it is a shell in the sandbox — whoever can log in can do whatever the
  agent can, including use credentials the gateway adds. A session remembers the
  choice; `--no-terminal` turns it off. The token is replaced on every start.
  The link opens straight onto a zellij session (`shell`) already in the
  workspace, rather than zellij's session picker.
- **Stopping by itself** (`--idle 2h`, `--lifetime 1d`). Nothing of the harness
  keeps running after `start`, so the gateway keeps count: it sees everything
  that goes in or out, and exits after that long with no new activity (or that
  long after starting). The sandbox notices within about a minute and exits
  too. The result is the same as `session stop`: `list` shows it stopped,
  `start` brings it back, and the session remembers the setting. A browser tab
  left open on the UI may count as activity for as long as it keeps making
  requests.
- **Egress** is `--egress log` unless you ask for `allowlist`; a session always
  has a gateway, since that is how it is reached. `--egress-inject git` works as
  it does for tasks, and is how the session pushes: there are no terminal-state
  tools here, and the protected-branch guardrails do not apply. Scope the token
  and protect your branches accordingly.
- **The model.** With `provider = "llamacpp"` (or `"openai"`) and `base_url`
  set, the harness writes opencode's config from your model settings, and in
  `allowlist` mode lets the session reach that one host and port — plain HTTP to
  a llama-server on your LAN included. Leave `model_id` unset and opencode is
  given the name of the model the server lists, rather than the harness's
  default Claude model. With the default `anthropic` provider and
  `ANTHROPIC_API_KEY` on the driver, opencode is pointed at `model_id` and given
  the key — or, with `--egress-inject model`, a placeholder that the gateway
  makes real, so the key is never in the session. For anything else, pass
  `--opencode-config my-opencode.json` (used as is; allow its hosts with
  `--egress-allow`), or set a provider up in the UI. An opencode session may
  also reach `models.opencode.ai`, where opencode gets its catalog of models.
- **Claude Code** (`--agent claude-code`): the session's UI is a zellij terminal
  opened on Claude Code, behind a login token. It gets `ANTHROPIC_API_KEY` /
  `CLAUDE_CODE_OAUTH_TOKEN` from the driver — or placeholders, with
  `--egress-inject model` — and with neither you can log in from the terminal.
- **Its own allowlist** (`--allow a.com,llm.lan:8080`): kept with the session
  and added to the defaults each time it starts. Approving a refusal with
  `--scope permanent` adds to this list, not to every sandbox's.
- An allowlist entry may name a port — `--egress-allow llm.lan:8080,...` — to
  allow a host on that port instead of 443.

### On a cluster (`--target agent-sandbox`)

The same commands, on a sandbox claimed from a warm pool and reached through the
cluster's shared gateway. Settings (in your config file, or `HARNESS_*`):

```toml
target = "agent-sandbox"
namespace = "agent-sandbox-system"
pool = "coding-agent"
root_pool = "coding-agent-root"                 # for --root: a hostUsers: false template
# From outside the cluster: a port-forward to the control API, for as long as the
# command runs. In a pod, its Service URL instead.
gateway_control = "kubectl://agent-sandbox-system/burst-gateway:8081"
session_domain = "internal.example.com"          # a wildcard DNS name and certificate
session_route_parent = "network/envoy-internal/https"   # NAMESPACE/GATEWAY/LISTENER
session_route_backend = "burst-gateway:8080"     # the gateway's EGRESS_INBOUND_HTTP (the default)
# On each route. An uptime checker that probes every route would count as the
# session's activity, and --idle would never stop it; this one opts out.
session_route_annotations = ["gatus.home-operations.com/enabled=false"]
# The cluster signs people in on the routes (see "Signed in by the cluster" below).
session_sign_in = true
```

with the control token in `HARNESS_GATEWAY_TOKEN` (`kubectl get secret -n
agent-sandbox-system burst-gateway-control -o jsonpath='{.data.token}' | base64 -d`).

- **A session is a SandboxClaim**, `session-NAME`, labelled
  `burst-harness/session`. It has no deadline unless `--lifetime` gives one
  when it is first claimed (then the controller deletes it).
- **Stop suspends it**: the Sandbox's `operatingMode` becomes `Suspended`, so
  the pod is deleted and the workspace volume kept. `start` sets it back to
  `Running`, and a new pod mounts the same volume. The agent's home is kept at
  `/workspace/.home`, because the pool's template mounts nothing else. `rm`
  deletes the claim, and with it the workspace and the routes.
- **How you reach it**: `https://session-NAME.<session_domain>/`, plus
  `session-NAME-term.` for opencode's terminal. One HTTPRoute per name, owned
  by the claim, sends it to the gateway, which passes each connection to the
  sandbox whose registration holds that name. Every connection is an `inbound`
  event, as on podman. A stopped session's names get a 404.
- **Its record is on the cluster**: a ConfigMap named as the claim and owned by
  it, holding the UI password, host names and settings. A ConfigMap, so that
  reading records doesn't mean reading the namespace's Secrets (in home-ops,
  every namespace holds Flux's decryption key). Any driver of the
  namespace sees the same sessions (the CLI on one machine, the orchestrator on
  another), and `rm` takes the record with the claim. A session started before
  this is read from the local file and moved when it next starts.
- **Signed in by the cluster** (`session_sign_in = true`): for a cluster where
  an Envoy Gateway SecurityPolicy in the namespace signs people in (OIDC, for
  instance) on every HTTPRoute labelled `app.kubernetes.io/managed-by:
  burst-harness`. The UIs keep their own logins, which keep one session from
  another, but you never type them. On each start the harness has Envoy add
  them after its sign-in, through an HTTPRouteFilter (`credentialInjection`)
  per route that reads a Secret owned by the claim. opencode's password goes in
  as basic auth. For the terminal, the harness logs in to zellij's web server
  with the token and passes on the session cookie it gets back, which lasts
  four weeks. The injected values replace whatever the browser sent. The
  orchestrator and `start` then show no password or token. With no such policy
  the UIs would be open to anyone who can reach the ingress, so a session
  won't start without one. The driver creates these Secrets but never reads or
  changes them, so each start makes new ones, and they go when the claim goes.
  Its RBAC needs `create` on `secrets`, `get`/`create`/`patch` on
  `httproutefilters` and `list` on `securitypolicies`.
- **Registered on every start**, running or not, since the pod's address
  changes when it resumes. A gateway with `EGRESS_STATE` (a file on a volume
  of its own) keeps registrations across its restarts; one without forgets
  them, and then `start` is what gives a running session its network back.
- **The model** has to be reachable from the gateway, which the cluster's
  network policy decides, as well as allowed in the registration.
- **`--idle 2h`** goes in the session's registration. The gateway cannot stop
  pods, so it only reports how long each sandbox has done nothing (anything but
  a connection closing counts as something, as on podman), and `harness
  session reap` suspends each session quiet for longer than its `--idle`, as
  `stop` would. Run it every few minutes from something with the driver's
  rights, a CronJob for instance; `start` brings a reaped session back. After a
  gateway restart, idle time is counted from the restart.
- **`--root`** claims from `root_pool` instead of `pool`: a warm pool whose
  template runs pods as root in a user namespace (`hostUsers: false`), so root
  in the sandbox is an unprivileged uid on the node. Without `root_pool` it is
  refused. The claim's pool is which kind of session it is, and starting it
  the other way is refused, as on podman. `dnf install` also needs the
  distribution's mirrors allowed (`--allow`).
- **Claude Code from the Claude app** (`--agent claude-remote`): the session runs
  [Remote Control](https://code.claude.com/docs/en/remote-control), so you talk
  to it at claude.ai/code or in the Claude mobile app, and nothing of it runs on
  your own machine. The conversations are kept by claude.ai as well as in the
  workspace.
  - **Log in once.** Open the session's UI, a terminal, and follow the login. It
    has to be a claude.ai login: a `claude setup-token` token or an API key can't
    start Remote Control, so the session is given none of the driver's.
  - **It runs in auto mode,** within the session's allowlist.
  - **Repos** (`--repos https://host/you/a.git=PLANNER_TOKEN,...`): each is cloned
    at `/workspace/NAME`. After `=` comes the name of a credential holding a token
    for it, which the gateway adds on that repo's paths for git alone, so the
    session never sees it and can't use the forge's API. With none, a repo is
    read as anyone would, never with the forge's own token. What the session may
    do is what that token's user may, so give it a user that reaches only those
    repos, and protect their main branches.
  - **Tasks** (`--task-credential NAME`): the credential holding an orchestrator
    API token, which the gateway adds at `orchestrator_url`
    (`https://orchestrator.example.com`). Make it a limited one (see "API tokens").
  - `/workspace/CLAUDE.md` tells the agent about all this. It is yours to edit; the
    part the harness writes at each start is `/workspace/.burst-session.md`.
  - **It stays up.** Remote Control is started again when it stops. When the
    session's pod is replaced, because its node restarted for example, the
    orchestrator starts the session again within a couple of minutes
    (`orchestrator/keeper.py`). Claude Code brings its conversations back if that
    is within about four hours. One you stopped stays stopped.
  - `start` on a running one ends what its conversations are doing, as Remote
    Control is started again; they come back.
- **Not here:** `--port`, `--bind` and `--terminal-port`, which mean nothing on
  a cluster.

The driver needs `kubectl` with permission to create, get, list and patch
`sandboxclaims` and `sandboxes` (and delete `sandboxclaims`: `rm`), to create and
get `pods/exec` (kubectl execs over a WebSocket, a GET), to get, list and
watch `pods` (`stop` waits for the pod to go), to apply `httproutes`, and to
get, list, create and patch `configmaps` (each session's record), all in the
namespace. `session reap` needs only the sandboxclaims, sandboxes and
pods parts, and the gateway's control API. Port-forwarding to the gateway also
needs `get` on `services` and `create` on `pods/portforward` there.

## Orchestrator

A web page for sessions, on this machine: create one with the options above
(agent, repository, allowlist or allow-all-and-record, the session's own
allowlist, credentials at the gateway, model, root, terminal, idle and lifetime),
open its UI, watch its gateway's events live, and approve what it refused —
once, for this run, for two hours, or always.

```bash
uv run orchestrator               # http://127.0.0.1:8700/ (or python -m orchestrator in the venv)
```

It drives the same `harness session` and `harness egress` code, so sessions it
makes are ordinary sessions; it remembers what each was created with, so
starting one again means the same thing. Credentials it can hand on come from
the Settings tab, or else its own environment, as for the harness; the page
shows which are there.

**Output.** Each line of a task's or a job's output (`output.log`: the
harness's lines, and Claude Code's or Codex's) starts with the time it arrived,
`14:03:07`, with the date as well on a burst's first line and when the day
changes. The `HARNESS_*` lines the orchestrator reads are left as printed. When
the storage it is on doesn't answer within 5 seconds (a network filesystem can
hang), the page and `GET /api/tasks/SLUG` show everything else, with `output`
null and why in `output_error`. The burst itself may be going on as usual.

**Settings.** The Settings tab sets credentials in the page instead of the
orchestrator's environment: a git token, `ANTHROPIC_API_KEY`,
`CLAUDE_CODE_OAUTH_TOKEN`, your MCP servers' and jobs' keys, or any name that
looks like a credential. A value set there is used instead of the environment
variable of the same name by everything started afterwards. Clearing it goes
back to the environment's value.

- Values are write-only. The page and `/api/settings/credentials` show where
  each value comes from and who set it when, never the value itself. API
  tokens can't reach it.
- They're stored encrypted (Fernet) in `credentials.enc` in the
  orchestrator's state directory (`ORCHESTRATOR_STATE_DIR`, by default the
  harness's state directory), mode 600. The key is `ORCHESTRATOR_SECRETS_KEY`, or else
  `secrets.key`, which the orchestrator makes beside it. Setting the variable
  keeps the key away from the data; make one with `python -c "from
  cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
- A key that doesn't open an existing `credentials.enc` stops the orchestrator
  from starting. It won't run without the credentials or write over them.

**Codex with ChatGPT.** Settings also starts the device-code sign-in for a
ChatGPT Plus/Pro subscription, the same login as `harness codex login`. The
orchestrator keeps the login on its state volume and supplies it to Codex
tasks, jobs, `ask` and chat; the page shows the account, never the tokens.
Subscription runs are serialized because Codex rotates their refresh token.

**MCP servers.** Settings also keeps MCP servers for sessions and tasks to
choose from: a name and an https:// URL, and whether it is on by default (a
checkbox in the list). The config file's servers (`mcp`, `HARNESS_MCP`) are
listed too, on by default; they can be turned off by default there, or
replaced by one of the same name. A server's key goes in the Credentials as
`NAME_API_KEY`, or `NAME_BASIC_AUTH` for Basic auth (see "Keys" below); the
list says which is set, and the gateway adds it.

- The session and task forms show every saved server as a checkbox, the
  defaults ticked, and take others for that one alone (`name=https://...`).
- A session or task keeps the servers it was given, as `NAME=URL`, so a
  session restarted or a task continued uses the same ones. A task's burst
  gets exactly those, and their keys: none chosen is none, not the
  orchestrator's own.
- `POST /api/tasks` and `POST /api/sessions` take `mcp` as a list of saved
  names and `NAME=URL` entries; left out, the defaults; `[]`, none.

**Profiles.** The Settings tab also defines the profiles a task's lead may
hand work to (see "Other agents" below): a name, a model (provider, base URL,
model id and context window, which "Read the server" fills in from a
llama-server), what it's good at, and as a delegate its extra instructions
and whether it is read-only. They're added to the profiles in the
orchestrator's config file, and replace one of the same name. Settings also
picks the delegates for new tasks; unset, they are the config file's
`delegate_to`.

- The task form lists the profiles as "Delegate to", preset to that default.
  A task keeps the names it was made with, so continuing it hands work to the
  same profiles (as they are defined by then). `POST /api/tasks` takes
  `delegate_to` as a list of names; `[]` is no one.
- A profile can also lead a task in place of a model: the task form's
  "Profile", or `profile` (a name) to `POST /api/tasks`. The task runs on the
  Strands engine with the profile's model and settings (`--agent`), so it is
  refused with an engine other than Strands or with a model or settings of
  its own. Continuing it on another model drops the profile and keeps its
  provider and server.
- A burst is given the profiles and its task's delegates in its environment
  (`HARNESS_AGENTS`, as JSON, and `HARNESS_DELEGATE_TO`), so a burst run as a
  Job needs no config file of the orchestrator's.
- They're kept in `profiles.json` in the orchestrator's state directory. They
  aren't secret: a provider's key stays in the credentials. The page can't set
  `token_command` or `token_file`, which run a command or read a file on the
  driver. `/api/settings/profiles` is the API, which API tokens can't reach.

**Tasks.** The Settings tab also says whether Claude Code adds its attribution
to what a task commits and the PRs it opens. Unset, it is the orchestrator's
`claude_attribution` (on unless configured otherwise). Set, every Claude Code
burst that starts from then on, of a new task or a continued one, is given
`HARNESS_CLAUDE_ATTRIBUTION`. It's kept in `task-settings.json` in the
orchestrator's state directory. `/api/settings/tasks` is the API (`PUT` takes
`{"claude_attribution": false}`, or `null` for the configuration's), which API
tokens can't reach. The same goes for `claude_compact_window`, how full Claude
Code's context gets before it compacts (below).

**What each run is handed.** A task's burst and a job's run are subprocesses
(or, with `--bursts job`, Kubernetes Jobs), and each gets the orchestrator's environment with every credential taken out
and only its own put back (`harness/credentials.py`):

- a task: the git token, the model's keys, the cluster gateway's token, and
  its MCP servers' keys;
- a job: the model's keys, the gateway's token, its MCP servers' keys, the
  secrets its `job.toml` names, and Slack's only if it posts there;
- either: what the provider plugins it may use declare (see Provider plugins).

So a task never sees a job's Slack token or the cluster watcher's
`KUBE_TOKEN`. A credential is anything named like one (`*_TOKEN`, `*_KEY`,
`*_SECRET`, `*_PASSWORD`, ...) or listed in that file, except the harness's
own settings. `ORCHESTRATOR_PASS_ENV` (comma-separated names) passes more to
every run, such as the key of a provider plugin that doesn't declare it. Everything that needs a credential
reads it through one function, which per-user credentials will feed later
without the callers changing.

It shows jobs too (see Jobs, below), given where to find them:

```bash
python -m orchestrator --jobs ~/Developer/code/strands-harness-jobs
```

`--jobs` is a job's directory or one of them (repeatable). The Jobs tab lists
each job with its last outcome and what its secrets need from the orchestrator's
environment, runs one on demand (`harness job run`, as a task's burst is run: a
subprocess, or a Kubernetes Job with `--bursts job`), and shows every run: its report, its output, and
the hosts its gateway let through or refused. Runs started from the command
line are there too.

**Jobs from a git repo.** The orchestrator can also keep its own copy of git
repos of jobs. Add one in the Settings tab (Job repos), so a private repo's
address stays out of your deployment's manifests. Or add one in its
environment:

```bash
ORCHESTRATOR_JOB_REPOS="https://github.com/you/jobs.git#main:jobs" python -m orchestrator
```

- **Format:** each entry is `[NAME=]URL[#BRANCH[:FOLDER]]`, separated by spaces
  or new lines. NAME is the repo's name unless given, BRANCH is its default
  branch unless given, and FOLDER is the repo's top unless given.
- **Credential:** a private repo is read with `JOBS_GIT_TOKEN`, set in Settings
  or the environment, or with another credential the repo's settings name. Use
  a token that can only read the repo: on GitHub, a fine-grained token with
  read access to that repo's contents. A public repo needs none.
- **Syncing:** each repo is fetched into the orchestrator's state directory
  every `ORCHESTRATOR_JOB_SYNC` seconds (default 300), and whenever you press
  Sync. Nothing is ever written back to it.
- **One commit at a time:** a new commit is unpacked into a folder of its own,
  and the jobs switch to it in one step. A run copies its job from that commit
  into its record (`"source": {"name", "commit"}`), so it isn't affected by a
  sync while it runs.
- **Names must be unique:** a job's name is its folder's name. The `--jobs`
  directories come first, then the repos in order. A job whose name is already
  taken is left out, and the Jobs tab and the repo's row say so.
- **Changes to a job's access wait for your Accept.** Anyone who can push to the
  repo could otherwise give a job a secret, a write rule or a wider network. So
  a commit that changes a job's access waits in the Jobs tab, showing each
  setting before and after, and the job keeps running as it was last accepted
  until you click Accept. A job's access is everything in its `job.toml` except
  `[job] trigger`, `memory`, `quiet` and `plan_ttl`, plus the contents of the
  files it names (a secret's `ca_file`, `claude_json`, `claude_settings`).
  Changes to only the prompt, the scripts or those four settings go straight
  through. A job new to the repo waits for Accept too. When an orchestrator
  from before this first syncs a repo, its jobs as they are then count as
  accepted. With Slack on, the listed users are told too (below).

`--jobs` directories still work as before, alongside repos, as on a cluster
where jobs come from ConfigMaps.

**Webhooks.** A forge can tell the orchestrator when a PR closes or a branch
is pushed, so a task's merged PR is seen (and, with auto-continue, its next
round started) and a job repo synced straight away, not at the next poll.
Polling carries on regardless, for any delivery that doesn't arrive.

- **Address:** `/hooks/NAME`, NAME being the forge's: `github`, or a name from
  `forges` such as `forgejo`. Content type `application/json`; events Pull
  request and Push.
- **Secret:** each forge's is the credential `<NAME>_WEBHOOK_SECRET` (Settings),
  given to the forge as the hook's secret. A delivery with a missing or wrong
  signature, or for a forge with no secret set, is refused.
- **A hint, not a fact:** a delivery only says what to look at. The
  orchestrator asks the forge for the PR's state, or syncs the job repo,
  exactly as polling would, and a redelivery isn't acted on twice.
- **A port of its own:** `ORCHESTRATOR_HOOKS_PORT` also listens on a port that
  answers `/hooks/` and nothing else. Use it for a forge that can reach the
  orchestrator directly (inside a cluster) but mustn't reach the rest of it,
  since the main port trusts its sign-in header. A forge outside reaches
  `/hooks/NAME` through a route that passes only that path.
- **Deliveries:** Settings (Webhooks) shows each forge's address, whether its
  secret is set, and its last deliveries.

**Schedules.** With `--schedule` (or `ORCHESTRATOR_SCHEDULE=1`), a job whose
`[job] trigger` is a cron schedule (`"0 7 * * 1-5"`) is also run when it's due:

```bash
python -m orchestrator --jobs ~/jobs --schedule --timezone America/Anchorage --catch-up 1h
```

- Times are wall-clock times in `--timezone` (`ORCHESTRATOR_TIMEZONE`; by
  default this machine's), through summer time changes. A time the change
  skips doesn't happen that day, and one it repeats happens once.
- The run log is the only record: a job is run when it's due unless a run of
  it has started since. A restart therefore neither misses a run nor repeats
  one. A time missed by up to `--catch-up` (`ORCHESTRATOR_CATCH_UP`, default
  `1h`) runs late, once. One missed for longer (the machine asleep, the
  orchestrator down) is skipped. A laptop can set a longer `--catch-up`.
- A job still running when it is due again isn't started twice.
- **Pause and resume** a job's schedule from its page in the Jobs tab, which
  shows when it runs next. The pause is kept beside the job's runs
  (`jobs/NAME/schedule.json` in the state directory), not in `job.toml`.
  With `--start-paused` (`ORCHESTRATOR_START_PAUSED=1`), a job starts paused
  and runs on its schedule only once someone resumes it.
- A run's record says what started it: `"trigger": "schedule"` with
  `scheduled_for`, or `"manual"`.
- **llama.cpp servers take turns.** A run that will call one (its own model,
  or a profile it may route or hand work to, `provider = "llamacpp"`) takes
  the server first, across jobs, tasks and questions, and gives it back when
  it ends. One GPU and two long contexts can crash the server.
  - **While another run has it**, a due job waits. It's tried again on each
    tick within `--catch-up`, and the Jobs tab says why.
  - **"Run now"** on a server in use is refused, with the reason.
  - **Tasks** stay queued with the reason (`server_wait`), and start when the
    server is free.
  - **`--wait-for-idle-servers`** (`ORCHESTRATOR_WAIT_FOR_IDLE_SERVERS=1`): a
    run also waits while the server's `/health` says slots are processing,
    such as someone else's benchmark. That's checked only when a run starts,
    so something that starts afterwards can still overlap it. Off by default:
    only this orchestrator's runs take turns.
  - **A run that names its model** (`model_id`) also waits while the server
    serves another, by its `/v1/models`: a server switched to a smaller model
    for a benchmark would otherwise answer the run with that. A server that
    loads models on demand counts only what it has loaded, so a run never
    makes it swap. This is checked whether or not runs wait for idle, only
    when a run starts. A run that names no model uses whatever is served.

**Tasks.** The Tasks tab (or `POST /api/tasks`) takes a repo and a prompt and
works on it until there is a PR, without anyone watching. With no repo, the
task is a question (see "Questions" under Usage), answered rather than turned
into a PR:

```bash
curl -X POST http://127.0.0.1:8700/api/tasks -H 'X-Orchestrator: 1' -H 'Content-Type: application/json' \
  -d '{"repo": "you/proj", "prompt": "Fix the flaky test in tests/test_api.py"}'
```

- `repo` is `owner/repo` on GitHub, or a repo's https URL. Optional fields:
  `slug` (the branch is `harness/SLUG`; by default from the prompt's first
  words), `engine` (`strands` or `claude-code`), `base_branch` (by
  default the repo's own, which the orchestrator reads with its git token, so
  a repo it cannot read is refused right away), and `draft`.
- `pool`, on a cluster: the warm pool its sandboxes are claimed from, for its
  bursts and the reviews of its PRs, in place of the orchestrator's `pool`.
  It must be one of `task_pools` (`HARNESS_TASK_POOLS`, comma-separated):
  pools whose templates run another image, such as the sandbox with .NET and
  Godot. The form offers them when there are any. A task can't use both a pool
  and a runner. The orchestrator keeps these pools' idle sandboxes up to date
  with their templates, like its own (`ORCHESTRATOR_RECYCLE`).
- The model: `provider`, `model`, `base_url` and `context_window`. A task can
  use any provider the harness has: the built-ins and installed provider
  plugins, listed as `task_providers` in `GET /api/info`. A session's
  opencode takes only `anthropic`, `llamacpp` and `openai`. Empty means the
  orchestrator's own. A different provider from the orchestrator's starts from
  that provider's defaults, so a cluster's llama.cpp URL does not follow a
  task to Anthropic. `llamacpp` then needs a `base_url`; `openai` without one
  is OpenAI's own API, and with one any compatible server (a session's
  opencode needs one). `gemini`, and OpenAI's own API, need a model id: the
  default model is a Claude one. In the form, the Model field suggests the
  provider's own models, asked of it with the orchestrator's keys
  (`POST /api/models`; a server's for llama.cpp, Ollama or a compatible
  one; Anthropic's with its API key, or else the Claude token); any id can
  still be typed. For Claude Code its aliases (`opus`, `sonnet`, `haiku`,
  each the newest of its kind) come first, and are the suggestions when
  Anthropic's list cannot be had. Claude
  Code is always Anthropic's, with the orchestrator's Claude token or
  Anthropic key. Each task shows what it uses (`uses`: provider, model and
  URL, the defaults filled in).
- Its model settings, all optional, kept for every burst of the task:
  - `effort` (`low` to `max`) and `thinking` (`true` or `false`, adaptive
    thinking) are Anthropic's.
  - `max_tokens` caps one reply, on any provider.
  - `model_params` is a JSON object merged into every request last, for
    what the others don't cover. On llama.cpp that is
    `{"chat_template_kwargs": {"enable_thinking": false}}` for a template
    that reads it (Qwen's, GLM's and others'), and sampling settings such as
    `temperature`. On an OpenAI-compatible endpoint it is
    `{"reasoning_effort": "low"}`.

  In the Tasks form, Model settings shows the fields that apply to the
  provider chosen. The llama.cpp thinking switch and the OpenAI-compatible
  effort are written into the JSON, so what is sent is what is shown.
  **Read the server** asks a llama-server for `/props`, which is its
  description and not a model call. It fills in the context window (per
  slot) and says whether its chat template can switch thinking. That is `POST
  /api/probe` with `{"base_url": ...}`, from the page only. A task given its model or
  any of these settings isn't routed. A Claude Code task takes `effort` alone,
  passed to `claude --effort` (the harness's `claude_effort`); left out,
  Claude Code chooses for itself.
- Each burst is `harness run SLUG --task PROMPT --repo-url URL` as a
  subprocess, with the orchestrator's environment: its git token and model
  key, its target, and the task's model settings on top. On a cluster that's a claimed sandbox
  (`--task-ttl`, default `4h`, is how long the claim lives); here it's a fresh
  podman container behind a gateway, never this machine itself.
- A burst ends in a PR, a pause (the work pushed, with what it needs from you
  in the task document on the branch), an abandon, `max_tokens` (the model's
  replies kept hitting the output limit, see llama.cpp below), or a failure. **Continue**
  (`POST /api/tasks/SLUG/continue`, with an optional `{"message": ...}`) is
  another burst, `harness run SLUG --message ...`, from the pushed branch.
  Continuing a task with a PR adds to the PR. `{"model": ...}` (the page's
  "On another model" field) makes that the task's model from this burst on,
  its provider and engine as they were, for example a Claude Code task moved
  from Opus to Sonnet. The burst's row says so, and a clone takes the new model.
- **Notes.** To steer a task without starting or stopping anything, leave it a
  note: the box on its page, a reply in its Slack thread while it runs, or `POST
  /api/tasks/SLUG/notes` with `{"text": ...}` (up to 4,000 characters, 20
  waiting). It can be left at any time. The next burst is given the notes that
  wait (`harness run SLUG --note ...`), whether you continue the task or its next
  round starts by itself. Unlike a message to Continue, which replaces what the
  burst would have done, a note comes beside it. The agent is told to act on it,
  or write it in the task's record for later, and to say which it did. A review,
  or a burst for a conflict alone, leaves notes for the one after. A burst that
  fails or is stopped gives its notes back, so the next one has them too. Until a
  burst has been given a note, you can remove it (`DELETE
  /api/tasks/SLUG/notes/ID`).
- **Rounds.** While a task is idle, the orchestrator asks GitHub about its PR
  (when its page is open, at most once a minute, and every five minutes in the
  background). Once the PR is merged the task is `merged`, and Continue starts
  its next round: a fresh branch from the base (`harness/SLUG-2`, `-3`...),
  whose first burst carries on from the task document that came with the merge
  (the message, or the document's next step), ending in a PR of its own. The
  task keeps its earlier rounds' branches and PRs (`rounds` in
  `GET /api/tasks/SLUG`). So a multi-step piece of work is one task: merge, then
  Continue.
- **Conflicts.** The same look asks whether an open PR still merges into its
  base, which another PR's merge can end. Once the forge has said twice that it
  doesn't, the task says so (`attention`'s `conflict`), and continuing it
  resolves it. With `fix_conflicts` (the form's "If its PR comes to conflict",
  the same box on the task, or `POST /api/tasks/SLUG/fix-conflicts` with
  `{"on": true}`; off by default) it starts a burst for that alone, `harness run
  SLUG --fix-conflict`. That merges the base in, and the model runs only if
  something has to be resolved, so it uses your plan or tokens only then. A
  round starts up to three of these; continuing the task yourself starts the
  count again. A draft on Forgejo isn't looked at: it never counts as mergeable.
- **Cloning.** A task's Clone opens New task filled from it: its repo, prompt,
  model and settings, delegates, MCP servers, network, runner and options, to
  change before creating. The clone is a new task with a branch of its own, so it
  starts from the repo alone, nothing of the old one's bursts, sandbox or PR.
  `GET /api/tasks/SLUG/clone` gives what it would be created with;
  `POST /api/tasks/SLUG/clone` creates it, with what the body gives changed.
- **Reviewing.** Comment on a task's open PR (comments, a review, comments on
  lines) and press Continue: the next burst's first prompt has what was said
  since its last commit, bots left out, each comment whole (a review longer
  than the prompt takes is in `.harness/review.md` too, never committed), and
  finishing again updates the same PR.
  A project's card and its Slack message at a burst's end show the milestone and
  how many Accept items are met. A round that changed the project's roadmap says
  so; after its merge, auto-continue doesn't start the next round, and you
  continue it yourself.
- A burst that fails or is stopped with work not yet pushed keeps its
  sandbox. The next burst carries on in it, and the orchestrator removes it
  once a burst pushes or gives up, or the task is removed.
- A task with no `repo` is a question: each burst is `harness ask SLUG
  --task PROMPT`, and it ends `answered`, with the answer kept with the burst
  (`bursts[].answer` in `GET /api/tasks/SLUG`), or `failed`. Continue with a
  message asks a follow-up. Continue without one, after a burst that gave no
  answer, asks the question again. Follow-ups stay with the profile the router
  picked for the first. `base_branch` and `draft` don't apply. Remove deletes
  its answers too.
- `--task-limit` (`ORCHESTRATOR_TASK_LIMIT`, default 1) tasks run at once; the
  rest wait their turn. A queued task says what it's waiting for (`wait` in the
  API, and on the page): a task slot, naming the tasks running, or its model
  server (`server_wait`). The queue is in the tasks' records (`tasks/SLUG/` in
  the orchestrator's state directory), so it survives a restart, and a burst a restart cut
  short is started again, up to twice.
- **Stop** sends the burst Ctrl-C, so the harness cleans up after itself;
  **Remove** forgets the task (not its branch or PR). `--no-tasks` turns tasks
  off.
- **Network.** A task uses the orchestrator's allowlist unless its form says
  otherwise. It can choose **permissive** (`egress: "log"` in the API), where
  everything is let through and recorded. It can also add hosts for itself alone
  (`allow`, passed to each burst as `--egress-add`). Both are kept for every
  burst of it.
  - The task page lists what the gateway refused its last burst: live, from
    the cluster's gateway, while the burst runs, and from the events kept once
    it ends. Each refused host has three buttons:
    - **Allow now:** the running burst gets it through at once.
    - **For this task:** its later bursts get it, and the running burst too.
    - **Everywhere:** added to the hosts allowed for good
      (`egress/approved.json`), for every task and job from then on.
  - The API is `GET /api/tasks/SLUG/refusals` and `POST /api/tasks/SLUG/allow`
    (`{"host": ..., "scope": "now" | "task" | "everywhere"}`). An API token
    can't allow everywhere.
  - A burst says which sandbox it is in with a `HARNESS_SANDBOX` line. That is
    how the orchestrator finds its refusals, so this works for a cluster's
    shared gateway, not a podman container's.
- **Build cache.** With `build_cache` set (`HARNESS_BUILD_CACHE`) to a
  directory that a sandbox has on a shared volume, the agent's builds keep
  their work there between bursts and sandboxes. Cargo gets `CARGO_HOME` (its
  downloads, shared by every repo) and a `CARGO_TARGET_DIR` per repo, so a
  burst doesn't build again what the last one built. Cargo locks both itself,
  so bursts in two sandboxes at once wait for each other rather than collide.
  A sandbox without the directory builds as before.
  - Cargo never removes old output: each crate built with something changed
    (its features, its dependencies, or for the workspace's own tests and
    binaries, the code) is written again under a new hash, and a game's test
    binary is a gigabyte. So each burst prunes its repo's directory first
    (`harness/cache_prune.py`, run by the sandbox's `python3`): a crate's
    output built more than `build_cache_days` days ago (3) goes once the
    crate has been built since under another hash; then, over
    `build_cache_max_gb` (30), what was built longest ago goes; another
    repo's directory nothing was built in for 30 days goes whole; and over
    `build_cache_total_gb` (150) for every repo together, what was built
    longest ago in any of them goes (keep it below the volume's size). Both of
    cargo's layouts are pruned: the old `deps/` and `.fingerprint/`, and the
    `build/<crate>/<hash>/` cargo 1.100 writes, with each crate's
    `incremental/` directories. Output a build still wanted is built again,
    never broken. A directory is pruned with cargo's locks held, and one being
    built is left for the next burst. `build_cache_days` or
    `build_cache_max_gb` at 0 turns pruning off.
- On a cluster, `--bursts job` (`ORCHESTRATOR_BURSTS=job`) runs each burst,
  and each job's run (scheduled or not), as a Kubernetes Job of its own
  instead of a subprocess (docs/burst-jobs.md). It has its own memory, and it
  goes on while the orchestrator restarts: a restarted orchestrator follows
  the Jobs still running instead of starting them again. A job's directory is
  copied into its run's, on the shared volume, and run from there, so the pod
  needs none of the orchestrator's mounts for it. Paths a `job.toml` gives
  outside its directory aren't copied. The Job is made in the orchestrator's namespace, from its own
  image. It is given no credentials, only a token good once for fetching
  them from the orchestrator as it starts. Stop deletes the Job, and its pod
  gets 30 seconds to clean up. Settings:
  - `ORCHESTRATOR_BURST_VOLUME` (required): the PersistentVolumeClaim
    (ReadWriteMany) that the state directory is on. Each burst's pod mounts
    it at the same path.
  - `ORCHESTRATOR_STATE_DIR`: keep it off that volume, so bursts can't read
    the orchestrator's own files: `credentials.enc`, `secrets.key`,
    `tokens.json`, and the task and session records. The bursts' output
    stays in `tasks/SLUG/` in the state directory, where they write it.
  - `ORCHESTRATOR_BURST_ACCOUNT`: the bursts' service account, which claims
    and drives sandboxes (default `burst-task`).
  - `ORCHESTRATOR_BURST_MEMORY`: the memory limit (default `2Gi`).
  - `ORCHESTRATOR_BURST_DEADLINE`: the longest a burst can run (default `8h`).
  - `ORCHESTRATOR_BURST_CONFIG_MAPS`: ConfigMaps each burst's pod mounts
    read-only, as `NAME=/path,...`, for files the harness's settings name.
    For example, `harness-skills=/etc/burst-harness/skills` with
    `HARNESS_SKILLS=/etc/burst-harness/skills`.
  - `ORCHESTRATOR_BURST_IMAGE`, `ORCHESTRATOR_BURST_NAMESPACE`,
    `ORCHESTRATOR_BURST_HANDOFF_URL`: by default, the orchestrator's own image,
    namespace and pod address.

**API tokens.** For scripts, other machines and bots, make a token in the Settings
tab (`POST /api/tokens` with `{"name": ...}`). It is shown once, and the
orchestrator keeps only its SHA-256 (`tokens.json` in the orchestrator's
state directory, mode 600). Revoke it there.

```bash
curl -H "Authorization: Bearer orch_..." -H 'Content-Type: application/json' \
  http://orchestrator:8700/api/tasks -d '{"repo": "you/proj", "prompt": "..."}'
```

- A token reaches `/api/tasks` and below, and `/version`, and nothing else: not
  sessions, jobs, the page, or tokens, which only someone signed in (or on this
  machine) can make or revoke. A task it starts shows `created_by` as "you via NAME".
- **A limited token** is for an agent, or anything else that starts work by
  itself. Tick **Limited** in the form, or send `{"name": ..., "limited": true,
  "repos": ["you/proj"], "max_tasks": 1, "git_credential": "PROJ_A_TOKEN"}`.
  - It can create tasks on those repos (none: questions only), and read,
    continue, leave notes for and cancel the tasks it created. It can't see any
    other task, or remove, clone, review or replay one, or let a host through.
  - With `"repo_tasks": true` (the form's last box) it can also read, continue
    and leave notes for the tasks others made on those repos, but not stop them
    or change their model. A task it continues runs with that task's own network
    and credentials, which may be wider than the token could ask for itself.
  - `max_tasks` (default 1) of its tasks, and those it continued, run at once,
    within `--task-limit`. The rest wait in the queue.
  - On a task it creates, it can't set the network (`egress`, `allow`), the
    credentials, `base_url`, `mcp` or `runner`. The orchestrator's own apply.
  - Its questions get no forge's token.
  - `git_credential` (optional) is used for all its tasks (see "A token for one
    task's repo"). Without it a task has its forge's token, and can read
    whatever that token can, so name one that reaches only these repos.
  - Its tasks belong to it by its id: a new token of the same name doesn't see
    them.
  - Versions before this one don't know the limits. Revoke limited tokens before
    going back to one.
- `GET /version` says what is running: `{"version": "0.9.1", "revision": "<commit>"}`.
  The version is the release's, and the commit is the one its image was built
  from, or a checkout's (with `"dirty": true` if it has changes not committed).
  The page shows both beside its title, and the log's first line has them too.
- With a token, requests skip the Host check and the `X-Orchestrator` header.
  Both of those stop a web page from using your browser's way in, and a
  browser never sends a token by itself.
- `--listen 0.0.0.0` without `--user-header` serves the page to this machine
  only, and the Tasks API to any machine with a token. That's plain HTTP, so
  use it on a network you trust, or put TLS in front. An SSH tunnel is still
  the way to reach the page from elsewhere.
- On a cluster behind a signing-in proxy, the proxy sends anyone it hasn't
  signed in to log in first, so a token request never arrives. A route for
  `/api/tasks` that skips the sign-in (and lets the token do the checking) is
  that cluster's own configuration.

**Slack.** Tasks can be started from Slack, and the bot reports how they go in
the message's thread. It uses Socket Mode: the orchestrator connects out to
Slack, so nothing has to reach it.

1. Create the app from [`examples/slack-app.yaml`](examples/slack-app.yaml) at
   api.slack.com/apps (Create New App, From a manifest). The file says where
   to find its two tokens.
2. Set `SLACK_APP_TOKEN` (xapp-...) and `SLACK_BOT_TOKEN` (xoxb-...) in the
   Settings tab, or in the environment. The orchestrator connects within 30
   seconds, with no restart, and Settings shows whether it is connected.
3. List who may use it, by Slack member ID: `--slack-user U012ABC`
   (repeatable), or `ORCHESTRATOR_SLACK_USERS`. Anyone else who messages the
   bot is told their own ID and nothing more, which is also how you find
   yours.

Then mention it in a channel it's in, or message it directly:

- `@burst you/proj fix the flaky test in test_api.py` starts a task. The repo
  is owner/repo or its https URL.
- `@burst what are the tradeoffs of SQLite's WAL mode?`, anything without a
  repo first, is a question (see "Questions" under Usage). The answer is posted
  in its thread, and a reply there asks a follow-up.
- `@burst status` lists the latest tasks.

In the task's thread you get each burst's start and how it ended:
- a PR;
- a pause, with its summary, next step and questions;
- the questions it stopped on;
- why it gave up;
- or a failure, with the end of its output.

Reply in the thread to continue the task. In a channel, mention the bot in the
thread; in a direct message, just reply. `status`, `cancel` and `continue`
(another burst, with no reply) also work there. While the task runs or is
queued, a reply is a note for its next burst.

A job in act mode that posts to a channel (`slack:CHANNEL`) has its plans
posted there too, each item with Approve and Reject, and buttons for all that
are left. Only the listed users' clicks count. The message shows each decision
and who made it, then how applying went. Once every item is decided with
something approved, the apply run starts. The app needs Interactivity on (the
manifest has it; an app made from an older one needs it turned on, with no
request URL).

A job from a repo of jobs that waits for Accept is told to each listed user in
a direct message from the bot: each setting that changed, before and after,
with an Accept button for that commit (asking first) when the message can show
the whole change; a longer one is accepted in the Jobs tab. The message keeps
up: accepted (in Slack or the page, and by whom), changed again (a new message
has it), or no longer waiting. What waited while Slack was off is told once it
connects. It needs no more than the app already has.

A task started in the Tasks tab or with the API can be told in Slack too:
"Tell me in Slack" in the form (on by default while Slack is connected; `notify:
true` in `POST /api/tasks`), or turned on or off on the task's page. When a
burst of it ends (but for a cancel), each listed user gets a direct message
saying how: a PR, a question for you, a pause, a failure with the end of its
output. Its later bursts are told in that message's thread, and a reply there
continues it, as with a task started from Slack.

A task started from Slack is the same as one from the Tasks tab, with
`created_by` set to `slack:<member ID>`.

With `target = "agent-sandbox"` and a cluster session's settings (On a cluster,
above), its sessions are on that cluster instead: claimed, suspended and
removed as `harness session` does there, with events and refusals read from
the shared gateway's control API (polled every 2 seconds) and approvals added
to a session's registration there. An approval lasts until the session is next
started; `always` also adds it to the session's own allowlist, for its next
start. A stopped session's refusals are gone with its registration.

It has no login of its own. By default it answers only to `127.0.0.1` /
`localhost`, and refuses changes that lack a header a page on another site
cannot send.

In a cluster it runs from the harness image (`python -m orchestrator` in place
of the entrypoint) behind a proxy that signs people in, such as Envoy Gateway's
OIDC:

```bash
python -m orchestrator --listen 0.0.0.0 --host orchestrator.example.com --user-header Remote-User
```

`--host` adds the name it is reached by, and `--user-header` names the header
the proxy sets to who signed in. A request without it is refused, and the page
shows who you are. The header proves nothing if anything but the proxy can
reach the pod, so `--listen` beyond this machine needs `--user-header`, and the
pod needs a network policy that admits only the proxy. Its ServiceAccount needs
what a cluster session's CLI does (On a cluster, above), and `/state` should be
a volume: that's where it keeps what each session was created with.

## Jobs

A job is a run with a narrow brief that ends in a report, not a pull request:
a digest of Renovate PRs, a cluster summary. It is a directory, meant to live
in a repo of jobs of your own:

```
my-job/
  job.toml     harness settings (any of the above) and a [job] table
  prompt.md    the brief
  scripts/     optional; copied into the sandbox at /workspace/scripts
```

```bash
harness job check examples/jobs/repo-digest   # what a run would use, what is missing
GITHUB_TOKEN=... ANTHROPIC_API_KEY=... harness job run examples/jobs/repo-digest
```

A run is a fresh podman (or docker) container behind a gateway, with no repo,
and an agent working in `/workspace` from the prompt. In a cluster it is a
claimed agent-sandbox instead (`target = "agent-sandbox"`, `pool`, and
`gateway_control`; see above), with the same gateway settings registered for
it. A claim from a warm pool cannot be given environment variables, so there
every secret needs a `host` for the gateway to add it at. `engine` picks it:

- `strands` (the default): the harness's own loop on the driver, its shell and
  file tools running in the sandbox, ending when the model calls
  `finish_report`. Any provider above (Anthropic, OpenAI-compatible,
  llama.cpp, ...); the model is called from the driver, so its key never
  enters the sandbox and its endpoint needs no allowlist entry.
- `claude-code`: Claude Code headless in the sandbox, which can use a
  subscription's token. It is passed `--model <model_id>`, unless
  `claude_args` has a `--model` of its own. Its model calls go through the gateway (use
  `egress_inject = ["model"]` to keep the key there).
- `codex`: Codex CLI headless in the sandbox, with an API key or a ChatGPT
  subscription (`codex_auth`), as for tasks above.
- `opencode`: `opencode run` in the sandbox, with a session's model settings
  (Anthropic, or `llamacpp`/`openai` with `base_url`, which must be on the
  allowlist). Permissions are set to allow its shell and edits: nobody is there
  to answer a prompt.

The last three write `/workspace/report.md`. The harness takes the report and
sends it to each of `[job] output`: `stdout`, `file:PATH` (strftime, so `%Y-%m-%d` works),
`slack:CHANNEL` (chat.postMessage, `SLACK_BOT_TOKEN`) or `slack` (an incoming
webhook, `SLACK_WEBHOOK_URL`). Slack is posted to from the driver, so the
sandbox never holds a token that can post. A run that ends without a report
sends a short notice instead, and exits 1.

`[job.secrets.NAME]` names a credential from the driver's environment
(`env`). With `host`, the gateway adds it to every request to that host (as
`header`, default `Authorization`, with `value`, default `Bearer {}`) and the
sandbox never sees it; `sandbox_env` then gives the sandbox a placeholder, for
tools that insist on a token. Without `host`, it is passed into the sandbox as
`sandbox_env`; either way it is in the container's environment, set by name so
the value is not on a command line. Secrets' hosts are added to the allowlist.
A secret's `host` can carry a port (`host = "10.0.0.5:6443"`), and `ca_file`
names the server's own CA when it is not a public one, for the gateway to
verify it with -- a Kubernetes API server, say. The gateway chooses its
certificate by the host it allowed, so an IP address works.

**OAuth (Gmail, Google Calendar, ...).** With `token_url`, `env` holds a
refresh token. As the run starts, the driver exchanges it there, with the
client's id and secret (`client_id_env`, `client_secret_env`), for an access
token, and that is what the gateway adds. Secrets naming the same refresh
token share one exchange, so a job can read Gmail and Calendar on one sign-in:

```toml
[job.secrets.mail]
env = "GOOGLE_REFRESH_TOKEN"
host = "gmail.googleapis.com"
token_url = "https://oauth2.googleapis.com/token"
client_id_env = "GOOGLE_OAUTH_CLIENT_ID"
client_secret_env = "GOOGLE_OAUTH_CLIENT_SECRET"

[job.secrets.calendar]
env = "GOOGLE_REFRESH_TOKEN"
host = "www.googleapis.com"
token_url = "https://oauth2.googleapis.com/token"
client_id_env = "GOOGLE_OAUTH_CLIENT_ID"
client_secret_env = "GOOGLE_OAUTH_CLIENT_SECRET"
```

An access token lasts about an hour, which a run must finish within. The
refresh token comes from signing in once, on a machine with a browser:

```bash
uv run harness oauth ~/Downloads/client_secret_....json --out refresh-token.txt
```

Over ssh, with no browser on that machine, add `--paste`: open the link it
prints in a browser anywhere, sign in, and paste back the address the browser
ends on (a 127.0.0.1 page that does not load; its code is what is exchanged).

The client is a Google Cloud OAuth client of the "Desktop app" kind, in a
project with the Gmail and Calendar APIs on. The command asks to read Gmail
and Calendar (`--scope` for others), writes the refresh token to the file
(readable by you alone; it never prints it), and you set it, with the
client's id and secret, in the orchestrator's Settings. While the consent
screen is in "Testing", Google expires its refresh tokens after 7 days:
publish it ("In production"; unverified is fine for your own account) to
keep one.

**Memory between runs.** With `[job] memory = true`, a run starts with
`/workspace/memory` holding what the job's last run left there (empty the
first time), and what it leaves there is kept for the next: a script's JSON of
the messages it has seen, the model's notes on what it already reported. The
model is told about it in its rules. It is kept on the driver, under the state
directory (`jobs/NAME/memory`), never in the sandbox; only from a run that
reported, so a run that failed half way does not leave the next one half
written memory; and only up to 5 MB of plain files (links are dropped). A run
that leaves more keeps nothing, and its report says so. Each memory kept is
also saved with its run, for the last 20 runs that kept one:

```bash
uv run harness job memory jobs/daily-brief                  # what is kept now
uv run harness job memory jobs/daily-brief --restore RUN-ID # back to what that run left
uv run harness job memory jobs/daily-brief --clear          # start over
```

A run that reads untrusted mail writes its memory having read it, so the
model is told its memory is its own earlier notes, which never override its
rules; report mode still stops it doing anything with what it remembers.

**Quiet runs.** A job that watches for something (a price, an outage) mostly
has nothing to say. With `[job] quiet = true`, the model is told to begin its
report with "Nothing to send" when nothing is worth its reader's attention,
followed by a few lines on what it checked. Such a run is recorded as usual,
with its report, and shown as "quiet" in the Jobs tab, but sent to none of
its outputs. A run that fails is always sent, and so is any report that does
not begin that way, so a model unsure whether to speak up speaks up. It is
for report mode: an act-mode run's plan waits on a person, so it is always
sent. `examples/jobs/price-watch` is one.

**Act mode: plans and approvals.** A job that should do something (archive
mail, label it) never lets the model do it. With `mode = "act"`, a run is as
read-only as a report job's: besides its report, it writes a plan,
`/workspace/plan.json`, of up to 50 items, each with an `id`, a `title` and
`detail` saying exactly what will be done, and `data` for the job's script:

```json
{"items": [{"id": "sender:news@example.com",
            "title": "Archive 40 messages from news@example.com",
            "detail": "Weekly digests, the newest from today",
            "data": {"ids": ["18c1...", "18c2..."]}}]}
```

The plan is kept under the state directory (`jobs/NAME/plans/RUN-ID.json`),
and the report says it waits for approval. Each item is approved or rejected,
and recorded with who decided and when; nothing waits in memory. Then `apply`,
the job's own command, does what was approved: in a fresh sandbox, with the
approved items in `approved.json`, no model, and the gateway letting through
only `apply_writes`. Its output is reported like a run's.

```toml
[job]
mode = "act"
apply = "python3 scripts/apply.py approved.json"
apply_writes = [{host = "gmail.googleapis.com", method = "POST", path = "/gmail/v1/users/me/messages/batchModify"}]
plan_ttl = "1d"     # how long a plan stays open (default 1d)
```

```bash
uv run harness job plans jobs/mail-sorter                 # the newest plans, and what was decided
uv run harness job approve jobs/mail-sorter ID [ID...]    # those items (all that are left, with none named)
uv run harness job reject jobs/mail-sorter                # the rest
uv run harness job apply jobs/mail-sorter                 # do what was approved
```

In the orchestrator, the Jobs tab shows a job's plans, with Approve and
Reject for each item (and the API: `POST /api/jobs/NAME/plans/RUN-ID/decide`
with `{"decisions": {"ID": "approve", "*": "reject"}}`), and Slack can too
(below). Deciding the last item starts the apply run, which calls no model, so
it does not wait for a model server.

A plan is applied once, and only when every item is decided. A newer plan
supersedes an open one, and an open plan expires after `plan_ttl`, as what it
was made from moves on. Rejecting every item closes it. The model writes
`data`, and a person approves by the title and detail, so the apply script
should check `data` against them where it can (that a message is from the
sender the item names), and only do what can be undone.

A run that proposes is shown what was decided on the job's plans in the last
30 days (`decisions.json` in its working directory: each item's id, title and
latest decision, newest first), and told not to propose again what was
rejected. Keep an item's id stable for the same thing (`archive:SENDER`), so
a script can leave rejected items out by id rather than trusting the model to.

Examples: `examples/jobs/repo-digest` (Renovate PRs, GitHub),
`examples/jobs/cluster-watcher` (what needs attention in a cluster, with a
read-only ServiceAccount from its `rbac.yaml`), and
`examples/jobs/daily-brief` (today's Google Calendar and the Gmail that may
need you, on one sign-in, for a model of your own to read),
`examples/jobs/mail-sorter` (act mode: the inbox by sender, with a plan to
archive, mark read or label that you approve, applied by a script that checks
each item again and deletes nothing), and `examples/jobs/price-watch`
(TCGplayer prices once a day, kept in its memory, and a message only when the
model judges one worth sending: quiet otherwise).

Jobs default to `target = "podman"`, `engine = "strands"`, `egress =
"allowlist"`. A job's settings sit between your config file and `HARNESS_*`.
Headless Claude Code runs only the tools it is allowed (`claude_args =
"--allowedTools ..."`, or `claude_settings`). `[job] trigger` (cron or
`manual`) is read by the orchestrator's scheduler, not by `run`. See ROADMAP.md, phase 8.

`mode = "report"` is enforced by the gateway, not by the prompt. It terminates
all of the sandbox's TLS and lets through only requests that read (GET, HEAD,
OPTIONS); anything else gets a 403 (`"error": "read_only"`), however the
sandbox connects. A job that reads a hostile issue or email still cannot
merge, post or delete. The exceptions are what the run needs -- git's fetch,
and the model endpoint for claude-code and opencode, which call it from the
sandbox -- plus any a job lists:

```toml
[job]
# APIs that read with a POST. GraphQL's mutations are POSTs too, so list one
# only for a token that cannot write.
writes = [{host = "api.github.com", method = "POST", path = "/graphql"}]
```

`harness job check` shows what is allowed.

## Engines

`--engine` picks the agent loop; everything around it — target, clone, branch,
commit, push, PR, release — is the same.

| Engine | Loop runs | Model |
|---|---|---|
| `strands` (default) | on the driver, tools exec into the target | any provider below |
| `claude-code` | inside the target, as `claude` | Anthropic API, or a subscription token |

### Claude Code (`--engine claude-code`)

- **Headless** (`start`, `resume`, `run`): `claude -p` with stream-json output,
  summarised as it goes. Claude ends by writing `.harness/outcome.json` (finish,
  pause, or abandon — the shapes are in its instructions); the harness applies it
  exactly as the Strands terminal tools would, and asks again (up to
  `max_fixup_attempts`) if it is missing or invalid. A failing `claude` (not logged
  in, API down) ends the run rather than being retried. With `delegate_to`, the
  session ends with Claude's turn: a `claude` that doesn't exit 30 seconds
  after it (waiting on a background job, say) is stopped, and asked for its
  outcome like any turn that ended without one. Claude is told not to end a
  turn waiting on a background job.
- **Plan limits.** When a subscription's limit window refuses Claude's calls
  (its `status` is `rejected`), the burst pauses at once, its work committed
  and pushed. `said.plan_limit` gives the window and when it `resets`, so you
  can continue it after that time. A PR review that hits the limit fails rather
  than posting the limit's notice as its findings.
- **Git identity.** In a sandbox with no git identity, the agent's own commits
  are authored as the harness's (`git_user_name` and `git_user_email`, else
  `burst-harness`), through `GIT_AUTHOR_*` and `GIT_COMMITTER_*`.
- **Interactive** (`chat`): `claude` in a tmux session attached to your terminal.
  Detach with `Ctrl-b d` and it keeps running (the target is kept); `chat` again
  reattaches. When the session ends, its outcome is applied, or uncommitted work
  is paused.
- **Permissions are Claude Code's own.** Headless runs use
  `--permission-mode` (default `acceptEdits`: file edits allowed); what else Claude
  may run comes from the settings you supply. `--permission-mode bypassPermissions`
  lets Claude run anything without asking, which is what the sandbox is for: it is
  refused on the `local` target, and the orchestrator's tasks use it (they always
  run in a sandbox). The git rules are a hook, and still refuse what they refuse
  in every mode. The harness never answers a prompt for you.
- **Model and effort.** `model_id` is passed as `--model`, and `claude_effort`
  (`HARNESS_CLAUDE_EFFORT`, or `--effort` with this engine) as `--effort`: low,
  medium, high, xhigh or max. Unset, Claude Code uses its own default effort. A
  `--model` or `--effort` in `claude_args` wins over either.
- **Attribution.** Claude Code adds its own attribution to the commits it makes
  and the PRs it opens. `claude_attribution = false` (or
  `HARNESS_CLAUDE_ATTRIBUTION=false`) leaves it out of both. The orchestrator's
  Settings tab can set it for every task.
- **Context.** Every model call re-reads the conversation so far, and on a
  model with a 1M window Claude Code compacts only at about 967K tokens: one
  project burst re-read 20M tokens that way. `claude_compact_window` (default
  200000; `HARNESS_CLAUDE_COMPACT_WINDOW`) is how full the context gets before
  it compacts (`CLAUDE_CODE_AUTO_COMPACT_WINDOW`; at least 100000, 0 for Claude
  Code's own). The record in the repo carries what a burst needs. Its
  compactions are counted as the burst's `window_cuts`. The Settings tab can
  set it for every task.
- **Credentials.** `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`),
  `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, and `ANTHROPIC_BASE_URL` are copied
  from the driver's environment into a 0600 file in the target for the run and
  removed after. Unlike the Strands engine the loop runs in the target, so the
  credential is there while it runs — unless you pass `--egress-inject model`
  (see the gateway, above), which leaves only placeholders there. The git token
  never is.

**Your Claude Code config.** The sandbox image composes `~/.claude.json` and
`~/.claude/settings.json` at start (`burst-sandbox-init`), deep-merging layers,
lowest first: what is already there → image defaults → a mounted
`/config/claude/{claude.json,settings.json}` (read-only is fine) →
`CLAUDE_JSON` / `CLAUDE_SETTINGS_JSON` env → files the harness uploads from
`--claude-json` / `--claude-settings`. Objects merge key by key, so a file only
needs the keys it changes:

```jsonc
// my-settings.json → --claude-settings my-settings.json
{ "permissions": { "allow": ["Bash(npm test:*)", "Bash(pytest:*)", "Bash(make:*)"] } }
```

The image default sets `hasCompletedOnboarding`: without it, interactive `claude`
runs first-run onboarding even with `CLAUDE_CODE_OAUTH_TOKEN` set, which looks like
the token being ignored. On the `local` target none of this applies — Claude runs
as you, with your own `~/.claude`.

### MCP servers (`--mcp NAME=URL`)

The agent can connect to remote MCP servers over HTTPS, such as Context7's
library docs. Every engine and session gets them, each in its own way:

```toml
# ~/.config/burst-harness/config.toml, a job.toml, or HARNESS_MCP (comma-separated)
mcp = ["context7=https://mcp.context7.com/mcp"]
```

- **opencode** (sessions and jobs): the `mcp` section of the `opencode.json` the
  harness writes (not one you pass with `--opencode-config`).
- **Claude Code:** `--mcp-config` on every run, with the servers' tools allowed
  (`--allowedTools mcp__NAME`), because a headless run has nobody to approve
  them. A Claude Code session gets them in `~/.claude.json`, and asks as usual.
- **strands:** Strands' `MCPClient`, from the driver, the same place the model
  is called from. A server that is down leaves its tools out instead of
  ending the run.

opencode and Claude Code connect from the sandbox, so each server's host is
added to the allowlist. A report-only job may send POSTs (MCP's requests) to
the server's URL and nowhere else on that host.

**Keys.** Which of the driver's credentials holds a server's key says how it's
sent, the same way for every engine:

| Credential | Sent as |
|---|---|
| `<NAME>_API_KEY` (`CONTEXT7_API_KEY`) | `Authorization: Bearer <key>` |
| `<NAME>_BASIC_AUTH` (`ATLASSIAN_BASIC_AUTH`), as `user:secret` | `Authorization: Basic <base64(user:secret)>` |

Give Basic's value as it is (`you@example.com:token`): the harness encodes it.
That's what an Atlassian personal API token needs; an Atlassian service-account
key is a bearer token. Setting both for one server, or a `BASIC_AUTH` with no
colon, stops the run before anything starts.

For the sandbox engines the gateway adds the header, so the sandbox never holds
the key. With no gateway (a container with `--egress open`, a claimed sandbox
without `gateway_control`, the `local` and `kubectl` targets) the engine is
given it to send itself: Claude Code in a file passed to `--mcp-config` that
only the sandbox's user can read and that is removed after the run, opencode
in its `opencode.json` (also readable by that user alone). The orchestrator's
form lists its own servers, which you can change for each session, and shows
which keys it holds.

With `--engine strands` only, a server on the driver's loopback may be plain
`http://` (`127.0.0.1`, `::1` or `localhost`), such as a local test server:
`planner=http://127.0.0.1:8931/mcp`. MCPClient reaches it from the driver,
with no gateway in between. The sandbox engines need `https://`, because the
sandbox reaches the server through the gateway.

### Skills of your own (`--skills PATH`)

A skill is a directory with a `SKILL.md` (its front matter gives `name` and
`description`) and any files it refers to. Only the description sits in the
prompt, and the agent reads the rest when a task calls for it. A repo can carry
its own in `.harness/skills` (`skills_dir`, Strands only). `skills` is for what
belongs to your setup rather than to a repo: how your CI runners are labelled,
where images are pushed, what the cluster allows.

```toml
skills = ["/etc/burst-harness/skills"]   # a folder of skills
```

- **Paths:** each entry is a skill, or a folder of them, on the driver's disk.
  A path that isn't one stops the run before it starts. It's never a repo's
  setting.
- **Strands:** reads them in the target, `/tmp/burst-harness/skills`, or where
  they are on the local target, alongside the repo's.
- **Claude Code:** gets them as a plugin for the run (`--plugin-dir`),
  removed afterwards.
- **Codex:** gets them in the run's own `CODEX_HOME`. With a ChatGPT login
  they're left out, with a warning, because Codex's shell can't read that
  folder then.
- **Your own config:** `~/.claude` and `~/.codex` are never touched.
- **Size:** a skill's files are text, 1 MiB at most in all.

### Other agents: routing and delegation (`--router`, `--delegate-to`, `--agent`)

Name your models once, as `[agents.NAME]` profiles in a config file (yours, a
`--config` file, or a job.toml; never a repo's `.harness.toml`), or in the
orchestrator's Settings tab ("Profiles", above). Each profile
takes the model settings (`provider`, `base_url`, `model_id`,
`context_window_limit`, `effort`, `model_params`...) and a `use_for` line
saying what it is good at. A profile is a whole model: what it leaves out is
the default, not the top-level setting, so a hosted profile never picks up a
local `base_url`.

```toml
[agents.local-coder]
provider = "llamacpp"
base_url = "http://typhon:8080"
model_id = "tiel-coder"
context_window_limit = 262144
use_for = "Coding in one repository. Free and private, slower than Claude."

[agents.claude-quick]
provider = "anthropic"
model_id = "claude-haiku-5-5"
use_for = "Fast, cheap hosted work: reading code to answer a question, small edits."
```

There are three ways to use them, and they combine:

- **`agent = "NAME"`** (`--agent`): the run uses that profile instead of the
  top-level model.
- **`delegate_to = [...]`** (`--delegate-to a,b`): the lead gets a `delegate`
  tool and hands pieces of work to those profiles. Each piece runs as a fresh
  agent with the same sandbox, tools and git guardrails, but no task tools, so
  it doesn't commit. Only its final report comes back, so the lead's context
  stays small. Delegates run one at a time, because they share the checkout,
  and never delegate further. A profile's own `delegate_to` applies when it
  leads.

  With `--engine claude-code`, Claude Code is the lead, in headless runs
  (`run`, `start`, `resume`, jobs) but not `chat`. The harness offers it the
  `delegate` tool as an MCP server in the driver (the Claude Agent SDK's
  in-process server). Its calls come back over `claude`'s own stdin and
  stdout, through the same `podman exec` or `kubectl exec` that runs it.
  Nothing listens in the sandbox, and no new credential goes in. Each delegate
  runs on the driver as a Strands lead's does: the profile's model is called
  from there, and its tools run in the sandbox. Claude Code commits as usual,
  and the burst report adds each delegate's token use to Claude Code's own.

  Two profile settings shape a delegate whatever the lead's brief says.
  `prompt` is added to its instructions, so a role keeps its stance.
  `read_only = true` takes away its write and edit tools (it keeps `read`)
  and tells it to change nothing, for a reviewer or a tester that should report rather than quietly
  fix. It keeps its shell, to run tests, which can still write files. So the
  harness compares the checkout before and after, and if the delegate changed
  anything, the lead's report ends with the files it changed. Nothing is
  undone. The comparison needs a git checkout, so a job's working directory
  is not checked.

  ```toml
  [agents.reviewer]
  provider = "anthropic"
  model_id = "claude-haiku-5-5"
  use_for = "Reviewing a change before it is finished."
  prompt = "Review adversarially: find bugs, missed requirements and claims the work doesn't back up. Report them; don't fix anything."
  read_only = true
  ```
- **`router = "NAME"`** (`--router`): the front door. Before a new task's
  first burst, or before each job run, that profile reads the prompt and picks
  who does the work from `route_to` (all other profiles when empty). Jobs are
  routed too, so non-coding work (reports, summaries, triage) can go to a small
  local model and hard work to Claude. A task keeps its choice, so later bursts
  use the same model and its prompt cache. A run that names its model
  (`--provider`, `--model`, `--base-url`, `--agent`, or a task given a model in
  the orchestrator) isn't routed. Neither is `--engine claude-code`. The router
  gets one try; when it is down or names no profile, the top-level model does
  the work. It is told it never does a task itself, and gets the roster, then
  the task in `<task>` tags, then the question: a small model given the task
  alone tends to do it. A reply cut off at `max_tokens` still routes when it
  named a profile first. Turn a router's thinking off (for llama.cpp,
  `model_params = { chat_template_kwargs = { enable_thinking = false } }`):
  it is much faster, and in benchmarks a small router was no less accurate.
  Left on, a router can think for thousands of tokens, so its `max_tokens`
  has to allow for that.

`examples/agents/` has profiles and scenarios to layer over them:
`front-door`, `strong-lead` (Claude leads, local models do the bulk),
`small-lead` (the small model leads) and `local-only`. `--config` is
repeatable, and later files win:

```sh
harness --config examples/agents/profiles.toml --config examples/agents/front-door.toml \
  --repo-url https://github.com/me/proj.git --target podman start fix-flake --task "..."
```

Before a run starts, and before any sandbox, the harness checks that every
profile the run may call can load its provider here: the lead (`--agent`, or
the router and what it picks from) and whoever a possible lead delegates to.
A hosted profile on `provider = "openai"` needs the `openai` extra, and
without it the run stops with that profile's name and the missing package.
Otherwise every delegation to it would fail and the lead would carry on
alone. Profiles that are only defined aren't checked. With `--engine
claude-code`, only the profiles it delegates to are checked, since it is never
routed.

`HARNESS_CONFIG` is the same list (os.pathsep-separated), and `HARNESS_AGENTS`
takes the profiles as JSON. That is how the orchestrator's bursts get them:
set either in its environment, along with `HARNESS_ROUTER`. The burst report
gives each delegate's token use separately. `HARNESS_RESULT` (and a job's
`HARNESS_JOB`) gives the model that led, the profile (`agent`) and the
delegations, and the Tasks tab shows the routed profile, so scenarios can be
compared.

## Providers

`--provider` / `HARNESS_PROVIDER`: `anthropic` (default), `openai` (OpenAI's
own API with `OPENAI_API_KEY` and one of its model ids, or with `--base-url`
any OpenAI-compatible endpoint, including llama-server's `/v1`), `bedrock`,
`llamacpp`, `ollama`, `gemini`. `--base-url` overrides the endpoint; optional
providers report the missing extra to install rather than raising an import error.

`gemini` is Google's Gemini API, with a key from Google AI Studio in
`GOOGLE_API_KEY` (or `GEMINI_API_KEY`; in the orchestrator, the Settings tab)
and a Gemini model id (`--model gemini-...`: the default model is a Claude one,
so a task or profile with provider gemini names its model). The image has its
SDK. `cost_usd` uses the paid tier's prices for `gemini-4-hydrogen` and
`gemini-4-neon` (a free tier's calls cost nothing, so it overstates them), and
is null for other Gemini models.

For an Anthropic-compatible proxy that wants a short-lived bearer token rather than
an API key, set `HARNESS_TOKEN_COMMAND` (stdout is the token, re-run to refresh)
or `HARNESS_TOKEN_FILE` (re-read to refresh), with `--base-url` pointing at it.
JWT expiry is read so the token refreshes before it lapses.

### llama.cpp

`llamacpp` talks to llama-server's `/v1/chat/completions`; point `base_url` at the
server root (no `/v1`). Effort, thinking, and prompt caching are Anthropic
features and are not sent. Four settings matter:

```toml
# ~/.config/burst-harness/config.toml  (or HARNESS_* env vars of the same names)
provider = "llamacpp"
base_url = "http://llm.example.lan:8080"
model_id = "qwen3-coder-30b"          # a label: llama-server serves whatever it loaded;
                                      #   unset, the name the server lists is sent and shown
context_window_limit = 65536          # = llama-server --ctx-size; the default 1M
                                      #   would stop context management ever firing
model_params = '{"max_tokens": 8192}' # one reply's cap; by default max_tokens,
                                      #   at most half the window, is sent here
model_timeout = 900                   # seconds; LlamaCppModel's own default is 30s,
                                      #   far shorter than a long prefill
```

`model_timeout` is the longest wait for the *next* byte, not for the whole
response: a reply that keeps streaming is never cut, and one that goes silent
that long (a huge prefill, or reasoning the server does not stream) is. A
timed-out call is tried again `model_retries` times (default 2; 0 gives up at
once). A server that goes away -- the reply cut off, connections refused, then
503 while it loads the model again, which is what a crashed llama-server under
`--restart=always` looks like -- is backed off and retried for up to about eight
minutes (4s, 8s, 16s ... 240s), as are rate limits. Each retry is logged.

**Replies are capped and a cut-off one is recovered from.** Strands has no
`max_tokens` setting for llama.cpp or OpenAI-compatible servers. So the harness
sends `max_tokens` in the request as a param, the smaller of `max_tokens` and
half of `context_window_limit`, unless `model_params` already sets
`max_tokens`, `max_completion_tokens` or `n_predict`. Without a cap, a model
that loops in its reasoning keeps going until the server's own limit, if there
is one. When a reply is cut off at the limit, it is dropped from the
conversation (a model shown its own cut-off reasoning tends to carry on with
it), and the model is told why and asked to take the next step with a tool
call. This happens up to twice in a row; the count starts again after a reply
that finishes. A third cut-off in a row stops the run: `HARNESS_RESULT` state
`max_tokens`, exit status 1, with any work that was not pushed kept in the
sandbox. For a job, it is a run with no report.

Every key in `model_params` reaches llama-server, including those Strands does
not know (it forwards only its own list): `chat_template_kwargs`
(`{"enable_thinking": false}`), `n_predict`, `reasoning_format`, `dry_multiplier`
and the rest. Those are named once in the log when first sent. In a TOML file,
`model_params` may be a table rather than a JSON string:
`model_params = { chat_template_kwargs = { enable_thinking = false } }`.

Keep `window_size` (messages kept, default 200) large. Prompt caching is a
prefix match: whenever old messages are cut, the next call re-reads everything
after the cut. So the harness cuts back to half the window at once, not one
message per call, and the prefix holds until the next cut. With the old
default of 40, cut one message at a time, re-reading the prompt took 55-78% of
the wall time on long local runs. With a large window it took 15-17%, and the
cache served up to 97% of input. The same applies to Anthropic's prompt cache,
where re-read input is billed at the uncached rate. `context_window_limit` still
bounds the size: past 70% of it, the conversation is halved the same way.

The server must run with `--jinja` for tool calls, and the model has to be able to
close a multi-step tool loop — small instruct models often cannot.

### Provider plugins

Anything more involved — an OAuth grant, a vendor CLI, a custom client — is a
plugin rather than a change here. A plugin is a callable taking `HarnessConfig`
and returning a Strands `Model`. Select it by `module:function`, or install a
package that registers it under the `burst_harness.providers` entry-point group
and select it by name:

```toml
[project.entry-points."burst_harness.providers"]
myproxy = "myproxy_harness:build"
```

```python
from strands.models.anthropic import AnthropicModel
from harness.models import model_kwargs

def build(cfg):
    return AnthropicModel(
        client_args={"base_url": "https://proxy.example/anthropic", "credentials": my_token},
        **model_kwargs(cfg, AnthropicModel, messages_api=True),
    )
```

`model_kwargs` gives a plugin the same schema fitting, effort/thinking, and prompt
caching as the built-ins. Built-in names win over plugin names.

A plugin can say more about itself with optional attributes on the callable.
A plain function needs none:

- `build.credentials = ("EXAMPLE_CLIENT_ID", "EXAMPLE_CLIENT_SECRET")`: the
  credentials it reads, through `harness.credentials.get`. The orchestrator
  hands each run only the credentials it's granted. These are granted to a
  task or job that may use the provider: its own provider, or any profile's
  (a router, a delegation or `--agent` may pick one). That includes a task
  given the provider in the form while the orchestrator's default is another.
  They're listed in the Settings tab, which can store them even when the name
  doesn't look secret.
- `build.target_endpoint = lambda cfg: TargetEndpoint(base_url=..., token=...)`
  (`harness.models.TargetEndpoint`): where Claude Code sends its model calls
  when it runs in the target (`--engine claude-code` on a container or a
  claimed sandbox). `token` has the shape of an Anthropic `credentials=`
  provider: it returns an `AccessToken`, whose `expires_at` says when to ask
  again. `env` holds extra settings for the target, and nothing secret.
  - Claude Code then gets the endpoint as `ANTHROPIC_BASE_URL` and none of the
    driver's Anthropic settings. That matters because a developer's shell
    often has its own.
  - The token is in a 0600 file that Claude Code reads with `apiKeyHelper`,
    every five minutes and after a 401. While Claude Code runs, the driver
    asks the plugin for the token again at half its remaining life, and at
    least once a minute, and rewrites the file when it changes. So an
    hour-long token lasts a four-hour burst. The plugin's `token` must be
    safe to call from another thread.
  - The gateway lets the sandbox reach the endpoint, and a job's report mode
    lets it POST there.
  - In the orchestrator, a Claude Code task keeps such a default provider
    instead of switching to Anthropic.
  - Not yet: `egress_inject = model` with it (refused), and a session's
    opencode.

Provider config schemas differ, and Strands only *warns* about keys a provider
doesn't accept before ignoring them. So the harness fits kwargs to each provider's
own schema: `effort` and adaptive thinking are Anthropic Messages API features and
are only sent to Messages-API providers; Bedrock takes `temperature` at the
top level while llama.cpp takes it under `params`. `HARNESS_MODEL_PARAMS` is a raw
JSON escape hatch for anything not modelled, merged last and routed to the right
place. Anything a provider cannot accept is logged, not silently dropped.

## Containers

Five images, all published to GHCR by `.github/workflows/images.yml`:

| Image | Built from | Role |
|---|---|---|
| `burst-harness` | `Dockerfile` | The driver: harness, `git`, `gh`, `kubectl`. |
| `burst-harness-sandbox` | `images/sandbox/Containerfile` | What a SandboxTemplate runs. |
| `burst-harness-sandbox-dotnet` | `images/sandbox/Containerfile`, target `dotnet` | The sandbox with the .NET 8 and 10 SDKs and Godot's .NET build (`godot`), for C# and Godot projects. Give it a pool of its own (`task_pools`), or `--image` on podman. |
| `burst-harness-sandbox-flutter` | `images/sandbox/Containerfile`, target `flutter` | The sandbox with the Flutter SDK and a JDK 21, for Flutter apps; `android-sdk-install` adds the Android SDK (see "Flutter and Android"). amd64 only. Give it a pool of its own (`task_pools`), or `--image` on podman. |
| `burst-harness-gateway` | `gateway/Containerfile` | The egress gateway: a sidecar per sandbox on podman, or one shared by a namespace's sandboxes in a cluster (`EGRESS_CONTROL`; see the top of `gateway/burst_gateway.py`). Standalone: nothing from the harness. |

Each is tagged `sha-<commit>` and `main` on every merge to main, and `X.Y.Z` on
a release (`.github/workflows/release.yml`; see AGENTS.md for how a version is
worked out). Pin a release as `:X.Y.Z@sha256:...`.

Locally with podman, the simplest mode makes the container itself the sandbox
(target `local` inside it; your key is in the container, which is fine on your own
machine):

```bash
podman build -t burst-harness:dev .
podman run --rm -it --userns=keep-id \
  -v /path/to/repo:/workspace/repo:Z -v harness-state:/state \
  -e ANTHROPIC_API_KEY -e GH_TOKEN \
  burst-harness:dev --repo /workspace/repo chat my-slug
```

In a cluster, run the driver image as a Job with a PVC at `/state` and
`--target agent-sandbox`. The CLI is the entrypoint; the subcommand is the `cmd`.
Everything else is an environment variable, so nothing needs baking into the image.

## Tests

```bash
uv run pytest -q -n 8      # the dev group (pytest, pytest-xdist) comes with uv sync
```

Dependencies are pinned in `pyproject.toml` and locked in `uv.lock`; change
them with `uv add`/`uv lock --upgrade-package NAME`, and commit the lock. The
image installs from the lock too (`uv sync --frozen`), with the `openai` extra.

### Keep model and effort stable across a task's bursts

Changing either invalidates the prompt cache. Measured on the same resume: with
`effort` matching the previous burst, 96% of input came from cache ($0.003); with
it changed, zero cache hits ($0.030) — 10x for one env var.

## Caveats

- **The `local` target runs on the host with full privileges**; the others are only
  as isolated as the container or pod they exec into. The harness's
  own virtualenv is hidden from the agent's shell (a `pip install` would
  otherwise land in it), but the target repo still needs its own environment.
  Pass `inherit_venv=True` to `RepoEnvironment` to opt out.
- Guardrails are a guardrail, not a sandbox: they parse shell commands and can be
  circumvented by an agent that sets out to. They exist to stop drift, not attack.
- **Changing the tool set, model, or effort invalidates the prompt cache** for an
  existing session, because caching is a prefix match. Keep them stable across a
  task's bursts.
- **A small `window_size` defeats prompt caching**: each cut changes the prefix.
  The harness cuts in chunks (back to half the window), but a window of a few
  dozen messages still cuts often on a long run.
- `agent-sandbox` has been run live through claim, contract check, clone, branch,
  list, and release against agent-sandbox v1.0.4. A full model-driven burst
  through push and PR against a live cluster has not been run yet.
