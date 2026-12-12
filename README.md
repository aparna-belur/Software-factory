# Software factory

Requirement in, tested (and optionally deployed) change out, in five phases. Only the first phase involves a person; everything after the spec is approved is automatic. Agents run on **free/open models** served by Groq by default (no Claude at run time), and script checks decide what may move forward. Python 3.11+ and git only; no pip installs.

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
```

## Run it from the browser (no command line after the first launch)
Double-click `start-ui.cmd` (or `python run.py ui`). A page opens on `http://localhost:8765/` with three steps:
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
python -m unittest discover -s tests                   # the factory's own 42 tests
```
**Windows:** keep `--runs-dir` short. Paths over 260 characters make file writes fail.

## Configure (`factory.toml`)
One model is enough. Set `roles.<agent>` to a list: first is primary, the rest are fallbacks used on rate limits/outages. Use a different model for the Reviewer than the Builder when you can. Token budget, time cap, retries and step limits are in `[run]`; the requirements conversation in `[requirements]`; the deploy step in `[deploy]`. Set `price_in` / `price_out` (USD per 1M tokens) on each model so the log and report show real cost.

**Groq** (set up by default). Copy `.env.example` to `.env` next to `factory.toml` and add your key (it is git-ignored):
```dotenv
GROQ_API_KEY=gsk_...
```
Groq uses the OpenAI chat protocol, so its models are plain `provider = "openai_compat"` blocks with `base_url = "https://api.groq.com/openai/v1"` and `api_key_env = "GROQ_API_KEY"`. `factory.toml` defines `groq_gptoss` (`openai/gpt-oss-120b`) and `groq_qwen` (`qwen/qwen3.8-27b`); the Reviewer uses a different model from the Builder, and each role lists the other as its fallback. Check the model ids against https://console.groq.com/docs/models and change them if Groq has renamed them. Free-tier Groq has per-minute token limits: a 429 is retried with backoff, then the fallback model is tried. Then:
```powershell
python run.py doctor        # calls every model once, prints which agent uses which model
```
**Other providers.** Any OpenAI-compatible endpoint (Ollama, OpenRouter) uses the same `openai_compat` block with its own `base_url` and `api_key_env`; add it to `factory.toml` and list it in `[roles]`. The Databricks AI Gateway / Model Serving client (`provider = "databricks"`, OAuth service principal or personal access token) is still in `factory/llm.py` but no longer configured by default. Agents never see any `GROQ_*`, `DATABRICKS_*` or other key/token variable in the commands they run. No Claude models at run time (Buildathon rule).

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
or run with `--deploy` after setting `git_url`. With an ssh URL, or if your machine is already logged in to git, leave `git_token_env` empty. The push only happens if the TEST phase passed, goes to `git_branch` (default: the run's own branch, so `main` is never touched unless you name it), and is never forced; a rejected push shows up as a failed deploy in `deploy.log` and `report.md`. The token is passed through git's environment and masked in logs. The hidden tests are committed only after deploy, so they are not part of what is pushed. Then open a pull request from that branch.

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

## Known gaps (be honest on Saturday)
- **Not yet run against a real model.** Only the scripted model and a fake HTTP server were used. First thing to do with real models: `python run.py doctor`, then a toy run, and tune `max_tokens`/prompts. Weak models may fail the JSON-action protocol.
- **Sunset UI docs are missing** (they need a Coditas login). Paste them into `skills/sunset-ui/SKILL.md`.
- **No UI station yet**: no phone/desktop screenshots or browser clicks. The plan flags `needs_ui` and the report says UI was not machine-checked. A Playwright station is the next thing to add.
- Node/Java/Go test detection is heuristic and only unit-tested for Python. Run the factory once on a sample repo of each stack you expect.
- The command sandbox is a deny-list, not isolation. Run the factory in a container/VM/devlab box for anything untrusted.
- Potato skill covers the auth pages only; the Employee Data API docs were not read.
- Deploy is a git push plus an optional command and health check, not a full pipeline: no rollback, no environments, no pull request (it pushes a branch). It is off by default. The push is never forced.
- Requirements can only change before the spec is approved; a change request in the middle of a run is not supported yet.
- A new (empty) repo has no test command, so the test checks are skipped; the Architect does not pick a stack yet.
