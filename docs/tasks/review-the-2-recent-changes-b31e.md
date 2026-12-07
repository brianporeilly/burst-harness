# Task: review-the-2-recent-changes-b31e

## Goal

Review the 2 recent changes to add codex support, propose an easy way to authenticate codex for tasks or jobs. Note that I'm on a Plus subscription plan with openai.

## Constraints

- The user has ChatGPT Plus, not OpenAI API billing: tasks/jobs must be able to use Codex's ChatGPT sign-in, not require OPENAI_API_KEY.
- Keep the existing API-key path working.
- auth.json is a secret (access + rotating refresh token): never commit it or expose it to the agent's shell.
- Never run two independent copies of one auth.json concurrently: Codex rotates refresh tokens and a used token is rejected.

## Done

- Reviewed #103 (v0.79.0: headless Codex tasks) and #104 (v0.80.0: jobs/ask, chat, browser sessions); verified Codex CLI 0.174.0 auth behavior from source. Tasks, ask, jobs and chat previously required OPENAI_API_KEY; only browser sessions used ChatGPT sign-in.
- Implemented `harness codex login|status|logout` and the orchestrator Settings device-code flow. The ChatGPT login lives in `state_dir/codex/auth.json` (0600), is copied into each run's temporary CODEX_HOME, and rotated tokens are written back under a whole-run exclusive lock. API-key behavior remains available and parallel.
- Subscription runs omit CODEX_API_KEY/OPENAI_BASE_URL, use auth-mode-aware task/job egress and job write rules, and no longer require an API key for orchestrator status/model suggestions.
- Protected the login from Codex's own shell: subscription runs use a generated `default_permissions` profile denying the temporary Codex home, with no `--sandbox` (which would select the legacy policy and bypass it). The profile keeps workspace write + network, so containers no longer get full access in this mode. Subscription runs require Codex CLI >= 0.174.0, the version whose profile/auth behavior was verified.
- Fixed the headless retry gap: a fixup now resumes the same Codex thread (no `--ephemeral`), so it keeps the earlier turn's context.
- Updated README for the two auth modes, serialization, shared-volume behavior, container shell restrictions, and the residual same-target-user boundary.
- Verified: full serial suite 925 passed/8 skipped; CI-style `pytest -q -n 8` 925 passed/8 skipped; Ruff 0.15.0 and `git diff --check` pass. The sandbox CARGO_* overrides were unset for the env-sensitive test. Also verified the generated permission profile against Codex 0.174.0: the shell cannot read the protected auth directory.
- Reviewed CodeQL feedback on PR #105: alerts #17/#18 (exception text returned by /api/settings/codex and /api/settings/codex/login/{id}) and #19/#20 (URL substring assertions in tests/test_containers.py).
- Fixed CodeQL #17/#18: the two Codex Settings endpoints now return fixed public messages (STATUS_ERROR / CodexAuthError.public / CodexSignInExpired.public / LOGIN_SAVE_ERROR) instead of exception text; detailed failures are logged server-side. Fixed CodeQL #19/#20: the allowlist test uses exact set comparisons. Added 5 regression tests. Full serial suite 930 passed/8 skipped; pytest -q -n 8 930 passed/8 skipped; Ruff 0.15.0 and git diff --check pass.

## Decisions

- Implement `harness codex login` and the orchestrator Settings device-code flow by calling the same device endpoints and public client id as the Codex CLI. This avoids requiring the Codex CLI on the driver/orchestrator and never asks users to paste browser tokens or copy auth.json by hand.
- Phase 1: serialize subscription runs per auth home for the whole run, copy auth.json into the run's temporary CODEX_HOME, and copy the refreshed file back under the same lock before release. This is required because refresh tokens rotate; API-key runs stay parallel.
- Subscription runs use a generated Codex permissions profile to deny shell reads of the run's auth home, and omit `--sandbox` so Codex does not fall back to its legacy policy. The profile is workspace write + network on every target; containers no longer get full access in this mode. The version check is restricted to subscription mode to avoid changing API-key compatibility.
- In subscription mode omit CODEX_API_KEY and OPENAI_BASE_URL, allow chatgpt.com and auth.openai.com, and permit only the required backend/token POSTs in jobs. The orchestrator reports ChatGPT login separately from an API key and provides Codex model suggestions without one.
- Headless fixups resume the same Codex thread, matching interactive chat; a temporary CODEX_HOME is still removed after the run, so no session is retained.
- Rejected naive one-time auth.json copying and sharing independent copies concurrently.
- Fixed public messages for Settings errors: Codex Settings responses never include exception text; they use fixed messages and log the detail server-side. Expired device codes have their own fixed message. Why: CodeQL #17/#18 flagged str(err) flowing into /api/settings/codex and /api/settings/codex/login/{id}. Catching without binding the exception keeps paths, OS errors and other local detail out of the browser while preserving the useful expiry guidance. Instead of: Keeping sanitized exception text was rejected: CodeQL treats exception objects as stack-trace sources, and dynamic paths/details are not needed by the UI.

## Open questions

Resolved: subscription runs may be serialized initially; support local/podman/docker, SSH and cluster, with cluster the priority; provide `harness codex login` for direct targets and an orchestrator-driven device-code flow for cluster use.

## Next step

Confirm PR #105's CodeQL check is clean, then merge and sign in per the task's post-merge step.
