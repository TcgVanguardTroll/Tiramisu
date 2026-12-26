"""
A local stand-in for the Anthropic API.

Mocking `llm.invoke` or the client hides mistakes in the request itself: a
fake that takes **kwargs accepted `temperature` long after the real SDK
dropped it. This server sits one level lower. Tests run the real scripts and
the real SDK, which talk to it over HTTP, and nothing leaves the machine.

Queue what it should do next, then look at what it was sent:

    api.reply("LGTM.")             # text
    api.reply(ToolUse("done", {"summary": "ok"}))
    api.reply(Fail(529))           # HTTP error
    api.reply(CutOff("The code"))  # stops mid-reply, connection closes cleanly
    api.reply(Dropped("The code")) # stops mid-reply, connection breaks
    api.requests                   # request bodies, oldest first

With nothing queued it answers `api.default`.
"""
import json
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REMOVED_PARAMS = ("temperature", "top_p", "top_k")

ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    429: "rate_limit_error",
    500: "api_error",
    529: "overloaded_error",
}


@dataclass
class ToolUse:
    name: str
    input: dict


@dataclass
class Fail:
    status: int
    message: str = "simulated failure"
    retry: bool = False     # True: tell the SDK it may retry, right away


@dataclass
class Stopped:
    """A reply that ends normally but early, e.g. reason "max_tokens"."""
    text: str
    reason: str


@dataclass
class CutOff:
    text: str


@dataclass
class Dropped:
    text: str


@dataclass
class ErrorMidReply:
    text: str
    type: str = "overloaded_error"


class FakeAnthropic:
    def __init__(self):
        self.default = "LGTM."
        self.requests = []
        self._queue = []
        self._lock = threading.Lock()
        api = self

        class Handler(_Handler):
            pass

        Handler.api = api
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def reply(self, *items):
        with self._lock:
            self._queue.extend(items)

    def next_item(self, body):
        with self._lock:
            self.requests.append(body)
            return self._queue.pop(0) if self._queue else self.default

    def close(self):
        self._server.shutdown()
        self._server.server_close()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    api: FakeAnthropic

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        item = self.api.next_item(body)

        problem = self._problem_with(body)
        if problem:
            item = Fail(400, problem)

        if isinstance(item, Fail):
            self._send_error(item)
        elif body.get("stream"):
            self._send_stream(body, item)
        else:
            self._send_message(body, item)

    def _problem_with(self, body):
        """Refuse what the real API refuses, so tests can't pass on bad input."""
        # anthropic 2.x sends the key as a bearer token, earlier versions as x-api-key.
        if not (self.headers.get("authorization") or self.headers.get("x-api-key")):
            return "an API key header is required"
        for field in ("model", "max_tokens", "messages"):
            if not body.get(field):
                return f"{field}: field required"
        for field in REMOVED_PARAMS:
            if field in body:
                return f"{field}: extra inputs are not permitted"
        return None

    # ----- responses -----

    def _send_error(self, item):
        payload = json.dumps({
            "type": "error",
            "error": {"type": ERROR_TYPES.get(item.status, "api_error"),
                      "message": item.message},
        }).encode()
        self.send_response(item.status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.send_header("x-should-retry", "true" if item.retry else "false")
        if item.retry:
            self.send_header("retry-after-ms", "10")
        self.end_headers()
        self.wfile.write(payload)

    def _send_message(self, body, item):
        payload = json.dumps({
            **_message(body), "content": [_block(item)],
            "stop_reason": "tool_use" if isinstance(item, ToolUse) else "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_stream(self, body, item):
        self.close_connection = True
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        if isinstance(item, Dropped):
            # Promise more chunks, then hang up: the client sees a broken read.
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            data = _opening(body, "") + _text_delta(item.text)
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            return
        self.send_header("connection", "close")
        self.end_headers()

        if isinstance(item, CutOff):
            self.wfile.write(_opening(body, "") + _text_delta(item.text))
        elif isinstance(item, ErrorMidReply):
            self.wfile.write(
                _opening(body, "") + _text_delta(item.text)
                + _event("error", error={"type": item.type, "message": "simulated"}))
        elif isinstance(item, ToolUse):
            self.wfile.write(
                _opening(body, item)
                + _event("content_block_delta", index=0, delta={
                    "type": "input_json_delta", "partial_json": json.dumps(item.input)})
                + _closing("tool_use"))
        else:
            text, reason = ((item.text, item.reason) if isinstance(item, Stopped)
                            else (item, "end_turn"))
            self.wfile.write(_opening(body, "") + _text_delta(text) + _closing(reason))


# ----- wire format -----

def _event(name, **fields):
    return f"event: {name}\ndata: {json.dumps({'type': name, **fields})}\n\n".encode()


def _message(body):
    return {"id": "msg_fake", "type": "message", "role": "assistant",
            "model": body["model"], "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}


def _block(item):
    if isinstance(item, ToolUse):
        return {"type": "tool_use", "id": "toolu_fake", "name": item.name, "input": item.input}
    return {"type": "text", "text": item}


def _opening(body, item):
    block = _block(item)
    if isinstance(item, ToolUse):
        block["input"] = {}
    return (_event("message_start", message=_message(body))
            + _event("content_block_start", index=0, content_block=block))


def _text_delta(text):
    return _event("content_block_delta", index=0,
                  delta={"type": "text_delta", "text": text})


def _closing(stop_reason):
    return (_event("content_block_stop", index=0)
            + _event("message_delta", usage={"output_tokens": 5},
                     delta={"stop_reason": stop_reason, "stop_sequence": None})
            + _event("message_stop"))
