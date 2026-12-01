# Configuration

whatships works without any. A file is for what it cannot guess about your repository.

It is read from the root of the repository: `.whatships.toml` (or `whatships.toml`), and when
neither exists, the `[tool.whatships]` table of `pyproject.toml`. `--config FILE` names another
one. An unknown key or a value of the wrong kind stops the run and names the key.

```toml
base = "main"
head = "stage"
long_lived = ["main", "stage", "develop", "release/*"]
ticket_pattern = '\b[A-Z][A-Z0-9]{1,9}-\d+\b'
ticket_url = "https://example.atlassian.net/browse/{ticket}"
ignore = ["vendor/**", "**/*.snap"]

[areas]
Billing = ["apps/billing/**", "apps/invoices/**"]
Checkout = ["apps/cart/**"]

[migrations]
paths = ["schema/changes/*.sql"]
ignore = ["apps/legacy/**"]

[terraform]
paths = ["infra/prod", "infra/modules"]
ignore = ["infra/sandbox/**"]

[settings]
enabled = true
ignore = ["DEBUG", "LOG_LEVEL"]

[watch]
Pipelines = []
"Feature flags" = ["config/flags/*.yaml"]
```

## Keys

| Key | Default | What it is |
| --- | --- | --- |
| `base` | `main`, else `master`, `production` or `prod`, whichever exists | What production runs. A branch, a tag or a commit; when a branch and a tag share a name, the branch is meant. `--base` wins. |
| `head` | the commit checked out | What is being promoted. `--head` wins. |
| `long_lived` | `main`, `master`, `trunk`, `develop`, `development`, `dev`, `stage`, `staging`, `preprod`, `pre-prod`, `qa`, `uat`, `test`, `release`, `release/*`, `releases/*`, `prod`, `production`, `live` | Branches that live for ever. A pull request *from* one of them is a promotion: it is not listed as a change, and the pull requests it carries are. The whole name has to match (`fix/test` is not `test`), and a branch of that name in somebody's fork does not count. Giving the key replaces the whole list. |
| `ticket_pattern` | `\b[A-Z][A-Z0-9]{1,9}-\d+\b` | A regular expression for ticket ids in branch names and titles. The whole match is the ticket, whatever groups the expression has. |
| `ticket_url` | none | Where a ticket opens, with `{ticket}` where the id goes. Without it, tickets are shown and not linked. |
| `ignore` | none | Files that never count, for any section: vendored code, generated files, snapshots. |
| `[areas]` | the directory | Names for parts of the code. Without it, a pull request is said to touch `apps/billing` (one level under `apps`, `packages`, `services`, `libs`, `modules`, `src`, `crates`, `internal`, `cmd`, `pkg` or `plugins`) or the top-level directory. |
| `migrations.paths` | none | More places where migrations live, for layouts whatships does not recognise by itself. |
| `migrations.ignore` | none | Migrations to leave out. |
| `terraform.paths` | every directory | Only these directories. For a repository with one directory per environment, name the one this promotion applies. |
| `terraform.ignore` | none | Terraform files to leave out. |
| `settings.enabled` | `true` | `false` (or `settings = false`) switches the settings section off. |
| `settings.ignore` | none | Variable names to leave out. |
| `[watch]` | Dependencies, Pipelines, Containers and deployment | Groups of files named under "Also changed" when they change. A group you give is added; one given as `[]` is switched off; the rest keep their defaults. |

## Patterns

Patterns are globs, read the way `.gitignore` reads them:

* `*` matches inside one directory, `**` across directories, `?` one character;
* a pattern **without a slash** names a file wherever it is: `Dockerfile` matches
  `services/api/Dockerfile`;
* a pattern **with a slash** starts at the root of the repository: `infra/prod/**`;
* a pattern ending in `/` is everything under that directory.

## Where migrations are found without configuration

| Kind | Files |
| --- | --- |
| Django | `*.py` (not `__init__.py`) directly inside a directory named `migrations`, holding a `Migration` class |
| Alembic | `*.py` under a directory named `versions`, or any migration file that sets `revision` and `down_revision` |
| SQL | `*.sql` named the Flyway way (`V2__add_users.sql`), ending in `.up.sql`, or under a directory named `migrations`, `migration`, `migrate`, `flyway`, `dbmate`, `changesets` or `db-migrations`. Files for the way back (`.down.sql`, `U2__…`) are left out. |
| Rails | `*.rb` under `migrate` or `migrations` |
| Scripts | `*.js`, `*.ts`, `*.cjs`, `*.mjs` under `migrations` or `migrate` |

## The environment

| Variable | Used for |
| --- | --- |
| `GITHUB_TOKEN` or `GH_TOKEN` | Asking GitHub for titles, authors and labels, and writing the comment. Sent only to the API host. `--no-github` keeps whatships offline even when it is set. |
| `GITHUB_API_URL` | The API of a GitHub Enterprise Server (`https://host/api/v3`). Must be HTTPS. |
| `GITHUB_REPOSITORY` | `owner/name`, when it is not the `origin` remote. |
| `GITHUB_EVENT_PATH`, `GITHUB_STEP_SUMMARY`, `GITHUB_OUTPUT` | Set by GitHub Actions: the two sides of the pull request are read from the event, and the report goes to the job summary and the step outputs. |
| `NO_COLOR` | No colours in the terminal. |

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | The report was made. |
| 1 | `--fail-on` was given and the report reaches that level. |
| 2 | It could not be made: a ref that does not exist, a shallow clone, a broken configuration or plan, GitHub refusing. The message says which. |
