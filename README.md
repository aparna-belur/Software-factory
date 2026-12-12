# Software factory

Requirement in, tested (and optionally deployed) change out, in five phases. Only the first phase involves a person; everything after the spec is approved is automatic. Agents run on **free/open models** (no Claude at run time): the Manager and Reviewer use Qwen on Groq, the Architect, Tester and Builder use a "planner" model from any OpenAI-compatible endpoint you set in `.env`. Script checks decide what may move forward. Python 3.11+ and git only; no pip installs.

```
problem.md + repo
  SETUP          (script)            safe copy + branch, intake: stack, commands, repo summary, baseline tests
  1 REQUIREMENTS  MANAGER + a person  Manager asks questions in the terminal, drafts the spec, the person
                                      approves it or asks for changes   -> requirements.md, spec.json, conversation.md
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

## Run it from the browser (no command line after the first launch)
Double-click `start-ui.cmd` (or `python run.py ui`). A page opens on `http://localhost:8765/` with three steps (the browser run reports to Factory Floor when `FACTORY_FLOOR_TOKEN` is set in `.env`):
1. **Repository**: paste the link and choose **Clone** or **Fork** (fork is GitHub only). If the repo is private, or forking needs a token, the page asks for an access token and retries. Tokens are used for that one step; they are not written to disk or to the repo's git config. Setting `GITHUB_TOKEN` in `.env` skips the prompt. Repos are kept in `repos/` (git-ignored).
2. **Problem statement**: type it in. Tick "skip the questions" to let the Manager assume. If the model key (e.g. `GROQ_API_KEY`) is missing the page asks for it for this session.
3. **Build**: the five phases, live status and log. The Manager's questions and the spec approval appear in the page; after you approve, the rest runs on its own. The result is a branch in the run's workspace; nothing is pushed.

The server listens on 127.0.0.1 only and refuses requests from other sites. It runs one flow at a time. Options: `--port`, `--runs-dir`, `--repos-dir`, `--no-browser`.

## Run it from the command line

```powershell
python run.py doctor                                   # are the models reachable and do they follow the JSON-action protocol?
python run.py run --repo <git url | path> --problem problem.md          # interactive requirements in this terminal
python run.py run --repo <...> --problem problem.md --mode auto         # no person: the Manager assumes
python run.py run --repo <...> --problem problem.md --deploy            # also run the [deploy] phase
python run.py status runs\<run-id> --watch             # the control screen (reads status.md)
```
Dry run with no model at all (scripted replies; shows a failed attempt being caught and retried):
```powershell
python run.py run --repo examples/toy-repo --problem examples/toy-problem.md --config examples/mock.toml --runs-dir <short path>
python -m unittest discover -s tests                   # the factory's own tests (core, browser UI, Factory Floor reporting)
```
`run` also takes `--config`, `--team`, `--max-minutes`; `ui` takes `--config`, `--runs-dir`, `--repos-dir`, `--port`, `--no-browser`.

**Windows:** keep `--runs-dir` short. Paths over 260 characters make file writes fail.

## Configure (`factory.toml`)
One model is enough. Set `roles.<agent>` to a list: first is primary, the rest are fallbacks: any failure (rate limit, quota, outage, timeout) moves to the next model at once, with no retry or waiting. Use a different model for the Reviewer than the Builder when you can. Token budget, time cap, retries and step limits are in `[run]`; the requirements conversation in `[requirements]`; the deploy step in `[deploy]`; Factory Floor reporting in `[reporting]`. Set `price_in` / `price_out` (USD per 1M tokens) on each model so the log and report show real cost.

Copy `.env.example` to `.env` next to `factory.toml` and fill it in (it is git-ignored; variables already set in the environment win). All keys and tokens live there, never in `factory.toml`.

**Which agent uses which model** (`[roles]` in `factory.toml`):
| Agent | Model | Why |
|---|---|---|
| Manager, Reviewer | `groq_qwen` (Qwen on Groq) | short chat / one small diff per task; the Reviewer never shares a model with the Builder |
| Architect, Tester, Builder | `planner` | they send the most tokens; Groq's free per-minute limit made them pause for minutes |

The **planner** model is read from `.env`, so nothing sensitive is in the repo: `BASE_URL` (the address before `/chat/completions`, e.g. `https://host/v1`), `MODEL` and `TOKEN`.

**Groq** (Manager and Reviewer). Add your key to `.env`:
```dotenv
GROQ_API_KEY=gsk_...
```
Groq uses the OpenAI chat protocol, so its models are plain `provider = "openai_compat"` blocks with `base_url = "https://api.groq.com/openai/v1"` and `api_key_env = "GROQ_API_KEY"`. `factory.toml` defines `groq_gptoss` (`openai/gpt-oss-120b`) and `groq_qwen` (`qwen/qwen3.8-27b`); the shipped `[roles]` use only `groq_qwen` and `planner`, and you can add a second name to a role as a fallback. Check the model ids against https://console.groq.com/docs/models and change them if Groq has renamed them. Free-tier Groq has per-minute token limits: a 429 is waited out on the same model (as long as the provider asks), and a fallback is tried only if a model keeps failing. Then:
```powershell
python run.py doctor        # calls every model once, prints which agent uses which model
```
**Other providers.** Any OpenAI-compatible endpoint uses the same `openai_compat` block with its own `base_url` and `api_key_env`; `factory.toml` also has a `local` block for Ollama on this computer (`ollama pull qwen2.5-coder:14b`). Add a block and list it in `[roles]`. `factory.local.toml` (git-ignored, see `factory.local.toml.example`) overrides settings for one computer only. The Databricks AI Gateway / Model Serving client (`provider = "databricks"`, OAuth service principal or personal access token) is still in `factory/llm.py` but no longer configured by default. Agents never see any `GROQ_*`, `TOKEN`, `DATABRICKS_*` or other key/token variable in the commands they run. No Claude models at run time (Buildathon rule).

## Push the result to your git repo (deploy phase)
Each run works in its own copy (`runs/<id>/workspace`, branch `factory/<id>`); the repo you pass in is never changed. To have the factory publish the result when everything passes, fill in `[deploy]` in `factory.toml`:
```toml
[deploy]
enabled = true
git_url = "https://github.com/your-org/your-repo.git"   # or git@github.com:your-org/your-repo.git
git_branch = ""                  # empty = factory/<run-id>; set a name to reuse one branch
git_token_env = "GIT_PUSH_TOKEN" # https only; the token itself goes in .env, never in the URL
```
```dotenv
GIT_PUSH_TOKEN=...
```
or run with `--deploy` (`--no-deploy` to turn it off) after setting `git_url`. Deploy is off in the code's defaults; the shipped `factory.toml` turns it on and points `git_url` at a test repository, so change `git_url` (or set `enabled = false`) before your own runs. With an ssh URL, or if your machine is already logged in to git, leave `git_token_env` empty. The push only happens if the TEST phase passed, goes to `git_branch` (default: the run's own branch, so `main` is never touched unless you name it), and is never forced; a rejected push shows up as a failed deploy in `deploy.log` and `report.md`. The token is passed through git's environment and masked in logs. The hidden tests are committed only after deploy, so they are not part of what is pushed. Then open a pull request from that branch.

## Factory Floor reporting (the big screen)
From the start of requirements until the end, the factory POSTs to `[reporting] url` with `Authorization: Bearer <team token>`:
- `pipeline` once (the phase names), `heartbeat` every `interval_sec` (60) even if nothing changed, `stage_change` straight away when the phase or status changes (`working`, `waiting_on_human` while a person is asked something, `done`), and a compulsory `done` at the end (the finish time).
- Each beat carries the current station and task, task progress, tests passed/failed, active agents, human interventions, repo/deploy links (credentials stripped from URLs) and token usage per model.
- The token comes from `FACTORY_FLOOR_TOKEN` in `.env` (optionally `FACTORY_FLOOR_HEADER` to use another header name; then the raw token is sent, no `Bearer `). On the command line, if it is not set the factory asks for it with hidden input (blank = no reporting); in the browser UI and in non-interactive runs it is read from the environment only. Set `enabled = false` in `[reporting]` to switch it off.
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
Free models cost $0, so the number to watch is tokens. Savers built in: one-line skill index with bodies loaded only for tagged tasks; narrow context per role; short written hand-offs; old turns trimmed; tool output capped; failures trimmed to the failing names/last lines; all checks are scripts; per-task retry cap and a hard `token_budget`. Per-role token counts are in `report.md`.

## Known gaps
- **Little real-model mileage.** The unit tests use the scripted model and fake HTTP servers; the browser UI has been run end to end on small repos only. With new models: `python run.py doctor`, then a toy run, and tune `max_tokens`/prompts. Weak models may fail the JSON-action protocol.
- **Sunset UI docs are missing** (they sit behind a login). Paste them into `skills/sunset-ui/SKILL.md`.
- **No UI station yet**: no phone/desktop screenshots or browser clicks. The plan flags `needs_ui` and the report says UI was not machine-checked. A Playwright station is the next thing to add.
- Node/Java/Go test detection is heuristic and only unit-tested for Python. Run the factory once on a sample repo of each stack you expect.
- The command sandbox is a deny-list, not isolation. Run the factory in a container/VM/devlab box for anything untrusted.
- Potato skill covers the auth pages only; the Employee Data API docs were not read.
- Deploy is a git push plus an optional command and health check, not a full pipeline: no rollback, no environments, no pull request (it pushes a branch). The push is never forced.
- Factory Floor reporting is only checked against the dummy receiver, not the real service.
- Requirements can only change before the spec is approved; a change request in the middle of a run is not supported yet.
- A new (empty) repo has no test command, so the test checks are skipped; the Architect does not pick a stack yet.
