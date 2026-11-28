"""Local peek over JSONL run files.

``bind`` serves ``peek.html`` for ``config.runs_dir``. It does not call
the model or write run files.
"""

from __future__ import annotations

import html
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

# files() is stdlib from Python 3.9. This package requires 3.12.
from importlib.resources import files  # pylint: disable=no-name-in-module
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from peekaboo.config import Config

_MARKER = "<!--PEEK-->"


def bind(config: Config) -> HTTPServer:
    """Bind the peek on ``config.peek_host`` and ``config.peek_port``."""
    return _Server(config)


class _Server(HTTPServer):
    """Peek server that keeps the ``Config`` it was bound with."""

    def __init__(self, config: Config) -> None:
        """Bind ``config`` and remember it for each request."""
        super().__init__((config.peek_host, config.peek_port), _Handler)
        self.config = config


class _Handler(BaseHTTPRequestHandler):
    """GET handler for the runs list and one run page."""

    def do_GET(self) -> None:  # pylint: disable=invalid-name
        """Write the HTML page for this request path.

        ``BaseHTTPRequestHandler`` requires the name ``do_GET``.
        """
        server = self.server
        if not isinstance(server, _Server):
            raise RuntimeError("The peek handler was not bound with bind.")
        status, inner = _view(server.config, self.path)
        page = _page(inner)
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def log_message(
        self,
        format: str,  # pylint: disable=redefined-builtin
        *args: object,
    ) -> None:
        """Skip the default stderr access log.

        ``format`` is the name on ``BaseHTTPRequestHandler.log_message``.
        """


def _page(inner: str) -> bytes:
    """Fill the packaged HTML shell with ``inner``."""
    shell = files("peekaboo").joinpath("peek.html").read_text(encoding="utf-8")
    return shell.replace(_MARKER, inner, 1).encode("utf-8")


def _view(config: Config, target: str) -> tuple[int, str]:
    """Map a request path to a status and an HTML fragment."""
    parts = [unquote(part) for part in urlsplit(target).path.split("/") if part]
    if not parts:
        return 200, _index(config.runs_dir)
    if len(parts) == 2 and parts[0] == "runs":
        path = _jsonl(config.runs_dir, parts[1])
        if path is not None:
            return 200, _run(path)
    return 404, "<p>No such run.</p>"


def _index(runs_dir: Path) -> str:
    """Render filename links for JSONL files directly in ``runs_dir``."""
    names = _names(runs_dir)
    if not names:
        return "<h1>Runs</h1><p>No runs.</p>"
    items = "".join(
        f'<li><a href="/runs/{quote(name, safe="")}">{html.escape(name)}</a></li>'
        for name in names
    )
    return f"<h1>Runs</h1><ul>{items}</ul>"


def _names(runs_dir: Path) -> list[str]:
    """List JSONL filenames that stay inside ``runs_dir``."""
    root = runs_dir.resolve()
    if not root.is_dir():
        return []
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    names = [path.name for path in entries if _jsonl(root, path.name) is not None]
    names.sort()
    return names


def _jsonl(runs_dir: Path, name: str) -> Path | None:
    """Return one regular ``*.jsonl`` file named ``name`` inside ``runs_dir``.

    A path the OS rejects, including an embedded null, is missing.
    """
    if not name.endswith(".jsonl") or name != Path(name).name:
        return None
    root = runs_dir.resolve()
    candidate = root / name
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return None
        if candidate.resolve().parent != root:
            return None
    except (OSError, ValueError):
        return None
    return candidate


def _run(path: Path) -> str:
    """Render every JSONL line in ``path`` as a turn."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return "<p>This run cannot be read as text.</p>"
    title = html.escape(path.name)
    parts = [f'<p><a href="/">Runs</a></p><h1>{title}</h1>']
    if not lines:
        parts.append("<p>No turns.</p>")
    events = [_event_object(line) for line in lines]
    paired, unmatched = _pair_calls_with_results(events)
    parts.extend(
        _turn(index, event, pairs, extra)
        for index, (event, pairs, extra) in enumerate(
            zip(events, paired, unmatched, strict=True), start=1
        )
    )
    return "".join(parts)


def _event_object(line: str) -> dict[str, object] | None:
    """Return the JSON object on ``line``, or ``None`` when it is not one."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    if isinstance(event, dict):
        return event
    return None


_Pair = tuple[dict[str, object], dict[str, object] | None, str]


def _turn(
    index: int,
    event: dict[str, object] | None,
    pairs: list[_Pair],
    unmatched: list[dict[str, object]],
) -> str:
    """Render one turn, or a short note when the line is not an object.

    ``pairs`` are this turn's tool calls and a result for each, with a
    label when the result was matched by order. ``unmatched`` are tool
    results that first appear on this turn and matched no call.
    """
    if not isinstance(event, dict):
        return f"<h2>Turn {index}</h2><p>This line is not valid JSON.</p>"
    raw = event.get("raw_response")
    shown = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    fields = (
        ("Model", _plain(event.get("model"))),
        ("Messages sent", _pairs(event.get("messages_sent"))),
        ("Assistant", _pairs(event.get("assistant"))),
        ("Stop reason", _plain(event.get("stop_reason"))),
        ("Error", _plain(event.get("error"))),
    )
    body = "".join(f"<h3>{label}</h3>{block}" for label, block in fields)
    raw_block = (
        f"<details><summary>Raw response</summary><pre>{_escape(shown)}</pre></details>"
    )
    return (
        f"<h2>Turn {index}</h2>{body}{_tools_block(event)}"
        f"{_tool_sections(pairs, unmatched)}{raw_block}"
    )


def _tools_block(event: dict[str, object]) -> str:
    """Render the ``tools`` schema when this turn recorded one.

    Chat turns omit the field, so they gain no block. The schema is the
    harness fields ``name``, ``description``, and ``parameters``.
    """
    if "tools" not in event:
        return ""
    tools = event["tools"]
    if not isinstance(tools, list):
        return f"<h3>Tools</h3>{_plain(tools)}"
    return "<h3>Tools</h3>" + "".join(_schema_block(tool) for tool in tools)


def _pair_calls_with_results(
    events: list[dict[str, object] | None],
) -> tuple[list[list[_Pair]], list[list[dict[str, object]]]]:
    """Match calls to results by id, then fill what is left in order.

    The second list is results that matched no call, one group per turn.
    """
    results = _tool_results(events)
    paired = [
        [
            (call, _take_result(results, call.get("tool_call_id")), "")
            for call in _assistant_calls(event)
        ]
        for event in events
    ]
    unmatched: list[list[dict[str, object]]] = [[] for _turn in events]
    _fill_by_order(paired, results, unmatched)
    return paired, unmatched


def _assistant_calls(event: dict[str, object] | None) -> list[dict[str, object]]:
    """Return tool calls on this turn's assistant message."""
    assistant = event.get("assistant") if isinstance(event, dict) else None
    calls = assistant.get("tool_calls") if isinstance(assistant, dict) else None
    if not isinstance(calls, list):
        return []
    return [call for call in calls if isinstance(call, dict)]


def _tool_results(
    events: list[dict[str, object] | None],
) -> list[tuple[int, dict[str, object]]]:
    """Return each new tool message and the turn that added it.

    Each turn's ``messages_sent`` replays the full history, so only the
    tail past the previous length is new.
    """
    found: list[tuple[int, dict[str, object]]] = []
    previous_length = 0
    for turn_index, event in enumerate(events):
        messages = event.get("messages_sent") if isinstance(event, dict) else None
        if not isinstance(messages, list):
            continue
        start = previous_length if previous_length <= len(messages) else 0
        previous_length = len(messages)
        found.extend(
            (turn_index, message)
            for message in messages[start:]
            if isinstance(message, dict) and message.get("role") == "tool"
        )
    return found


def _take_result(
    results: list[tuple[int, dict[str, object]]],
    call_id: object,
) -> dict[str, object] | None:
    """Remove the first result whose ``tool_call_id`` equals ``call_id``."""
    if not isinstance(call_id, str) or call_id == "":
        return None
    for index, item in enumerate(results):
        result = item[1]
        if result.get("tool_call_id") == call_id:
            results.pop(index)
            return result
    return None


def _fill_by_order(
    paired: list[list[_Pair]],
    results: list[tuple[int, dict[str, object]]],
    unmatched: list[list[dict[str, object]]],
) -> None:
    """Give each open call the next result, and keep what no call takes.

    An order match is labelled. A leftover stays on the turn that added it.
    """
    for turn in paired:
        for index, (call, result, _label) in enumerate(turn):
            if result is not None or not results:
                continue
            taken = results.pop(0)[1]
            turn[index] = (call, taken, "matched by order")
    for turn_index, result in results:
        unmatched[turn_index].append(result)


def _tool_sections(
    pairs: list[_Pair],
    unmatched: list[dict[str, object]],
) -> str:
    """Render tool calls, paired results, and results that matched no call."""
    if not pairs and not unmatched:
        return ""
    call_blocks: list[str] = []
    result_blocks: list[str] = []
    for call, result, label in pairs:
        call_blocks.append(f"<div>{_call_block(call)}</div>")
        result_blocks.append(f"<div>{_result_block(result, label)}</div>")
    for result in unmatched:
        result_blocks.append(f"<div>{_result_block(result, 'matched no call')}</div>")
    parts: list[str] = []
    if call_blocks:
        parts.append("<h3>Tool calls</h3>" + "".join(call_blocks))
    if result_blocks:
        parts.append("<h3>Tool results</h3>" + "".join(result_blocks))
    return "".join(parts)


def _call_block(call: dict[str, object]) -> str:
    """Render one tool call's name, id, and arguments."""
    return (
        f"<h4>{_escape(call.get('tool_name'))}</h4>"
        f"<p>{_escape(call.get('tool_call_id'))}</p>"
        f"<pre>{_escape(call.get('arguments'))}</pre>"
    )


def _result_block(result: dict[str, object] | None, label: str) -> str:
    """Render one tool result. None is null. ``label`` says how it paired."""
    if result is None:
        return "<pre>null</pre>"
    note = f"<p>{_escape(label)}</p>" if label else ""
    return (
        f"<h4>{_escape(result.get('tool_name'))}</h4>"
        f"<p>{_escape(result.get('tool_call_id'))}</p>"
        f"{note}"
        f"<pre>{_escape(result.get('content'))}</pre>"
    )


def _schema_block(tool: object) -> str:
    """Render one tool schema."""
    if not isinstance(tool, dict):
        return _plain(tool)
    return (
        f"<h4>{_escape(tool.get('name'))}</h4>"
        f"<pre>{_escape(tool.get('description'))}</pre>"
        f"<pre>{_escape(tool.get('parameters'))}</pre>"
    )


def _pairs(value: object) -> str:
    """Render role and content, whether ``value`` is one message or a list."""
    items = [value] if isinstance(value, dict) else value
    if not isinstance(items, list):
        return _plain(value)
    blocks: list[str] = []
    for item in items:
        if isinstance(item, dict):
            blocks.append(
                f"<p>{_escape(item.get('role'))}</p><pre>{_escape(item.get('content'))}</pre>"
            )
        else:
            blocks.append(_plain(item))
    return "".join(blocks)


def _plain(value: object) -> str:
    """Escape ``value`` inside a ``pre`` block."""
    return f"<pre>{_escape(value)}</pre>"


def _escape(value: object) -> str:
    """Escape ``value`` for HTML. ``None`` is the word null."""
    if value is None:
        return "null"
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    return html.escape(value, quote=True)
