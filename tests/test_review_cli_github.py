"""Review findings in the command and the GitHub client. Each test failed when it was written.

The client is only ever pointed at servers this file starts on 127.0.0.1.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from whatships.cli import main
from whatships.github import GitHub, GitHubError

from .conftest import Sandbox

TOKEN = "made-up-token-for-this-test"
Behaviour = Callable[[BaseHTTPRequestHandler], None]


@pytest.fixture(autouse=True)
def no_github_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_REPOSITORY",
        "GITHUB_EVENT_PATH",
        "GITHUB_ACTIONS",
        "GITHUB_API_URL",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def promotion(flow: Sandbox) -> Sandbox:
    flow.commit("work", {"a.py": "1\n"})
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")
    return flow


@pytest.fixture
def serve() -> Iterator[Callable[[Behaviour], tuple[str, list[tuple[str, str, str | None]]]]]:
    servers: list[ThreadingHTTPServer] = []

    def start(behaviour: Behaviour) -> tuple[str, list[tuple[str, str, str | None]]]:
        seen: list[tuple[str, str, str | None]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def answer(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path, self.headers.get("Authorization")))
                behaviour(self)

            do_GET = do_POST = do_PATCH = answer

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}", seen

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def reply(handler: BaseHTTPRequestHandler, code: int, body: bytes, headers: dict[str, str] | None = None) -> None:
    handler.send_response(code)
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


# -- the command -----------------------------------------------------------------------------------


def test_a_configuration_file_that_is_not_there_is_an_error_message(promotion: Sandbox) -> None:
    # Today: FileNotFoundError and a traceback (exit 1). The same for a file that is not UTF-8.
    assert main(["-C", str(promotion.path), "--base", "main", "--config", "no-such-file.toml"]) == 2


def test_an_output_file_that_cannot_be_written_is_an_error_message(promotion: Sandbox, tmp_path: Path) -> None:
    target = tmp_path / "no" / "such" / "directory" / "report.md"
    assert main(["-C", str(promotion.path), "--base", "main", "-o", str(target)]) == 2


def test_a_plan_written_by_windows_powershell_is_read_or_refused_politely(promotion: Sandbox, tmp_path: Path) -> None:
    # `terraform show -json tfplan > plan.json` in Windows PowerShell 5 writes UTF-16. Today: a
    # UnicodeDecodeError traceback.
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"format_version": "1.2", "resource_changes": []}), encoding="utf-16")
    assert main(["-C", str(promotion.path), "--base", "main", "--plan", str(path)]) in (0, 2)


def test_two_plans_with_the_same_file_name_are_two_plans(
    promotion: Sandbox, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # stacks/a/plan.json and stacks/b/plan.json: plans are kept by file name, so the second replaces
    # the first and the database destroyed by the first is not in the report.
    arguments = ["-C", str(promotion.path), "--base", "main", "-f", "json", "--no-github"]
    for stack, address in (("a", "aws_db_instance.one"), ("b", "aws_db_instance.two")):
        (tmp_path / stack).mkdir()
        change = {"address": address, "mode": "managed", "type": "aws_db_instance", "change": {"actions": ["delete"]}}
        (tmp_path / stack / "plan.json").write_text(json.dumps({"format_version": "1.2", "resource_changes": [change]}))
        arguments += ["--plan", str(tmp_path / stack / "plan.json")]
    assert main(arguments) == 0
    changed = json.loads(capsys.readouterr().out)["infrastructure"]["changes"]
    assert sorted(c["address"] for c in changed) == ["aws_db_instance.one", "aws_db_instance.two"]


# -- the client ------------------------------------------------------------------------------------


def test_the_token_does_not_follow_a_redirect_to_another_host(serve: Callable[..., tuple[str, list]]) -> None:
    # "The token is sent ... to the API host only": urllib follows the redirect and keeps the header.
    other, seen_by_other = serve(lambda handler: reply(handler, 200, b"{}"))
    elsewhere = other.replace("127.0.0.1", "localhost") + "/elsewhere"
    api, _ = serve(lambda handler: reply(handler, 302, b"", {"Location": elsewhere}))
    with contextlib.suppress(GitHubError):  # refusing the redirect is a fine answer
        GitHub(TOKEN, api, timeout=5).request("GET", "repos/a/b")
    assert not any(authorization and TOKEN in authorization for _, _, authorization in seen_by_other)


@pytest.mark.parametrize("body", [b"<html>Sign in to the proxy</html>", b"[1, 2, 3]"])
def test_an_answer_that_is_not_what_github_sends_is_a_github_error(
    serve: Callable[..., tuple[str, list]], body: bytes
) -> None:
    # JSONDecodeError and AttributeError are not GitHubError: enrichment does not catch them, and
    # `comment --allow-failure` does not either, so the whole report is lost to a traceback.
    api, _ = serve(lambda handler: reply(handler, 200, body))
    with pytest.raises(GitHubError):
        GitHub(TOKEN, api, timeout=5).graphql("query { viewer { login } }", {})


def test_a_connection_cut_short_is_a_github_error(serve: Callable[..., tuple[str, list]]) -> None:
    def cut(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        handler.wfile.write(b'{"data": ')

    api, _ = serve(cut)
    with pytest.raises(GitHubError):  # today: http.client.IncompleteRead
        GitHub(TOKEN, api, timeout=5).request("GET", "repos/a/b")


def test_a_comment_post_that_is_redirected_is_not_taken_for_written(serve: Callable[..., tuple[str, list]]) -> None:
    # A renamed repository answers 301. urllib turns the POST into a GET, the list of comments comes
    # back, and today that is an AttributeError. It should follow with a POST, or say it could not.
    def moved(handler: BaseHTTPRequestHandler) -> None:
        if handler.path.startswith("/repos/"):
            reply(handler, 301, b"", {"Location": "/repositories/1/issues/5/comments"})
        else:
            reply(handler, 200, b"[]")

    api, seen = serve(moved)
    try:
        GitHub(TOKEN, api, timeout=5).upsert_comment("a/b", 5, "body", "<!-- marker -->")
    except GitHubError:
        return
    assert ("POST", "/repositories/1/issues/5/comments") in [(method, path) for method, path, _ in seen]


def test_a_server_that_drips_does_not_hold_the_job(serve: Callable[..., tuple[str, list]]) -> None:
    # The timeout is per read, so a byte now and then keeps the request alive for as long as the
    # server likes. With timeout=0.3 this one should be given up on long before its 6 seconds.
    def drip(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.end_headers()
        for _ in range(20):
            handler.wfile.write(b" ")
            handler.wfile.flush()
            time.sleep(0.3)

    api, _ = serve(drip)
    started = time.monotonic()
    with pytest.raises(GitHubError):
        GitHub(TOKEN, api, timeout=0.3).request("GET", "repos/a/b")
    assert time.monotonic() - started < 5
