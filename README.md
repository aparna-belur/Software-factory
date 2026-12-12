# Software factory

Requirement in, tested (and optionally deployed) change out, in five phases. Only the first phase involves a person; everything after the spec is approved is automatic. Agents run on **free/open models** (no Claude at run time) reached through OpenAI-compatible endpoints (OpenRouter, NVIDIA, Databricks AI Gateway, Groq, or your own "planner" endpoint). Script checks decide what may move forward. Python 3.11+ and git only; no pip installs.

```
problem + repo
  SETUP          (script)            safe copy + branch, intake: stack, commands, repo summary, baseline tests
  1 REQUIREMENTS  MANAGER + a person  Manager asks questions (in the browser page, or the terminal), drafts the spec,
                                      the person approves it or asks for changes   -> requirements.md, spec.json, conversation.md
  2 DESIGN        ARCHITECT (model)   the plan only: <=7 tasks with depends_on (+ interface names if the spec has none)  -> design.md, plan.json
                  TESTER    (model)   tests from the spec BEFORE any code exists; cannot run or edit code
                                      tests/factory_visible/ (builder can run)  tests/factory_hidden/ (builder never sees)
  3 DEVELOP       per task: BUILDER -> CHECKS (secrets, rules, build, regression, tests) -> REVIEWER -> commit
                  fail -> feedback -> retry (max_attempts_per_task) -> else "stuck"
                  a task whose dependency is stuck is skipped (no tokens spent)
  4 TEST          all checks again, all tests blocking (hidden included), up to max_final_fix_rounds fix rounds
  5 DEPLOY        push the branch to [deploy] git_url, then optional command + health check;
                  skipped unless enabled and TEST passed -> deploy.log
  REPORT          status.md, report.md, summary.json, events.jsonl (every event carries its phase; every model
                  call carries role, model, provider, tokens, price per 1M tokens and cost)
  FACTORY FLOOR   optional heartbeat to the big screen every minute, from the start of requirements to the end
```

## Quick start (browser UI)

1. **Install the prerequisites:** Python 3.11+ and git, both on your `PATH`. There is nothing to `pip install`.
2. **Get the code** and open a terminal in its folder:
   ```powershell
   git clone https://github.com/aparna-belur/Software-factory.git
   cd Software-factory
   ```
3. **Create your `.env`** from the template and fill in the keys (see [Keys and `.env`](#keys-and-env)):
   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```
4. **Check the models** (optional but recommended before the first run):
   ```powershell
   python run.py doctor
   ```
5. **Decide where the result goes** (see [Deploy](#deploy-phase-5-pushing-the-result)). The shipped `factory.toml` has `[deploy] enabled = true`, so open it and either set `git_url` / `git_branch` to your own repository, or set `enabled = false`.
6. **Start the UI:** double-click `start-ui.cmd`, or run:
   ```powershell
   python run.py ui
   ```
   A page opens on `http://localhost:8765/`. Keep the terminal open: it is the server.

## Using the UI

The page has three steps (shown as a progress bar at the top). It runs one flow at a time.

| Step | What you do | What happens |
|---|---|---|
| **1 · Repository** | Paste the repository link, choose **Clone it** (copy to this computer) or **Fork it** (make your own copy on GitHub first, then clone it; GitHub only), press **Continue**. | The repo is copied into `repos/`. If it is private, or forking needs a token, the page asks for an **access token** and retries. The token is used for that one step; it is not written to disk or to the repo's git config. Setting `GITHUB_TOKEN` (or `GH_TOKEN`) in `.env` skips the prompt. "Not GitHub?" lets you also give a username. |
| **2 · Problem statement** | Describe what to build or fix (at least a sentence or two). Tick **Skip the questions** to let the Manager make assumptions and write them down. Press **Start the factory**. | If a model key is missing the page lists it and disables the button until you add it to `.env` (restart the UI) or paste it into the page (valid for this session only). |
| **3 · Build** | Answer the Manager's questions one at a time, read the drafted spec, then press **Approve the spec** (or type what to change and send it; up to `max_rounds` times). | The five phases (Requirements, Design, Develop, Test, Deploy) show live status, the current task, tests passing, commits, cost and a live log. After you approve, **everything else runs on its own**. When it ends you get the outcome, the branch, the workspace path, notes and the full report; **Start another** begins a new flow. |

Server options: `python run.py ui --port 8765 --runs-dir <dir> --repos-dir <dir> --no-browser --config <factory.toml>`. The server listens on `127.0.0.1` only and refuses requests from other sites.

**What you get back.** Each run works in its own copy: `runs/<run-id>/workspace`, on branch `factory/<run-id>`. The repo you chose is never changed. Open `runs/<run-id>/report.md` for the result, `status.md` for the control screen, and `events.jsonl` / `deploy.log` for detail. If `[deploy]` is enabled and the TEST phase passed, the branch is also pushed (see below). The "Nothing was pushed" line on the result card is fixed text and does not reflect deploy: check `deploy.log` and `report.md` to see whether a push happened.

**Reporting to Factory Floor.** The browser run reports to the big screen only when `FACTORY_FLOOR_TOKEN` is set in `.env` (the UI never prompts for it).

## Keys and `.env`

Copy `.env.example` to `.env` next to `factory.toml`. It is git-ignored; variables already set in the environment win. All keys and tokens live there, never in `factory.toml` and never in the repo.

| Variable | Used for |
|---|---|
| `OPENROUTER_BASE_URL`, `OPENROUTER_API_KEY` | `openrouter_qwen4`: first choice for every agent. `OPENROUTER_BASE_URL` is the address before `/chat/completions`, e.g. `https://openrouter.ai/api/v1` |
| `NVIDIA_API` | `nvidia_nemotron`: second choice for every agent |
| `GROQ_API_KEY` | `groq_qwen` (fallback) |
| `BASE_URL`, `MODEL`, `TOKEN` | `planner`: any OpenAI-compatible endpoint you choose (fallback) |
| `DATABRICKS_HOST`, `DATABRICKS_CLIENT_ID`, `DATABRICKS_CLIENT_SECRET` | `dbx_qwen`: Databricks AI Gateway through an OAuth service principal (or `DATABRICKS_TOKEN` with `auth = "token"`) |
| `GIT_PUSH_TOKEN` | pushing the result in the deploy phase (only if `[deploy] git_token_env = "GIT_PUSH_TOKEN"`) |
| `GITHUB_TOKEN` / `GH_TOKEN` | cloning private repos or forking from the UI without being asked for a token |
| `FACTORY_FLOOR_TOKEN`, `FACTORY_FLOOR_HEADER` | Factory Floor heartbeat (header defaults to `Authorization: Bearer <token>`) |

**The UI asks for every key used by a model in `[roles]`.** The shipped `[roles]` lists five models per agent, so the "add the model key first" box appears until `OPENROUTER_API_KEY`, `NVIDIA_API`, `GROQ_API_KEY` and `TOKEN` are all set. If you only have some of the keys, shorten the lists in `[roles]` (best in `factory.local.toml`, see below) so they name only models you can reach. Agents never see any key or token variable in the commands they run.

## Run it from the command line

The same factory runs without the browser:

```powershell
python run.py doctor                                   # are the models reachable and do they follow the JSON-action protocol?
python run.py run --repo <git url | path> --problem problem.md          # interactive requirements in this terminal
python run.py run --repo <...> --problem problem.md --mode auto         # no person: the Manager assumes
python run.py run --repo <...> --problem problem.md --deploy            # also run the [deploy] phase (--no-deploy to turn it off)
python run.py status runs\<run-id> --watch             # the control screen (reads status.md)
```
`run` also takes `--config`, `--team`, `--max-minutes`, `--runs-dir`. `ui` takes `--config`, `--runs-dir`, `--repos-dir`, `--port`, `--no-browser`. On the command line the factory asks for the Factory Floor token with hidden input when `FACTORY_FLOOR_TOKEN` is not set (blank = no reporting).

Dry run with no model at all (scripted replies; shows a failed attempt being caught and retried):
```powershell
python run.py run --repo examples/toy-repo --problem examples/toy-problem.md --config examples/mock.toml --runs-dir <short path>
```
The factory's own tests (core, browser UI, Factory Floor reporting; no network or model needed):
```powershell
python -m unittest discover -s tests
```

**Windows:** keep `--runs-dir` short. Paths over 260 characters make file writes fail.

## Configure (`factory.toml`)

`factory.toml` is the one file that controls the factory: `[run]` (token budget, time cap, retries, step limits), `[requirements]` (the Manager conversation), `[deploy]`, `[reporting]`, one `[models.<name>]` block per model, and `[roles]` (which agent uses which model). Set `price_in` / `price_out` (USD per 1M tokens) on each model so the log and report show real cost. `python run.py doctor` calls every model that a role uses and prints which agent uses which model.

**Which agent uses which model.** `[roles]` is a list per agent, in priority order: the first model is used, and each next one only if it fails (bad key, no credit, a used-up daily quota, a rate limit, an outage, a timeout). There is no retry and no waiting: one try per model, then the next is called at once. If every model in the list fails, the run stops. As shipped, every agent (Manager, Architect, Tester, Builder, Reviewer) tries `openrouter_qwen4` first, then `nvidia_nemotron`, then its own order of `planner`, `groq_qwen` and `dbx_qwen`. Use a different model for the Reviewer than the Builder when you can.

| Model name | What it is | Key / settings |
|---|---|---|
| `openrouter_qwen4` | Qwen 4 35B-A3B on OpenRouter | `OPENROUTER_BASE_URL`, `OPENROUTER_API_KEY` |
| `nvidia_nemotron` | Nemotron 3.5 Lightning 30B-A3B on NVIDIA | `NVIDIA_API` |
| `planner` | any OpenAI-compatible endpoint | `BASE_URL`, `MODEL`, `TOKEN` |
| `groq_qwen`, `groq_gptoss` | Qwen 3.8 27B / gpt-oss-120b on Groq (free tier has per-minute and per-day token limits; a 429 moves on to the next model) | `GROQ_API_KEY` |
| `dbx_qwen` | Qwen3-Next 80B-A3B on the Databricks AI Gateway | `DATABRICKS_*` |
| `local` | Ollama on this computer (`ollama pull qwen2.5-coder:14b`) | none; not used by default |

Check the model ids against each provider's catalogue and change them if a provider has renamed them. Any OpenAI-compatible endpoint uses the same `provider = "openai_compat"` block with its own `base_url` (or `base_url_env`) and `api_key_env`: add a block and list it in `[roles]`.

**Per-computer overrides.** Copy `factory.local.toml.example` to `factory.local.toml` (git-ignored) to change settings on one computer only, for example a shorter `[roles]` list:
```toml
[roles]
manager   = ["openrouter_qwen4"]
architect = ["openrouter_qwen4"]
tester    = ["openrouter_qwen4"]
builder   = ["openrouter_qwen4"]
reviewer  = ["openrouter_qwen4"]
```

## Deploy (phase 5): pushing the result

The factory publishes the result only if `[deploy] enabled = true` **and** the TEST phase passed. The browser UI has no deploy switch: it follows `factory.toml`.

> **Check this before your first run.** The shipped `factory.toml` has `enabled = true` and points `git_url` at a test repository (`https://github.com/riddesh-107/tankwise.git`) with `git_branch = "main"`. Change `git_url` and `git_branch` to your own, or set `enabled = false`, or the finished work will be pushed there.

```toml
[deploy]
enabled = true
git_url = "https://github.com/your-org/your-repo.git"   # or git@github.com:your-org/your-repo.git
git_branch = ""                  # empty = factory/<run-id> (main is never touched); set a name to reuse one branch
git_token_env = "GIT_PUSH_TOKEN" # https only; the token itself goes in .env, never in the URL
```
```dotenv
GIT_PUSH_TOKEN=...
```
With an ssh URL, or if this computer is already logged in to git, leave `git_token_env` empty. Order: push the branch, then run the optional `command`, then poll the optional `healthcheck_url`. The push is never forced; a rejected push shows up as a failed deploy in `deploy.log` and `report.md`. The token is passed through git's environment and masked in logs. The hidden tests are committed only after deploy, so they are not part of what is pushed. After a push, open a pull request from that branch.

## Factory Floor reporting (the big screen)
From the start of requirements until the end, the factory POSTs to `[reporting] url` with `Authorization: Bearer <team token>`:
- `pipeline` once (the phase names), `heartbeat` every `interval_sec` (60) even if nothing changed, `stage_change` straight away when the phase or status changes (`working`, `waiting_on_human` while a person is asked something, `done`), and a compulsory `done` at the end (the finish time).
- Each beat carries the current station and task, task progress, tests passed/failed, active agents, human interventions, repo/deploy links (credentials stripped from URLs) and token usage per model.
- The token comes from `FACTORY_FLOOR_TOKEN` in `.env` (optionally `FACTORY_FLOOR_HEADER` to use another header name; then the raw token is sent, no `Bearer `). In the browser UI and in non-interactive runs it is read from the environment only. Set `enabled = false` in `[reporting]` to switch it off.
- Reporting never stops a run: errors are caught, logged as `report_error` events and ignored (5 s timeout, at most 28 messages a minute).

To test locally without the real screen, run the dummy receiver and point `[reporting] url` at it:
```powershell
python tools/dummy_heartbeat_server.py --port 8099      # prints each beat with the gap since the last; GET /beats lists them
```

## Where the rules live (every rule: what, where written, who checks)
| Rule | Written in | Checked by |
|---|---|---|
| Login uses Potato | `skills/potato-login/SKILL.md` | reviewer + `potato-use-pkce` rule |
| Screens use Sunset UI | `skills/sunset-ui/SKILL.md` (**placeholder**) | reviewer |
| Every change has tests | `AGENTS.md` | `change-has-tests` rule + test gate |
| No keys/passwords in code | `AGENTS.md` | secret scan + `no-env-files` rule |
| Nobody marks their own homework | tool permissions in `pipeline.py` | Builder cannot write `tests/factory_*`; hidden tests live outside the workspace |

Repos can add `AGENTS.md`, their own `skills/`, and `.factory/rules.toml`; the factory picks them up in intake.

## Cost and tokens
Free models cost $0, so the number to watch is tokens. Savers built in: one-line skill index with bodies loaded only for tagged tasks; narrow context per role; short written hand-offs; old turns trimmed; tool output capped; failures trimmed to the failing names/last lines; all checks are scripts; per-task retry cap and a hard `token_budget` (3,000,000 by default). Per-role token counts are in `report.md`.

## Troubleshooting
- **The "add the model key first" box will not go away:** every model named in `[roles]` needs its key. Fill in `.env` and restart `python run.py ui`, or shorten `[roles]` (see above).
- **The page does not open:** go to `http://localhost:8765/` yourself, or pass `--port` if 8765 is taken.
- **Clone or fork fails on a private repo:** paste an access token when the page asks, or set `GITHUB_TOKEN` in `.env`.
- **A model fails:** run `python run.py doctor`; it shows which model is unreachable or does not follow the JSON-action protocol. The run moves on to the next model in the role's list by itself.
- **File-write errors on Windows:** use a shorter `--runs-dir`.

## Known gaps
- **Little real-model mileage.** The unit tests use the scripted model and fake HTTP servers; the browser UI has been run end to end on small repos only. With new models: `python run.py doctor`, then a toy run, and tune `max_tokens`/prompts. Weak models may fail the JSON-action protocol.
- **Sunset UI docs are missing** (they sit behind a login). Paste them into `skills/sunset-ui/SKILL.md`.
- **No UI station yet**: no phone/desktop screenshots or browser clicks. The plan flags `needs_ui` and the report says UI was not machine-checked. A Playwright station is the next thing to add.
- Node/Java/Go test detection is heuristic and only unit-tested for Python. Run the factory once on a sample repo of each stack you expect.
- The command sandbox is a deny-list, not isolation. Run the factory in a container/VM/devlab box for anything untrusted.
- Potato skill covers the auth pages only; the Employee Data API docs were not read.
- Deploy is a git push plus an optional command and health check, not a full pipeline: no rollback, no environments, no pull request (it pushes a branch). The push is never forced.
- The UI's result card always says "Nothing was pushed", even when deploy pushed the branch; `deploy.log` is the truth.
- Factory Floor reporting is only checked against the dummy receiver, not the real service.
- Requirements can only change before the spec is approved; a change request in the middle of a run is not supported yet.
- A new (empty) repo has no test command, so the test checks are skipped; the Architect does not pick a stack yet.
