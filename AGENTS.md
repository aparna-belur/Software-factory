# Factory rules (every agent follows these)

1. Work only inside the workspace. Never touch `.git`, never push, never change git config.
2. No passwords, keys, tokens or client secrets in code, tests or logs. Read them from environment variables; commit `.env.example` only.
3. Every change has tests. The Tester owns `tests/factory_visible/` and `tests/factory_hidden/`; the Builder never edits them.
4. Follow the repo's existing style, structure and tooling. Do not add dependencies unless the task needs them.
5. Login uses Potato (skill: `potato-login`). Screens use Sunset UI (skill: `sunset-ui`). Load the skill before touching those areas.
6. Keep changes small and focused on the task. No drive-by refactors.
7. Be economical: read only the files you need, prefer `grep` over reading whole files, run the visible tests before you finish.
8. If something is unclear, state the assumption you made in your finish message instead of stopping.
