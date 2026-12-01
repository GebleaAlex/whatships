# Contributing

The most useful thing you can send is a case the report got wrong: a migration it should have
flagged, a false alarm, a pull request it attributed to the wrong place. Reduce it to the smallest
migration, Terraform block or sequence of git commands that shows it, and change any names that
are yours to keep.

## Setup

```bash
python -m venv .venv && . .venv/bin/activate      # .venv\Scripts\activate on Windows
pip install -e ".[dev]"
```

## Before you open a pull request

```bash
pytest
ruff check . && ruff format --check .
mypy
```

* A fix comes with a test that fails without it.
* The tests build real repositories (`tests/conftest.py`): to test a shape of history, make that
  history. Nothing about git is mocked.
* `docs/example-report.md` is the output of `python examples/demo.py`; a test compares them. If you
  change what a report says, regenerate it: `python examples/demo.py > docs/example-report.md`.

## What a signal is

Every line in a report that says "attention" or "check" is a claim about a database or about
Terraform, read by someone about to push to production. So:

* **It has to be true.** If it depends on the database engine or version, say which.
* **It says what happens and to what**: "Drops the column of `order.legacy_ref` with its data",
  not "destructive operation detected".
* **Attention is for data loss and for breaking running code.** Anything whose cost depends on the
  size of a table is a check: whatships cannot see the table.
* **A false alarm costs more than it looks.** A report that cries wolf on every promotion stops
  being read. When in doubt, be quiet.

## Layout

* `gitrepo.py`: everything read from git. `changes.py`: commits to pull requests.
* `migrations/`: `django.py`, `alembic.py`, `sql.py`, and the finding of files in `__init__.py`.
* `terraform/`: `hcl.py` reads, `diff.py` compares, `plan.py` reads a plan.
* `settings.py`: environment variables. `report.py`: puts a report together.
* `render/`: Markdown, text, Slack. `cli.py`, `github.py`, `action.yml`: the ways in.

whatships has no runtime dependencies and should keep none: it runs in CI before anything is
installed.
