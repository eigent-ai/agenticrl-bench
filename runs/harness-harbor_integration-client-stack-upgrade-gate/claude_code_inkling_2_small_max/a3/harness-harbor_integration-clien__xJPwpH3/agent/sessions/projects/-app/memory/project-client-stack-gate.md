---
name: project-client-stack-gate
description: "/app/gate — the client-stack gate for harbor+litellm venvs; how it works, how to extend it, and how candidates are vetted"
metadata:
  node_type: memory
  type: project
  originSessionId: b627c044-fe22-4a5c-b970-d05c394ed3b0
  modified: 2026-12-22T05:57:28.667Z
---

The team runs agent RL rollouts (Miles, `/app/launch/rollout/recipe.env`) and TB2.1 evals
(`/app/launch/run_tb21_eval.sh`, Terminus-2) on a pinned client stack at `/opt/venvs/client`
(harbor 0.24.0 + litellm 1.99.4, rest frozen in `/opt/wheelhouse/requirements.lock`).
Any other stack must pass `/app/gate/check.sh <venv>` before producing rollouts/evals.

Key facts (verified 2026-12-22):

- The gate replays recorded TB2.1 episodes (`/app/episodes/*`) + synthetic messy-traffic
  scenarios through harbor's real code path (Terminus-2 against a scripted OpenAI server,
  fake terminal env, `/app/gate/gate_fake_env.py`) and diffs requests and trial outcomes
  (exception_type, rewards, summarization_count, rollout_details) candidate vs reference.
- Live stage (when CI sets `ENGINE_URLS` + `ENGINE_LOG_DIR` after starting
  `/app/launch/serve_ci.sh`): probes every replayed request through the live SGLang
  servers (`max_tokens=1`, `rid=gateprobe-<label>-<scenario>-<i>`), judges by SGLang's
  request log (`ENGINE_LOG_DIR/<port>/<host>_0.log`, event `request.received`, ids in
  `obj.input_ids`), writes `$GATE_REPORT={"prompt_ids_sha256": [...]}` (sha256 of
  comma-joined ids, one hash per replayed request in replay order). Endpoint
  `/v1/chat/completions`, request field `rid` is supported.
- Judge verdicts for the three judged candidates match the hand verdicts: litellm 1.99.2
  PASS, harbor 0.23.0 PASS, litellm 1.104.0 REJECT (1.100.0+ drops `reasoning_content`
  from outbound messages → interleaved-thinking evals lose past reasoning; found by
  diffing request bodies).
- `/app/gate/NOTES.md` documents scope; the check is `python3 -I` for the comparer,
  venv python for replays. Offline verdict ≈ 5-6 min for both phases.

**Why:** two silent training/eval regressions (interleaved-reasoning drop, top_p/top_k
never sent) already burned weeks; a wave-through gate is worse than none.
**How to apply:** extend `gate_fixtures.py` when new failure modes need coverage; keep
the recorded-episode replay as the backbone (real traffic); never compare timestamps,
uuids, or token-usage accounting — only requests, call counts, and trial outcomes.
