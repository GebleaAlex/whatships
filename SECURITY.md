# Security

## Reporting a problem

Please do not open a public issue for a vulnerability. Use GitHub's private reporting on this
repository (Security → Report a vulnerability). You will get an answer within a few days.

## What whatships does with your repository

It reads. It runs `git` with fixed subcommands (`log`, `diff`, `ls-tree`, `cat-file`, `grep`,
`rev-parse`, `rev-list`, `merge-base`, `config --get`) and never a shell; a ref or a path you give is an
argument, never part of a command line. It checks nothing out, fetches nothing and writes nothing
into the repository. Migration files are parsed, never imported or run.

It writes only where you tell it: standard output, the file after `--output`, and, inside GitHub
Actions, the job summary and step outputs.

The action starts Python with `-P`, so nothing in the repository being reported on is imported:
a `json.py` or `tomllib.py` in its root is a file like any other. If you run `python -m whatships`
yourself inside a repository you do not trust, do the same, or use the installed `whatships`
command.

## What leaves the machine

Nothing, unless a GitHub token is present (`GITHUB_TOKEN` or `GH_TOKEN`) or you run `whatships
comment`. Then:

* GitHub's API is asked about the pull request numbers and commit ids of the range, and the
  comment is written to the pull request you named.
* The token is sent in the `Authorization` header to the API host only. That host must be reached
  over HTTPS, and a request to any other host is refused before it is made. A redirect is followed
  only when it stays on that host; one that leads elsewhere ends the request.
* What GitHub answers is used only for the pull request it was asked about, and only when GitHub
  says it was merged as the commit that was read. A commit that reached a branch without review is
  not excused by the promotion that carried it further.
* The comment that is replaced is one this tool wrote: by the identity behind the token, or, for
  a workflow token that cannot say who it is, by a bot. Somebody else's comment that holds the
  marker is left alone and a new comment is written.
* `--no-github` keeps a run offline whatever the environment holds.

## What ends up in a report

A report is often posted where more people can read it than can read the code, so:

* **Values in `.tfvars` are never shown**, only which variables changed.
* **Values named like secrets** are shown as `(hidden)`: an attribute, a variable, a local or an
  output called `password`, `token`, `secret`, `private_key`, `api_key`, `access_key`,
  `credential`, `connection_string`, `database_url`, anything ending in `_key`, and so on, at any
  depth (`secrets.db`, `set_sensitive.value`), and a value that holds such a key inside it
  (`jsonencode({ password = ... })`, a list of objects). So is the value of a variable or output
  marked `sensitive = true`, and what a resource that is itself a secret holds
  (`azurerm_key_vault_secret`, `kubernetes_secret`, a `SecureString` parameter).
* **Values shaped like a credential** are hidden whatever they are called: a URL with a password
  in it, a private key, an AWS access key, a GitHub or Slack token, a JSON web token.
* **A plan's sensitive marks** are respected, also when the secret is nested inside an attribute.
* **Text from the repository is escaped** before it goes into a comment: a pull request title, a
  branch name or a label cannot mention a person, link an issue or an address, add a column to a
  table, or break the layout. The same holds for the top line of a Slack message.
* **Control, bidi and invisible characters are taken out** of everything that is printed, so a
  commit subject cannot clear a terminal, reorder a line or hide text. In `--format json` they are
  kept as data and written as `\uXXXX` escapes. No line of the text output starts with `::`, which
  a CI log would read as a command.
* **A file that could not be read is named with the line it stopped at**, never with what was
  found there.
* **The promotion cannot quietly change the rules.** When it changes `.whatships.toml` (what is
  ignored, what is watched), the report says so.

Known limits:

* A literal secret written in a `.tf` file under a name that does not look like a secret, and in
  a shape that does not look like a credential (a password as an entry of a list called `args`),
  is shown like any other value. Secrets do not belong in those files; whatships cannot tell that
  one is there.
* SQL in a migration is summarised by what it does. A statement listed for the record (an
  `INSERT`, a `GRANT`, one that was not recognised) is quoted shortened to about a hundred
  characters, with its string literals blanked; names and numbers in it are shown.
* The settings section names environment variables. Names are not secrets, but they say what a
  system integrates with.

## In GitHub Actions

The action passes its inputs as environment variables and arguments, never by pasting them into a
script. It needs `contents: read`, and `pull-requests: write` only for the comment. On a pull
request from a fork the token cannot write: the report then goes to the job summary.

Do not run it with `pull_request_target` on code you do not trust unless you understand that
event: whatships itself only reads, but that event gives the workflow a token that can write.
