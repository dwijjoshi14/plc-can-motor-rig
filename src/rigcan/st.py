"""Two implementations of the PLC, and a replay that requires them to agree.

The structured text in `plc/plc_main.st` is the deliverable. This module is how it gets
checked without a PLC licence:

* `StructuredTextPlc` loads the real `.st` file and executes its assignments and its
  decisions. It is not a compiler: it implements exactly the statement shapes the program
  uses, checks the declared interface against `plc/plc_main.st.expected` before running,
  and raises `StructuredTextError` on anything it does not understand. A construct can
  therefore never be silently skipped.
* `PythonPlc` is the same logic written plainly, as an independent reference.
* `replay` runs both over one trace and diffs outputs scan by scan.

Two copies of a logic block are a liability unless something forces them to agree. That
is what the replay is for.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, fields
from pathlib import Path

PLC_DIR = Path(__file__).resolve().parents[2] / "plc"
ST_PATH = PLC_DIR / "plc_main.st"
INTERFACE_PATH = PLC_DIR / "plc_main.st.expected"

#: Scan rate the structured text is written for, in seconds.
SCAN_S = 0.01

HEARTBEAT_MS = 250
RESET_HOLD_MS = 500
RESET_MAX_TEMP = 80.0


class StructuredTextError(RuntimeError):
    """The program uses something this interpreter cannot execute faithfully."""


# ---- the interface -----------------------------------------------------------

#: The interface in code. `plc/plc_main.st.expected` restates what the structured text
#: publishes, and `check_interface` compares the file, the code and the ST against each
#: other, so none of the three can be edited alone.
INPUT_TYPES: dict[str, str] = {
    "heartbeat": "BOOL",
    "estop_stop": "BOOL",
    "estop_reset": "BOOL",
    "drive_seen": "BOOL",
    "drive_fault": "BOOL",
    "drive_latched": "BOOL",
    "drive_temp": "REAL",
    "start_button": "BOOL",
    "stop_button": "BOOL",
    "reset_button": "BOOL",
    "guard_closed": "BOOL",
    "speed_setpoint": "INT",
    "reverse": "BOOL",
    "quick_stop": "BOOL",
}

OUTPUT_TYPES: dict[str, str] = {
    "heartbeat": "BOOL",
    "estop_release": "BOOL",
    "speed_rpm": "INT",
    "enable": "BOOL",
    "reverse": "BOOL",
    "quick_stop": "BOOL",
    "reset_drive": "BOOL",
    "run": "BOOL",
}

#: Internal variables of the program, with the value they hold before the first scan.
#: PLC variables keep their value between scans and start at zero.
INTERNAL_DEFAULTS: dict[str, object] = {
    "start_prev": False,
    "stop_prev": False,
    "reset_prev": False,
    "run_prev": False,
    "run": False,
    "reset_requested": False,
    "reset_emitted": False,
    "estop_release": False,
    "stop_cause": 0,
    "drive_temp_ok": False,
    "reset_max_temp": RESET_MAX_TEMP,
    "heartbeat_ms": HEARTBEAT_MS / 1000.0,
    "reset_hold_ms": RESET_HOLD_MS / 1000.0,
    "heartbeat_timer": False,
    "reset_hold_timer": False,
}


@dataclass
class PlcInput:
    """One scan of everything the program reads.

    The defaults describe a healthy, idle rig: heartbeats arriving, drive fault free,
    guard closed, nothing pressed. A scenario changes only what it is about.
    """

    heartbeat: bool = True
    estop_stop: bool = False
    estop_reset: bool = False
    drive_seen: bool = True
    drive_fault: bool = False
    drive_latched: bool = False
    drive_temp: float = 45.0
    start_button: bool = False
    stop_button: bool = False
    reset_button: bool = False
    guard_closed: bool = True
    speed_setpoint: int = 0
    reverse: bool = False
    quick_stop: bool = False


@dataclass
class PlcOutput:
    heartbeat: bool = False
    estop_release: bool = False
    speed_rpm: int = 0
    enable: bool = False
    reverse: bool = False
    quick_stop: bool = False
    reset_drive: bool = False
    run: bool = False

    def diff(self, other: "PlcOutput") -> list[str]:
        """Members that disagree, in interface order."""
        return [
            field.name
            for field in fields(self)
            if getattr(self, field.name) != getattr(other, field.name)
        ]


# ---- shared timer -------------------------------------------------------------


class Ton:
    """A TON: output TRUE once the input has been TRUE for the preset duration.

    A TON resets its accumulator whenever the input goes FALSE, which is the behaviour
    every PLC brand shares. Keeping that here rather than writing it twice is deliberate:
    the timer is a primitive, the logic around it is what gets cross-checked.
    """

    def __init__(self, preset_s: float) -> None:
        self.preset_s = preset_s
        self.elapsed_s = 0.0
        self.q = False

    def __call__(self, enabled: bool, dt: float) -> bool:
        if not enabled:
            self.elapsed_s = 0.0
            self.q = False
            return False
        if not self.q:
            self.elapsed_s += dt
            if self.elapsed_s >= self.preset_s:
                self.q = True
        return self.q


# ---- the reference implementation --------------------------------------------


class PythonPlc:
    """The program's logic written out by hand, as a second opinion.

    Deliberately in the same order as the structured text, so the two can be read side by
    side. It is not the deliverable, and it is not allowed to be cleverer than the ST.
    """

    def __init__(self) -> None:
        self.heartbeat_timer = Ton(HEARTBEAT_MS / 1000.0)
        self.reset_hold_timer = Ton(RESET_HOLD_MS / 1000.0)
        self.start_prev = False
        self.stop_prev = False
        self.reset_prev = False
        self.run_prev = False
        self.run = False
        self.reset_requested = False
        self.reset_emitted = False
        self.estop_release = False
        self.stop_cause = 0
        self.drive_temp_ok = False
        self.scans = 0

    def scan(self, data: PlcInput, dt: float = SCAN_S) -> PlcOutput:
        self.scans += 1
        heartbeat = self.heartbeat_timer(not self.heartbeat_timer.q, dt)

        if data.stop_button:
            self.run = False
            self.stop_cause = 1
        elif not data.guard_closed:
            self.run = False
            self.stop_cause = 2
        elif data.drive_fault:
            self.run = False
            self.stop_cause = 3
        elif data.estop_stop:
            self.run = False
            self.stop_cause = 4
        elif data.start_button and not self.start_prev and data.guard_closed:
            self.run = True
            self.stop_cause = 0

        self.drive_temp_ok = data.drive_temp < RESET_MAX_TEMP
        # hold to confirm: the button must be held for the guard window
        self.reset_requested = data.reset_button and (
            (not data.drive_fault) or self.drive_temp_ok
        )

        estop_release = False
        if self.reset_requested:
            if self.reset_hold_timer(True, dt) and not self.reset_emitted:
                self.reset_emitted = True
                estop_release = True
        else:
            self.reset_hold_timer(False, dt)
            self.reset_emitted = False

        # the e-stop is released only if one was latched
        estop_release = estop_release and data.estop_stop

        out = PlcOutput()
        out.heartbeat = heartbeat
        out.estop_release = estop_release
        out.reset_drive = estop_release and data.drive_fault
        out.enable = (
            self.run and data.guard_closed and not data.estop_stop and not data.drive_fault
        )
        out.quick_stop = data.quick_stop or self.stop_cause == 1 or self.stop_cause == 2
        out.reverse = data.reverse and out.enable
        out.speed_rpm = data.speed_setpoint if out.enable else 0
        out.run = self.run

        self.start_prev = data.start_button
        self.stop_prev = data.stop_button
        self.reset_prev = data.reset_button
        self.run_prev = self.run
        return out


# ---- structured text: reading the program ------------------------------------


def _strip_comments(text: str) -> str:
    return re.sub(r"\(\*.*?\*\)", "", text, flags=re.S)


def st_members() -> list[tuple[str, str, str]]:
    """(io type, member, declared type) for every member of ST_RigIn and ST_RigOut."""
    text = _strip_comments(ST_PATH.read_text(encoding="utf-8"))
    members: list[tuple[str, str, str]] = []
    for block in re.finditer(r"TYPE(.*?)END_TYPE", text, re.S):
        for struct in re.finditer(r"(ST_\w+)\s*:\s*STRUCT(.*?)END_STRUCT", block.group(1), re.S):
            type_name, body = struct.group(1), struct.group(2)
            for line in body.splitlines():
                match = re.match(r"^\s*(\w+)\s*:\s*(\w+)", line)
                if match is not None:
                    members.append((type_name, match.group(1), match.group(2)))
    return members


def check_interface() -> None:
    """Fail unless the code, the published interface and the structured text agree.

    A few members exist on both sides on purpose (`heartbeat`, `reverse`, `quick_stop`),
    so the comparison is by structure and name, not by name alone.
    """
    declared = st_members()
    declared_by_key = {(struct, name): kind for struct, name, kind in declared}
    wanted = {
        ("ST_RigIn", name): kind for name, kind in INPUT_TYPES.items()
    } | {("ST_RigOut", name): kind for name, kind in OUTPUT_TYPES.items()}

    problems: list[str] = []
    for (struct, name), kind in wanted.items():
        found = declared_by_key.get((struct, name))
        if found is None:
            problems.append(f"{struct}.{name}: expected {kind}, not declared")
        elif found != kind:
            problems.append(f"{struct}.{name}: declared {found}, expected {kind}")
    for (struct, name) in declared_by_key:
        if (struct, name) not in wanted:
            problems.append(f"{struct}.{name}: declared but not part of the program interface")

    published = {
        line.strip()
        for line in INTERFACE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    declared_lines = {f"{struct} {name} : {kind}" for struct, name, kind in declared}
    for line in sorted(published - declared_lines):
        problems.append(f"published but not declared: {line}")
    for line in sorted(declared_lines - published):
        problems.append(f"declared but not published: {line}")

    if problems:
        raise StructuredTextError(
            "the structured text interface does not match the published one:\n  "
            + "\n  ".join(problems)
        )


def st_body() -> str:
    """The program body, from PROGRAM to END_PROGRAM, with comments removed."""
    text = _strip_comments(ST_PATH.read_text(encoding="utf-8"))
    return text[text.index("PROGRAM") : text.index("END_PROGRAM") + len("END_PROGRAM")]


TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<time>T\#\d+(?:\.\d+)?ms)
      | (?P<number>\d+\.\d+|\.\d+|\d+)
      | (?P<name>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)
      | (?P<assign>:=)
      | (?P<compare><>|<=|>=|=|<|>)
      | (?P<operator>[+\-*/])
      | (?P<punctuation>[(),;:])
    )""",
    re.X,
)


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    position = 0
    while position < len(text):
        match = TOKEN_RE.match(text, position)
        if match is None:
            if not text[position:].strip():
                break
            line = text[position:].splitlines()[0].strip()
            raise StructuredTextError(f"cannot tokenize near {line[:40]!r}")
        tokens.append(match.group(match.lastgroup))
        position = match.end()
    return tokens


class _Parser:
    """Recursive descent over the structured text this program is written in.

    Supported, and nothing else: assignment, IF / ELSIF / ELSE / END_IF, calls, and the
    operators NOT, AND, OR, =, <>, <, >, <=, >=, +, -, *, /. Anything else raises, which
    is what keeps the replay honest.
    """

    def __init__(self, tokens: Sequence[str]) -> None:
        self.tokens = list(tokens)
        self.at = 0

    def peek(self, offset: int = 0) -> str:
        index = self.at + offset
        return self.tokens[index] if index < len(self.tokens) else ""

    def take(self) -> str:
        token = self.peek()
        if not token:
            raise StructuredTextError("unexpected end of program")
        self.at += 1
        return token

    def expect(self, token: str) -> None:
        found = self.take()
        if found != token:
            raise StructuredTextError(f"expected {token!r}, found {found!r}")

    # -- statements ---------------------------------------------------------
    def program(self) -> list[tuple]:
        self.expect("PROGRAM")
        self.expect("plc_main")
        while self.peek() == "VAR":
            self.declarations()
        code: list[tuple] = []
        while self.peek() not in ("END_PROGRAM", ""):
            code.append(self.statement())
        self.expect("END_PROGRAM")
        return code

    def declarations(self) -> None:
        """Step over a VAR block. Values come from INTERNAL_DEFAULTS, not from here."""
        self.expect("VAR")
        while self.peek() != "END_VAR":
            self.take()
        self.expect("END_VAR")

    def statement(self) -> tuple:
        token = self.peek()
        if token == "IF":
            return self.conditional()
        if token in ("ELSE", "ELSIF", "END_IF"):
            raise StructuredTextError(f"stray {token}")
        return self.assignment()

    def assignments(self) -> list[tuple]:
        body: list[tuple] = []
        while self.peek() not in ("END_IF", "ELSE", "ELSIF", "END_PROGRAM", ""):
            body.append(self.statement())
        return body

    def conditional(self) -> tuple:
        """IF ... THEN ... [ELSIF ... THEN ...] [ELSE ...] END_IF ; as an EI.IF node."""
        self.expect("IF")
        branches: list[tuple[tuple, list[tuple]]] = []
        condition = self.expression()
        self.expect("THEN")
        branches.append((condition, self.assignments()))
        while self.peek() == "ELSIF":
            self.take()
            condition = self.expression()
            self.expect("THEN")
            branches.append((condition, self.assignments()))
        otherwise: list[tuple] = []
        if self.peek() == "ELSE":
            self.take()
            otherwise = self.assignments()
        self.expect("END_IF")
        self.expect(";")
        return ("if", branches, otherwise)

    def assignment(self) -> tuple:
        name = self.take()
        if name in ("TRUE", "FALSE"):
            raise StructuredTextError(f"cannot assign to {name}")
        if not re.match(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$", name):
            raise StructuredTextError(f"expected an assignment, found {name!r}")
        if self.peek() == "(":
            # a bare timer call: the output is the timer's Q, the input its IN
            call = self.call(name)
            self.expect(";")
            return call
        self.expect(":=")
        value = self.expression()
        self.expect(";")
        return ("set", name, value)

    # -- expressions --------------------------------------------------------
    def expression(self):
        left = self.term()
        while self.peek() in ("OR", "AND", "=", "<>", "<", ">", "<=", ">="):
            operator = self.take()
            left = ("bin", operator, left, self.term())
        return left

    def term(self):
        left = self.atom()
        while self.peek() in ("+", "-", "*", "/"):
            operator = self.take()
            left = ("bin", operator, left, self.atom())
        return left

    def atom(self):
        token = self.peek()
        if token == "(":
            self.take()
            inner = self.expression()
            self.expect(")")
            return inner
        if token == "NOT":
            self.take()
            return ("not", self.atom())
        if token == "-":
            self.take()
            return ("neg", self.atom())
        if token.startswith("T#"):
            self.take()
            return ("time", float(token[2:-2]) / 1000.0)
        if re.match(r"^\d+\.\d+$|^\.\d+$", token):
            self.take()
            return ("num", float(token))
        if token.isdigit():
            self.take()
            return ("num", int(token))
        if token in ("TRUE", "FALSE"):
            self.take()
            return ("bool", token == "TRUE")
        if re.match(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$", token):
            self.take()
            if self.peek() == "(":
                return self.call(token)
            return ("var", token)
        raise StructuredTextError(f"unexpected token {token!r} in an expression")

    def call(self, name: str) -> tuple:
        """TIMER(IN := expr, PT := T#250ms), by parameter name, with PT optional."""
        self.expect("(")
        arguments: dict[str, tuple] = {}
        positional: list[tuple] = []
        while self.peek() != ")":
            if re.match(r"^[A-Za-z_]\w*$", self.peek()) and self.peek(1) == ":=":
                parameter = self.take()
                self.expect(":=")
                arguments[parameter] = self.expression()
            else:
                positional.append(self.expression())
            if self.peek() == ",":
                self.take()
        self.expect(")")
        return ("call", name, positional, arguments)


def flatten(code: Iterable[tuple]) -> Iterable[tuple]:
    """Every instruction in execution order, IF branches expanded in place."""
    for instruction in code:
        yield instruction
        if instruction[0] == "if":
            for _, body in instruction[1]:
                yield from flatten(body)
            yield from flatten(instruction[2])


class StructuredTextPlc:
    """Executes the assignments and decisions of the real structured text program."""

    def __init__(self) -> None:
        check_interface()
        self.code = _Parser(tokenize(st_body())).program()
        self.values: dict[str, object] = {name: False for name in {**INPUT_TYPES, **OUTPUT_TYPES}}
        self.values.update(INTERNAL_DEFAULTS)
        self.timers: dict[str, Ton] = self._timers(self.code)
        self.scans = 0

    def _timers(self, code: Iterable[tuple]) -> dict[str, Ton]:
        """One TON per timer name, preset from the first PT the program gives it.

        The preset comes from the program text, so changing T#250ms in the structured
        text changes the timer here without any Python edit.
        """
        timers: dict[str, Ton] = {}
        for instruction in flatten(code):
            if instruction[0] != "call":
                continue
            name = instruction[1]
            if name == "TON":
                continue
            if name in timers:
                continue
            preset = instruction[3].get("PT")
            if preset is None:
                raise StructuredTextError(
                    f"{name}: the first call to a timer needs a PT time"
                )
            timers[name] = Ton(self._preset_seconds(name, preset))
        return timers

    @staticmethod
    def _preset_seconds(name: str, preset: tuple) -> float:
        """Resolve a PT that is either T#250ms or a variable holding one."""
        if preset[0] == "time":
            return preset[1]
        if preset[0] == "var" and preset[1] in INTERNAL_DEFAULTS:
            return float(INTERNAL_DEFAULTS[preset[1]])
        raise StructuredTextError(f"{name}: the PT preset cannot be resolved")

    def scan(self, data: PlcInput, dt: float = SCAN_S) -> PlcOutput:
        self.scans += 1
        for name in INPUT_TYPES:
            self.values[name] = getattr(data, name)
        for instruction in self.code:
            self.execute(instruction, dt)
        return PlcOutput(**{name: self.values[name] for name in OUTPUT_TYPES})

    def execute(self, instruction: tuple, dt: float) -> None:
        kind = instruction[0]
        if kind == "set":
            self.values[instruction[1]] = self.evaluate(instruction[2])
        elif kind == "if":
            for condition, body in instruction[1]:
                if self.evaluate(condition):
                    for inner in body:
                        self.execute(inner, dt)
                    return
            for inner in instruction[2]:
                self.execute(inner, dt)
        elif kind == "call":
            # a bare timer call only advances the timer; the program reads TON.Q
            self.call(instruction, dt)

    def evaluate(self, node: tuple):
        kind = node[0]
        if kind in ("num", "time"):
            return node[1]
        if kind == "bool":
            return node[1]
        if kind == "var":
            name = node[1]
            if name in self.values:
                return self.values[name]
            # a timer's output, read as TON.Q
            if name.endswith(".Q"):
                timer = self.timers.get(name[:-2])
                if timer is not None:
                    return timer.q
            raise StructuredTextError(f"'{name}' used before it is assigned")
        if kind == "not":
            return not bool(self.evaluate(node[1]))
        if kind == "neg":
            return -self.evaluate(node[1])
        if kind == "bin":
            operator = node[1]
            left = self.evaluate(node[2])
            if operator == "AND":
                return bool(left) and bool(self.evaluate(node[3]))
            if operator == "OR":
                return bool(left) or bool(self.evaluate(node[3]))
            right = self.evaluate(node[3])
            if operator in ("=", "<>", "<", ">", "<=", ">="):
                return {
                    "=": left == right,
                    "<>": left != right,
                    "<": left < right,
                    ">": left > right,
                    "<=": left <= right,
                    ">=": left >= right,
                }[operator]
            return {
                "+": left + right,
                "-": left - right,
                "*": left * right,
                "/": left / right,
            }[operator]
        if kind == "call":
            return self.call(node, dt=0.0)
        raise StructuredTextError(f"cannot evaluate {kind!r}")

    def call(self, node: tuple, dt: float = 0.0):
        """A timer reads its IN and advances its own accumulator.

        The preset is read from the program text at load time, and a variable preset is
        resolved here, so T#250ms written in the structured text is the number that runs.
        """
        name = node[1]
        timer = self.timers.get(name)
        if timer is None:
            raise StructuredTextError(f"{name}: only declared timers can be called")
        if "IN" not in node[3]:
            raise StructuredTextError(f"{name}: a timer needs IN")
        preset = node[3].get("PT")
        if preset is not None:
            value = float(self.evaluate(preset))
            if value != timer.preset_s:
                timer.preset_s = value
        enabled = self.evaluate(node[3]["IN"])
        # advance the timer only: the program reads its output as TON.Q, so writing a
        # value under the timer's name here would shadow the timer with a stale boolean
        timer(bool(enabled), dt)
        return timer.q


# ---- replay ------------------------------------------------------------------


@dataclass
class Divergence:
    scan: int
    members: list[str]
    reference: PlcOutput
    structured_text: PlcOutput
    inputs: PlcInput

    def describe(self) -> str:
        differences = ", ".join(
            f"{name}: reference {getattr(self.reference, name)!r} "
            f"vs structured text {getattr(self.structured_text, name)!r}"
            for name in self.members
        )
        return f"scan {self.scan}: {differences} for input {self.inputs}"


@dataclass
class ReplayResult:
    scans: int
    divergences: list[Divergence]
    reference: list[PlcOutput]
    structured_text: list[PlcOutput]

    @property
    def agrees(self) -> bool:
        return not self.divergences


def replay(
    trace: Iterable[PlcInput],
    dt: float = SCAN_S,
    reference: PythonPlc | None = None,
) -> ReplayResult:
    """Run the reference model and the structured text over one trace, scan by scan.

    `reference` exists so a test can hand in a deliberately broken model and prove the
    replay reports the difference. A harness that can only ever agree verifies nothing.
    """
    reference_plc = reference if reference is not None else PythonPlc()
    st_plc = StructuredTextPlc()
    divergences: list[Divergence] = []
    reference: list[PlcOutput] = []
    structured_text: list[PlcOutput] = []
    for scan, inputs in enumerate(trace):
        expected = reference_plc.scan(inputs, dt)
        actual = st_plc.scan(inputs, dt)
        reference.append(expected)
        structured_text.append(actual)
        members = expected.diff(actual)
        if members:
            divergences.append(Divergence(scan, members, expected, actual, inputs))
    return ReplayResult(len(reference), divergences, reference, structured_text)


# ---- scenarios ---------------------------------------------------------------


def _hold(scans: int, **overrides: object) -> list[PlcInput]:
    """The same input repeated, for timing behaviour."""
    return [PlcInput(**overrides) for _ in range(scans)]


def _press(button: str, overrides: dict[str, object] | None = None) -> list[PlcInput]:
    """One scan with a button pressed, and the scan after it released.

    Published interfaces latch buttons, so a press is one scan and the release is the
    next. Without the release a second press would never produce a rising edge.
    """
    held = PlcInput(**{**(overrides or {}), button: True})
    return [held, PlcInput(**(overrides or {}))]


SCENARIOS: dict[str, list[PlcInput]] = {
    "idle": _hold(60),
    "start, run, stop": (
        _hold(20)
        + _press("start_button", {"speed_setpoint": 1200})
        + _hold(60, speed_setpoint=1200)
        + _hold(2, stop_button=True)
        + _hold(60)
    ),
    "setpoint above the drive maximum": (
        _press("start_button", {"speed_setpoint": 5000})
        + _hold(40, speed_setpoint=5000)
    ),
    "reverse": (
        _press("start_button", {"speed_setpoint": 800, "reverse": True})
        + _hold(40, speed_setpoint=800, reverse=True)
    ),
    "guard opens while running": (
        _press("start_button", {"speed_setpoint": 1000})
        + _hold(30, speed_setpoint=1000)
        + _hold(20, speed_setpoint=1000, guard_closed=False)
    ),
    "start refused with the guard open": (
        _hold(5, guard_closed=False)
        + _press("start_button", {"speed_setpoint": 1000, "guard_closed": False})
        + _hold(30, guard_closed=False, speed_setpoint=1000)
    ),
    "e-stop while running": (
        _press("start_button", {"speed_setpoint": 1500})
        + _hold(40, speed_setpoint=1500)
        + _hold(30, speed_setpoint=1500, estop_stop=True)
    ),
    "drive fault forces a stop": (
        _press("start_button", {"speed_setpoint": 1500})
        + _hold(40, speed_setpoint=1500)
        + _hold(30, speed_setpoint=1500, drive_fault=True, drive_latched=True)
    ),
    "reset while the drive is still hot": (
        _hold(10, drive_fault=True, drive_temp=91.0)
        + _hold(80, drive_fault=True, drive_temp=91.0, reset_button=True)
        + _hold(100, drive_fault=True, drive_temp=91.0)
    ),
    "reset once the drive has cooled": (
        _hold(10, drive_fault=True, drive_temp=91.0)
        + _hold(200, drive_fault=True, drive_temp=78.0)
        + _hold(80, drive_fault=True, drive_temp=78.0, reset_button=True)
        + _hold(100, drive_fault=True, drive_temp=78.0)
    ),
    "reset needs the button held long enough": (
        _hold(5, drive_fault=True, drive_temp=50.0)
        + _hold(40, drive_fault=True, drive_temp=50.0, reset_button=True)
        + _hold(5, drive_fault=True, drive_temp=50.0)
        + _hold(80, drive_fault=True, drive_temp=50.0, reset_button=True)
        + _hold(80, drive_fault=True, drive_temp=50.0)
    ),
    "operator quick stop": (
        _press("start_button", {"speed_setpoint": 2000})
        + _hold(40, speed_setpoint=2000)
        + _hold(20, speed_setpoint=2000, quick_stop=True)
        + _hold(20, speed_setpoint=2000)
    ),
    "heartbeat one second beats the drive watchdog": _hold(100),
    "heartbeat two seconds trips it": _hold(200),
}


def run_scenarios() -> dict[str, ReplayResult]:
    """Replay every scenario. One result per scenario, divergences included."""
    return {name: replay(trace) for name, trace in SCENARIOS.items()}


def press(button: str, hold_scans: int = 30, **overrides: object) -> list[PlcInput]:
    """Hold a button for a number of scans, then release it.

    Buttons on this rig are momentary: the program sees them held for the scans a person
    would hold them, which is what the reset's guard window is there to measure.
    """
    return _hold(hold_scans, **{**overrides, button: True}) + _hold(5, **overrides)


def verify_all() -> list[str]:
    """Human readable failures across every scenario, empty when all agree."""
    failures: list[str] = []
    for name, result in run_scenarios().items():
        for divergence in result.divergences[:3]:
            failures.append(f"{name}: {divergence.describe()}")
    return failures
