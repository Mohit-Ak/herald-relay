## What this changes

<!-- One or two sentences. Link the issue: "Closes #123". -->

## Why

<!-- The problem, or what a user could not do before. -->

## How it was tested

<!-- Paste the commands you ran and their last lines. -->

```
ruff check .
(cd backend && python -m pytest -q)
(cd plugin && python -m pytest -q)
python -m pytest -q tests examples
```

## Checklist

- [ ] A test fails without this change and passes with it.
- [ ] An older Bridge, relay and app keep working (fields added, none renamed or removed).
- [ ] Nothing new is logged that could hold a token, a key, a path or message text.
- [ ] No device token, pairing link, key or private transcript is in the diff or in this description.
- [ ] Docstrings and docs are updated (`ARCHITECTURE.md`, `docs/EXTENDING.md`, `plugin/README.md`) where behavior changed.
- [ ] `plugin/pyproject.toml` version and `backend/release/plugin-manifest.json` are untouched (maintainers release).

## Risk

<!-- What could break, for whom, and how to undo it. Write "none" for docs-only changes. -->
