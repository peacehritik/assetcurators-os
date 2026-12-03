# Pull Request - AssetCurators OS

## Checklist

- [ ] Isolated tests pass: `CRM_NO_BOOT=1 CRM_TEST_MODE=1 CRM_DATA_DIR=/tmp/crm_pr_tests python -X utf8 run_tests.py`
- [ ] Pure ASCII English in all new/modified code and public docs (no character >= 128, no emoji)
- [ ] All SQL uses parameterized queries with `?` placeholders (no string-built SQL)
- [ ] No secrets, API tokens or `.env` content added anywhere
- [ ] Every SQLite connection is closed in a `finally:` block
- [ ] Project invariants preserved: 245 routes, 37 tables, A11y gate 0/0/0/0
- [ ] I acknowledge this project is licensed under the PolyForm Noncommercial License 1.0.0

## Description

<!-- What does this PR change, and why? Link the issue if any. -->
