"""The repository reader, the configuration, and the settings finder."""

from __future__ import annotations

from pathlib import Path

import pytest

from whatships import settings
from whatships.config import Config, ConfigError, load, matches
from whatships.gitrepo import GitError, Repo

from .conftest import Sandbox

# -- git -------------------------------------------------------------------------------------------


def test_file_names_are_read_as_they_are(sandbox: Sandbox) -> None:
    sandbox.commit("start", {"plain.txt": "a\n", "to rename.txt": "the same long enough content to be followed\n" * 5})
    sandbox.branch("stage")
    sandbox.git("mv", "to rename.txt", 'renamed ș "quoted".txt') if False else sandbox.git(
        "mv", "to rename.txt", "renamed ș file.txt"
    )
    sandbox.commit("change", {"dir with space/naïve file.py": "x = 1\n", "plain.txt": None})
    repo = sandbox.repo
    found = {(c.status, c.path, c.old_path) for c in repo.changed_files("main", "stage")}
    assert found == {
        ("A", "dir with space/naïve file.py", None),
        ("D", "plain.txt", None),
        ("R", "renamed ș file.txt", "to rename.txt"),
    }
    assert repo.read("stage", "dir with space/naïve file.py") == "x = 1\n"
    assert repo.list_files("stage", ["dir with space"]) == ["dir with space/naïve file.py"]


def test_reading_many_files_at_once(sandbox: Sandbox) -> None:
    sandbox.commit("start", {"a.txt": "A\n", "b.txt": "", "c.txt": "C without newline", "bin.dat": "x\0y"})
    repo = sandbox.repo
    found = repo.read_many("main", ["c.txt", "missing.txt", "a.txt", "bin.dat", "b.txt", "a.txt"])
    assert found == {"c.txt": "C without newline", "a.txt": "A\n", "b.txt": ""}  # binary and missing are left out
    assert repo.read("main", "missing.txt") is None and repo.read_many("main", []) == {}


def test_refs(sandbox: Sandbox, tmp_path: Path) -> None:
    first = sandbox.commit("start", {"a.txt": "a\n"})
    sandbox.git("tag", "v1")
    repo = sandbox.repo
    assert repo.resolve("main") == first == repo.resolve("v1") == repo.resolve(first[:10])
    with pytest.raises(GitError, match="no commit named 'nope'"):
        repo.resolve("nope")
    with pytest.raises(GitError, match="no commit named"):
        repo.resolve("--upload-pack=evil")  # a ref is never read as an option
    with pytest.raises(GitError, match="not inside a git repository"):
        Repo(tmp_path / "elsewhere")


def test_a_branch_that_exists_only_on_the_remote(sandbox: Sandbox, tmp_path: Path) -> None:
    sandbox.commit("start", {"a.txt": "a\n"})
    sandbox.branch("stage")
    tip = sandbox.commit("on stage", {"b.txt": "b\n"})
    clone = tmp_path / "clone"
    sandbox.git("clone", "-q", "--branch", "main", str(sandbox.path), str(clone))
    assert Repo(clone).resolve("stage") == tip  # found as origin/stage, as in CI


def test_a_shallow_clone_is_explained(sandbox: Sandbox, tmp_path: Path) -> None:
    sandbox.commit("one", {"a.txt": "a\n"})
    sandbox.commit("two", {"a.txt": "b\n"})
    clone = tmp_path / "shallow"
    sandbox.git("clone", "-q", "--depth", "1", sandbox.path.as_uri(), str(clone))
    repo = Repo(clone)
    assert repo.is_shallow()
    with pytest.raises(GitError, match="fetch-depth: 0"):
        repo.resolve("stage")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/acme/app.git", ("github.com", "acme/app")),
        ("https://github.com/acme/app", ("github.com", "acme/app")),
        ("git@github.com:acme/app.git", ("github.com", "acme/app")),
        ("ssh://git@git.example.com:2222/team/sub/app.git", ("git.example.com", "team/sub/app")),
        ("https://user:secret@gitlab.example.com/group/sub/app.git", ("gitlab.example.com", "group/sub/app")),
        ("/srv/git/app.git", None),
        ("", None),
    ],
)
def test_the_remote_says_where_the_repository_lives(
    sandbox: Sandbox, url: str, expected: tuple[str, str] | None
) -> None:
    sandbox.commit("start", {"a.txt": "a\n"})
    if url:
        sandbox.git("remote", "add", "origin", url)
    assert sandbox.repo.remote_slug() == expected


def test_words_present(sandbox: Sandbox) -> None:
    sandbox.commit("start", {"a.py": "API_KEY = os.environ['API_KEY']\nOTHER_KEY_2 = 1\n"})
    assert sandbox.repo.words_present("main", ["API_KEY", "OTHER_KEY", "NOT_THERE", "bad name"]) == {"API_KEY"}


# -- configuration ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("Dockerfile", "Dockerfile", True),
        ("services/api/Dockerfile", "Dockerfile", True),  # a bare name is found anywhere
        ("services/api/Dockerfile.prod", "Dockerfile.*", True),
        (".github/workflows/ci.yml", ".github/workflows/**", True),
        ("x/.github/workflows/ci.yml", ".github/workflows/**", False),  # a path is anchored at the top
        ("apps/billing/models.py", "apps/billing/**", True),
        ("apps/billing2/models.py", "apps/billing/**", False),
        ("apps/a/b/c.py", "apps/*/c.py", False),
        ("apps/a/b/c.py", "apps/**/c.py", True),
        ("apps/c.py", "apps/**/c.py", True),
        ("release/1.2", "release/*", True),
        ("requirements/prod.txt", "requirements/*.txt", True),
        ("a.py", "?.py", True),
        ("ab.py", "?.py", False),
        ("vendor/x.py", "vendor/", True),
    ],
)
def test_globs(path: str, pattern: str, expected: bool) -> None:
    assert matches(path, pattern) is expected


def test_defaults_and_areas() -> None:
    config = Config()
    assert (
        config.is_long_lived("develop")
        and config.is_long_lived("release/1.2")
        and not config.is_long_lived("feature/x")
    )
    assert not config.is_long_lived(None)
    assert config.area_of("README.md") == "(top level)"
    assert config.area_of("apps/billing/models.py") == "apps/billing"
    assert config.area_of("apps/readme.md") == "apps"
    assert config.area_of("docs/guide/a.md") == "docs"
    named = Config(areas={"Billing": ["apps/billing/**", "apps/invoices/**"]})
    assert named.area_of("apps/invoices/x.py") == "Billing" and named.area_of("apps/other/x.py") == "apps/other"
    assert config.tickets_in("feature/ABC-12-x", "Fix [XY-7] and ABC-12", None) == ["ABC-12", "XY-7"]


def test_a_configuration_file(tmp_path: Path) -> None:
    (tmp_path / ".whatships.toml").write_text(
        """
base = "production"
head = "staging"
long_lived = ["production", "staging", "trunk"]
ticket_url = "https://tickets.example.com/{ticket}"
ignore = ["vendor/**"]

[areas]
Billing = ["apps/billing/**"]

[migrations]
paths = ["schema/*.sql"]

[terraform]
paths = ["infra/prod"]

[settings]
ignore = ["DEBUG"]

[watch]
Pipelines = []
Fixtures = ["fixtures/**"]
""",
        encoding="utf-8",
    )
    config = load(tmp_path)
    assert (config.base, config.head, config.long_lived) == (
        "production",
        "staging",
        ("production", "staging", "trunk"),
    )
    assert config.areas == {"Billing": ["apps/billing/**"]} and config.migration_paths == ["schema/*.sql"]
    assert (
        config.terraform_paths == ["infra/prod"]
        and config.settings_ignore == ["DEBUG"]
        and config.ignore == ["vendor/**"]
    )
    assert (
        "Pipelines" not in config.watch
        and config.watch["Fixtures"] == ["fixtures/**"]
        and "Dependencies" in config.watch
    )


def test_configuration_in_pyproject_and_none_at_all(tmp_path: Path) -> None:
    assert load(tmp_path).base is None
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n\n[tool.whatships]\nbase = "live"\nsettings = false\n', encoding="utf-8"
    )
    config = load(tmp_path)
    assert config.base == "live" and config.settings is False


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("base = [1]", "base must be text"),
        ("bse = 'main'", "unknown key 'bse'"),
        ("long_lived = 'main'", "long_lived must be a list of text"),
        ("ticket_pattern = '['", "ticket_pattern is not a valid regular expression"),
        ("ticket_url = 'https://x/'", "ticket_url must contain {ticket}"),
        ("[areas]\nBilling = 'apps'", "areas.Billing must be a list of text"),
        ("migrations = 3", "migrations must be a table"),
        ("[settings]\nenabled = 'yes'", "settings.enabled must be true or false"),
        ("base = ", "not valid TOML"),
    ],
)
def test_a_wrong_configuration_names_the_key(text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load(Path("."), text)


# -- settings --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("language", "source", "expected"),
    [
        (
            "python",
            'a = os.environ["REQUIRED"]\nb = os.environ.get("OPTIONAL")\nc = os.getenv("WITH_DEFAULT", "x")',
            {"REQUIRED": False, "OPTIONAL": True, "WITH_DEFAULT": True},
        ),
        (
            "python",
            'DEBUG = env.bool("DEBUG", default=False)\nKEY = env("SECRET_KEY")\nDB = config("DATABASE_URL")',
            {"DEBUG": True, "SECRET_KEY": False, "DATABASE_URL": False},
        ),
        ("python", 'a = os.environ.get("TWICE", "x")\nb = os.environ["TWICE"]', {"TWICE": False}),
        (
            "javascript",
            "const a = process.env.API_URL;\nconst b = process.env.PORT ?? 3000;\nconst c = process.env['WITH_OR'] || 'x';\nconst d = import.meta.env.VITE_KEY",
            {"API_URL": False, "PORT": True, "WITH_OR": True, "VITE_KEY": False},
        ),
        ("go", 'a := os.Getenv("ADDR")\nb, ok := os.LookupEnv("MAYBE")', {"ADDR": False, "MAYBE": True}),
        ("ruby", 'a = ENV["A"]\nb = ENV.fetch("B")\nc = ENV.fetch("C", "x")', {"A": False, "B": False, "C": True}),
        ("rust", 'let a = env::var("A").unwrap();', {"A": False}),
        ("php", "$a = getenv('A'); $b = env('B', 'x'); $c = $_ENV['C'];", {"A": False, "B": True, "C": False}),
        ("jvm", 'String a = System.getenv("A");', {"A": False}),
        ("dotnet", 'var a = Environment.GetEnvironmentVariable("A");', {"A": False}),
        ("python", "x = environment['NOT_THIS']\ny = os.environ[name]", {}),
    ],
)
def test_reading_the_environment_in_each_language(language: str, source: str, expected: dict[str, bool]) -> None:
    assert settings.names_in(source, language) == expected


def test_settings_new_to_the_repository(sandbox: Sandbox) -> None:
    sandbox.commit(
        "start",
        {
            "app/config.py": 'A = os.environ["EXISTING"]\nB = os.environ["GOING_AWAY"]\n',
            "app/other.py": 'C = os.environ.get("MOVED")\n',
            ".env.example": "EXISTING=\nGOING_AWAY=\n",
        },
    )
    sandbox.branch("stage")
    sandbox.commit(
        "change",
        {
            "app/config.py": 'A = os.environ["EXISTING"]\nK = os.environ["PAYMENTS_KEY"]\nT = os.environ.get("TIMEOUT", "5")\nM = os.environ.get("MOVED")\nH = os.environ["HOME"]\n',
            "app/other.py": "C = 1\n",
            "web/src/api.ts": "export const url = import.meta.env.VITE_API_URL\n",
            "tests/test_config.py": 'X = os.environ["ONLY_IN_TESTS"]\n',
            ".env.example": "EXISTING=\nPAYMENTS_KEY=\nDOCUMENTED_ONLY=1\n",
        },
    )
    repo = sandbox.repo
    found = settings.collect(repo, "main", "stage", repo.changed_files("main", "stage"), Config(), lambda path: [3])
    assert [(s.name, s.action, s.has_default, s.documented, s.where) for s in found] == [
        ("DOCUMENTED_ONLY", "added", None, True, []),
        ("PAYMENTS_KEY", "added", False, True, ["app/config.py"]),
        ("TIMEOUT", "added", True, False, ["app/config.py"]),
        ("VITE_API_URL", "added", False, False, ["web/src/api.ts"]),
        ("GOING_AWAY", "removed", None, False, ["app/config.py"]),
    ]
    assert found[1].pull_requests == [3]
    # switched off, or told to ignore a name
    assert settings.collect(repo, "main", "stage", repo.changed_files("main", "stage"), Config(settings=False)) == []
    quiet = settings.collect(
        repo, "main", "stage", repo.changed_files("main", "stage"), Config(settings_ignore=["TIMEOUT"])
    )
    assert "TIMEOUT" not in [s.name for s in quiet]
