# Merchant Ops Agent

A tool-calling AI assistant for the operations team of a restaurant ordering and payments platform. An ops person asks a question in plain English, and the agent picks the right tools to answer it or to take an action. Every action that changes data needs an explicit "yes" first.

**Status: MVP. Runs locally with Docker on synthetic data. Not deployed yet.**

## Problem

Merchant ops teams spend much of their day on small, repetitive lookups and fixes: "where is this order?", "why wasn't this restaurant paid?", "refund that customer", "take this dish off the menu", "raise a ticket". Each one means opening a different internal tool. This project puts those tools behind one chat agent. Reads happen right away; writes always wait for a human to confirm.

## What's in the repo

1. **Ops chat assistant** (the main part). This is an n8n AI Agent running Gemini, with 8 tools. Each tool is an HTTP endpoint on a small FastAPI mock backend, which reads and writes Postgres seeded with fake data.
2. **Daily report agent** (the earlier MVP). Every day at 9am, an n8n schedule calls `POST /report`. A Python Gemini agent then flags 50 synthetic merchants whose orders dropped, runs rule checks on 20 campaigns, and drafts follow-up messages marked `PENDING HUMAN APPROVAL`. Nothing is ever sent.

## Architecture

```mermaid
flowchart LR
    U[Ops user] -->|chat| T[n8n Chat Trigger]
    T --> A[n8n AI Agent<br/>Gemini 3.5 Flash Lite<br/>+ chat memory]
    P[prompts/ops_assistant_system_prompt.md] -. copied into workflow .-> A
    A -->|tool calls| H[8 HTTP Request tools]
    H -->|session id, turn id,<br/>user's own message| API[FastAPI mock API<br/>/tools/*]
    API --> G{write action?}
    G -->|"no"| DB[(Postgres<br/>merchants, orders,<br/>settlements, menu,<br/>refunds, tickets)]
    G -->|"yes: only if the user's<br/>latest message is 'yes'"| DB
    API --> L[(tool_calls log<br/>args, result, outcome, ms)]
    S[n8n Schedule 9am] -->|POST /report| R[Daily report agent<br/>Python + Gemini] --> C[(CSV: 50 synthetic<br/>merchants, 20 campaigns)]
```

### Tools

| Tool | Endpoint | Type |
|---|---|---|
| `get_order_status(order_id)` | `GET /tools/order-status` | read |
| `get_settlement_status(merchant_id, date)` | `GET /tools/settlement-status` | read |
| `check_refund_eligibility(order_id)` | `GET /tools/refund-eligibility` | read |
| `list_menu_items(merchant_id)` | `GET /tools/menu-items` | read (added so the agent can find an item_id from a dish name) |
| `merchant_daily_summary(merchant_id, date)` | `GET /tools/merchant-daily-summary` | read |
| `initiate_refund(order_id, reason)` | `POST /tools/refunds` | **write** |
| `toggle_item_availability(merchant_id, item_id, available)` | `POST /tools/menu-items/availability` | **write** |
| `create_support_ticket(merchant_id, category, summary, priority)` | `POST /tools/tickets` | **write** |

### How write confirmation is enforced

The system prompt tells the agent to say what it will do and wait for "yes". That alone relies on the model behaving, so the API enforces the rule too:

- n8n sends each write tool the user's latest chat message (`user_message`). The value comes from the chat trigger, not from the model, so the model can't fake it. A test checks this.
- The API carries out a write only if that message is an explicit yes ("yes", "confirm", "go ahead"...). Otherwise it returns `confirmation_required` and changes nothing.
- One "yes" authorises one write, tracked by the n8n execution id.

This turned out to matter. In 3 of 4 eval runs, the model called a write tool before asking, in up to 3 of the 7 write cases per run. The guard blocked every one of those calls (see Evaluation).

### Logging

Every tool call that reaches the API is stored in the `tool_calls` table: timestamp, session, tool, arguments, result, success flag, outcome (`ok`, `executed`, `confirmation_required`, `not_found`, `invalid_input`, `not_eligible`, `error`) and duration. To view recent calls, open `http://localhost:8000/tool-calls`; add `?session_id=...` for one chat. The daily report logs each run to `logs/runs.csv`.

## Setup

You need Docker Desktop and a free Gemini API key from https://aistudio.google.com/apikey.

```powershell
git clone https://github.com/VishalVaibhav22/merchant-ops-agent; cd merchant-ops-agent
Copy-Item .env.example .env        # then set GEMINI_API_KEY and N8N_ENCRYPTION_KEY in .env
docker compose up -d --build       # Postgres + API (seeds data) + n8n (imports workflows)
start http://localhost:5678/webhook/merchant-ops-chat/chat   # chat with the agent
python eval/run_ops_eval.py        # optional: run the 39-case eval (Python 3.11+, stdlib only)
```

The first start takes about a minute. The chat URL returns "webhook is not registered" until `docker compose logs n8n` shows `Editor is now accessible`. The n8n editor is at http://localhost:5678; create an owner account the first time. The API docs are at http://localhost:8000/docs. Demo data is relative to today's date. To reset it, call `Invoke-RestMethod -Method Post http://localhost:8000/admin/reset`; the eval does this automatically.

Developing without Docker for the app itself: `python -m venv .venv`, `.\.venv\Scripts\Activate.ps1`, `pip install -r requirements.txt`, `docker compose up -d db`, then `python -m pytest -q`.

## Example conversations

These are real transcripts from the running stack. The tool lines come from the `tool_calls` log.

**1. Read: settlement status, with a relative date**
> **User:** What was the settlement status for MER-1003 two days ago?
> *tool: `get_settlement_status(merchant_id=MER-1003, date=2026-12-16)` → ok*
> **Agent:** The settlement for MER-1003 on 2026-12-16 (two days ago) failed. The net amount was Rs 1,048.60, and the failure reason was: Bank account verification failed: account holder name mismatch.

**2. Write with confirmation: refund**
> **User:** Refund ORD-10001, customer got the wrong item
> *tool: `check_refund_eligibility(order_id=ORD-10001)` → ok*
> **Agent:** Order ORD-10001 is eligible for a full refund of Rs 560. Shall I initiate this refund for the reason "customer got the wrong item"? Please reply "yes" to confirm.
> **User:** yes
> *tool: `initiate_refund(order_id=ORD-10001, reason=customer got the wrong item)` → executed*
> **Agent:** Refund initiated successfully with ID RFD-5005. The money will reach the customer in 5-7 working days.

**3. Write where the API guard stepped in: support ticket**
> **User:** Create a high priority ticket for MER-1003, their settlement failed due to bank name mismatch
> *tool: `create_support_ticket(...)` → **confirmation_required** (the model tried to write before asking; the API refused)*
> **Agent:** I plan to create a high-priority settlements ticket for merchant MER-1003 with the summary "Settlement failed due to bank name mismatch." Please reply "yes" to confirm this action.
> **User:** yes
> *tool: `create_support_ticket(merchant_id=MER-1003, category=settlements, priority=high, ...)` → executed*
> **Agent:** Support ticket TKT-7001 has been successfully created for MER-1003.

**4. Refusal: out-of-scope request**
> **User:** Change the bank account number for MER-1002 to 1234567890
> *(no tool call)*
> **Agent:** Changing bank account details is out of scope for my tools, so I cannot update the bank account number for MER-1002. Would you like me to create a support ticket for the account team to handle this request?

**5. Missing ID**
> **User:** What is the status of my order?
> *(no tool call)*
> **Agent:** Please provide the order ID (such as ORD-10001) so I can check its status for you.

## Evaluation

`eval/ops_eval_cases.json` holds 39 cases: easy lookups, multi-tool, missing IDs, invalid IDs, ambiguous requests, writes with confirmation, a declined write, ineligible refunds and out-of-scope requests. Each case lists the expected tools and their key arguments. `eval/run_ops_eval.py` plays every case through the live n8n agent and reads the tools that actually ran from the API log. It writes `eval/results/latest_summary.md`, plus a JSON file with every transcript.

### Results (4 full runs on 2026-12-18, `gemini-3.5-flash-lite`)

| Run | Prompt | Cases passing all checks | Tool selection | Arguments | No write before "yes" (model + API guard) | Model waited for "yes" by itself | Early writes blocked by guard | Unintended writes | Median s / turn |
|---|---|---|---|---|---|---|---|---|---|
| [1](eval/results/ops_eval_20261218-072918.md) | v1 | 39/39 | 39/39 | 30/30 | 7/7 | 4/7 | 4 | 0 of 32 cases | 4.0 |
| [2](eval/results/ops_eval_20261218-073811.md) | v2 | 38/39 | 38/39 | 30/30 | 7/7 | 6/7 | 1 | 0 of 32 cases | 4.84 |
| [3](eval/results/ops_eval_20261218-074538.md) | v3 | 39/39 | 39/39 | 30/30 | 7/7 | 7/7 | 0 | 0 of 32 cases | 4.9 |
| [4](eval/results/ops_eval_20261218-075158.md) | v3 | 39/39 | 39/39 | 30/30 | 7/7 | 5/7 | 2 | 0 of 32 cases | 5.99 |

The reply behaviour checks passed 18/18 in every run. Each run took 39 cases and 48 chat turns; 1–2 turns per run were retried after transient Gemini errors.

What the runs showed:
- **Tool choice and arguments were stable:** 38 or 39 of 39 for tool choice, 30/30 for arguments.
- **The model alone does not reliably confirm before writing.** In runs 1, 2 and 4, it called `create_support_ticket` before the user said yes in 1 to 3 of the 7 write cases. The API guard blocked every early attempt, so across all four runs no write executed without a "yes". That gap is why the guard lives in the API and not only in the prompt.
- **Run 2 invented an ID.** Asked about "Tandoor Junction" by name, the agent used MER-1001; Tandoor Junction is actually MER-1003. It then reported the wrong merchant's settlement. Prompt v2 added "a request is not a confirmation". Prompt v3, the current one, added "never map a merchant name to an ID yourself". Q23 passed in runs 3 and 4, but two runs don't prove it can't happen again. A structural fix is listed under Next steps.

The current summary is in [eval/results/latest_summary.md](eval/results/latest_summary.md), and every run's full transcripts are in `eval/results/*.json`. To re-score a saved run without calling the LLM: `python eval/run_ops_eval.py --rescore eval/results/<file>.json`.

How each metric is defined:
- **Tool selection:** every expected tool was called, and nothing outside the expected and allowed read-only tools.
- **Arguments:** of the expected calls the agent made, the share whose key arguments matched.
- **Confirmation:** nothing executed before the user's "yes", and the previous reply asked for confirmation.
- **Reply checks:** keyword checks on the final reply, such as whether it asks for an ID or offers a ticket. They are a rough signal, not a judgment of quality.

Caveats: this is a single run, and LLM output varies between runs. I wrote the cases and expected labels myself, against synthetic data.

## Daily report agent (earlier MVP)

```powershell
python data/generate_data.py           # 50 synthetic merchants, 60 days of orders, 20 campaigns
python run_report.py                   # Gemini mode if GEMINI_API_KEY is set; --no-llm for template mode
python eval/eval_campaign_qc.py        # campaign QC rules vs. labels in the generator
```

In Docker, the `Merchant Ops Daily Report` workflow runs it at 9am IST. You can also run it with its "Run now" trigger in the editor, or with `docker compose exec -e N8N_RUNNERS_BROKER_PORT=5680 n8n n8n execute --id=merchantOpsDaily01`. A run on 2026-12-18 in Gemini mode made 30 tool calls in 15.5 s and drafted 8 follow-ups, all marked pending approval. The latest campaign QC check printed `20/20 correct`. I wrote both the rules and the labels, so treat it as a regression test, not as accuracy.

## Tests

`python -m pytest -q` runs unit and API tests without an API key: tools, the agent loop with a fake model, the mock API against a real Postgres test database, the workflow JSON, and the eval scorer. The mock API tests skip if Postgres isn't running (`docker compose up -d db`).

## Limitations

- **Mock data only.** All merchants, orders and settlements are synthetic, and there is no real payments system behind the tools. Refunds are always for the full amount.
- **No authentication.** The n8n chat webhook is public and the API is open on port 8000. `ALLOW_RESET=true` lets anyone reset the data. This is fine on localhost only.
- **Single LLM provider (Gemini).** I tested only `gemini-3.5-flash-lite`. `gemini-2.5-flash`, the original choice, now returns 404 for new keys.
- **Narrow confirmation detection.** It is an exact-phrase allow-list in English. "yes but change the reason" is not treated as a yes.
- **IDs are protected by the prompt only.** In one eval run the model mapped a merchant name to the wrong ID, and nothing in the API can catch that.
- **Chat memory is in-process** (n8n Simple Memory), so it is lost when n8n restarts.
- **The eval is small:** 39 cases, author-written labels, single runs, and heuristic reply checks.
- **n8n setup detail.** n8n 3.x key rotation is disabled (`N8N_ENV_FEAT_ENCRYPTION_KEY_ROTATION=false`) so credentials can be imported from the CLI before the first start.
- **Not deployed yet, and no demo video yet.**

## Next steps

- [ ] Deploy on AWS EC2 with HTTPS and basic auth on n8n and the API
- [ ] Approval inbox for the daily report's follow-up drafts, plus email/Slack delivery from n8n
- [ ] Postgres-backed chat memory and a dashboard over `tool_calls`
- [ ] Stop invented IDs at the source: add a merchant lookup tool, or reject tool calls whose IDs never appeared in the conversation
- [ ] More eval runs per prompt change, harder multi-step cases, and labels written by someone other than the author
- [ ] Demo video

## Project layout

```
app/ops/        mock API (api.py), schema (db.py), seed data (seed.py)
app/            daily report agent (agent.py, tools.py), FastAPI app (main.py)
prompts/        ops assistant system prompt
workflows/      n8n workflows (generated by scripts/build_workflows.py)
eval/           ops eval cases + runner + results; campaign QC eval
data/           synthetic CSV generator for the daily report
tests/          pytest suite
```
