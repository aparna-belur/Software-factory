# Software factory

Requirement in, tested (and optionally deployed) change out, in five phases. Only the first phase involves a person; everything after the spec is approved is automatic. Agents run on **free/open models** (no Claude at run time), and script checks decide what may move forward. Python 3.11+ and git only; no pip installs.

```
problem.md + repo
  SETUP          (script)            safe copy + branch, intake: stack, commands, repo summary, baseline tests
  1 REQUIREMENTS  MANAGER + a person  Manager asks questions in the terminal, drafts the spec, the person
                                      approves it or asks for changes   -> requirements.md, spec.json, conversation.md
  2 DESIGN        ARCHITECT (model)   approach, components, <=7 tasks with depends_on  -> design.md, plan.json
                  TESTER    (model)   tests from the spec BEFORE any code exists
                                      tests/factory_visible/ (builder can run)  tests/factory_hidden/ (builder never sees)
  3 DEVELOP       per task: BUILDER -> CHECKS (secrets, rules, build, regression, tests) -> REVIEWER -> commit
                  fail -> feedback -> retry (max_attempts_per_task) -> else "stuck"
                  a task whose dependency is stuck is skipped (no tokens spent)
  4 TEST          all checks again, all tests blocking (hidden included), up to max_final_fix_rounds fix rounds
  5 DEPLOY        [deploy] command + optional health check; skipped unless enabled -> deploy.log
  REPORT          status.md, report.md, summary.json, events.jsonl (every event carries its phase; every model
                  call carries role, model, provider, tokens, price per 1M tokens and cost)
```

## Run it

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
One model is enough. Set `roles.<agent>` to a list: first is primary, the rest are fallbacks used on rate limits/outages. Use a different model for the Reviewer than the Builder when you can. Token budget, time cap, retries and step limits are in `[run]`; the requirements conversation in `[requirements]`; the deploy command in `[deploy]`. Set `price_in` / `price_out` (USD per 1M tokens) on each model so the log and report show real cost.

**Databricks AI Gateway** (set up by default). Copy `.env.example` to `.env` next to `factory.toml` and fill it in (it is git-ignored):
```dotenv
DATABRICKS_HOST=https://adb-xxxxxxxxxxxx.azuredatabricks.net
DATABRICKS_CLIENT_ID=...
DATABRICKS_CLIENT_SECRET=...
```
The factory exchanges the service principal's ID and secret for a short-lived token at `<host>/oidc/v1/token`, renews it before it expires, and sends every model call to the same gateway address, `<host>/ai-gateway/mlflow/v1` (set `[databricks] gateway_url` if your gateway has its own URL). Only the model name changes per model. Add a `[models.<name>]` block for each gateway model you want and choose per agent in `[roles]`. Then:
```powershell
python run.py doctor        # logs in, calls every model once, prints which agent uses which model
```
A personal access token also works: `DATABRICKS_TOKEN=dapi...` in `.env` and `auth = "token"`. Model Serving endpoints instead of the gateway: `api = "serving"`. Agents never see any `DATABRICKS_*` variable in the commands they run. Other OpenAI-compatible endpoints (Ollama, OpenRouter, Groq) use `provider = "openai_compat"` with `base_url` and `api_key_env`. No Claude models at run time (Buildathon rule).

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
- Deploy is a configured command plus a health check, not a full pipeline: no rollback, no environments. It is off by default.
- Requirements can only change before the spec is approved; a change request in the middle of a run is not supported yet.
- A new (empty) repo has no test command, so the test checks are skipped; the Architect does not pick a stack yet.
