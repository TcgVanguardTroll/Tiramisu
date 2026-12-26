"""
Eclair's docs lookup (Context7).

This is the one agent tool that sends text to a service other than
Anthropic, so the safety rules come first:
  - it doesn't exist without a key
  - nothing is sent without a yes, and you see exactly what would be
  - files and blocks of code are refused, and the key never follows a redirect
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import docs_lookup
from docs_lookup import LookupFailed, look_up
from fake_anthropic import ToolUse
from implement import AgentState, execute_tool

SEARCH = json.dumps({"results": [{"id": "/anthropics/sdk"}, {"id": "/other/sdk"}]})


@pytest.fixture
def context7(monkeypatch):
    """A local stand-in for Context7. `replies` maps a path to (status, body)."""
    class Api:
        replies = {"/libs/search": (200, SEARCH), "/context": (200, "Use stream().")}
        requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlparse(self.path)
            Api.requests.append((url.path, {k: v[0] for k, v in parse_qs(url.query).items()},
                                 self.headers.get("authorization")))
            status, body = Api.replies.get(url.path, (404, "{}"))
            self.send_response(status)
            if status == 301:
                self.send_header("location", body)
            self.end_headers()
            self.wfile.write(body.encode())

    Api.requests = []
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(docs_lookup, "BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("CONTEXT7_API_KEY", "ctx7sk-test")
    yield Api
    server.shutdown()
    server.server_close()


def ask(state, library="anthropic", question="how to stream"):
    return execute_tool("look_up_docs", {"library": library, "question": question}, state)


# ----- safety -----

@pytest.mark.integration
@pytest.mark.parametrize("where", [None, "environment", ".env file"])
def test_the_tool_exists_only_with_a_key(project, fake_api, tmp_path, where):
    project.env.pop("CONTEXT7_API_KEY", None)
    if where == "environment":
        project.env["CONTEXT7_API_KEY"] = "ctx7sk-test"
    if where == ".env file":
        (tmp_path / "tiramisu_home").mkdir(exist_ok=True)
        (tmp_path / "tiramisu_home" / ".env").write_text("CONTEXT7_API_KEY=ctx7sk-test\n")
    fake_api.reply(ToolUse("done", {"summary": "ok"}))
    r = project.run("implement", "add a greeting")

    assert r.returncode == 0, r.output
    offered = [t["name"] for t in fake_api.requests[0]["tools"]]
    assert ("look_up_docs" in offered) == (where is not None)


@pytest.mark.parametrize("answer, sent", [("n", False), (EOFError(), False), ("", False), ("y", True)])
def test_it_asks_before_sending(context7, monkeypatch, capsys, answer, sent):
    def fake_input(prompt):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr("builtins.input", fake_input)
    ask(AgentState(auto_writes=True))       # --auto must still ask

    assert bool(context7.requests) == sent
    shown = capsys.readouterr().out
    assert "anthropic" in shown and "how to stream" in shown


@pytest.mark.parametrize("library, question", [
    ("anthropic", "why does this fail?\nkey = 'hunter2'"),
    ("anthropic", "why does this fail?\rkey = 'hunter2'"),
    ("anthropic", "x" * 201),
    ("x" * 201, "how to stream"),
    ("", "how to stream"),
])
def test_files_and_blocks_of_code_are_refused(context7, library, question):
    assert ask(AgentState(auto_shell=True), library, question).startswith("Error: not sent")
    assert context7.requests == []


def test_the_key_does_not_follow_a_redirect(context7):
    context7.replies = {"/context": (301, "/elsewhere")}
    with pytest.raises(LookupFailed):
        look_up("/anthropics/sdk", "how to stream")
    assert [path for path, *_ in context7.requests] == ["/context"]


# ----- looking things up -----

def test_a_name_is_resolved_and_then_read(context7):
    text = ask(AgentState(auto_shell=True))
    search, docs = context7.requests

    assert search == ("/libs/search", {"libraryName": "anthropic", "query": "how to stream"},
                      "Bearer ctx7sk-test")
    assert docs[1] == {"libraryId": "/anthropics/sdk", "query": "how to stream", "type": "txt"}
    assert "Docs for /anthropics/sdk" in text and "Use stream()." in text
    assert "/other/sdk" in text, "she can only fix a wrong match if she sees the others"


def test_an_id_skips_the_search(context7):
    look_up("/anthropics/sdk", "how to stream")
    assert [path for path, *_ in context7.requests] == ["/context"]


def test_long_docs_are_cut(context7):
    context7.replies = {"/context": (200, "x" * 50_000)}
    assert len(look_up("/a/b", "q")) < docs_lookup.MAX_DOCS_CHARS + 300


# ----- when it goes wrong, she carries on -----

@pytest.mark.parametrize("path, reply, reason", [
    ("/libs/search", (401, "{}"), "rejected the key"),
    ("/libs/search", (200, '{"results": []}'), "no library called"),
    ("/libs/search", (200, "<html>"), "can't read"),
    ("/context", (202, "{}"), "still preparing"),
    ("/context", (429, "{}"), "limit is used up"),
    ("/context", (500, "{}"), "error (500)"),
])
def test_failures_are_explained_not_raised(context7, path, reply, reason):
    context7.replies = {**context7.replies, path: reply}
    result = ask(AgentState(auto_shell=True))
    assert reason in result and "weren't checked" in result
    assert "ctx7sk" not in result


def test_no_connection(context7, monkeypatch):
    monkeypatch.setattr(docs_lookup, "BASE_URL", "http://127.0.0.1:9")
    assert "Could not reach Context7" in ask(AgentState(auto_shell=True))
