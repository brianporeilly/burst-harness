# Task: review-the-2-recent-changes-b31e

## Goal

Review the 2 recent changes to add codex support, propose an easy way to authenticate codex for tasks or jobs. Note that I'm on a Plus subscription plan with openai.

## Constraints

- The user has ChatGPT Plus, not OpenAI API billing: tasks/jobs must be able to use Codex's ChatGPT sign-in, not require OPENAI_API_KEY.
- Keep the existing API-key path working.
- auth.json is a secret (access + rotating refresh token): never commit it or expose it to the agent's shell.
- Never run two independent copies of one auth.json concurrently: Codex rotates refresh tokens and a used token is rejected.

## Done

- Reviewed #103 (v0.79.0: headless Codex tasks) and #104 (v0.80.0: jobs/ask, chat, browser sessions); #103's hard failure is harness/codex.py:61-62, and #104 adds device-code sign-in only for sessions (harness/session.py:94-95,392-398).
- Verified Codex CLI 0.174.0 auth behaviour from its source: CODEX_API_KEY takes precedence over auth.json; ChatGPT auth uses https://chatgpt.com/backend-api/codex and refreshes at https://auth.openai.com/oauth/token; refresh returns a new refresh token and reuses of the old one fail; concurrent processes are safe only when sharing one CODEX_HOME (auth.lock).
- Identified the required code changes for subscription auth: omit CODEX_API_KEY and OPENAI_BASE_URL in that mode, persist rotated auth.json, make the task/job egress allowlist and job write rules auth-mode aware, and update orchestrator status/model-listing which assume an API key.
- Found an unrelated gap: headless fixup attempts start fresh `codex exec` sessions (harness/codex.py:208-221 with --ephemeral), so a retry loses the previous turn's context.
- Tests were not run: this sandbox has no uv and no pytest/venv.
- Reviewed both Codex commits and verified Codex 0.174.0's auth behaviour. Tasks, ask, jobs and chat require OPENAI_API_KEY today; only browser sessions use ChatGPT/device-code sign-in. The safe Plus-friendly proposal is a `harness codex login` (device auth) into a persistent auth home, then reuse it for runs with auth.json copied in and refreshed tokens copied back under an exclusive lock; naive one-time auth.json copying fails because refresh tokens rotate. Also documented the current API-key limitation in README and recorded the egress, orchestrator UI, and headless-retry findings. Tests could not run here (no uv/pytest).

## Decisions

- Recommend a `harness codex login` command that runs `codex login --device-auth` against a dedicated persistent auth home (e.g. <state_dir>/codex), then reuse that login for tasks/jobs; do not ask the user to paste a browser token or copy auth.json by hand.
- Phase 1 (simple and safe): for subscription auth, hold an exclusive per-auth-home lock for the whole run, copy auth.json into the run's temp CODEX_HOME, and copy it back before release so rotated tokens survive. Serialize subscription runs and say why; API-key runs stay parallel.
- Phase 2 (if concurrency matters): share the persistent auth home itself (bind mount for local/podman, shared volume for cluster) and use per-run profile files for config, letting Codex's own auth.lock serialize refreshes.
- In subscription mode omit CODEX_API_KEY and OPENAI_BASE_URL, otherwise Codex selects API-key auth and/or sends ChatGPT credentials to api.openai.com. Egress must allow chatgpt.com and auth.openai.com; job writes must allow POST /backend-api/codex/responses* and /oauth/token.
- The orchestrator should report a "Codex subscription" status separately from openai_api_key, and Codex model suggestions must not require an API key.
- Rejected naive one-time auth.json copying: it breaks after the first token refresh.

## Open questions

1) Is serializing all ChatGPT-subscription Codex runs acceptable initially, or must task/job runs stay concurrent? 2) Which targets first: local/podman, SSH, cluster, or all? 3) CLI-only login (`harness codex login`), or also an orchestrator Settings device-code flow for cluster use?

## Next step

Answer the three scope questions (concurrency, targets, CLI vs orchestrator login), then implement the auth-home/lock/write-back path with tests and docs.
