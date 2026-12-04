# Contributing

Bug reports, ideas and pull requests are welcome. For anything larger than a fix, open an issue first so we can
agree on the approach before you write it.

## Set up

```bash
git clone https://github.com/vineeth2309/Research-Hub && cd Research-Hub
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[test]" ruff
hub serve --home /tmp/hub-dev --port 6231          # a hub with its own data, apart from any real one
```

The dashboard is in `web/` (React, TypeScript, Vite) and needs Node 22:

```bash
cd web && npm ci
npm run dev        # live reload against a hub on :6230; see web/vite.config.ts
npm run build      # writes research_hub/ui, which is committed so the hub runs without Node
```

## Before you open a pull request

```bash
ruff check .
pytest -q
cd web && npm run build && git status --short ../research_hub/ui   # commit the rebuilt dashboard with your change
```

CI runs the same checks on Python 3.10, 3.12 and 3.13, and fails if `research_hub/ui` does not match `web/`.

## How the code is kept

- **No new runtime dependencies.** The server, client and CLI use the Python standard library only. Optional
  features may use an extra in `pyproject.toml`.
- **Tests are scenarios.** `tests/test_hub.py` drives a real hub through HTTP, the Python client and the CLI, the
  way people and agents use it. Add to a scenario, or add one, when it would catch a real bug. Small tests of
  single functions are not wanted.
- **Every API route declares the role it needs** in the route table in `research_hub/server.py`. A change to
  access rules also updates `docs/security.md`.
- **Docs change with the code.** The guides in `docs/` are also built into the dashboard's Docs page.
- **No dead code** and no commented-out code. Remove what a change makes unused.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/): `feat(datasets): ...`,
  `fix(client): ...`, `docs: ...`.

## Releasing (maintainers)

1. Set `__version__` in `research_hub/__init__.py` and add the release to the changelog in `README.md`.
2. `python -m build && twine check dist/*`, then `twine upload dist/*`.
3. `git tag -a vX.Y.Z -m "Release notes"` and push the tag. The release workflow builds the package again and
   publishes a GitHub release with the tag's notes and the files attached.
