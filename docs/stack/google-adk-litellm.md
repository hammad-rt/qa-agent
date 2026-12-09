# Google ADK + LiteLLM (how qa-agent uses them)

Upstream: [ADK docs](https://google.github.io/adk-docs/), [LiteLLM connector](https://adk.dev/agents/models/litellm/), [adk-python](https://github.com/google/adk-python).

## Roles in this repo

| Role | Module | ADK usage |
|---|---|---|
| Planner / reviewer / judge | `agent_tester/agents/` | `LlmAgent` + `Runner` + `InMemorySessionService` |
| Tester (per app) | `agent_tester/agents/tester.py` | `LlmAgent` + Playwright `McpToolset` |
| Coordinator | `agent_tester/coordinator.py` | Plain code (not an ADK agent) |

Deterministic work (Redmine fetch, approvals, action log, math, reports) stays in fixed Python. The model only plans, navigates unfamiliar UI, and judges.

## Model factory

```python
# agent_tester/agents/llm.py
from google.adk.models.lite_llm import LiteLlm

LiteLlm(
    model=f"openai/{settings.llm_model}",  # e.g. openai/gemma4
    api_base=settings.llm_base_url,        # .../v1
    api_key=settings.llm_api_key,
    max_tokens=...,
    response_format={"type": "json_object"},  # when LLM_JSON_MODE=1
)
```

Rules that matter here:

- Always prefix with `openai/` so LiteLLM routes to an OpenAI-compatible `/v1/chat/completions`.
- Parameter is `api_base`, not `base_url`.
- `api_base` must include `/v1`.
- JSON mode is for planner / reviewer / judge only; testers need free-form tool calls.
- Cap concurrency with `LLM_MAX_CONCURRENCY` (semaphore in `run_agent`).
- Retries (`retry=True`) are only for side-effect-free agents. Never auto-replay a tester turn that already changed data — pause and `resume` instead.

## MCP toolset pattern

```python
from mcp import StdioServerParameters
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StdioConnectionParams

McpToolset(connection_params=StdioConnectionParams(
    server_params=StdioServerParameters(
        command="npx",
        args=["-y", "@playwright/mcp@latest", "--user-data-dir", profile, ...],
        env=os.environ,  # need DISPLAY / WAYLAND_DISPLAY for headed login
    ),
    timeout=60,
))
```

Known ADK issue: MCP sessions historically could recreate per tool call and close the browser. This project keeps one toolset / profile per app for the run (`runs/<run>/profiles/<app>`). If logins vanish mid-case, check ADK MCP session persistence first.

## Env knobs

| Variable | Purpose |
|---|---|
| `LLM_BASE_URL` | OpenAI-compatible base (`https://…/v1`) |
| `LLM_MODEL` | Model id without `openai/` prefix |
| `LLM_API_KEY` | Often `none` for internal vLLM |
| `LLM_JSON_MODE` | `1` enables `response_format=json_object` |
| `LLM_MAX_TOKENS` | Planner/judge reply budget (server default may be 512) |
| `LLM_PLANNER_TIMEOUT_S` | `90`: the planner and plan reviewer give up on one silent model call after this many seconds (`timeout=` on the LiteLLM call). They use no LiteLLM or OpenAI-client retries; `with_retries` makes one retry, so a dead gateway costs 2 requests. `0` = no limit |
| `LLM_TIMEOUT_S` | `0` (no limit): the same for every other job (tester, judge, vision) |
| `TESTER_MAX_TOKENS` | Tester reply budget (smaller to protect context) |
| `TESTER_KEEP_PAGE_READS` | How many page reads stay in tester history |
| `TESTER_MAX_PAGE_CHARS` | Truncate page text before it hits the model |
| `TESTER_COMPACT` | `1` (default): above the threshold, older long notes/tool results are shortened in the request only (originals in `history_archive/`, readable with the `recall_history` tool); dropped page reads get a recallable stub. `0` = off, as before |
| `TESTER_COMPACT_THRESHOLD_TOKENS` | `40000` (of the 65,536 window), estimated as characters / `TESTER_CHARS_PER_TOKEN` (3.5) |
| `TESTER_KEEP_RECENT_EVENTS` | `12` newest messages are never shortened |
| `TESTER_CASE_LEDGER` | `1` (default): a code-built case ledger (steps, values, notes, errors, evidence, current URL) is the last model message; `0` = off, as before |

## Upgrade / security notes

- ADK requires `litellm>=1.84`. Avoid 1.82.7 / 1.82.8 (supply-chain advisory, Mar 2026).
- Import ADK lazily so offline unit tests can run without the heavy stack.
- There is no local fallback LLM: if the host does not resolve, fail fast (`model_host_ok`) and pause the run.
