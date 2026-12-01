# Changelog

## 0.1.0

First release.

* **Pull requests** from the commits of a range: GitHub merge and squash commits, GitLab, Bitbucket
  and Azure DevOps. Promotions between long-lived branches are skipped and what they carry is
  listed; commits belong to the innermost pull request; commits without one, and reverts, are named.
* **Database migrations**: Django (with the app's history replayed, so `AlterField` says what
  changes in the table), Alembic, SQL files, and Rails and JavaScript migrations by name. Signals
  at three levels; conflicts, edited and renamed migrations; tables created by the same promotion
  are not flagged, judged against what production has. What could not be read is said so.
* **Infrastructure**: Terraform and OpenTofu read from the files (resources, modules, variables,
  outputs, providers, backend, lock file, `.tfvars` names), with undeclared renames, `moved` and
  `removed` blocks, and removed guards pointed out; and from a plan in JSON, one per stack, which
  replaces the reading of the files only where it accounts for what they change.
* **Settings**: environment variables the code starts or stops reading, in nine languages.
* **Output**: text, Markdown that fits a pull request comment, JSON, a Slack message. Text from the
  repository is escaped, and control and invisible characters are taken out of it.
* **GitHub**: titles, authors and labels with a token; one comment kept up to date; a composite
  action with a job summary and outputs.
* Work that production already has under another commit (a squashed promotion, a cherry-pick) is
  not reported again.
