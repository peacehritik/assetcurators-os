# Contributing - AssetCurators OS

Thank you for improving AssetCurators OS. This project is a
single-process, stdlib-heavy Flask application with a deterministic test
suite. Keep changes small, isolated and provable.

## Running the test suite (isolated)

The suite never touches your live database and never calls the network.
Always point `CRM_DATA_DIR` at a throwaway directory:

```
# Windows PowerShell
$env:CRM_NO_BOOT="1"
$env:CRM_TEST_MODE="1"
$env:CRM_DATA_DIR="$env:TEMP\crm_pr_tests"
python -X utf8 run_tests.py

# Linux / macOS / CI
CRM_NO_BOOT=1 CRM_TEST_MODE=1 CRM_DATA_DIR=/tmp/crm_pr_tests python -X utf8 run_tests.py
```

- `CRM_NO_BOOT=1` - import the app without boot side effects.
- `CRM_TEST_MODE=1` - fail-closed SMTP/IMAP guard (no mail can be sent).
- `CRM_DATA_DIR` - isolated database location; never the repository root
  while a live database sits there.

Run a single class while iterating:

```
CRM_NO_BOOT=1 CRM_TEST_MODE=1 CRM_DATA_DIR=/tmp/crm_pr_tests python -X utf8 -m unittest tests.test_crm.TestYourClass -v
```

## Demo data

```
python -X utf8 scripts/seed_demo.py
```

generates a 100% fictional database in `./demo_data/portfolio.db`
(git-ignored). The script refuses to overwrite an existing file without
`--force`, and refuses to write the live root `portfolio.db` even with
`--force`. `docker compose up -d --build` then starts the 2-container
demo stack (see `docker-compose.yml`).

## Code rules

- **Pure ASCII English in all new/modified code and public docs**: no
  character >= 128, no emoji, no typographic dashes or quotes.
- **Parameterized SQL only**: `?` placeholders, never string-built SQL.
- **Close every connection**: `conn.close()` in a `finally:` block.
- **Never read or print secrets**: settings are read from the encrypted
  `app_settings` store; tests use in-memory state only.
- **Project invariants** (guarded by the test suite):
  - 245 HTTP routes,
  - 37 stable database tables,
  - A11y gate 0/0/0/0 (labels, forms and contrast checks),
  - the assistant system prompt stays ASCII.
- **No new routes or tables** without an explicit decision recorded in
  the pull request description.

## License

AssetCurators OS is licensed under the **PolyForm Noncommercial License
1.0.0** (see `LICENSE`). Commercial use requires a separate Commercial
License - contact hafid@AssetCurators.com.

By submitting a pull request you confirm that your contribution is
original, that you have the right to contribute it, and that it is
compatible with the PolyForm Noncommercial License 1.0.0.
