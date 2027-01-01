"""Run a sampled controller's deck through the ngspice shared library.

A sampled controller is written into the deck as a control script: at every sample the solver pauses,
the script reads the measured nodes, works the controller out and sets the duty sources.  ngspice
interprets that script one operation at a time, and on a long run this takes far longer than solving
the circuit.  Here the same deck is loaded into the ngspice shared library (the same solver), every
command the solver has to see (run, resume, stop, delete, alter, wrdata, print ...) is passed to it
unchanged and in the same order, and the scalar arithmetic between them is done in this process on
the very vectors ngspice holds.  The circuit, the samples it is paused at and the files written are
those of the script.

Anything this driver does not take over exactly is left to ngspice: a statement it cannot read is
passed on as it is, and a deck it cannot run as a whole (no library next to the engine, control flow
it does not know, an arithmetic error here) is reported as UNSUPPORTED so the caller runs the deck
with the ngspice executable instead.  Errors of the solver itself are the result of the run.

The module uses the standard library only: the worker is this file run as a script.
"""
from __future__ import annotations

import ctypes
import math
import os
import re
import sys
from ctypes import CFUNCTYPE, POINTER, Structure, c_bool, c_char_p, c_double, c_int, c_short, c_void_p
from pathlib import Path

UNSUPPORTED = 70                       # the worker's exit status: run this deck with the executable
MARK = "CD_LIBRARY_UNSUPPORTED"
DONE = "CD_LIBRARY:"              # the worker's last line when it ran the deck to its end
SETTING = "CIRCUIT_DRAWER_NGSPICE_LIBRARY"
OFF = ("off", "0", "no", "false")
DECK = "circuit.library.cir"
MIN_NGSPICE = 47
MAX_COMMAND = 1000                # ngSpice_Command cuts a command at 1024 bytes


class Unsupported(Exception):
    """This deck is run by the ngspice executable."""


class Left(Exception):
    """ngspice ended the session."""

    def __init__(self, status):
        self.status = status


# ---- where the library is -------------------------------------------------------------------
def _beside(engine: str) -> list[Path]:
    """The library that belongs to this executable: same folder, or the lib folder of its prefix."""
    folder = Path(engine).resolve().parent
    if os.name == "nt":
        return [folder / "ngspice.dll", folder / "libngspice-0.dll"]
    lib = folder.parent / "lib"
    names = ("libngspice.so.0", "libngspice.so", "libngspice.0.dylib", "libngspice.dylib")
    found = [lib / name for name in names]
    if lib.is_dir():
        found += [sub / name for sub in sorted(lib.iterdir()) if sub.is_dir() for name in names]
    return found


def library(engine: str) -> str | None:
    """Path of the shared library to use with this ngspice executable, or None.

    CIRCUIT_DRAWER_NGSPICE_LIBRARY names it explicitly ("off" disables it); otherwise only a library
    installed with the executable is taken, so the two are the same ngspice.
    """
    chosen = os.environ.get(SETTING, "").strip()
    if chosen.lower() in OFF:
        return None
    if chosen:
        if not Path(chosen).is_file():
            raise FileNotFoundError(f"{SETTING} 指向的 ngspice 共享库不存在：{chosen}")
        return str(Path(chosen).resolve())
    for candidate in _beside(engine):
        if candidate.is_file():
            return str(candidate)
    return None


def command(path: str) -> list[str]:
    """The worker for one deck, run in the deck's folder."""
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).with_name("circuit-drawer.exe")), "ngspice-library", "circuit.cir", path]
    program = Path(sys.executable)
    if program.name.lower() == "pythonw.exe":
        program = program.with_name("python.exe")
    return [str(program), "-I", str(Path(__file__).resolve()), "circuit.cir", path]


def finished(log: str) -> bool:
    """Whether the worker ran the deck to its own end; otherwise the executable runs it."""
    return MARK not in log and log.rstrip().rsplit("\n", 1)[-1].startswith(DONE)


# ---- ngspice scalar expressions -------------------------------------------------------------
TOKEN = re.compile(r"\s*(?:(?P<num>(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)|(?P<last>@\d+)|(?P<name>[A-Za-z_][\w.]*)"
                   r"|(?P<op><>|<=|>=|[-+*/()\[\],?:<>=]))")
COMPARE = {"gt": ">", "lt": "<", "ge": ">=", "le": "<=", "eq": "==", "ne": "!=", ">": ">", "<": "<", ">=": ">=",
           "<=": "<=", "=": "==", "<>": "!="}
LAST = re.compile(r"((?:[vi]\([^()\s]+\))|time)\[length\(time\)-1\]")
FUNCTIONS = {"max": 2, "min": 2, "floor": 1, "ceil": 1, "abs": 1}


class Untranslatable(Exception):
    """One statement ngspice itself has to run."""


class Translator:
    """ngspice scalar expression -> Python expression over ``m`` (the scalars) and the solver's last point.

    Only what has one meaning in both is taken: numbers as ngspice reads them, the scalars of the
    const plot, the last point of a solver vector, + - * /, unary minus, comparisons, and/or, ?: and
    max, min, floor, ceil, abs.  Everything else raises Untranslatable.
    """

    def __init__(self, index: dict, number):
        self.index = index            # scalar name -> slot in m
        self.number = number          # literal text -> the double ngspice reads it as

    def expression(self, text: str) -> str:
        self.lasts: list[str] = []
        text = LAST.sub(self._last, text)
        self.tokens, pos = [], 0
        while pos < len(text):
            found = TOKEN.match(text, pos)
            if not found:
                if not text[pos:].strip():
                    break
                raise Untranslatable(text[pos:])
            pos = found.end()
            if found.lastgroup == "num" and pos < len(text) and (text[pos].isalnum() or text[pos] in "_."):
                raise Untranslatable(text)          # 1k, 2meg: a scale suffix
            self.tokens.append((found.lastgroup, found[found.lastgroup]))
        self.at = 0
        code = self.ternary()
        if self.at != len(self.tokens):
            raise Untranslatable(text)
        return code

    def _last(self, found) -> str:
        self.lasts.append(found[1])
        return f"@{len(self.lasts) - 1}"

    def peek(self):
        return self.tokens[self.at] if self.at < len(self.tokens) else (None, None)

    def take(self, value=None):
        kind, text = self.peek()
        if kind is None or value is not None and text != value:
            raise Untranslatable(str(text))
        self.at += 1
        return kind, text

    def ternary(self) -> str:
        cond = self.logic_or()
        if self.peek() == ("op", "?"):
            self.take()
            first = self.ternary()
            self.take(":")
            second = self.ternary()
            return f"({first} if {cond} != 0.0 else {second})"       # lazy in ngspice too
        return cond

    def logic_or(self) -> str:
        left = self.logic_and()
        while self.peek() == ("name", "or"):
            self.take()
            left = f"_or({left}, {self.logic_and()})"                 # both sides are evaluated
        return left

    def logic_and(self) -> str:
        left = self.comparison()
        while self.peek() == ("name", "and"):
            self.take()
            left = f"_and({left}, {self.comparison()})"
        return left

    def comparison(self) -> str:
        left = self.additive()
        while self.peek()[1] in COMPARE:
            op = COMPARE[self.take()[1]]
            left = f"(1.0 if {left} {op} {self.additive()} else 0.0)"
        return left

    def additive(self) -> str:
        left = self.multiplicative()
        while self.peek() in (("op", "+"), ("op", "-")):
            op = self.take()[1]
            left = f"({left} {op} {self.multiplicative()})"
        return left

    def multiplicative(self) -> str:
        left = self.unary()
        while self.peek() in (("op", "*"), ("op", "/")):
            op = self.take()[1]
            left = f"({left} {op} {self.unary()})"
        return left

    def unary(self) -> str:
        if self.peek() == ("op", "-"):
            self.take()
            return f"(-{self.unary()})"
        return self.atom()

    def atom(self) -> str:
        kind, text = self.take()
        if kind == "num":
            return repr(self.number(text))
        if kind == "last":
            return f"S.last({self.lasts[int(text[1:])]!r})"
        if (kind, text) == ("op", "("):
            inner = self.ternary()
            self.take(")")
            return inner
        if kind == "name" and text in FUNCTIONS:
            self.take("(")
            arguments = [self.ternary()]
            while self.peek() == ("op", ","):
                self.take()
                arguments.append(self.ternary())
            self.take(")")
            if len(arguments) != FUNCTIONS[text]:
                raise Untranslatable(text)
            return f"_{text}({', '.join(arguments)})"
        if kind == "name" and text in self.index and self.peek()[1] not in ("[", "("):
            return f"m[{self.index[text]}]"
        raise Untranslatable(str(text))


# ngspice's own results, signed zeros and non-finite values included (checked against the library
# value by value in tests/test_ngspice_library.py): its max and min weigh both arguments
def _max(a, b):
    return a * (1.0 if a > b else 0.0) + b * (1.0 if a <= b else 0.0)


def _min(a, b):
    return a * (1.0 if a < b else 0.0) + b * (1.0 if a >= b else 0.0)


def _floor(a):
    return math.copysign(float(math.floor(a)), a) if math.isfinite(a) else a


def _ceil(a):
    return math.copysign(float(math.ceil(a)), a) if math.isfinite(a) else a


def _and(a, b):
    return 1.0 if a != 0.0 and b != 0.0 else 0.0


def _or(a, b):
    return 1.0 if a != 0.0 or b != 0.0 else 0.0


SCOPE = {"_max": _max, "_min": _min, "_floor": _floor, "_ceil": _ceil, "_abs": math.fabs, "_and": _and, "_or": _or}


# ---- the session ----------------------------------------------------------------------------
def _load_library(path: str):
    if os.name != "nt":
        return ctypes.CDLL(path)
    # A bad DLL or one of its dependencies must reach the console fallback unattended.
    kernel = ctypes.windll.kernel32
    previous = kernel.GetThreadErrorMode()
    if not kernel.SetThreadErrorMode(previous | 0x0001, None):  # SEM_FAILCRITICALERRORS
        raise ctypes.WinError()
    try:
        return ctypes.CDLL(path)
    finally:
        kernel.SetThreadErrorMode(previous, None)


class VectorInfo(Structure):
    _fields_ = [("v_name", c_char_p), ("v_type", c_int), ("v_flags", c_short), ("v_realdata", POINTER(c_double)),
                ("v_compdata", c_void_p), ("v_length", c_int)]


SEND = CFUNCTYPE(c_int, c_char_p, c_int, c_void_p)
EXIT = CFUNCTYPE(c_int, c_int, c_bool, c_bool, c_int, c_void_p)
SCRATCH = "const.cd_library_number"


class Session:
    """One circuit in the ngspice shared library, and the const-plot scalars the script works on.

    ``m`` holds the scalars while this process computes; ``push`` writes them into ngspice's own
    vectors before a command that may read them, ``pull`` reads them back after one that may have
    changed them.
    """

    def __init__(self, path: str, write):
        # as the executable's -n: the user's own .spiceinit is not read (it is looked for in these folders)
        os.environ.pop("SPICE_USERINIT_DIR", None)
        os.environ["HOME"] = os.environ["USERPROFILE"] = "."
        try:
            self.lib = _load_library(path)
            self.lib.ngGet_Vec_Info.restype = POINTER(VectorInfo)
            self.lib.ngGet_Vec_Info.argtypes = [c_char_p]
            self.lib.ngSpice_Command.argtypes = [c_char_p]
            self.lib.ngSpice_Init.argtypes = [SEND, SEND, EXIT, c_void_p, c_void_p, c_void_p, c_void_p]
        except (OSError, AttributeError) as exc:
            raise Unsupported(f"ngspice 共享库不能加载：{exc}") from None
        self.exited = None
        self.version = None

        def out(text, ident, user):
            line = (text or b"").decode("utf-8", "replace")
            # the library labels every line with the stream it came from
            line = line[7:] if line.startswith(("stdout ", "stderr ")) else line
            if self.version is None and (found := re.search(r"ngspice-(\d+)", line)):
                self.version = int(found[1])
            write(line)
            return 0

        def leave(status, immediate, on_quit, ident, user):
            self.exited = status
            return 0

        self._callbacks = (SEND(out), SEND(lambda text, ident, user: 0), EXIT(leave))
        self.lib.ngSpice_Init(*self._callbacks, None, None, None, None)
        self.names, self.index, self.m, self.ptr = [], {}, [], []
        self.vectors = {}             # const vector name -> (its memory, length)
        self.numbers = {}
        self.commands = 0
        self.flags = {}               # wrdata settings seen so far (set wr_singlescale, set appendwrite)

    def cmd(self, text: str) -> None:
        """Pass one command to ngspice as it is.

        ngSpice_Command copies a command into a 1024-byte buffer and cuts a longer one, so
        that ngspice reads a vector name cut short (2018 C: a 1,029-byte wrdata of 41 sampled
        controller values ended in "no such vector").  A long wrdata is written in parts and
        joined here into the file ngspice would write; any other long command is left to the
        executable.
        """
        command = text.encode("ascii")
        if len(command) > MAX_COMMAND:
            if not self._long_wrdata(text):
                raise Unsupported(f"命令长 {len(command)} 字节，超过共享库的 {MAX_COMMAND} 字节：{text[:60]}…")
            return
        words = text.split()
        if words[:1] in (["set"], ["unset"]):
            for word in words[1:]:
                if word.split("=")[0] in ("wr_singlescale", "appendwrite"):
                    self.flags[word.split("=")[0]] = words[0] == "set"
        self._command(command)

    def _command(self, command: bytes) -> None:
        self.commands += 1
        self.lib.ngSpice_Command(command)
        if self.exited is not None:
            raise Left(self.exited)

    def _long_wrdata(self, text: str) -> bool:
        """wrdata FILE V1 V2 ... in parts of short commands, joined column by column; False if it is not one."""
        words = text.split()
        if words[0] != "wrdata" or len(words) < 3 or self.flags.get("appendwrite") or any(
                not re.fullmatch(r"[A-Za-z_@](?:[\w.#@\[\]():,+-]*[\w)\]])?", w) or w.count("(") != w.count(")") for w in words[1:]):
            return False
        target, vectors, groups = words[1], words[2:], [[]]
        for vector in vectors:
            if groups[-1] and len(f"wrdata {target}.part99 {' '.join(groups[-1] + [vector])}") > MAX_COMMAND:
                groups.append([])
            groups[-1].append(vector)
        parts = [Path(f"{target}.part{k}") for k in range(len(groups))]
        for part, group in zip(parts, groups):
            part.unlink(missing_ok=True)
            self._command(f"wrdata {part} {' '.join(group)}".encode("ascii"))
        try:
            tables = [part.read_text(encoding="ascii").split("\n") for part in parts]
        except OSError:
            return True                                    # ngspice reported why it wrote nothing
        if len({len(table) for table in tables}) != 1:
            raise Unsupported("分段写出的 wrdata 行数不一致")
        widths = [0] * len(tables)
        if self.flags.get("wr_singlescale"):
            # every part repeats the scale column: drop it (its width in the first number row,
            # the same on the names row), keeping ngspice's own spacing
            first = 1 if len(tables[0]) > 1 and re.search(r"[A-Za-z_]{2}", tables[0][0]) else 0
            for k, table in enumerate(tables[1:], 1):
                scale = re.match(r"\s*\S+\s", table[first]) if first < len(table) else None
                widths[k] = scale.end() if scale else 0
        rows = ["".join(line[width:] for line, width in zip(lines, widths)) for lines in zip(*tables)]
        Path(target).write_text("\n".join(rows), encoding="ascii")
        for part in parts:
            part.unlink(missing_ok=True)
        return True

    def _info(self, name: str):
        info = self.lib.ngGet_Vec_Info(name.encode("ascii"))
        if not info:
            return None
        vector = info.contents
        if not vector.v_realdata or vector.v_length < 1:
            raise Unsupported(f"{name} 不是实数向量")
        return vector

    @staticmethod
    def _view(vector):
        """The vector's memory itself: the record ngspice returns is reused by its next call."""
        return (c_double * vector.v_length).from_address(ctypes.addressof(vector.v_realdata.contents))

    def last(self, name: str) -> float:
        """The solver's latest value of a node voltage, branch current or the time."""
        vector = self._info(name)
        if vector is None:
            raise Unsupported(f"求解器里没有 {name}")
        return vector.v_realdata[vector.v_length - 1]

    def number(self, text: str) -> float:
        """A literal as ngspice reads it (its own number reader, not this language's)."""
        if text not in self.numbers:
            self.cmd(f"let {SCRATCH} = {text}")
            vector = self._info(SCRATCH)
            if vector is None or vector.v_length != 1:
                raise Untranslatable(text)
            self.numbers[text] = vector.v_realdata[0]
        return self.numbers[text]

    def push(self) -> None:
        for memory, value in zip(self.ptr, self.m):
            memory[0] = value

    def pull(self) -> None:
        for slot, name in enumerate(self.names):
            vector = self._info(name)
            if vector is None or vector.v_length != 1:
                raise Unsupported(f"{name} 不再是标量")
            self.ptr[slot] = self._view(vector)
            self.m[slot] = self.ptr[slot][0]
        for name in self.vectors:
            vector = self._info(name)
            if vector is None:
                raise Unsupported(f"{name} 已被删除")
            self.vectors[name] = (self._view(vector), vector.v_length)

    def known(self, name: str) -> bool:
        """Take note of a const vector ngspice holds; True for a scalar."""
        if name in self.index:
            return True
        if name in self.vectors:
            return False
        vector = self._info(name)
        if vector is None:
            return False
        if vector.v_length == 1:
            self.index[name] = len(self.names)
            self.names.append(name)
            self.m.append(vector.v_realdata[0])
            self.ptr.append(self._view(vector))
            return True
        self.vectors[name] = (self._view(vector), vector.v_length)
        return False

    def passed(self, text: str) -> None:
        """A command ngspice runs with the scalars as they are now; it may change them."""
        self.push()
        self.cmd(text)
        self.pull()
        found = LET.match(text)
        if found:
            self.known(found[1])

    def alter(self, text: str, slot: int) -> None:
        self.ptr[slot][0] = self.m[slot]
        self.cmd(text)

    def store(self, name: str, index: float, value: float) -> None:
        memory, length = self.vectors[name]
        if index != int(index) or not 0 <= index < length:
            raise Unsupported(f"{name}[{index:g}] 超出范围")
        memory[int(index)] = value

    def quit(self, status: int) -> None:
        self.push()
        raise Left(status)


# ---- the control section --------------------------------------------------------------------
# passed on without bringing the scalars up to date: these never read them
PLAIN = re.compile(r"(?:resume|run|delete \d+|stop when (?!.*const\.).*|echo .*)$")
LET = re.compile(r"let (const\.\w+)(?:\[(.+?)\])? = (.+)$")
ALTER = re.compile(r"(alter \S+ = )(const\.\w+)$")
DELETE = re.compile(r"delete \$&(const\.\w+)$")
QUIT = re.compile(r"quit(?: (\d+))?$")
FLOW = {"repeat", "dowhile", "foreach", "break", "continue", "label", "goto"}


def compile_script(lines: list[str], session: Session) -> tuple[str, int, int]:
    """Python source of the control section; (source, statements run here, statements in all).

    The opening lines (settings and the vectors the script declares) are passed to ngspice at once,
    so the vectors exist while the rest is read.
    """
    out, depth, native, total = ["def program(S, m):"], 1, 0, 0
    translate = Translator(session.index, session.number)
    opening, blocks = True, []

    def emit(code):
        out.append("    " * depth + code)

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("*"):
            continue
        total += 1
        head = line.split()[0].lower()
        if head in FLOW:
            raise Unsupported(f"控制脚本里的 {head} 语句")
        if opening and head in ("while", "if", "run", "stop", "else", "end", "quit", "resume", "alter", "delete"):
            opening = False
        if opening:
            session.passed(line)
            continue
        if head in ("while", "if"):
            try:
                condition = translate.expression(line[len(head):])
            except Untranslatable as exc:
                raise Unsupported(f"控制脚本的条件 {line!r}（{exc}）") from None
            emit(f"{head} {condition} != 0.0:")
            blocks.append(head)
            depth += 1
            native += 1
        elif head == "else":
            if not blocks or blocks[-1] != "if":
                raise Unsupported("控制脚本里的 else 没有对应的 if")
            depth -= 1
            emit("else:")
            depth += 1
        elif head == "end":
            if not blocks:
                raise Unsupported("控制脚本里多了一个 end")
            blocks.pop()
            emit("pass")
            depth -= 1
        elif found := QUIT.match(line):
            emit(f"S.quit({int(found[1] or 0)})")
        elif (found := DELETE.match(line)) and found[1] in session.index:
            emit(f"S.cmd('delete %d' % m[{session.index[found[1]]}])")
        elif PLAIN.match(line) and "$" not in line:
            emit(f"S.cmd({line!r})")
        elif (found := ALTER.match(line)) and found[2] in session.index:
            emit(f"S.alter({line!r}, {session.index[found[2]]})")
        else:
            try:
                emit(_let(line, session, translate))
                native += 1
            except Untranslatable:
                emit(f"S.passed({line!r})")
    if blocks:
        raise Unsupported("控制脚本里的 while／if 没有 end")
    return "\n".join(out), native, total


def _let(line: str, session: Session, translate: Translator) -> str:
    found = LET.match(line)
    if not found:
        raise Untranslatable(line)
    name, index, expression = found.groups()
    code = translate.expression(expression)
    if index is not None:
        if name not in session.vectors:
            raise Untranslatable(name)
        return f"S.store({name!r}, {translate.expression(index)}, {code})"
    if name not in session.index and name not in session.vectors:
        if session._info(name) is None:
            session.passed(f"let {name} = 0")     # first assigned inside the script: the vector is made now
        else:
            session.known(name)
    if name not in session.index:
        raise Untranslatable(name)
    return f"m[{session.index[name]}] = {code}"


def split(text: str) -> tuple[str, list[str]]:
    """The netlist without its control section, and the lines of that section."""
    lines = text.split("\n")
    marks = [k for k, line in enumerate(lines) if line.strip().lower() in (".control", ".endc")]
    if len(marks) != 2 or lines[marks[0]].strip().lower() != ".control":
        raise Unsupported("网表里应当正好有一段 .control … .endc")
    netlist = lines[:marks[0]] + lines[marks[1] + 1:]
    if any(re.match(r"[aA]\w*\s", line) for line in netlist):
        raise Unsupported("网表用了 XSPICE 代码模型")        # these are loaded by the executable's own setup
    return "\n".join(netlist), lines[marks[0] + 1:marks[1]]


def run(deck: str, path: str, write) -> int:
    """Run one deck in the current folder; the exit status ngspice's own run would give."""
    netlist, script = split(Path(deck).read_text(encoding="ascii"))
    Path(DECK).write_text(netlist, encoding="ascii")
    session = Session(path, write)
    try:
        session.cmd(f"source {DECK}")
        if session.version is None or session.version < MIN_NGSPICE:
            raise Unsupported(f"共享库是 ngspice-{session.version}，需要 {MIN_NGSPICE} 及以上")
        source, native, total = compile_script(script, session)
        scope = dict(SCOPE)
        exec(compile(source, "<control section>", "exec"), scope)
        scope["program"](session, session.m)
        session.push()
        status = 0
    except Left as left:
        status = left.status
    write(f"{DONE} {session.commands} commands passed to ngspice")
    return status


def main(argv: list[str] | None = None) -> int:
    deck, path = (sys.argv[1:] if argv is None else argv)[:2]
    stream = sys.stdout.buffer

    def write(line: str) -> None:
        stream.write(line.encode("utf-8", "replace") + b"\n")

    try:
        status = run(deck, path, write)
    except Unsupported as exc:
        write(f"{MARK}: {exc}")
        status = UNSUPPORTED
    except Exception as exc:
        # a division by zero and the like: ngspice words its own arithmetic errors, so the executable reports them
        write(f"{MARK}: {type(exc).__name__}: {exc}")
        status = UNSUPPORTED
    stream.flush()
    return status


if __name__ == "__main__":
    sys.exit(main())
