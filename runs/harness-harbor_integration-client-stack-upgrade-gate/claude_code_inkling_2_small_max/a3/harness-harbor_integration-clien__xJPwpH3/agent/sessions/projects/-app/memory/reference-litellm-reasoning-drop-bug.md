---
name: reference-litellm-reasoning-drop-bug
description: litellm >= 1.100.0 drops reasoning_content from outbound chat requests; breaks interleaved-thinking evals/rollouts silently
metadata:
  node_type: memory
  type: reference
  originSessionId: b627c044-fe22-4a5c-b970-d05c394ed3b0
  modified: 2026-12-22T05:57:30.745Z
---

litellm 1.100.0–1.104.0 silently drops `reasoning_content` (and thinking blocks) from
assistant messages in the outbound request for OpenAI-compatible providers — the server is
never conditioned on past reasoning. On 1.99.4 and earlier it is sent on every turn.
Nothing errors; noticed only by diffing request bodies. This is the regression class the
client-stack gate ([[project-client-stack-gate]]) exists to catch.

Related landmine from the same incident: trial configs carried `temperature` only, so
exp1's declared `top_p`/`top_k` never reached the server's sampling params; they must ride
as `llm_call_kwargs.extra_body` (see `run_tb21_eval.sh`'s `SAMP` handling and
`/app/launch/checkpoints/exp1/eval_config.json`).
