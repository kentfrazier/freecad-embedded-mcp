#!/usr/bin/env python3
"""Record the native FreeCAD contract through the embedded MCP server.

This is a stdlib-only MCP client. It never imports the add-on.

Modes
    (default)   Verification run. Executes every probe except the
                deliberately invalid constraint constructions. On a
                confirmed FreeCAD crash it records the journal entry,
                captures the crash report, prints the reason, and exits
                non-zero. It never restarts FreeCAD and never retries a
                crashed step. tests/native_contract.json is rewritten only
                when no step crashed.
    --dev       Test development. Same probes as the default run, but a
                confirmed crash restarts FreeCAD, recreates the probe
                document, and resumes at the next step. Bounded at 12
                restarts per run.
    --sweep     Implies --dev and adds the deliberately invalid D1
                constraint constructions, one step per candidate, so an
                abort is recorded as an observation and recovered through
                a restart. Merges only probes["constraint.forms"] into
                tests/native_contract.json.
    --record    Read and write a different contract record.

Crash handling
    A transport failure is only a crash candidate. The failure is
    confirmed as a crash when pgrep reports no FreeCAD process within
    5 seconds. When the process is alive the step records outcome
    "error" and is retried once. Crash evidence is taken from
    ~/Library/Logs/DiagnosticReports/freecad-*.ips files newer than the
    process start of this run.

Isolation
    Every run creates one document named MCP_NativeContract_<pid> and
    closes it at the end. No other document is opened, saved, closed, or
    modified. Probe output files are written under .native-contract/tmp/.

Environment
    FREECAD_MCP_URL    Server URL; default http://127.0.0.1:9876/mcp.
    FREECAD_MCP_TOKEN  Bearer token from Connection Details. Never printed.
"""

from __future__ import annotations

import argparse
import datetime
import glob
import http.client
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse

PROTOCOL_VERSION = "2026-07-28"
HTTP_TIMEOUT_S = 120.0
RESTART_POLL_S = 180.0
MAX_RESTARTS = 12

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTRACT_DIR = os.path.join(REPO, ".native-contract")
TMP_DIR = os.path.join(CONTRACT_DIR, "tmp")
JOURNAL_PATH = os.path.join(CONTRACT_DIR, "journal.jsonl")
RECORD_PATH = os.path.join(REPO, "tests", "native_contract.json")
DIAG_DIR = os.path.expanduser("~/Library/Logs/DiagnosticReports")

SESSION_ID = "native-contract-probe"
RESULT_PREFIX = "PROBE_RESULT:"

# The plan's "pgrep -f FreeCAD" would also match this probe process,
# because this repository path itself contains "FreeCAD". The app-binary
# pattern is the same check without the self-match.
PGREP_PATTERN = "FreeCAD.app"


class ProtocolFailure(Exception):
    """A protocol-level JSON-RPC error from the server."""


class UnparseableResponse(Exception):
    """The response body could not be parsed; a crash candidate."""


class ToolFailure(Exception):
    """A complete tool result with isError:true."""

    def __init__(self, tool: str, error: dict) -> None:
        self.error = error
        super().__init__(f"{tool}: {error.get('code')}: {error.get('message')}")


class ProbeFatal(Exception):
    """An unrecoverable run-level condition; message is the reason."""


class VerificationCrash(Exception):
    """A confirmed crash during a verification run; terminal failure."""

    def __init__(self, step: str, journal_path: str, report_path: str | None) -> None:
        self.step = step
        self.journal_path = journal_path
        self.report_path = report_path
        super().__init__(step)


TRANSPORT_ERRORS = (
    ConnectionResetError,
    ConnectionRefusedError,
    TimeoutError,
    http.client.RemoteDisconnected,
    UnparseableResponse,
)


# ---------------------------------------------------------------------------
# Client.
# ---------------------------------------------------------------------------


class FreeCadMcpClient:
    """Minimal stdlib MCP client for the embedded FreeCAD server."""

    def __init__(self, url: str, token: str) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http",) or not parsed.path:
            raise ValueError(f"expected an http URL with a path, got {url!r}")
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or 80
        self._path = parsed.path
        self._token = token
        self._next_id = 0

    def _headers(self, method: str, name: str | None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            "Mcp-Method": method,
        }
        if name is not None:
            headers["Mcp-Name"] = name
        headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _meta(self) -> dict:
        return {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientInfo": {
                "name": "native-contract-probe",
                "version": "1",
            },
            "io.modelcontextprotocol/clientCapabilities": {
                "elicitation": {"form": {}},
            },
        }

    def _read_response(self, conn: http.client.HTTPConnection, request_id: int) -> dict:
        """Return the full JSON-RPC response for ``request_id``.

        Handles both direct JSON bodies and SSE final events.
        """
        response = conn.getresponse()
        content_type = (response.getheader("Content-Type") or "").lower()
        body = response.read()
        try:
            if "text/event-stream" in content_type:
                events = []
                for raw_line in body.decode("utf-8").splitlines():
                    if raw_line.startswith("data:"):
                        events.append(raw_line[5:].strip())
                if not events:
                    raise UnparseableResponse("SSE response carried no data events")
                message = json.loads(events[-1])
            else:
                message = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise UnparseableResponse(f"{type(exc).__name__}: {exc}") from None
        if message.get("id") != request_id:
            raise ProtocolFailure(
                f"response id {message.get('id')!r} does not match request {request_id}"
            )
        if "error" in message:
            error = message["error"]
            raise ProtocolFailure(
                f"{error.get('code')}: {error.get('message')}"
                + (f" ({error.get('data')!r})" if error.get("data") else "")
            )
        return message["result"]

    def request(
        self,
        method: str,
        params: dict | None = None,
        name: str | None = None,
        timeout: float = HTTP_TIMEOUT_S,
    ) -> dict:
        """One JSON-RPC request; returns the full result object."""
        self._next_id += 1
        request_id = self._next_id
        envelope: dict = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": {"_meta": self._meta(), **(params or {})},
        }
        body = json.dumps(envelope).encode("utf-8")
        conn = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
        try:
            conn.request("POST", self._path, body=body, headers=self._headers(method, name))
            return self._read_response(conn, request_id)
        finally:
            conn.close()

    def call_tool(self, name: str, arguments: dict, timeout: float = HTTP_TIMEOUT_S) -> dict:
        """Call a tool, accepting client elicitation and awaiting any FreeCAD approval.

        Returns ``structuredContent`` from a complete result.
        """
        params: dict = {"name": name, "arguments": arguments}
        result = self.request("tools/call", params, name=name, timeout=timeout)
        if result.get("resultType") == "input_required":
            request_state = result.get("requestState")
            if request_state is None:
                raise ProtocolFailure("input_required result without a requestState token")
            params["requestState"] = request_state
            params["inputResponses"] = {
                "confirm": {"action": "accept", "content": {"confirmed": True}}
            }
            result = self.request("tools/call", params, name=name, timeout=timeout)
        if result.get("isError"):
            raise ToolFailure(name, result.get("structuredContent", {}).get("error", {}))
        if result.get("resultType") != "complete":
            raise ProtocolFailure(f"unexpected resultType: {result.get('resultType')!r}")
        return result.get("structuredContent", {})

    def run_script(
        self, code: str, session_id: str = SESSION_ID, timeout: float = HTTP_TIMEOUT_S
    ) -> dict:
        """Run FreeCAD Python code; returns stdout/stderr/executed."""
        return self.call_tool(
            "run_script", {"code": code, "session_id": session_id}, timeout=timeout
        )

    def discover_capabilities(self) -> dict:
        """Return the merged capabilities payload."""
        result = self.call_tool("discover_capabilities", {})
        caps = result.get("capabilities")
        if not isinstance(caps, dict):
            caps = {}
        gui = result.get("gui")
        if isinstance(gui, dict):
            caps["gui"] = gui
        return caps


# ---------------------------------------------------------------------------
# Journal and process helpers.
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="milliseconds")


def redact(value: object, token: str) -> object:
    """Drop any token material from journaled payloads."""
    if isinstance(value, dict):
        clean: dict = {}
        for key, item in value.items():
            if "token" in str(key).lower():
                clean[key] = "<redacted>"
            else:
                clean[key] = redact(item, token)
        return clean
    if isinstance(value, list):
        return [redact(item, token) for item in value]
    if isinstance(value, str) and token and token in value:
        return "<redacted>"
    return value


class Journal:
    """Append-only JSONL journal; every record is flushed and fsynced."""

    def __init__(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self._fh = open(path, "a", encoding="utf-8")

    def record(self, payload: dict) -> None:
        entry = {"ts": now_iso(), **payload}
        self._fh.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self) -> None:
        self._fh.close()


def freecad_pids() -> list[int]:
    out = subprocess.run(
        ["pgrep", "-f", PGREP_PATTERN], capture_output=True, text=True, check=False
    )
    return [int(line) for line in out.stdout.split() if line.strip().isdigit()]


def process_start_epoch(pid: int) -> float | None:
    out = subprocess.run(
        ["ps", "-p", str(pid), "-o", "etimes="], capture_output=True, text=True, check=False
    )
    try:
        return time.time() - float(out.stdout.strip())
    except ValueError:
        return None


def wait_alive_verdict(window_s: float) -> bool:
    """True when FreeCAD is still alive after ``window_s``; False once gone."""
    deadline = time.monotonic() + window_s
    while True:
        if not freecad_pids():
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.5)


def wait_pgrep_empty(window_s: float) -> bool:
    """True when pgrep reports no FreeCAD process within the window."""
    deadline = time.monotonic() + window_s
    while True:
        if not freecad_pids():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1.0)


def newest_crash_report(since_epoch: float) -> str | None:
    """Newest freecad-*.ips at or after ``since_epoch``; waits briefly."""
    deadline = time.monotonic() + 10.0
    while True:
        candidates = []
        for path in glob.glob(os.path.join(DIAG_DIR, "freecad-*.ips")):
            try:
                if os.path.getmtime(path) >= since_epoch - 1.0:
                    candidates.append(path)
            except OSError:
                continue
        if candidates:
            return max(candidates, key=os.path.getmtime)
        if time.monotonic() >= deadline:
            return None
        time.sleep(1.0)


def parse_ips(path: str) -> dict:
    """Extract the diagnostic digest from a two-document .ips file."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        meta = json.loads(fh.readline())
        body = json.loads(fh.read())
    frames: list[str] = []
    for thread in body.get("threads", []):
        if thread.get("triggered"):
            for frame in (thread.get("frames") or [])[:25]:
                symbol = frame.get("symbol") or f"image{frame.get('imageIndex')}"
                location = frame.get("symbolLocation", frame.get("imageOffset"))
                frames.append(f"{symbol} + {location}")
            break
    return {
        "captureTime": meta.get("captureTime"),
        "exception": body.get("exception"),
        "termination": body.get("termination"),
        "triggeredThreadFrames": frames,
    }


# ---------------------------------------------------------------------------
# D1 candidate matrix: (type, arguments, datum).
# datum selects the FreeCAD quantity appended after the arguments:
# "none" | "mm" -> Quantity("10 mm") | "deg" -> Quantity("10 deg")
# | "unit" -> Quantity("1.0").
# ---------------------------------------------------------------------------

DOCUMENTED_FORMS: list[tuple[str, tuple, str]] = [
    ("Coincident", (0, 2, 1, 1), "none"),
    ("Coincident", (0, 1, -1, 1), "none"),
    ("Coincident", (0, 1, -1, 0), "none"),  # documented as not working
    ("Horizontal", (0,), "none"),
    ("Vertical", (1,), "none"),
    ("Block", (2,), "none"),
    ("PointOnObject", (4, 1, 0), "none"),
    ("Parallel", (0, 1), "none"),
    ("Perpendicular", (0, 1), "none"),
    ("Equal", (2, 3), "none"),
    ("Tangent", (0, 2), "none"),
    ("Tangent", (0, 2, 1, 1), "none"),
    ("Symmetric", (0, 1, 1, 2, -1), "none"),
    ("Symmetric", (0, 1, 1, 2, 0, 2), "none"),
    ("DistanceX", (0, 1, 1, 2), "mm"),
    ("DistanceX", (0, 1, 2), "mm"),
    ("DistanceY", (1, 1, 0, 2), "mm"),
    ("DistanceY", (1, 1, 2), "mm"),
    ("Distance", (2, 0), "mm"),
    ("Distance", (0, 1, 2), "mm"),
    ("Distance", (0, 1, 1, 2), "mm"),
    ("Radius", (2,), "mm"),
    ("Diameter", (2,), "mm"),
    ("Angle", (0, 1), "deg"),
    ("Angle", (0, 1, 0, 2), "deg"),
    ("Weight", (5, 1), "unit"),
]

# D1 crash reproductions: the datum-less four-token forms are what the
# structured path and run_script reach the native constructor with.
KNOWN_BAD_FORMS: list[tuple[str, tuple, str]] = [
    ("DistanceX", (0, 1, 1, 7), "none"),
    ("DistanceX", (0, 1, 1, 7.0), "none"),
]

WRONG_LENGTH_FORMS: list[tuple[str, tuple, str]] = [
    ("Coincident", (0, 2, 1), "none"),
    ("Horizontal", (0, 1), "none"),
    ("Vertical", (0, 1), "none"),
    ("Block", (0, 1), "none"),
    ("PointOnObject", (4, 1), "none"),
    ("Parallel", (0,), "none"),
    ("Perpendicular", (0,), "none"),
    ("Equal", (0,), "none"),
    ("Tangent", (0,), "none"),
    ("Symmetric", (0, 1, 1), "none"),
    ("DistanceX", (0, 1), "none"),
    ("DistanceY", (0, 1), "none"),
    ("Distance", (2,), "none"),
    ("Radius", (2, 0), "none"),
    ("Diameter", (2, 0), "none"),
    ("Angle", (0,), "none"),
    ("Weight", (5,), "none"),
]

CANDIDATE_FORMS = DOCUMENTED_FORMS + KNOWN_BAD_FORMS + WRONG_LENGTH_FORMS
DOCUMENTED_KEYS = {f"{ctype}:{json.dumps(list(args))}" for ctype, args, _ in DOCUMENTED_FORMS}


def candidate_key(candidate: tuple[str, tuple, str]) -> str:
    return f"{candidate[0]}:{json.dumps(list(candidate[1]))}"


SWEEP_FIXTURE = """
_name = "SweepSketch"
if doc.getObject(_name) is not None:
    doc.removeObject(_name)
    doc.recompute()
_sk = doc.addObject("Sketcher::SketchObject", _name)
_sk.addGeometry(Part.LineSegment(Vector(0, 0, 0), Vector(40, 0, 0)), False)
_sk.addGeometry(Part.LineSegment(Vector(40, 0, 0), Vector(40, 30, 0)), False)
_sk.addGeometry(Part.Circle(Vector(5, 5, 0), Vector(0, 0, 1), 3.0), False)
_sk.addGeometry(
    Part.ArcOfCircle(Part.Circle(Vector(0, 0, 0), Vector(0, 0, 1), 5.0), 0.0, 1.0), False
)
_sk.addGeometry(Part.Point(Vector(1, 1, 0)), False)
_bs = Part.BSplineCurve()
_bs.buildFromPolesMultsKnots(
    [Vector(0, 0, 0), Vector(10, 0, 0), Vector(20, 0, 0)],
    [3, 3],
    [0.0, 1.0],
    False,
    2,
    [1.0, 1.0, 1.0],
)
_sk.addGeometry(_bs, False)
doc.recompute()
"""

SWEEP_FIXTURE_IN_LOOP = (
    '    _name = "SweepSketch"\n'
    "    if doc.getObject(_name) is not None:\n"
    "        doc.removeObject(_name)\n"
    "        doc.recompute()\n"
    '    _sk = doc.addObject("Sketcher::SketchObject", _name)\n'
    "    _sk.addGeometry(Part.LineSegment(Vector(0, 0, 0), Vector(40, 0, 0)), False)\n"
    "    _sk.addGeometry(Part.LineSegment(Vector(40, 0, 0), Vector(40, 30, 0)), False)\n"
    "    _sk.addGeometry(Part.Circle(Vector(5, 5, 0), Vector(0, 0, 1), 3.0), False)\n"
    "    _sk.addGeometry(\n"
    "        Part.ArcOfCircle(Part.Circle(Vector(0, 0, 0), Vector(0, 0, 1), 5.0),\n"
    "        0.0, 1.0), False)\n"
    "    _sk.addGeometry(Part.Point(Vector(1, 1, 0)), False)\n"
    "    _bs = Part.BSplineCurve()\n"
    "    _bs.buildFromPolesMultsKnots(\n"
    "        [Vector(0, 0, 0), Vector(10, 0, 0), Vector(20, 0, 0)],\n"
    "        [3, 3],\n"
    "        [0.0, 1.0],\n"
    "        False,\n"
    "        2,\n"
    "        [1.0, 1.0, 1.0],\n"
    "    )\n"
    "    _sk.addGeometry(_bs, False)\n"
    "    doc.recompute()\n"
)

SWEEP_QUANTITIES = (
    "_quantities = {\n"
    '    "none": None,\n'
    '    "mm": App.Units.Quantity("10 mm"),\n'
    '    "deg": App.Units.Quantity("10 deg"),\n'
    '    "unit": App.Units.Quantity("1.0"),\n'
    "}\n"
)

SWEEP_PROGRAM = (
    "import json as _json\n"
    "import Part\n"
    "import Sketcher\n"
    "from FreeCAD import Vector\n"
    "\n"
    'doc = App.getDocument("@DOC@")\n'
    '_candidate = _json.loads(r"""@CANDIDATE@""")\n'
    '_ctype = _candidate["type"]\n'
    '_cargs = tuple(_candidate["arguments"])\n'
    '_cdatum = _candidate["datum"]\n'
    + SWEEP_QUANTITIES
    + "_q = _quantities.get(_cdatum)\n"
    + SWEEP_FIXTURE
    + '_result = {"type": _ctype, "arguments": list(_cargs), "datum": _cdatum}\n'
    "try:\n"
    "    if _q is None:\n"
    "        _c = Sketcher.Constraint(_ctype, *_cargs)\n"
    "    else:\n"
    "        _c = Sketcher.Constraint(_ctype, *(_cargs + (_q,)))\n"
    '    _result["constructor"] = "ok"\n'
    "except Exception as _exc:\n"
    '    _result["constructor"] = type(_exc).__name__ + ": " + str(_exc)\n'
    '_result["outcome"] = "rejected"\n'
    'if _result.get("constructor") == "ok":\n'
    "    try:\n"
    "        _idx = _sk.addConstraint(_c)\n"
    '        _result["addConstraint"] = "ok"\n'
    '        _result["index"] = int(_idx)\n'
    '        _result["outcome"] = "accepted"\n'
    "    except Exception as _exc:\n"
    '        _result["addConstraint"] = type(_exc).__name__ + ": " + str(_exc)\n'
    'print("PROBE_RESULT:" + _json.dumps(_result, sort_keys=True))\n'
)

DEFAULT_FORMS_PROGRAM = (
    "import json as _json\n"
    "import Part\n"
    "import Sketcher\n"
    "from FreeCAD import Vector\n"
    "\n"
    'doc = App.getDocument("@DOC@")\n'
    '_candidates = _json.loads(r"""@CANDIDATES@""")\n' + SWEEP_QUANTITIES + "_forms = {}\n"
    "for _cand in _candidates:\n"
    '    _ctype = _cand["type"]\n'
    '    _cargs = tuple(_cand["arguments"])\n'
    '    _q = _quantities[_cand["datum"]]\n'
    '    _key = _ctype + ":" + _json.dumps(list(_cargs))\n'
    + SWEEP_FIXTURE_IN_LOOP
    + "    _entry = {}\n"
    "    try:\n"
    "        if _q is None:\n"
    "            _c = Sketcher.Constraint(_ctype, *_cargs)\n"
    "        else:\n"
    "            _c = Sketcher.Constraint(_ctype, *(_cargs + (_q,)))\n"
    '        _entry["constructor"] = "ok"\n'
    "    except Exception as _exc:\n"
    '        _entry["constructor"] = type(_exc).__name__ + ": " + str(_exc)\n'
    '    _entry["outcome"] = "rejected"\n'
    '    if _entry.get("constructor") == "ok":\n'
    "        try:\n"
    "            _idx = _sk.addConstraint(_c)\n"
    '            _entry["addConstraint"] = "ok"\n'
    '            _entry["index"] = int(_idx)\n'
    '            _entry["outcome"] = "accepted"\n'
    "        except Exception as _exc:\n"
    '            _entry["addConstraint"] = type(_exc).__name__ + ": " + str(_exc)\n'
    "    _forms[_key] = _entry\n"
    'doc.removeObject("SweepSketch")\n'
    "doc.recompute()\n"
    'print("PROBE_RESULT:" + _json.dumps({"outcome": "ok", "forms": _forms}, sort_keys=True))\n'
)


# ---------------------------------------------------------------------------
# Probe programs. @DOC@ and @TMP@ are substituted by the runner.
# ---------------------------------------------------------------------------

PROGRAM_NULL_SHAPE = """
import json as _json

doc = App.getDocument("@DOC@")
body = doc.addObject("PartDesign::Body", "NullShapeProbe")
result = {}
try:
    shape = body.Shape
    result["shape_access"] = "ok"
except Exception as exc:
    shape = None
    result["shape_access"] = type(exc).__name__ + ": " + str(exc)
if shape is not None:
    # hasattr is not safe here: FreeCAD property getters raise
    # RuntimeError for a null shape, which hasattr does not swallow.
    for name in ("Volume", "Area", "ShapeType", "BoundBox", "Solids"):
        try:
            value = getattr(shape, name)
            if name == "Solids":
                value = len(value)
            result[name] = {"present": True, "result": repr(value)[:120]}
        except Exception as exc:
            result[name] = {
                "present": type(exc).__name__ != "AttributeError",
                "raised": type(exc).__name__ + ": " + str(exc),
            }
    for name in ("isValid", "check", "isNull", "getTolerance"):
        try:
            value = getattr(shape, name)()
            result[name] = {"present": True, "result": repr(value)[:120]}
        except Exception as exc:
            result[name] = {
                "present": type(exc).__name__ != "AttributeError",
                "raised": type(exc).__name__ + ": " + str(exc),
            }
doc.removeObject(body.Name)
doc.recompute()
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

# Native check() contract the diagnostics reader depends on: a valid solid
# returns None, and an invalid face raises ValueError listing one finding per line.
PROGRAM_SHAPE_CHECK = """
import json as _json
import Part

result = {}
cases = {
    "valid_box": Part.makeBox(1, 1, 1),
    "bowtie_face": Part.Face(Part.makePolygon([
        App.Vector(0, 0, 0), App.Vector(1, 1, 0), App.Vector(1, 0, 0),
        App.Vector(0, 1, 0), App.Vector(0, 0, 0),
    ])),
}
for name, shape in cases.items():
    entry = {"isValid": bool(shape.isValid())}
    try:
        entry["check"] = {"returned": repr(shape.check())}
    except Exception as exc:
        entry["check"] = {
            "raised": type(exc).__name__,
            "lines": [line for line in str(exc).splitlines() if line.strip()],
        }
    result[name] = entry
valid, invalid = result["valid_box"], result["bowtie_face"]
checks = {
    "valid_returns_none": valid["isValid"] and valid["check"] == {"returned": "None"},
    "invalid_raises_value_error": not invalid["isValid"]
    and invalid["check"].get("raised") == "ValueError"
    and bool(invalid["check"].get("lines")),
}
result["checks"] = checks
result["outcome"] = "ok" if all(checks.values()) else "mismatch"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_ATTACHMENT = """
import json as _json

doc = App.getDocument("@DOC@")
body = doc.addObject("PartDesign::Body", "AttachProbe")
result = {}
for type_id in (
    "Sketcher::SketchObject",
    "PartDesign::Plane",
    "PartDesign::Pad",
    "Part::Box",
):
    obj = None
    try:
        obj = body.newObject(type_id, type_id.split("::")[-1] + "Probe")
        route = "body.newObject"
    except Exception:
        try:
            obj = doc.addObject(type_id, type_id.split("::")[-1] + "Probe")
            route = "doc.addObject"
        except Exception as exc:
            result[type_id] = {
                "outcome": "create_error",
                "error": type(exc).__name__ + ": " + str(exc),
            }
            continue
    entry = {"route": route}
    props = {}
    for prop in ("Support", "AttachmentSupport", "MapMode"):
        props[prop] = hasattr(obj, prop)
    entry["properties"] = props
    entry["outcome"] = "ok"
    result[type_id] = entry
    doc.removeObject(obj.Name)
doc.removeObject(body.Name)
doc.recompute()
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps({"types": result, "outcome": "ok"}, sort_keys=True))
"""

GEOMETRY_FIXTURE = """
import json as _json
import Part
from FreeCAD import Vector

doc = App.getDocument("@DOC@")
sk = doc.addObject("Sketcher::SketchObject", "GeoProbe")
sk.addGeometry(Part.LineSegment(Vector(0, 0, 0), Vector(10, 0, 0)), False)
sk.addGeometry(Part.Circle(Vector(0, 0, 0), Vector(0, 0, 1), 5.0), False)
sk.addGeometry(
    Part.ArcOfCircle(Part.Circle(Vector(0, 0, 0), Vector(0, 0, 1), 5.0), 0.0, 1.0), False
)
sk.addGeometry(Part.Point(Vector(1, 2, 0)), False)
"""

PROGRAM_GEOMETRY_ATTRS = (
    GEOMETRY_FIXTURE
    + """
names = (
    "StartPoint",
    "EndPoint",
    "Circle",
    "Center",
    "Radius",
    "FirstParameter",
    "LastParameter",
    "x",
    "y",
    "Construction",
)
elements = {}
for i, geo in enumerate(sk.Geometry):
    entry = {"native": type(geo).__name__}
    attrs = {}
    for name in names:
        item = {"present": hasattr(geo, name)}
        if item["present"]:
            try:
                item["result"] = repr(getattr(geo, name))
            except Exception as exc:
                item["raised"] = type(exc).__name__ + ": " + str(exc)
        attrs[name] = item
    entry["attributes"] = attrs
    elements[str(i)] = entry
doc.removeObject(sk.Name)
doc.recompute()
print("PROBE_RESULT:" + _json.dumps({"outcome": "ok", "elements": elements}, sort_keys=True))
"""
)

PROGRAM_GET_CONSTRUCTION = (
    GEOMETRY_FIXTURE
    + """
sk.addGeometry(Part.LineSegment(Vector(0, 5, 0), Vector(10, 5, 0)), True)
result = {"getConstruction": {"present": hasattr(sk, "getConstruction")}}
result["getConstruction"]["callable"] = callable(getattr(sk, "getConstruction", None))
if result["getConstruction"]["callable"]:
    for index in (0, 1):
        try:
            result["getConstruction"]["index%d" % index] = repr(sk.getConstruction(index))
        except Exception as exc:
            result["getConstruction"]["index%d_error" % index] = (
                type(exc).__name__ + ": " + str(exc)
            )
result["elements_have_Construction"] = [hasattr(g, "Construction") for g in sk.Geometry]
result["outcome"] = "ok"
doc.removeObject(sk.Name)
doc.recompute()
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""
)

PROGRAM_CONSTRAINT_ATTRS = """
import json as _json
import Part
import Sketcher
from FreeCAD import Vector

doc = App.getDocument("@DOC@")
sk = doc.addObject("Sketcher::SketchObject", "ConAttrProbe")
sk.addGeometry(Part.LineSegment(Vector(0, 0, 0), Vector(10, 0, 0)), False)
sk.addGeometry(Part.LineSegment(Vector(10, 0, 0), Vector(10, 10, 0)), False)
sk.addConstraint(Sketcher.Constraint("Coincident", 0, 2, 1, 1))
c = sk.Constraints[0]
entry = {}
for name in ("Driving", "IsDriving", "IsActive", "Type", "Value", "Name"):
    item = {"present": hasattr(c, name)}
    if item["present"]:
        try:
            value = getattr(c, name)
            item["result"] = repr(value() if callable(value) else value)
        except Exception as exc:
            item["raised"] = type(exc).__name__ + ": " + str(exc)
    entry[name] = item
doc.removeObject(sk.Name)
doc.recompute()
print("PROBE_RESULT:" + _json.dumps({"outcome": "ok", "constraint": entry}, sort_keys=True))
"""

PROGRAM_SOLVER_ATTRS = """
import json as _json
import Part
from FreeCAD import Vector

doc = App.getDocument("@DOC@")
sk = doc.addObject("Sketcher::SketchObject", "SolverProbe")
sk.addGeometry(Part.LineSegment(Vector(0, 0, 0), Vector(10, 0, 0)), False)
doc.recompute()
solve_result = None
solve_error = None
try:
    solve_result = repr(sk.solve())
except Exception as exc:
    solve_error = type(exc).__name__ + ": " + str(exc)
entry = {}
for name in ("DoF", "FullyConstrained"):
    item = {"present": hasattr(sk, name)}
    if item["present"]:
        try:
            item["value"] = repr(getattr(sk, name))
        except Exception as exc:
            item["raised"] = type(exc).__name__ + ": " + str(exc)
    entry[name] = item
for name in ("getSolverDoF", "getSolverMessages"):
    item = {"present": hasattr(sk, name), "callable": callable(getattr(sk, name, None))}
    if item["callable"]:
        try:
            item["result"] = repr(getattr(sk, name)())
        except Exception as exc:
            item["raised"] = type(exc).__name__ + ": " + str(exc)
    entry[name] = item
doc.removeObject(sk.Name)
doc.recompute()
print(
    "PROBE_RESULT:"
    + _json.dumps(
        {
            "outcome": "ok",
            "solve": solve_result,
            "solve_error": solve_error,
            "attributes": entry,
        },
        sort_keys=True,
    )
)
"""


def datum_program(kind: str) -> str:
    """One setDatum probe: fixture constraint plus a string or quantity edit."""
    edit_line = (
        '    sk.setDatum(_idx, "12 mm")\n'
        if kind == "string"
        else '    sk.setDatum(_idx, App.Units.Quantity("12 mm"))\n'
    )
    return (
        "import json as _json\n"
        "import Part\n"
        "import Sketcher\n"
        "from FreeCAD import Vector\n"
        "\n"
        'doc = App.getDocument("@DOC@")\n'
        'sk = doc.addObject("Sketcher::SketchObject", "DatumProbe")\n'
        "sk.addGeometry(Part.LineSegment(Vector(0, 0, 0), Vector(10, 0, 0)), False)\n"
        '_idx = int(sk.addConstraint(Sketcher.Constraint("DistanceX", 0, 1, 0, 2, '
        'App.Units.Quantity("10 mm"))))\n'
        'result = {"constraint_index": _idx}\n'
        "try:\n" + edit_line + '    result["edit"] = "ok"\n'
        "except Exception as exc:\n"
        '    result["edit"] = type(exc).__name__ + ": " + str(exc)\n'
        "try:\n"
        '    result["value_after"] = repr(sk.Constraints[_idx].Value)\n'
        "except Exception as exc:\n"
        '    result["value_after"] = type(exc).__name__ + ": " + str(exc)\n'
        'result["outcome"] = "ok" if result.get("edit") == "ok" else "rejected"\n'
        "doc.removeObject(sk.Name)\n"
        "doc.recompute()\n"
        'print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))\n'
    )


PROGRAM_PROPERTY_STATUS = """
import json as _json

doc = App.getDocument("@DOC@")
box = doc.addObject("Part::Box", "PropProbe")
result = {}
props = {}
props["PropertiesList"] = {"present": hasattr(box, "PropertiesList")}
if props["PropertiesList"]["present"]:
    props["PropertiesList"]["result"] = list(box.PropertiesList)
props["supportedTypes"] = {"present": hasattr(doc, "supportedTypes")}
if props["supportedTypes"]["present"]:
    try:
        props["supportedTypes"]["result"] = repr(doc.supportedTypes())
    except Exception as exc:
        props["supportedTypes"]["raised"] = type(exc).__name__ + ": " + str(exc)
for name in ("Length", "Width", "Height", "Missing"):
    entry = {}
    if hasattr(box, "getPropertyStatus"):
        try:
            entry["status"] = list(box.getPropertyStatus(name))
        except Exception as exc:
            entry["status_error"] = type(exc).__name__ + ": " + str(exc)
    if hasattr(box, "getTypeIdOfProperty"):
        try:
            entry["typeId"] = repr(box.getTypeIdOfProperty(name))
        except Exception as exc:
            entry["typeId_error"] = type(exc).__name__ + ": " + str(exc)
    props[name] = entry
result["properties"] = props
result["outcome"] = "ok"
try:
    import Import

    try:
        Import.insert()
    except TypeError as exc:
        result["import_insert_signature"] = str(exc)
    except Exception as exc:
        result["import_insert_signature"] = type(exc).__name__ + ": " + str(exc)
except ImportError as exc:
    result["import_insert_signature"] = "Import module unavailable: " + str(exc)
doc.removeObject(box.Name)
doc.recompute()
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_MESH_PIPELINE = """
import json as _json
import os
import Part
import Mesh
import MeshPart


def _solid(mesh):
    return repr(mesh.isSolid() if callable(mesh.isSolid) else mesh.isSolid)


tmp = "@TMP@"
box = Part.makeBox(10, 10, 10)
result = {}
try:
    MeshPart.meshFromShape()
except TypeError as exc:
    result["signature_error"] = str(exc)
except Exception as exc:
    result["signature_error"] = type(exc).__name__ + ": " + str(exc)
try:
    mesh = MeshPart.meshFromShape(Shape=box)
except RuntimeError as exc:
    if "SMESH was built without NETGEN support" not in str(exc):
        raise
    result["defaults"] = {"unavailable": str(exc)}
else:
    result["defaults"] = {
        "countFacets": int(mesh.CountFacets),
        "isSolid": _solid(mesh),
        "boundBox": repr(mesh.BoundBox),
    }
tuned = MeshPart.meshFromShape(
    Shape=box, LinearDeflection=0.03, AngularDeflection=0.12, Relative=False
)
result["addon_kwargs"] = {"accepted": True, "countFacets": int(tuned.CountFacets)}
stl_path = os.path.join(tmp, "probe_mesh.stl")
tuned.write(stl_path)
reread = Mesh.Mesh(stl_path)
result["stl_readback"] = {
    "countFacets": int(reread.CountFacets),
    "isSolid": _solid(reread),
    "boundBox": repr(reread.BoundBox),
}
m3mf_path = os.path.join(tmp, "probe_mesh.3mf")
try:
    tuned.write(m3mf_path)
    result["write_3mf_plain"] = "ok"
except Exception as exc:
    result["write_3mf_plain"] = type(exc).__name__ + ": " + str(exc)
try:
    tuned.write(m3mf_path, Format="3MF")
    result["write_3mf_format_kwarg"] = "ok"
except Exception as exc:
    result["write_3mf_format_kwarg"] = type(exc).__name__ + ": " + str(exc)
reread3 = Mesh.Mesh(m3mf_path)
result["threemf_readback"] = {
    "countFacets": int(reread3.CountFacets),
    "isSolid": _solid(reread3),
}
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_PART_READ = """
import json as _json
import os
import Part

tmp = "@TMP@"
box = Part.makeBox(10, 10, 10)
step_path = os.path.join(tmp, "probe_part.step")
result = {}
try:
    Part.write(box, step_path)
    result["part_write"] = "ok"
except Exception as exc:
    result["part_write"] = type(exc).__name__ + ": " + str(exc)
if result["part_write"] != "ok":
    try:
        box.exportStep(step_path)
        result["shape_exportStep"] = "ok"
    except Exception as exc:
        result["shape_exportStep"] = type(exc).__name__ + ": " + str(exc)
shape = Part.read(step_path)
solids = list(shape.Solids)
result["readback"] = {
    "type": type(shape).__name__,
    "volume": repr(sum(solid.Volume for solid in solids)),
    "solidCount": len(solids),
    "isValid": repr(shape.isValid()),
    "boundBox": repr(shape.BoundBox),
}
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_GUI_SELECTION = """
import json as _json
import os

doc = App.getDocument("@DOC@")
box = doc.addObject("Part::Box", "SelProbe")
doc.recompute()
result = {}
Gui.Selection.clearSelection()
try:
    Gui.Selection.addSelection(box)
    result["addSelection_obj"] = "ok"
except Exception as exc:
    result["addSelection_obj"] = type(exc).__name__ + ": " + str(exc)
try:
    Gui.Selection.addSelection(doc.Name, box.Name, "Face3", 1.0, 2.0, 3.0)
    result["addSelection_doc_sub_xyz"] = "ok"
except Exception as exc:
    result["addSelection_doc_sub_xyz"] = type(exc).__name__ + ": " + str(exc)
try:
    sel = Gui.Selection.getSelectionEx(doc.Name)
    first = sel[0] if len(sel) else None
    result["getSelectionEx"] = {
        "count": len(sel),
        "first_object": repr(first.ObjectName) if first else None,
        "first_subelements": list(first.SubElementNames) if first else None,
        "first_has_shape": getattr(first, "HasShape", None),
    }
except Exception as exc:
    result["getSelectionEx"] = type(exc).__name__ + ": " + str(exc)
try:
    result["sendMsgToActiveView"] = repr(Gui.SendMsgToActiveView("ViewFit"))
except Exception as exc:
    result["sendMsgToActiveView"] = type(exc).__name__ + ": " + str(exc)
try:
    view = Gui.activeDocument().activeView()
    if view is None:
        result["saveImage"] = "no active view"
    else:
        image_path = os.path.join("@TMP@", "probe_view.png")
        view.saveImage(image_path, 400, 300, "Current")
        result["saveImage"] = {
            "arity": "path, width, height, style",
            "file_exists": os.path.exists(image_path),
        }
except Exception as exc:
    result["saveImage"] = type(exc).__name__ + ": " + str(exc)
doc.removeObject(box.Name)
doc.recompute()
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_QT_SCHEDULE = """
import json as _json
from PySide import QtCore

state = globals().setdefault("_probe_state", {})
app = QtCore.QCoreApplication.instance()
state["qt_thread_is_app_thread"] = bool(
    app is not None and QtCore.QThread.currentThread() is app.thread()
)
state["timer_fired"] = False
state["timer_thread_is_app_thread"] = None


def _on_timer(state=state):
    state["timer_fired"] = True
    app2 = QtCore.QCoreApplication.instance()
    state["timer_thread_is_app_thread"] = bool(
        app2 is not None and QtCore.QThread.currentThread() is app2.thread()
    )


QtCore.QTimer.singleShot(0, _on_timer)
print(
    "PROBE_RESULT:"
    + _json.dumps(
        {
            "outcome": "ok",
            "stage": "scheduled",
            "qt_thread_is_app_thread": state["qt_thread_is_app_thread"],
        },
        sort_keys=True,
    )
)
"""

PROGRAM_QT_COLLECT = """
import json as _json

state = globals().get("_probe_state", {})
print(
    "PROBE_RESULT:"
    + _json.dumps(
        {
            "outcome": "ok",
            "stage": "collected",
            "timer_fired": state.get("timer_fired"),
            "timer_thread_is_app_thread": state.get("timer_thread_is_app_thread"),
        },
        sort_keys=True,
    )
)
"""

PROGRAM_FEM_OBJECTS = """
import json as _json
import ObjectsFem

factories = sorted(n for n in dir(ObjectsFem) if n.startswith("make"))
print(
    "PROBE_RESULT:"
    + _json.dumps({"outcome": "ok", "factories": factories}, sort_keys=True)
)
"""

PROGRAM_FEATURE_HELIX = """
import json as _json
import Part

doc = App.getDocument("@DOC@")
body = doc.addObject("PartDesign::Body", "HelixBody")
doc.recompute()
xy_plane = next(
    m for m in body.Origin.OriginFeatures if getattr(m, "Role", "") == "XY_Plane"
)


def _sketch(name, radius):
    sketch = body.newObject("Sketcher::SketchObject", name)
    sketch.AttachmentSupport = (xy_plane, [""])
    sketch.MapMode = "FlatFace"
    sketch.addGeometry(
        Part.Circle(App.Vector(2, 0, 0), App.Vector(0, 0, 1), radius), False
    )
    doc.recompute()
    return sketch


result = {}
profile = _sketch("HelixSketch", 1)
helix = body.newObject("PartDesign::AdditiveHelix", "AdditiveHelix")
helix.Profile = profile
helix.ReferenceAxis = (profile, ["V_Axis"])
helix.Mode = 1
helix.Pitch = 3
helix.Height = 9
helix.Turns = 2
helix.Angle = 0
doc.recompute()
result["additive"] = {
    "valid": bool(helix.Shape.isValid()),
    "volume": repr(helix.Shape.Volume),
    "modeEnumerations": list(helix.getEnumerationsOfProperty("Mode")),
    "tipAdvance": bool(body.Tip is helix),
}
stock = _sketch("HelixPadSketch", 5)
pad = body.newObject("PartDesign::Pad", "HelixPad")
pad.Profile = stock
pad.Length = 10
doc.recompute()
groove = _sketch("HelixGrooveSketch", 1)
subtractive = body.newObject("PartDesign::SubtractiveHelix", "SubtractiveHelix")
subtractive.Profile = groove
subtractive.ReferenceAxis = (groove, ["V_Axis"])
subtractive.Mode = 1
subtractive.Pitch = 3
subtractive.Height = 9
subtractive.Turns = 2
subtractive.Angle = 0
doc.recompute()
result["subtractive"] = {
    "valid": bool(subtractive.Shape.isValid()),
    "volume": repr(subtractive.Shape.Volume),
    "state": list(subtractive.State),
}
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_FEATURE_PRIMITIVES = """
import json as _json

doc = App.getDocument("@DOC@")
# Exact recorded dims from PartDesignTests/TestPrimitive.py: each additive
# case is followed by its subtractive inner primitive.
PRIMITIVE_DIMS = {
    "box": (
        {"Length": 11, "Width": 11, "Height": 11},
        {"Length": 10, "Width": 10, "Height": 10},
    ),
    "cylinder": (
        {"Radius": 11, "Height": 10, "Angle": 360},
        {"Radius": 10, "Height": 10, "Angle": 360},
    ),
    "cone": (
        {"Radius1": 0, "Radius2": 4, "Height": 10},
        {"Radius1": 0, "Radius2": 3, "Height": 10},
    ),
    "sphere": ({"Radius": 6}, {"Radius": 5}),
    "prism": (
        {"Polygon": 6, "Circumradius": 4, "Height": 10},
        {"Polygon": 6, "Circumradius": 3, "Height": 10},
    ),
    "torus": ({"Radius1": 10, "Radius2": 4}, {"Radius1": 10, "Radius2": 3}),
    "ellipsoid": ({"Radius1": 2, "Radius2": 4}, {"Radius1": 1.5, "Radius2": 3}),
    "wedge": (
        {"X2min": 5, "X2max": 5, "Z2min": 0, "Z2max": 10},
        {
            "Xmin": 1,
            "Xmax": 9,
            "Ymax": 9,
            "X2min": 5,
            "X2max": 5,
            "Z2min": 0,
            "Z2max": 10,
        },
    ),
}
result = {}
for shape, (additive_dims, subtractive_dims) in PRIMITIVE_DIMS.items():
    body = doc.addObject("PartDesign::Body", "PrimBody_" + shape)
    doc.recompute()
    additive = body.newObject(
        "PartDesign::Additive" + shape.capitalize(), "PrimAdd_" + shape
    )
    for key, value in additive_dims.items():
        setattr(additive, key, value)
    doc.recompute()
    result[shape + ".additive"] = {
        "valid": bool(additive.Shape.isValid()),
        "volume": repr(additive.Shape.Volume),
        "tipAdvance": bool(body.Tip is additive),
    }
    subtractive = body.newObject(
        "PartDesign::Subtractive" + shape.capitalize(), "PrimSub_" + shape
    )
    for key, value in subtractive_dims.items():
        setattr(subtractive, key, value)
    doc.recompute()
    result[shape + ".subtractive"] = {
        "valid": bool(subtractive.Shape.isValid()),
        "volume": repr(subtractive.Shape.Volume),
        "tipAdvance": bool(body.Tip is subtractive),
    }
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_FEATURE_SUBSHAPEBINDER = """
import json as _json

doc = App.getDocument("@DOC@")
result = {}
source_body = doc.addObject("PartDesign::Body", "BinderBodyA")
doc.recompute()
box = source_body.newObject("PartDesign::AdditiveBox", "BinderBox")
box.Length = 10
box.Width = 10
box.Height = 10
doc.recompute()
target_body = doc.addObject("PartDesign::Body", "BinderBodyB")
doc.recompute()
binder = target_body.newObject("PartDesign::SubShapeBinder", "Binder")
binder.Support = [(box, "Face1")]
doc.recompute()
result["binder"] = {
    "valid": bool(binder.Shape.isValid()),
    "volume": repr(binder.Shape.Volume),
    "state": list(binder.State),
    "tipAdvance": bool(target_body.Tip is binder),
}
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_FEATURE_MULTITRANSFORM = """
import json as _json
import Part

doc = App.getDocument("@DOC@")
body = doc.addObject("PartDesign::Body", "MtBody")
doc.recompute()
xy_plane = next(
    m for m in body.Origin.OriginFeatures if getattr(m, "Role", "") == "XY_Plane"
)
sketch = body.newObject("Sketcher::SketchObject", "MtSketch")
sketch.AttachmentSupport = (xy_plane, [""])
sketch.MapMode = "FlatFace"
sketch.addGeometry(Part.LineSegment(App.Vector(0, 0, 0), App.Vector(10, 0, 0)), False)
sketch.addGeometry(Part.LineSegment(App.Vector(10, 0, 0), App.Vector(10, 10, 0)), False)
sketch.addGeometry(Part.LineSegment(App.Vector(10, 10, 0), App.Vector(0, 10, 0)), False)
sketch.addGeometry(Part.LineSegment(App.Vector(0, 10, 0), App.Vector(0, 0, 0)), False)
doc.recompute()
pad = body.newObject("PartDesign::Pad", "MtPad")
pad.Profile = sketch
pad.Length = 10
doc.recompute()
# Children carry no Originals: the parent drives them.
mirrored = body.newObject("PartDesign::Mirrored", "MtMirrored")
mirrored.MirrorPlane = (sketch, ["H_Axis"])
linear = body.newObject("PartDesign::LinearPattern", "MtLinear")
linear.Direction = (sketch, ["H_Axis"])
linear.Length = 20
linear.Occurrences = 3
polar = body.newObject("PartDesign::PolarPattern", "MtPolar")
polar.Axis = (sketch, ["N_Axis"])
polar.Angle = 360
polar.Occurrences = 4
multi = body.newObject("PartDesign::MultiTransform", "Mt")
multi.Originals = [pad]
multi.Transformations = [mirrored, linear, polar]
doc.recompute()
result = {
    "multiTransform": {
        "valid": bool(multi.Shape.isValid()),
        "volume": repr(multi.Shape.Volume),
        "state": list(multi.State),
        "tipName": body.Tip.Name,
    },
    "outcome": "ok",
}
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_FEATURE_SCALED = """
import json as _json
import Part

doc = App.getDocument("@DOC@")
body = doc.addObject("PartDesign::Body", "ScaledBody")
doc.recompute()
xy_plane = next(
    m for m in body.Origin.OriginFeatures if getattr(m, "Role", "") == "XY_Plane"
)
sketch = body.newObject("Sketcher::SketchObject", "ScaledSketch")
sketch.AttachmentSupport = (xy_plane, [""])
sketch.MapMode = "FlatFace"
sketch.addGeometry(Part.LineSegment(App.Vector(0, 0, 0), App.Vector(10, 0, 0)), False)
sketch.addGeometry(Part.LineSegment(App.Vector(10, 0, 0), App.Vector(10, 10, 0)), False)
sketch.addGeometry(Part.LineSegment(App.Vector(10, 10, 0), App.Vector(0, 10, 0)), False)
sketch.addGeometry(Part.LineSegment(App.Vector(0, 10, 0), App.Vector(0, 0, 0)), False)
doc.recompute()
pad = body.newObject("PartDesign::Pad", "ScaledPad")
pad.Profile = sketch
pad.Length = 10
doc.recompute()
scaled = body.newObject("PartDesign::Scaled", "Scaled")
scaled.Originals = [pad]
scaled.Factor = 2
scaled.Occurrences = 2
doc.recompute()
result = {
    "scaled": {
        "valid": bool(scaled.Shape.isValid()),
        "volume": repr(scaled.Shape.Volume),
        "state": list(scaled.State),
        "tipName": body.Tip.Name,
    },
    "outcome": "ok",
}
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_FEATURE_DATUMPOINT = """
import json as _json

doc = App.getDocument("@DOC@")
body = doc.addObject("PartDesign::Body", "DatumPointBody")
doc.recompute()
xy_plane = next(
    m for m in body.Origin.OriginFeatures if getattr(m, "Role", "") == "XY_Plane"
)
point = body.newObject("PartDesign::Point", "DatumPoint")
point.AttachmentSupport = [(xy_plane, "")]
point.MapMode = "ObjectOrigin"
doc.recompute()
result = {
    "datumPoint": {
        "state": list(point.State),
        "attachmentOffsetBase": repr(point.AttachmentOffset.Base),
        "tipAdvance": bool(body.Tip is point),
    },
    "outcome": "ok",
}
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_HOLE_THREAD_ENUMS = """
import json as _json
import Part

doc = App.getDocument("@DOC@")
body = doc.addObject("PartDesign::Body", "HoleBody")
doc.recompute()
xy_plane = next(
    m for m in body.Origin.OriginFeatures if getattr(m, "Role", "") == "XY_Plane"
)
stock_sketch = body.newObject("Sketcher::SketchObject", "HoleStockSketch")
stock_sketch.AttachmentSupport = (xy_plane, [""])
stock_sketch.MapMode = "FlatFace"
stock_sketch.addGeometry(
    Part.Circle(App.Vector(0, 0, 0), App.Vector(0, 0, 1), 5), False
)
doc.recompute()
stock = body.newObject("PartDesign::Pad", "HoleStock")
stock.Profile = stock_sketch
stock.Length = 10
doc.recompute()
hole_sketch = body.newObject("Sketcher::SketchObject", "HoleSketch")
hole_sketch.AttachmentSupport = (xy_plane, [""])
hole_sketch.MapMode = "FlatFace"
hole_sketch.addGeometry(
    Part.Circle(App.Vector(0, 0, 0), App.Vector(0, 0, 1), 2), False
)
doc.recompute()
hole = body.newObject("PartDesign::Hole", "Hole")
hole.Profile = hole_sketch
hole.DepthType = "ThroughAll"
doc.recompute()
result = {"enumerations": {}}
for name in ("HoleCutType", "DepthType", "ThreadType", "DrillPoint", "ThreadSize"):
    result["enumerations"][name] = list(hole.getEnumerationsOfProperty(name))
hole.ThreadType = "ISOMetricProfile"
result["threadSizeAfter"] = list(hole.getEnumerationsOfProperty("ThreadSize"))
first_size = result["threadSizeAfter"][0]
try:
    hole.ThreadSize = first_size
    result["firstSizeAssign"] = {"size": first_size, "ok": True}
except Exception as exc:
    result["firstSizeAssign"] = {"size": first_size, "ok": False, "error": str(exc)}
result["holeState"] = list(hole.State)
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_DOC_LIFECYCLE = """
import json as _json
import os

doc = App.getDocument("@DOC@")
result = {}
result["undo_mode_present"] = hasattr(doc, "UndoMode")
result["undo_mode"] = repr(getattr(doc, "UndoMode", None))
doc.openTransaction("probe")
doc.addObject("Part::Box", "LifecycleBox")
doc.commitTransaction()
result["doc_isTouched_present"] = hasattr(doc, "isTouched")
if result["doc_isTouched_present"]:
    try:
        result["doc_isTouched_after_commit"] = bool(doc.isTouched())
    except Exception as exc:
        result["doc_isTouched_after_commit"] = type(exc).__name__ + ": " + str(exc)
doc.recompute()
if result["doc_isTouched_present"]:
    try:
        result["doc_isTouched_after_recompute"] = bool(doc.isTouched())
    except Exception as exc:
        result["doc_isTouched_after_recompute"] = type(exc).__name__ + ": " + str(exc)
path = os.path.join("@TMP@", "lifecycle.FCStd")
doc.saveAs(path)
result["saved_path_exists"] = os.path.exists(path)
name = doc.Name
App.closeDocument(name)
reopened = App.openDocument(path)
result["reopened"] = {
    "name": reopened.Name,
    "label": reopened.Label,
    "object_count": len(reopened.Objects),
    "file_name": os.path.relpath(reopened.FileName, "@TMP@"),
}
if hasattr(reopened, "isTouched"):
    try:
        result["reopened_isTouched"] = bool(reopened.isTouched())
    except Exception as exc:
        result["reopened_isTouched"] = type(exc).__name__ + ": " + str(exc)
App.closeDocument(reopened.Name)
result["outcome"] = "ok"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""


# ---------------------------------------------------------------------------
# Runner.
# ---------------------------------------------------------------------------


class Runner:
    """Executes probe steps with journaling, crash policy, and restarts."""

    def __init__(self, client: FreeCadMcpClient, journal: Journal, dev: bool, token: str) -> None:
        self.client = client
        self.journal = journal
        self.dev = dev
        self.token = token
        self.restarts = 0
        self.doc_name: str | None = None
        self.steps: list[tuple[str, str, bool]] = []
        self.process_start = self._record_process_start()

    def _record_process_start(self) -> float:
        starts = [s for s in (process_start_epoch(p) for p in freecad_pids()) if s is not None]
        return min(starts) if starts else time.time()

    def ensure_document(self) -> str:
        if self.doc_name:
            return self.doc_name
        wanted = f"MCP_NativeContract_{os.getpid()}"
        result = self.client.call_tool("new_document", {"name": wanted})
        self.doc_name = str(result["name"])
        return self.doc_name

    def close_document(self) -> None:
        if not self.doc_name:
            return
        name = self.doc_name
        self.doc_name = None
        try:
            self.client.call_tool("close_document", {"document": name})
            self.journal.record({"step": "cleanup.close_document", "outcome": "closed"})
        except (ToolFailure, ProtocolFailure, *TRANSPORT_ERRORS) as exc:
            self.journal.record(
                {"step": "cleanup.close_document", "outcome": "skipped", "error": repr(exc)}
            )

    def substitute(self, program: str) -> str:
        return program.replace("@DOC@", self.ensure_document()).replace("@TMP@", TMP_DIR)

    def run_program(self, program: str) -> dict:
        return self.client.run_script(self.substitute(program))

    @staticmethod
    def extract_payload(result: dict) -> dict:
        for line in reversed((result.get("stdout") or "").splitlines()):
            if line.startswith(RESULT_PREFIX):
                return json.loads(line[len(RESULT_PREFIX) :])
        return {
            "outcome": "script_error",
            "stdoutTail": (result.get("stdout") or "")[-1500:],
            "stderrTail": (result.get("stderr") or "")[-1500:],
        }

    def step(self, name: str, sent: dict, perform) -> tuple[dict, bool]:
        """Journal, run, classify one probe step. Returns (payload, crashed)."""
        self.journal.record({"step": name, "sent": redact(sent, self.token)})
        try:
            payload = perform()
        except ToolFailure as exc:
            self.steps.append((name, "script_error", False))
            return {"outcome": "script_error", "error": repr(exc)}, False
        except TRANSPORT_ERRORS as exc:
            return self._transport_failure(name, exc, perform)
        self.steps.append((name, str(payload.get("outcome", "?")), False))
        return payload, False

    def script_step(self, name: str, program: str) -> tuple[dict, bool]:
        sent = {
            "tool": "run_script",
            "arguments": {"code": program, "session_id": SESSION_ID},
        }
        return self.step(name, sent, lambda: self.extract_payload(self.run_program(program)))

    def _transport_failure(self, name: str, exc: Exception, perform) -> tuple[dict, bool]:
        if wait_alive_verdict(5.0):
            self.journal.record({"step": name, "outcome": "error", "error": repr(exc)})
            try:
                payload = perform()
            except ToolFailure as exc2:
                self.steps.append((name, "script_error", False))
                return {"outcome": "script_error", "error": repr(exc2)}, False
            except TRANSPORT_ERRORS as exc2:
                if wait_alive_verdict(5.0):
                    self.journal.record({"step": name, "outcome": "error", "error": repr(exc2)})
                    self.steps.append((name, "error", False))
                    return {"outcome": "error", "error": repr(exc2)}, False
                exc = exc2
            else:
                self.steps.append((name, str(payload.get("outcome", "?")), False))
                return payload, False
        return self._on_crash(name, exc)

    def _on_crash(self, name: str, exc: Exception) -> tuple[dict, bool]:
        self.journal.record({"step": name, "outcome": "crash", "error": repr(exc)})
        report = newest_crash_report(self.process_start)
        diagnosis = None
        copied_path: str | None = None
        if report:
            diagnosis = parse_ips(report)
            copied_path = os.path.join(CONTRACT_DIR, os.path.basename(report))
            shutil.copy2(report, copied_path)
        self.journal.record({"step": name, "crashReport": copied_path, "diagnosis": diagnosis})
        print(f"CRASH confirmed at step {name!r}; FreeCAD process is gone ({exc!r})")
        if copied_path:
            print(f"  crash report copy: {copied_path}")
        else:
            print("  no crash report newer than this run's process start was found")
        if not self.dev:
            raise VerificationCrash(name, self.journal.path, copied_path)
        self.steps.append((name, "crash:restarted", True))
        self._restart(name)
        return {"outcome": "abort", "error": repr(exc)}, True

    def _restart(self, name: str) -> None:
        if self.restarts >= MAX_RESTARTS:
            raise ProbeFatal(
                f"restart bound of {MAX_RESTARTS} exceeded; journal: {self.journal.path}"
            )
        self.restarts += 1
        print(f"restarting FreeCAD (restart {self.restarts}/{MAX_RESTARTS})")
        subprocess.run(
            ["osascript", "-e", 'quit app "FreeCAD"'],
            capture_output=True,
            check=False,
            timeout=60,
        )
        if not wait_pgrep_empty(20.0):
            raise ProbeFatal(
                f"FreeCAD did not quit within 20 seconds; journal: {self.journal.path}"
            )
        try:
            subprocess.run(
                ["osascript", "-e", 'tell application "FreeCAD" to activate'],
                check=True,
                capture_output=True,
                timeout=60,
            )
        except subprocess.SubprocessError:
            subprocess.run(["open", "-a", "FreeCAD"], capture_output=True, check=False, timeout=60)
        deadline = time.monotonic() + RESTART_POLL_S
        caps_ok = False
        ready = False
        while time.monotonic() < deadline:
            try:
                caps = self.client.discover_capabilities()
                caps_ok = True
                gui = caps.get("gui") or {}
                if gui.get("state") == "healthy" and gui.get("queuedJobs") == 0:
                    self.doc_name = None
                    doc = self.ensure_document()
                    self.client.call_tool("inspect_objects", {"document": doc}, timeout=60.0)
                    ready = True
                    break
            except (ToolFailure, ProtocolFailure, *TRANSPORT_ERRORS):
                pass
            time.sleep(2.0)
        if not ready:
            if caps_ok:
                raise ProbeFatal(
                    "FreeCAD restarted but the MCP server never reported a healthy, "
                    f"idle GUI within {RESTART_POLL_S:.0f}s; check for a startup "
                    f"dialog; journal: {self.journal.path}"
                )
            raise ProbeFatal(
                "FreeCAD restarted but the MCP server did not start; start it "
                f"manually and re-run; journal: {self.journal.path}"
            )
        self.process_start = self._record_process_start()
        self.journal.record({"step": name, "outcome": "restarted", "document": self.doc_name})


# ---------------------------------------------------------------------------
# Probe sequence.
# ---------------------------------------------------------------------------


def server_version_payload(client: FreeCadMcpClient) -> dict:
    caps = client.discover_capabilities()
    freecad = caps.get("freecad") or {}
    version = [str(part) for part in freecad.get("version") or []]
    return {
        "outcome": "ok",
        "version": ".".join(version[:3]),
        "full": [str(part) for part in freecad.get("full") or []],
    }


def _create_object(
    runner: Runner, doc: str, name: str, type_id: str, properties: dict | None = None
) -> str:
    """Create one object through ``create_object``; return its actual name."""

    arguments: dict = {"document": doc, "type": type_id, "name": name}
    if properties is not None:
        arguments["properties"] = properties
    created = runner.client.call_tool("create_object", arguments)
    return str(created["object"]["name"])


def _create_primitive_box(runner: Runner, doc: str, body: str, name: str, length: float) -> str:
    """Create one additive 10 mm-wide box feature in ``body``; return its name."""

    created = runner.client.call_tool(
        "create_feature",
        {
            "document": doc,
            "body": body,
            "kind": "primitive",
            "name": name,
            "parameters": {
                "shape": "box",
                "mode": "additive",
                "length": length,
                "width": 10.0,
                "height": 10.0,
            },
            "expected_solids": 1,
        },
    )
    return str(created["object"]["name"])


def _delete_objects(runner: Runner, doc: str, names: list[str]) -> list[str]:
    """Delete each name; return one description per deletion that failed."""

    failures: list[str] = []
    for name in names:
        try:
            runner.client.call_tool("delete_object", {"document": doc, "object": name})
        except (ToolFailure, ProtocolFailure) as exc:
            failures.append(f"{name}: {exc!r}")
    return failures


def measure_difference_payload(runner: Runner) -> dict:
    """``measure(mode="difference")`` over a 10 mm box and a nested 5 mm box."""

    doc = runner.ensure_document()
    big = _create_object(
        runner, doc, "ContractDiffBig", "Part::Box", {"Length": 10.0, "Width": 10.0, "Height": 10.0}
    )
    small = _create_object(
        runner, doc, "ContractDiffSmall", "Part::Box", {"Length": 5.0, "Width": 5.0, "Height": 5.0}
    )
    forward = runner.client.call_tool(
        "measure",
        {"document": doc, "a": {"object": big}, "mode": "difference", "b": {"object": small}},
    )
    reverse = runner.client.call_tool(
        "measure",
        {"document": doc, "a": {"object": small}, "mode": "difference", "b": {"object": big}},
    )
    cleanup_failures = _delete_objects(runner, doc, [big, small])
    forward_volume = forward.get("difference_volume")
    reverse_volume = reverse.get("difference_volume")
    checks = {
        "forward_volume_875": isinstance(forward_volume, (int, float))
        and abs(float(forward_volume) - 875.0) <= 1e-6,
        "forward_solid_count_1": forward.get("solid_count") == 1,
        "forward_bounds_present": isinstance(forward.get("bounds"), list),
        "reverse_volume_0": reverse_volume == 0.0,
        "reverse_bounds_null": reverse.get("bounds") is None,
        "cleanup": not cleanup_failures,
    }
    return {
        "a": big,
        "b": small,
        "difference_volume": forward_volume,
        "solid_count": forward.get("solid_count"),
        "bounds": forward.get("bounds"),
        "reverse_difference_volume": reverse_volume,
        "reverse_bounds": reverse.get("bounds"),
        "checks": checks,
        "cleanup_failures": cleanup_failures,
        "outcome": "ok" if all(checks.values()) else "mismatch",
    }


def delete_reroute_payload(runner: Runner) -> dict:
    """Delete a mid-chain feature whose only dependent uses the BaseFeature link.

    The native removal clears the dependent's ``BaseFeature`` link so the
    feature falls back to the previous solid feature; the probe records the
    resulting link and proves the Body result is unchanged.
    """

    doc = runner.ensure_document()
    body = _create_object(runner, doc, "ContractRerouteBody", "PartDesign::Body")
    features = [
        _create_primitive_box(runner, doc, body, f"ContractReroute{index}", length)
        for index, length in enumerate((10.0, 20.0, 30.0), 1)
    ]
    first, middle, third = features
    before = runner.client.call_tool(
        "inspect_objects",
        {"document": doc, "detail": "full", "property_filter": ["BaseFeature"]},
    )
    link_before = {
        row["name"]: (row.get("properties") or {}).get("BaseFeature")
        for row in before["objects"]
        if row["name"] == third
    }
    # A whole-object link property reads back as a canonical ``{object}``
    # reference, and as null when the link is empty.
    linked_to = (link_before.get(third) or {}).get("object")
    body_before = runner.client.call_tool(
        "validate_geometry", {"document": doc, "objects": [body]}
    )["objects"][0]
    deleted = runner.client.call_tool("delete_object", {"document": doc, "object": middle})
    report = runner.client.call_tool("validate_geometry", {"document": doc, "objects": [body]})
    entry = report["objects"][0]
    rerouted = deleted.get("rerouted")
    entries = rerouted if isinstance(rerouted, list) else []
    checks = {
        "dependent_was_linked": linked_to == middle,
        "one_reroute_named": len(entries) == 1 and entries[0].get("feature") == third,
        # The native removal clears the link; any other outcome is recorded,
        # not assumed, so a build that repoints instead still reports "ok".
        "link_cleared_or_repointed": entries and entries[0].get("baseFeature") in (None, first),
        "body_valid": entry.get("valid") is True,
        "body_solid_count_1": entry.get("solid_count") == 1,
        "body_volume_unchanged": entry.get("volume") == body_before.get("volume"),
    }
    return {
        "body": body,
        "features": features,
        "deleted": middle,
        "dependentBaseFeatureBefore": link_before.get(third),
        "dependentLinkedTo": linked_to,
        "rerouted": rerouted,
        "bodyVolumeBefore": body_before.get("volume"),
        "bodyVolumeAfter": entry.get("volume"),
        "body_valid": entry.get("valid"),
        "body_solid_count": entry.get("solid_count"),
        "checks": checks,
        "outcome": "ok" if all(checks.values()) else "mismatch",
    }


def edit_session_payload(runner: Runner) -> dict:
    """GUI state a feature creation leaves behind: no edit session at all.

    ``Gui.Document.ActiveObject`` — what ``inspect_documents.editObject``
    reports — maps to ``App::Document::getActiveObject()``, which native
    ``addObject(..., ActivateObject)`` sets for every created object (a
    ``run_script`` ``doc.addObject`` sets it too). It is not an edit session:
    the session lives in ``getInEdit()``, which only ``setEdit`` opens and
    ``resetEdit`` clears, and no add-on tool ever calls ``setEdit``.
    """

    doc = runner.ensure_document()
    body = _create_object(runner, doc, "ContractEditBody", "PartDesign::Body")
    feature = _create_primitive_box(runner, doc, body, "ContractEditBox", 10.0)
    documents = runner.client.call_tool("inspect_documents", {})
    row = next(
        (entry for entry in documents.get("documents") or () if entry.get("name") == doc),
        None,
    )
    edit_object = row.get("editObject") if isinstance(row, dict) else None
    gui = runner.extract_payload(runner.run_program(PROGRAM_GUI_EDIT_STATE))
    checks = {
        "document_listed": row is not None,
        "no_edit_session": gui.get("inEditName") is None,
        "active_object_is_created_feature": edit_object == feature,
        "gui_active_object_matches": gui.get("activeObject") == feature,
    }
    return {
        "document": doc,
        "createdFeature": feature,
        "editObject": edit_object,
        "inEditName": gui.get("inEditName"),
        "guiActiveObject": gui.get("activeObject"),
        "checks": checks,
        "outcome": "ok" if all(checks.values()) else "mismatch",
    }


# Body with a 40 x 30 x 10 pad and four r=3 circles on the XY plane at z=0.
# A pocket from that sketch cuts empty space unless it is reversed.
PROGRAM_EXPECTATION_PLATE = r"""
import json
import FreeCAD as App, Part
doc = App.getDocument("@DOC@")
body = doc.addObject("PartDesign::Body", "ContractExpBody")
xy = [f for f in body.Origin.OriginFeatures if f.Role == "XY_Plane"][0]
plate = body.newObject("Sketcher::SketchObject", "ContractExpPlate")
plate.AttachmentSupport = [(xy, "")]
plate.MapMode = "FlatFace"
corners = [App.Vector(0, 0, 0), App.Vector(40, 0, 0), App.Vector(40, 30, 0), App.Vector(0, 30, 0)]
for i in range(4):
    plate.addGeometry(Part.LineSegment(corners[i], corners[(i + 1) % 4]))
pad = body.newObject("PartDesign::Pad", "ContractExpPad")
pad.Profile = plate
pad.Length = 10
holes = body.newObject("Sketcher::SketchObject", "ContractExpHoles")
holes.AttachmentSupport = [(xy, "")]
holes.MapMode = "FlatFace"
for x, y in ((10, 10), (30, 10), (10, 20), (30, 20)):
    holes.addGeometry(Part.Circle(App.Vector(x, y, 0), App.Vector(0, 0, 1), 3))
doc.recompute()
print("PROBE_RESULT:" + json.dumps({
    "outcome": "ok", "body": body.Name, "holes": holes.Name,
    "volume": body.Shape.Volume, "names": [o.Name for o in body.Group],
}))
"""

# Remove the expectation Body and everything it owns from the probe document.
PROGRAM_EXPECTATION_CLEANUP = r"""
import json
import FreeCAD as App
doc = App.getDocument("@DOC@")
body = doc.getObject("ContractExpBody")
if body is not None:
    body.removeObjectsFromDocument()
    doc.removeObject(body.Name)
doc.recompute()
remaining = doc.getObject("ContractExpBody") is not None
print("PROBE_RESULT:" + json.dumps({"outcome": "ok", "remaining": remaining}))
"""


def write_expectations_payload(runner: Runner) -> dict:
    """Write-time expectations and the material report on a real PartDesign pocket.

    The first pocket cuts away from the pad, so the Body volume stays 12000 and
    ``expected_volume`` MUST refuse and roll it back. The reversed pocket cuts
    four through holes: 12000 - 4*pi*9*10 = 10869.03 mm3, four cylindrical
    faces, and 1130.97 mm3 removed at x 7-33, y 7-23, z 0-10.
    """

    doc = runner.ensure_document()
    setup = runner.extract_payload(runner.run_program(PROGRAM_EXPECTATION_PLATE))
    if setup.get("outcome") != "ok":
        return setup
    # Shared request: only the pocket direction differs between the two calls.
    request = {
        "document": doc,
        "body": setup["body"],
        "kind": "pocket",
        "name": "ContractExpPocket",
        "profile": setup["holes"],
        "include_material_change": True,
        "expected_solids": 1,
        "expected_volume": {"min": 10860, "max": 10880},
        "expected_topology_counts": [
            {"query": [{"role": "face", "selector": "%CYLINDER"}], "min": 4, "max": 4}
        ],
    }
    # The wrong-way pocket must fail; a success here is itself a mismatch.
    refusal: dict = {}
    try:
        runner.client.call_tool(
            "create_feature", dict(request, parameters={"extent": "through_all"})
        )
    except ToolFailure as exc:
        refusal = exc.error
    after_refusal = runner.client.call_tool("inspect_objects", {"document": doc})
    leftover = sorted(
        str(row.get("name"))
        for row in after_refusal.get("objects") or ()
        if str(row.get("name", "")).startswith("ContractExpPocket")
    )
    created = runner.client.call_tool(
        "create_feature",
        dict(request, parameters={"extent": "through_all", "reversed": True}),
    )
    cleanup = runner.extract_payload(runner.run_program(PROGRAM_EXPECTATION_CLEANUP))
    details = refusal.get("details") or {}
    results = (created.get("expectationResults") or [{}])[0]
    measured_volume = (results.get("volume") or {}).get("measured")
    measured_count = ((results.get("topologyCounts") or [{}])[0]).get("measured")
    change = (created.get("materialChanges") or [{}])[0]
    removed = change.get("removed") or {}
    added = change.get("added") or {}
    removed_volume = removed.get("volume")
    removed_bounds = removed.get("bounds")
    checks = {
        "setup_volume_12000": abs(float(setup.get("volume") or 0.0) - 12000.0) <= 1e-6,
        "wrong_way_refused": refusal.get("code") == "VALIDATION_FAILED"
        and details.get("reason") == "expected_volume",
        "wrong_way_measured_12000": isinstance(details.get("measured"), (int, float))
        and abs(float(details["measured"]) - 12000.0) <= 1e-6,
        "wrong_way_rolled_back": details.get("operationState") == "rolled_back",
        "wrong_way_left_no_object": not leftover,
        "reversed_volume_in_range": isinstance(measured_volume, (int, float))
        and 10860 <= float(measured_volume) <= 10880,
        "reversed_four_cylinders": measured_count == 4,
        "material_status_ok": change.get("status") == "ok",
        "material_added_empty": added.get("volume") == 0.0 and added.get("bounds") is None,
        "material_removed_volume": isinstance(removed_volume, (int, float))
        and abs(float(removed_volume) - 1130.9733552923) <= 1e-3,
        "material_removed_bounds": isinstance(removed_bounds, list)
        and len(removed_bounds) == 6
        and all(
            abs(float(got) - want) <= 1e-6
            for got, want in zip(removed_bounds, (7.0, 7.0, 0.0, 33.0, 23.0, 10.0), strict=True)
        ),
        "cleanup": cleanup.get("outcome") == "ok" and cleanup.get("remaining") is False,
    }
    return {
        "refusal": {
            "code": refusal.get("code"),
            "reason": details.get("reason"),
            "measured": details.get("measured"),
            "operationState": details.get("operationState"),
        },
        "leftover": leftover,
        "expectationResults": created.get("expectationResults"),
        "materialChanges": created.get("materialChanges"),
        "checks": checks,
        "outcome": "ok" if all(checks.values()) else "mismatch",
    }


def run_constraint_forms_default(runner: Runner, record_path: str) -> tuple[dict, bool, dict]:
    """One verification step over the documented candidates."""
    program = DEFAULT_FORMS_PROGRAM.replace(
        "@CANDIDATES@",
        json.dumps(
            [
                {"type": ctype, "arguments": list(args), "datum": datum}
                for ctype, args, datum in DOCUMENTED_FORMS
            ]
        ),
    )
    payload, crashed = runner.script_step("constraint.forms", program)
    forms: dict = {}
    if isinstance(payload.get("forms"), dict):
        forms = dict(payload["forms"])
    stale = load_record(record_path).get("probes", {}).get("constraint.forms") or {}
    stale_forms = stale.get("forms") if isinstance(stale, dict) else None
    if isinstance(stale_forms, dict):
        for key, entry in stale_forms.items():
            if key not in DOCUMENTED_KEYS:
                forms[key] = entry
    return {"outcome": payload.get("outcome", "?"), "forms": forms}, crashed, payload


PROGRAM_VIEW_CAMERA = """
import json as _json

import FreeCAD as App
import FreeCADGui as Gui

from mcp_server.tools.view import _camera_axes
from mcp_server.tools.view import (
    _disable_navigation_animations,
    _restore_navigation_animations,
)

doc = App.getDocument("@DOC@")
probe = doc.addObject("Part::Box", "ViewCamProbe")
probe.Length = 21.0
probe.Width = 13.0
probe.Height = 7.0
doc.recompute()
result = {"orientations": {}, "roundtrip": False, "outcome": "ok"}
view = Gui.activeDocument().activeView()
if view is None:
    result["outcome"] = "no_active_view"
else:
    # Orientation changes animate when UseNavigationAnimations is on; the
    # production capture path disables the animation preference around
    # orientation changes for the same reason. Pump events after each
    # change so the camera settles before the parser reads it.
    animation_state = _disable_navigation_animations()
    orientation_methods = [
        ("Isometric", "viewIsometric"),
        ("Front", "viewFront"),
        ("Top", "viewTop"),
        ("Right", "viewRight"),
        ("Back", "viewRear"),
        ("Left", "viewLeft"),
        ("Bottom", "viewBottom"),
        ("Dimetric", "viewDimetric"),
        ("Trimetric", "viewTrimetric"),
    ]
    for name, method in orientation_methods:
        try:
            getattr(view, method)()
            Gui.updateGui()
            axes = _camera_axes(view)
            if axes is None:
                result["orientations"][name] = "parse_failed"
                result["outcome"] = "parse_failed"
            else:
                result["orientations"][name] = {
                    "direction": axes[0],
                    "up": axes[1],
                }
        except Exception as exc:
            result["orientations"][name] = "error: " + type(exc).__name__ + ": " + str(exc)
            result["outcome"] = "parse_failed"
    try:
        camera = view.getCamera()
        view.setCamera(camera)
        result["roundtrip"] = str(view.getCamera()) == str(camera)
    except Exception as exc:
        result["roundtrip"] = False
        result["roundtrip_error"] = type(exc).__name__ + ": " + str(exc)
    _restore_navigation_animations(animation_state)
doc.removeObject(probe.Name)
doc.recompute()
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

PROGRAM_VIEW_CLIPPING = """
import json as _json

import FreeCAD as App
import FreeCADGui as Gui

doc = App.getDocument("@DOC@")
probe = doc.addObject("Part::Box", "ClipProbe")
doc.recompute()
result = {}
view = Gui.activeDocument().activeView()
before = bool(view.hasClippingPlane())
result["before"] = before
placement = App.Placement(
    App.Vector(10.0, 10.0, 5.0),
    App.Rotation(App.Vector(0.0, 0.0, 1.0), App.Vector(1.0, 0.0, 0.0)),
)
view.toggleClippingPlane(1, False, True, placement)
result["after_enable"] = bool(view.hasClippingPlane())
view.toggleClippingPlane(0)
result["after_disable"] = bool(view.hasClippingPlane())
transparency_before = int(probe.ViewObject.Transparency)
probe.ViewObject.Transparency = 75
transparency_set = int(probe.ViewObject.Transparency)
probe.ViewObject.Transparency = transparency_before
transparency_restored = int(probe.ViewObject.Transparency)
result["transparency"] = [transparency_before, transparency_set, transparency_restored]
doc.removeObject(probe.Name)
doc.recompute()
roundtrip_holds = (
    not before
    and result["after_enable"]
    and not result["after_disable"]
    and [transparency_before, transparency_set, transparency_restored] == [0, 75, 0]
)
result["outcome"] = "ok" if roundtrip_holds else "roundtrip_failed"
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""

# Distinguishes the two GUI states a caller can confuse: the object the
# document reports as active (``ActiveObject``, native object activation) and
# the object actually open in an edit session (``getInEdit``).
PROGRAM_GUI_EDIT_STATE = """
import json as _json

import FreeCADGui as Gui

gui_document = Gui.getDocument("@DOC@")
getter = getattr(gui_document, "getInEdit", None)
in_edit = getter() if callable(getter) else None
active = getattr(gui_document, "ActiveObject", None)
inner = getattr(active, "Object", active) if active is not None else None
result = {
    "inEditName": str(getattr(getattr(in_edit, "Object", in_edit), "Name", "")) or None,
    "activeObject": str(getattr(inner, "Name", "")) or None,
    "outcome": "ok",
}
print("PROBE_RESULT:" + _json.dumps(result, sort_keys=True))
"""


def run_constraint_forms_sweep(runner: Runner, payloads: dict) -> None:
    """One step per candidate; aborts are observations through restarts."""
    matrix: dict[str, dict] = {}
    for index, candidate in enumerate(CANDIDATE_FORMS):
        key = candidate_key(candidate)
        step_name = f"constraint.forms[{index:02d}] {key}"
        program = SWEEP_PROGRAM.replace(
            "@CANDIDATE@",
            json.dumps(
                {"type": candidate[0], "arguments": list(candidate[1]), "datum": candidate[2]}
            ),
        )
        payload, crashed = runner.script_step(step_name, program)
        entry = {
            "type": candidate[0],
            "arguments": list(candidate[1]),
            "datum": candidate[2],
        }
        if crashed:
            entry["outcome"] = "abort"
            entry["error"] = str(payload.get("error", "process abort"))
        else:
            entry.update(payload)
        matrix[key] = entry
        payloads["constraint.forms"] = {"outcome": "ok", "forms": dict(matrix)}


def run_probe_sequence(runner: Runner, payloads: dict, sweep: bool, record_path: str) -> None:
    """Execute every probe into ``payloads`` keyed by probe name."""
    runner.ensure_document()

    payload, _crashed = runner.step(
        "server.version",
        {"tool": "discover_capabilities", "arguments": {}},
        lambda: server_version_payload(runner.client),
    )
    payloads["server.version"] = payload

    script_probes = [
        ("shape.null_attributes", PROGRAM_NULL_SHAPE),
        ("shape.check", PROGRAM_SHAPE_CHECK),
        ("attachment.properties", PROGRAM_ATTACHMENT),
        ("geometry.attributes", PROGRAM_GEOMETRY_ATTRS),
        ("geometry.getConstruction", PROGRAM_GET_CONSTRUCTION),
        ("constraint.attributes", PROGRAM_CONSTRAINT_ATTRS),
        ("solver.attributes", PROGRAM_SOLVER_ATTRS),
        ("setDatum.string", datum_program("string")),
        ("setDatum.quantity", datum_program("quantity")),
        ("object.property_status", PROGRAM_PROPERTY_STATUS),
        ("mesh.pipeline", PROGRAM_MESH_PIPELINE),
        ("part.read", PROGRAM_PART_READ),
        ("gui.selection", PROGRAM_GUI_SELECTION),
        ("fem.objects", PROGRAM_FEM_OBJECTS),
        ("feature.helix", PROGRAM_FEATURE_HELIX),
        ("feature.primitives", PROGRAM_FEATURE_PRIMITIVES),
        ("feature.subshape_binder", PROGRAM_FEATURE_SUBSHAPEBINDER),
        ("feature.multi_transform", PROGRAM_FEATURE_MULTITRANSFORM),
        ("feature.scaled", PROGRAM_FEATURE_SCALED),
        ("feature.datum_point", PROGRAM_FEATURE_DATUMPOINT),
        ("hole.thread_enums", PROGRAM_HOLE_THREAD_ENUMS),
        ("view.camera", PROGRAM_VIEW_CAMERA),
        ("view.clipping", PROGRAM_VIEW_CLIPPING),
    ]
    for name, program in script_probes:
        payload, _crashed = runner.script_step(name, program)
        payloads[name] = payload

    # Structured-tool probes: measure difference, delete reroute, and the GUI
    # edit session a feature creation must not leave behind.
    payloads["measure.difference"] = runner.step(
        "measure.difference",
        {
            "tool": "measure",
            "arguments": {
                "mode": "difference",
                "a": {"object": "<10mm box>"},
                "b": {"object": "<5mm box>"},
            },
        },
        lambda: measure_difference_payload(runner),
    )[0]
    payloads["feature.delete_reroute"] = runner.step(
        "feature.delete_reroute",
        {
            "tool": "delete_object",
            "arguments": {"object": "<middle primitive box of a three-box Body>"},
        },
        lambda: delete_reroute_payload(runner),
    )[0]
    payloads["gui.edit_session"] = runner.step(
        "gui.edit_session",
        {"tool": "inspect_documents", "arguments": {}},
        lambda: edit_session_payload(runner),
    )[0]
    payloads["feature.write_expectations"] = runner.step(
        "feature.write_expectations",
        {
            "tool": "create_feature",
            "arguments": {
                "kind": "pocket",
                "parameters": "<through_all, then reversed through_all>",
                "expected_volume": {"min": 10860, "max": 10880},
                "expected_topology_counts": "<four %CYLINDER faces>",
                "include_material_change": True,
            },
        },
        lambda: write_expectations_payload(runner),
    )[0]

    # qt.signals: two run_script calls through one persistent session.
    qt_sent = {
        "tool": "run_script",
        "arguments": [
            {"code": PROGRAM_QT_SCHEDULE, "session_id": SESSION_ID},
            {"code": PROGRAM_QT_COLLECT, "session_id": SESSION_ID},
        ],
    }

    def qt_perform() -> dict:
        scheduled = runner.extract_payload(runner.run_program(PROGRAM_QT_SCHEDULE))
        if scheduled.get("outcome") != "ok":
            return scheduled
        collected = runner.extract_payload(runner.run_program(PROGRAM_QT_COLLECT))
        merged = {"outcome": collected.get("outcome", "error")}
        merged.update({k: v for k, v in scheduled.items() if k != "outcome"})
        merged.update({k: v for k, v in collected.items() if k != "outcome"})
        return merged

    payloads["qt.signals"] = runner.step("qt.signals", qt_sent, qt_perform)[0]

    # doc.lifecycle must stay last: it closes and reopens the probe document.
    if sweep:
        run_constraint_forms_sweep(runner, payloads)
        payloads["doc.lifecycle"] = runner.script_step("doc.lifecycle", PROGRAM_DOC_LIFECYCLE)[0]
    else:
        payloads["constraint.forms"], _, _ = run_constraint_forms_default(runner, record_path)
        payloads["doc.lifecycle"] = runner.script_step("doc.lifecycle", PROGRAM_DOC_LIFECYCLE)[0]


# ---------------------------------------------------------------------------
# Record writing.
# ---------------------------------------------------------------------------


def load_record(record_path: str) -> dict:
    try:
        with open(record_path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def write_record(record: dict, record_path: str) -> None:
    with open(record_path, "w", encoding="utf-8") as fh:
        json.dump(record, fh, sort_keys=True, indent=2)
        fh.write("\n")


def build_default_record(payloads: dict, version: str) -> dict:
    return {
        "schema": 1,
        "freecad": version,
        "captured": now_iso(),
        "probes": payloads,
    }


def build_sweep_record(payloads: dict, version: str, record_path: str) -> dict:
    existing = load_record(record_path)
    if not existing:
        existing = {"schema": 1, "freecad": version, "captured": now_iso(), "probes": {}}
    probes = dict(existing.get("probes") or {})
    forms = payloads.get("constraint.forms")
    if forms is not None:
        probes["constraint.forms"] = forms
        existing["freecad"] = version
        existing["captured"] = now_iso()
    existing["probes"] = probes
    return existing


# ---------------------------------------------------------------------------
# Main.
# ---------------------------------------------------------------------------


def print_summary(steps: list[tuple[str, str, bool]]) -> None:
    print()
    print(f"{'step':<52} {'outcome':<18} crash")
    print("-" * 82)
    for name, outcome, crashed in steps:
        print(f"{name:<52} {outcome:<18} {'YES' if crashed else 'no'}")


def finish(runner: Runner, payloads: dict, sweep: bool, record_path: str) -> int:
    version = "?"
    raw_version = payloads.get("server.version", {}).get("version")
    if isinstance(raw_version, str):
        version = raw_version
    if sweep:
        write_record(build_sweep_record(payloads, version, record_path), record_path)
    else:
        crashed = any(flag for _, _, flag in runner.steps)
        if crashed:
            print("a step crashed; the record was not rewritten")
        else:
            write_record(build_default_record(payloads, version), record_path)
    print_summary(runner.steps)
    print(f"record:  {record_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dev", action="store_true", help="restart FreeCAD after a confirmed crash"
    )
    parser.add_argument(
        "--sweep", action="store_true", help="imply --dev and add the invalid D1 constructions"
    )
    parser.add_argument("--record", default=RECORD_PATH, help="path to the contract JSON")
    args = parser.parse_args()
    sweep = args.sweep
    dev = args.dev or sweep

    token = os.environ.get("FREECAD_MCP_TOKEN")
    if not token:
        parser.error("set FREECAD_MCP_TOKEN from the FreeCAD Connection Details dialog")
    url = os.environ.get("FREECAD_MCP_URL") or "http://127.0.0.1:9876/mcp"
    os.makedirs(CONTRACT_DIR, exist_ok=True)
    os.makedirs(TMP_DIR, exist_ok=True)

    journal = Journal(JOURNAL_PATH)
    client = FreeCadMcpClient(url, token)
    runner = Runner(client, journal, dev, token)
    payloads: dict = {}
    print(f"journal: {JOURNAL_PATH}")
    print(f"record:  {args.record}")
    try:
        try:
            run_probe_sequence(runner, payloads, sweep, args.record)
        except VerificationCrash as exc:
            print()
            print(f"VERIFICATION RUN STOPPED: FreeCAD crashed at step {exc.step!r}.")
            print(f"  journal:      {exc.journal_path}")
            print(f"  crash report: {exc.report_path or 'not found'}")
            print("A crashed verification run is a terminal failure; FreeCAD was not restarted.")
            print_summary(runner.steps)
            return 2
        except ProbeFatal as exc:
            print(f"FATAL: {exc}")
            if sweep and "constraint.forms" in payloads:
                version = str(payloads.get("server.version", {}).get("version") or "?")
                write_record(build_sweep_record(payloads, version, args.record), args.record)
                print("partial constraint.forms matrix was merged into the record")
            print_summary(runner.steps)
            return 3
        return finish(runner, payloads, sweep, args.record)
    finally:
        runner.close_document()
        journal.close()


if __name__ == "__main__":
    sys.exit(main())
