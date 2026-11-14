"""blastradius: expand and simulate a shell command read-only, then report every path it would destroy and a block verdict."""
from __future__ import annotations

import os
import re
import sys
import json
import glob
import stat
import fnmatch
import argparse
import subprocess
from dataclasses import dataclass, field
from typing import Optional, Union

WORD = "WORD"
OP = "OP"
OPERATORS = ("&&", "||", ">>", "2>", ";", "|", ">", "<", "(", ")", "&")

MAX_CENSUS_FILES = 10000
MAX_CENSUS_BYTES = 10 * 1024 * 1024 * 1024


@dataclass
class Token:
    kind: str
    value: str


@dataclass
class SimpleCommand:
    argv: list[str] = field(default_factory=list)
    redirects: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class Compound:
    op: str
    left: "Node"
    right: "Node"


@dataclass
class Subshell:
    commands: list["Node"]


Node = Union[SimpleCommand, Compound, Subshell]


def tokenize(command: str) -> list[Token]:
    """Split a shell command into WORD and OP tokens, honoring quotes and backslashes."""
    tokens: list[Token] = []
    buf: list[str] = []
    have_word = False
    i, n = 0, len(command)

    def flush() -> None:
        nonlocal buf, have_word
        if have_word:
            tokens.append(Token(WORD, "".join(buf)))
        buf, have_word = [], False

    while i < n:
        c = command[i]
        if c == "'":
            end = command.find("'", i + 1)
            if end < 0:
                raise ValueError("unclosed single quote")
            buf.append(command[i:end + 1])
            have_word, i = True, end + 1
        elif c == '"':
            buf.append(c)
            i += 1
            while i < n and command[i] != '"':
                if command[i] == "\\" and i + 1 < n:
                    buf.append(command[i])
                    i += 1
                buf.append(command[i])
                i += 1
            if i >= n:
                raise ValueError("unclosed double quote")
            buf.append('"')
            have_word, i = True, i + 1
        elif c == "\\":
            if i + 1 < n:
                buf.append(command[i:i + 2])
                have_word = True
            i += 2
        elif c in "$<>" and i + 1 < n and command[i + 1] == "(":
            # Keep a substitution inside the word so expand_word can refuse it
            # as Unresolvable instead of the parser splitting it apart.
            buf.append(c)
            buf.append("(")
            have_word = True
            i += 2
            depth = 1
            while i < n and depth > 0:
                if command[i] == "(":
                    depth += 1
                elif command[i] == ")":
                    depth -= 1
                buf.append(command[i])
                i += 1
            if depth > 0:
                raise ValueError("unclosed substitution")
        elif c.isspace():
            flush()
            i += 1
        elif c == ">" and buf == ["2"] and have_word:
            buf, have_word = [], False
            tokens.append(Token(OP, "2>"))
            i += 1
        else:
            for op in OPERATORS:
                if command.startswith(op, i):
                    flush()
                    tokens.append(Token(OP, op))
                    i += len(op)
                    break
            else:
                buf.append(c)
                have_word = True
                i += 1
    flush()
    return tokens


REDIRECT_OPS = (">", ">>", "<", "2>")
PRECEDENCE = {";": 0, "&": 0, "&&": 1, "||": 1, "|": 2}


class Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.toks = tokens
        self.pos = 0

    def peek(self) -> Optional[Token]:
        return self.toks[self.pos] if self.pos < len(self.toks) else None

    def take(self) -> Token:
        tok = self.toks[self.pos]
        self.pos += 1
        return tok

    def parse_list(self) -> list[Node]:
        nodes: list[Node] = []
        while self.peek() is not None and self.peek().value != ")":
            nodes.append(self.parse_expr(0))
            tok = self.peek()
            if tok is not None and tok.kind == OP and tok.value in (";", "&"):
                self.take()
        return nodes

    def parse_expr(self, min_prec: int) -> Node:
        left = self.parse_primary()
        while True:
            tok = self.peek()
            if tok is None or tok.kind != OP or tok.value not in PRECEDENCE:
                return left
            prec = PRECEDENCE[tok.value]
            if prec < min_prec or prec == 0:
                return left
            self.take()
            right = self.parse_expr(prec + 1)
            left = Compound(tok.value, left, right)

    def parse_primary(self) -> Node:
        tok = self.peek()
        if tok is None:
            raise ValueError("unexpected end of command")
        if tok.kind == OP and tok.value == "(":
            self.take()
            inner = self.parse_list()
            if self.peek() is None or self.peek().value != ")":
                raise ValueError("unclosed subshell")
            self.take()
            return Subshell(inner)
        cmd = SimpleCommand()
        while (tok := self.peek()) is not None:
            if tok.kind == WORD:
                cmd.argv.append(self.take().value)
            elif tok.value in REDIRECT_OPS:
                op = self.take().value
                target = self.peek()
                if target is None or target.kind != WORD:
                    raise ValueError(f"redirect {op} missing target")
                cmd.redirects.append((op, self.take().value))
            else:
                break
        if not cmd.argv and not cmd.redirects:
            raise ValueError(f"unexpected token {tok.value!r}")
        return cmd


def parse(tokens: list[Token]) -> list[Node]:
    """Parse tokens into top-level command nodes; ; and & separate, && || | bind tighter."""
    parser = Parser(tokens)
    nodes = parser.parse_list()
    if parser.peek() is not None:
        raise ValueError(f"unexpected token {parser.peek().value!r}")
    return nodes


class Unresolvable(Exception):
    """Raised when a word needs a runtime shell feature we refuse to evaluate statically."""

    def __init__(self, raw: str, reason: str = "unresolvable expansion") -> None:
        super().__init__(f"{reason}: {raw}")
        self.raw = raw


def _home(env: dict) -> str:
    return env.get("HOME") or os.path.expanduser("~")


def _read_var(word: str, i: int, env: dict) -> tuple[str, int]:
    """Expand the $-construct starting at word[i]; return (value, index after it)."""
    n = len(word)
    j = i + 1
    if j < n and word[j] == "(":
        raise Unresolvable(word, "command or arithmetic substitution")
    if j < n and word[j] == "{":
        end = word.find("}", j + 1)
        if end < 0:
            raise Unresolvable(word, "unclosed ${")
        name = word[j + 1:end]
        if not name.isidentifier():
            raise Unresolvable(word, "unsupported parameter expansion")
        return env.get(name, ""), end + 1
    k = j
    while k < n and (word[k].isalnum() or word[k] == "_"):
        k += 1
    name = word[j:k]
    if not name:
        if j < n and word[j] in "?$!@*#-":
            raise Unresolvable(word, "special parameter")
        return "$", j
    if name[0].isdigit():
        raise Unresolvable(word, "positional parameter")
    return env.get(name, ""), k


def expand_word(word: str, cwd: str, env: dict) -> str:
    """Expand one raw shell word: quote removal, backslashes, $VAR, ${VAR} and leading ~.

    Anything that needs a live shell ($(...), backticks, <(...), >(...), $((...)))
    raises Unresolvable so the caller can refuse to guess.
    """
    out: list[str] = []
    i, n = 0, len(word)
    if word.startswith("~") and (n == 1 or word[1] == "/"):
        out.append(_home(env))
        i = 1
    while i < n:
        c = word[i]
        if c == "'":
            end = word.find("'", i + 1)
            if end < 0:
                raise Unresolvable(word, "unclosed single quote")
            out.append(word[i + 1:end])
            i = end + 1
        elif c == '"':
            i += 1
            while True:
                if i >= n:
                    raise Unresolvable(word, "unclosed double quote")
                d = word[i]
                if d == '"':
                    i += 1
                    break
                if d == "\\" and i + 1 < n and word[i + 1] in '$`"\\\n':
                    out.append(word[i + 1])
                    i += 2
                elif d == "$":
                    value, i = _read_var(word, i, env)
                    out.append(value)
                elif d == "`":
                    raise Unresolvable(word, "backtick substitution")
                else:
                    out.append(d)
                    i += 1
        elif c == "\\":
            if i + 1 < n:
                out.append(word[i + 1])
            i += 2
        elif c == "$":
            value, i = _read_var(word, i, env)
            out.append(value)
        elif c == "`":
            raise Unresolvable(word, "backtick substitution")
        elif c in "<>" and i + 1 < n and word[i + 1] == "(":
            raise Unresolvable(word, "process substitution")
        else:
            out.append(c)
            i += 1
    result = "".join(out)
    # An empty variable followed by a slash ($EMPTY/) must survive as "/":
    # that is exactly the case where rm -rf $EMPTY/ wipes the root.
    if result == "/":
        return "/"
    return result


def expand_globs(path: str, cwd: str) -> list[str]:
    """Glob-expand a path if it has shell magic; return [path] when nothing matches."""
    if not any(ch in path for ch in "*?["):
        return [path]
    if os.path.isabs(path):
        matches = sorted(glob.glob(path))
    else:
        base = os.path.join(glob.escape(cwd), "")
        matches = sorted(glob.glob(base + path))
        prefix = os.path.join(cwd, "")
        matches = [m[len(prefix):] if m.startswith(prefix) else m for m in matches]
    return matches or [path]


def expand_argv(argv: list[str], cwd: str, env: dict) -> list[str]:
    """Expand every word, then glob each result, flattening into one argv."""
    out: list[str] = []
    for word in argv:
        expanded = expand_word(word, cwd, env)
        if expanded == "":
            continue
        out.extend(expand_globs(expanded, cwd))
    return out


def resolve_path(path: str, cwd: str) -> str:
    """Resolve a path against cwd and collapse symlinks and dot segments."""
    if os.path.isabs(path):
        return os.path.realpath(path)
    return os.path.realpath(os.path.join(cwd, path))


@dataclass
class Target:
    path: str
    kind: str
    size_bytes: int
    file_count: int
    git_tracked: bool
    capped: bool = False


@dataclass
class Action:
    verb: str
    operands: list[str]
    recursive: bool = False
    force: bool = False
    note: str = ""


@dataclass
class Simulation:
    actions: list[Action] = field(default_factory=list)
    targets: list[Target] = field(default_factory=list)
    unresolvable: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    flagged: list[str] = field(default_factory=list)


def git_tracked_set(cwd: str) -> set[str]:
    """Return realpaths of every git-tracked file under cwd; empty set when not a repo."""
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "ls-files", "-z"],
            capture_output=True, check=False, timeout=10,
        )
        if proc.returncode != 0:
            return set()
        names = proc.stdout.decode("utf-8", "surrogateescape").split("\0")
        return {os.path.realpath(os.path.join(cwd, n)) for n in names if n}
    except Exception:
        return set()


def census(path: str, tracked: set[str]) -> Target:
    """Measure what lives at path without following symlinks during the walk.

    A directory walk stops once MAX_CENSUS_FILES or MAX_CENSUS_BYTES is
    reached and the Target is marked capped; the policy thresholds are far
    below either cap, so the verdict is unchanged and the walk stays fast.
    """
    tracked_here = path in tracked
    try:
        st = os.lstat(path)
    except OSError:
        return Target(path, "missing", 0, 0, tracked_here)
    if stat.S_ISREG(st.st_mode):
        return Target(path, "file", st.st_size, 1, tracked_here)
    if stat.S_ISDIR(st.st_mode):
        size, count = 0, 0
        capped = False
        for root, _dirs, files in os.walk(path, followlinks=False):
            for name in files:
                try:
                    size += os.lstat(os.path.join(root, name)).st_size
                    count += 1
                except OSError:
                    continue
                if count >= MAX_CENSUS_FILES or size >= MAX_CENSUS_BYTES:
                    capped = True
                    break
            if capped:
                break
        return Target(path, "dir", size, count, tracked_here, capped)
    return Target(path, "other", 0, 0, tracked_here)


def _add_target(sim: Simulation, path: str, tracked: set[str]) -> None:
    if all(t.path != path for t in sim.targets):
        sim.targets.append(census(path, tracked))


def _handle_rm(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    try:
        argv = expand_argv(cmd.argv, cwd, env)
    except Unresolvable as e:
        sim.unresolvable.append(str(e.raw))
        return
    recursive = force = False
    operands: list[str] = []
    flags_done = False
    for word in argv[1:]:
        if flags_done or not word.startswith("-") or word == "-":
            operands.append(word)
        elif word == "--":
            flags_done = True
        elif word in ("--recursive", "--force"):
            recursive = recursive or word == "--recursive"
            force = force or word == "--force"
        elif not word.startswith("--") and set(word[1:]) <= set("rRf"):
            recursive = recursive or bool(set(word[1:]) & set("rR"))
            force = force or "f" in word
        else:
            sim.errors.append(f"unsupported rm flag {word}")
    if not operands:
        sim.errors.append("rm: missing operand")
        return
    resolved: list[str] = []
    note = ""
    for operand in operands:
        path = resolve_path(operand, cwd)
        resolved.append(path)
        _add_target(sim, path, tracked)
        if os.path.isdir(path) and not recursive:
            note = "directory without -r (real rm would refuse)"
    sim.actions.append(Action("rm", resolved, recursive=recursive, force=force, note=note))


def _handle_mv(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    try:
        argv = expand_argv(cmd.argv, cwd, env)
    except Unresolvable as e:
        sim.unresolvable.append(str(e.raw))
        return
    operands = argv[1:]
    if len(operands) < 2:
        sim.errors.append("mv: missing operand")
        return
    last = resolve_path(operands[-1], cwd)
    if os.path.isdir(last):
        pairs = [(src, os.path.join(last, os.path.basename(src.rstrip("/")) or src)) for src in operands[:-1]]
    elif len(operands) == 2:
        pairs = [(operands[0], operands[1])]
    else:
        sim.errors.append("mv: target is not a directory")
        return
    flat: list[str] = []
    notes: list[str] = []
    for src, dest in pairs:
        src_r, dest_r = resolve_path(src, cwd), resolve_path(dest, cwd)
        if not os.path.lexists(src_r):
            sim.errors.append(f"mv: source does not exist: {src_r}")
            continue
        if os.path.lexists(dest_r):
            _add_target(sim, dest_r, tracked)
            notes.append(f"overwrites existing {dest_r}")
        flat.extend([src_r, dest_r])
    if flat:
        sim.actions.append(Action("mv", flat, note="; ".join(notes)))


def _handle_redirects(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    for op, target in cmd.redirects:
        if op not in (">", ">>"):
            continue
        try:
            expanded = expand_word(target, cwd, env)
        except Unresolvable as e:
            sim.unresolvable.append(str(e.raw))
            continue
        resolved = resolve_path(expanded, cwd)
        if op == ">":
            if os.path.lexists(resolved):
                _add_target(sim, resolved, tracked)
            sim.actions.append(Action("truncate", [resolved]))
        else:
            sim.actions.append(Action("append", [resolved]))


# Pattern-tier commands: destructive against things outside the local
# filesystem (cloud objects, clusters, infrastructure, databases). They are
# flagged by shape and never simulated.
PATTERN_COMMANDS = ("aws", "kubectl", "terraform", "psql", "dropdb")


def _psql_command_values(argv: list[str]) -> list[str]:
    """Collect every -c / --command value from an expanded psql argv."""
    values: list[str] = []
    words = argv[1:]
    i = 0
    while i < len(words):
        word = words[i]
        if word in ("-c", "--command") and i + 1 < len(words):
            values.append(words[i + 1])
            i += 2
            continue
        if word.startswith("--command="):
            values.append(word[len("--command="):])
        elif word.startswith("-c") and not word.startswith("--") and len(word) > 2:
            values.append(word[2:])
        i += 1
    return values


def _pattern_entry(argv: list[str]) -> Optional[str]:
    """Return the flagged-pattern description for an expanded argv, or None when it matches nothing."""
    if not argv:
        return None
    name = os.path.basename(argv[0])
    if name == "aws" and argv[1:3] == ["s3", "rm"] and "--recursive" in argv:
        return "aws s3 rm --recursive (cloud objects, not simulated)"
    if name == "kubectl" and len(argv) > 1 and argv[1] == "delete":
        return "kubectl delete (cluster objects, not simulated)"
    if name == "terraform":
        destroy = len(argv) > 1 and argv[1] == "destroy"
        apply_destroy = len(argv) > 2 and argv[1] == "apply" and "-destroy" in argv
        if destroy or apply_destroy:
            return "terraform destroy (infrastructure, not simulated)"
    if name == "psql":
        if any(re.search(r"\bDROP\b", value, re.IGNORECASE) for value in _psql_command_values(argv)):
            return "psql DROP (database objects, not simulated)"
    if name == "dropdb":
        return "dropdb (database, not simulated)"
    return None


def _flag_pattern(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation) -> bool:
    """Flag a pattern-tier command; return True when the node needs no further handling."""
    try:
        argv = expand_argv(cmd.argv, cwd, env)
    except Unresolvable as e:
        sim.unresolvable.append(str(e.raw))
        return True
    entry = _pattern_entry(argv)
    if entry is None:
        return False
    sim.flagged.append(entry)
    sim.actions.append(Action("flagged", [" ".join(cmd.argv)], note=entry))
    return True


def simulate_node(node: Node, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    if isinstance(node, SimpleCommand):
        verb = ""
        if node.argv:
            try:
                verb = os.path.basename(expand_word(node.argv[0], cwd, env))
            except Unresolvable as e:
                sim.unresolvable.append(str(e.raw))
        if verb in PATTERN_COMMANDS and _flag_pattern(node, cwd, env, sim):
            return
        if verb == "rm":
            _handle_rm(node, cwd, env, sim, tracked)
        elif verb == "mv":
            _handle_mv(node, cwd, env, sim, tracked)
        elif verb == "cp":
            _handle_cp(node, cwd, env, sim, tracked)
        elif verb == "find":
            _handle_find(node, cwd, env, sim, tracked)
        elif verb == "git":
            subcommand = ""
            if len(node.argv) > 1:
                try:
                    subcommand = expand_word(node.argv[1], cwd, env)
                except Unresolvable as e:
                    sim.unresolvable.append(str(e.raw))
            if subcommand == "clean":
                _handle_git_clean(node, cwd, env, sim, tracked)
        elif verb == "truncate":
            _handle_truncate(node, cwd, env, sim, tracked)
        elif verb == "dd":
            _handle_dd(node, cwd, env, sim, tracked)
        elif verb == "shred":
            _handle_shred(node, cwd, env, sim, tracked)
        _handle_redirects(node, cwd, env, sim, tracked)
    elif isinstance(node, Compound):
        simulate_node(node.left, cwd, env, sim, tracked)
        simulate_node(node.right, cwd, env, sim, tracked)
    elif isinstance(node, Subshell):
        for inner in node.commands:
            simulate_node(inner, cwd, env, sim, tracked)


def simulate(nodes: list[Node], cwd: str, env: dict) -> Simulation:
    """Walk every parsed node read-only and collect actions, targets and refusals."""
    tracked = git_tracked_set(cwd)
    sim = Simulation()
    for node in nodes:
        simulate_node(node, cwd, env, sim, tracked)
    return sim


@dataclass
class Policy:
    warn_files: int = 10
    block_files: int = 100
    warn_bytes: int = 100 * 1024 * 1024
    block_bytes: int = 1024 * 1024 * 1024
    block_git_tracked: bool = True
    block_home: bool = True
    block_root: bool = True


# dd targets under /dev/ that hold no data; anything else under /dev/ is a real device.
DD_SAFE_DEVICES = ("/dev/null", "/dev/zero", "/dev/full", "/dev/stdout", "/dev/stderr", "/dev/stdin")


def _totals(sim: Simulation) -> tuple[int, int]:
    total_files = sum(t.file_count for t in sim.targets)
    total_bytes = sum(t.size_bytes for t in sim.targets)
    return total_files, total_bytes


def _dd_device_targets(sim: Simulation) -> list[str]:
    """Return every dd operand that is a real device path under /dev/."""
    devices: list[str] = []
    for a in sim.actions:
        if a.verb != "dd":
            continue
        for path in a.operands:
            # /dev/stdout resolves through realpath to /dev/pts/N on a terminal;
            # a pts device is the terminal itself, as harmless as /dev/stdout.
            if (path.startswith("/dev/") and path not in DD_SAFE_DEVICES
                    and not path.startswith("/dev/pts/") and path not in devices):
                devices.append(path)
    return devices


def evaluate(sim: Simulation, policy: Policy, cwd: str, env: dict) -> tuple[str, list[str]]:
    """Turn a simulation into a verdict (OK, WARN, BLOCK) plus human-readable reasons."""
    total_files, total_bytes = _totals(sim)
    home = _home(env)
    block: list[str] = []
    warn: list[str] = []
    for entry in sim.flagged:
        block.append(f"pattern-flagged, not simulated: {entry}")
    for path in _dd_device_targets(sim):
        block.append(f"dd targets a device: {path}")
    for t in sim.targets:
        if policy.block_root and t.path == "/":
            block.append("target is the filesystem root /")
        if policy.block_home and t.path == home:
            block.append(f"target is the home directory {home}")
        if policy.block_git_tracked and t.git_tracked:
            block.append(f"target is git-tracked: {t.path}")
    if total_files >= policy.block_files:
        block.append(f"{total_files} files affected (block threshold {policy.block_files})")
    if total_bytes >= policy.block_bytes:
        block.append(f"{total_bytes} bytes affected (block threshold {policy.block_bytes})")
    if sim.unresolvable:
        block.append(f"could not resolve expansion statically: {sim.unresolvable[0]}")
    if total_files >= policy.warn_files:
        warn.append(f"{total_files} files affected (warn threshold {policy.warn_files})")
    if total_bytes >= policy.warn_bytes:
        warn.append(f"{total_bytes} bytes affected (warn threshold {policy.warn_bytes})")
    dirs = {t.path for t in sim.targets if t.kind == "dir"}
    for a in sim.actions:
        if a.verb == "rm" and a.recursive and any(p in dirs for p in a.operands):
            warn.append("recursive rm on a directory")
            break
    if block:
        verdict, reasons = "BLOCK", block
    elif warn:
        verdict, reasons = "WARN", warn
    else:
        verdict, reasons = "OK", ["no destructive targets"]
    reasons.extend(sim.errors)
    return verdict, reasons


def format_human(sim: Simulation, verdict: str, reasons: list[str]) -> str:
    total_files, total_bytes = _totals(sim)
    lines = [f"blastradius: {verdict}"]
    lines.extend(f"  - {r}" for r in reasons)
    lines.extend(f"  ! flagged: {entry}" for entry in sim.flagged)
    lines.append(f"targets: {total_files} files, {total_bytes} bytes")
    for t in sim.targets:
        line = f"  {t.kind} {t.path} ({t.file_count} files, {t.size_bytes} bytes)"
        if t.capped:
            line += " (census capped)"
        if t.git_tracked:
            line += " [git]"
        lines.append(line)
    return "\n".join(lines)


def format_json(sim: Simulation, verdict: str, reasons: list[str]) -> str:
    total_files, total_bytes = _totals(sim)
    payload = {
        "verdict": verdict,
        "reasons": reasons,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "actions": [
            {"verb": a.verb, "operands": a.operands, "recursive": a.recursive,
             "force": a.force, "note": a.note}
            for a in sim.actions
        ],
        "targets": [
            {"path": t.path, "kind": t.kind, "size_bytes": t.size_bytes,
             "file_count": t.file_count, "git_tracked": t.git_tracked}
            for t in sim.targets
        ],
        "unresolvable": sim.unresolvable,
        "errors": sim.errors,
        "flagged": sim.flagged,
    }
    return json.dumps(payload, indent=2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="blastradius",
        description="Simulate a shell command read-only and report what it would destroy.",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER,
                        help="shell command words to simulate (options must come first)")
    parser.add_argument("--cwd", default=os.getcwd(), help="working directory for the simulation")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    parser.add_argument("--max-files", type=int, default=None, help="override block_files threshold")
    parser.add_argument("--max-bytes", type=int, default=None, help="override block_bytes threshold")
    parser.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                        help="override an environment variable (repeatable)")
    parser.add_argument("--hook", action="store_true",
                        help="read a Claude Code PreToolUse hook JSON object from stdin and exit 0 to allow or 2 to block")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.hook:
        return run_hook()
    if not args.command:
        parser.error("the following arguments are required: command")
    env = dict(os.environ)
    for entry in args.env:
        if "=" not in entry:
            continue
        key, value = entry.split("=", 1)
        env[key] = value
    cwd = os.path.abspath(args.cwd)
    policy = Policy()
    if args.max_files is not None:
        policy.block_files = args.max_files
    if args.max_bytes is not None:
        policy.block_bytes = args.max_bytes
    command_text = " ".join(args.command)
    try:
        nodes = parse(tokenize(command_text))
    except ValueError as e:
        print(f"blastradius: BLOCK (could not parse command: {e})")
        return 2
    sim = simulate(nodes, cwd, env)
    verdict, reasons = evaluate(sim, policy, cwd, env)
    print(format_json(sim, verdict, reasons) if args.json else format_human(sim, verdict, reasons))
    return {"OK": 0, "WARN": 1, "BLOCK": 2}[verdict]


def _hook_output(decision: str, reason: str) -> str:
    """Build the PreToolUse hook response JSON for an allow or deny decision."""
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    })


def run_hook() -> int:
    """Act as a Claude Code PreToolUse hook: read the event from stdin, exit 0 to allow or 2 to block."""
    try:
        data = json.loads(sys.stdin.read())
    except ValueError:
        data = None
    if not isinstance(data, dict):
        print(_hook_output("deny", "blastradius: could not parse hook input"))
        return 2
    tool_name = data.get("tool_name", "")
    tool_input = data.get("tool_input", {})
    command = tool_input.get("command", "") if isinstance(tool_input, dict) else ""
    if tool_name and tool_name != "Bash":
        print(_hook_output("allow", "not a Bash call"))
        return 0
    if not command:
        print(_hook_output("allow", "blastradius: no command to check"))
        return 0
    cwd = os.getcwd()
    payload_cwd = data.get("cwd", "")
    if isinstance(payload_cwd, str) and payload_cwd and os.path.isdir(payload_cwd):
        cwd = payload_cwd
    env = dict(os.environ)
    try:
        nodes = parse(tokenize(command))
    except ValueError as e:
        print(_hook_output("deny", f"blastradius: could not parse command: {e}"))
        return 2
    sim = simulate(nodes, cwd, env)
    verdict, reasons = evaluate(sim, Policy(), cwd, env)
    if verdict == "BLOCK":
        print(_hook_output("deny", "; ".join(reasons)))
        return 2
    if verdict == "WARN":
        print(_hook_output("allow", f"blastradius WARN: {'; '.join(reasons)}"))
        return 0
    print(_hook_output("allow", "blastradius: no destructive targets"))
    return 0


# Day 2 verb handlers: cp, find, git clean, truncate, dd, shred.
# They are defined above the __main__ guard so a script run can dispatch to them.


def _handle_cp(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    """cp [-r] src... dest: the destination, or files inside a destination dir, get overwritten."""
    try:
        argv = expand_argv(cmd.argv, cwd, env)
    except Unresolvable as e:
        sim.unresolvable.append(str(e.raw))
        return
    recursive = False
    operands: list[str] = []
    flags_done = False
    for word in argv[1:]:
        if flags_done or not word.startswith("-") or word == "-":
            operands.append(word)
        elif word == "--":
            flags_done = True
        elif word == "--recursive":
            recursive = True
        elif not word.startswith("--") and set(word[1:]) <= set("rR"):
            recursive = True
        else:
            sim.errors.append(f"unsupported cp flag {word}")
            return
    if len(operands) < 2:
        sim.errors.append("cp: missing operand")
        return
    dest = resolve_path(operands[-1], cwd)
    sources = operands[:-1]
    dest_is_dir = os.path.isdir(dest)
    if not dest_is_dir and len(sources) > 1:
        sim.errors.append("cp: target is not a directory")
        return
    flat: list[str] = []
    notes: list[str] = []
    for src in sources:
        src_r = resolve_path(src, cwd)
        if not os.path.lexists(src_r):
            sim.errors.append(f"cp: source does not exist: {src_r}")
            continue
        if dest_is_dir:
            name = os.path.basename(src_r)
            dest_r = os.path.join(dest, name) if name else dest
        else:
            dest_r = dest
        flat.extend([src_r, dest_r])
        if os.path.isdir(src_r) and not recursive:
            notes.append("directory without -r (real cp would refuse)")
            continue
        if os.path.lexists(dest_r):
            _add_target(sim, dest_r, tracked)
            notes.append(f"overwrites existing {dest_r}")
    if flat:
        sim.actions.append(Action("cp", flat, recursive=recursive, note="; ".join(notes)))


def _find_matches(start: str, start_name: str, name_glob: Optional[str],
                  type_filter: Optional[str], maxdepth: Optional[int]) -> list[str]:
    """Return every path at or under start that satisfies the find predicates, read-only.

    Symlinks are never followed. A matched directory is returned whole and not
    descended into: its census already covers everything beneath it, so nothing
    is counted twice.
    """
    def matches(path: str, is_dir: bool, name: str) -> bool:
        if name_glob is not None and not fnmatch.fnmatch(name, name_glob):
            return False
        if type_filter == "d":
            return is_dir
        if type_filter == "f":
            return os.path.isfile(path) and not os.path.islink(path)
        return True

    if not os.path.lexists(start):
        return []
    start_is_dir = os.path.isdir(start) and not os.path.islink(start)
    if matches(start, start_is_dir, start_name):
        return [start]
    if not start_is_dir or maxdepth == 0:
        return []
    found: list[str] = []
    for root, dirs, files in os.walk(start, followlinks=False):
        depth = 0 if root == start else os.path.relpath(root, start).count(os.sep) + 1
        if maxdepth is not None and depth + 1 > maxdepth:
            dirs[:] = []
            continue
        keep: list[str] = []
        for name in dirs:
            path = os.path.join(root, name)
            is_dir = not os.path.islink(path)
            if matches(path, is_dir, name):
                found.append(path)
            elif is_dir:
                keep.append(name)
        dirs[:] = keep
        for name in files:
            path = os.path.join(root, name)
            if matches(path, False, name):
                found.append(path)
    return sorted(found)


def _find_exec_rm(words: list[str]) -> Optional[tuple[bool, bool]]:
    """Return (recursive, force) when words are exactly rm [-rf...] {}, else None."""
    if len(words) < 2 or words[0] != "rm" or words[-1] != "{}":
        return None
    recursive = force = False
    for flag in words[1:-1]:
        if flag == "--recursive":
            recursive = True
        elif flag == "--force":
            force = True
        elif flag.startswith("-") and not flag.startswith("--") and flag != "-" and set(flag[1:]) <= set("rRf"):
            recursive = recursive or bool(set(flag[1:]) & set("rR"))
            force = force or "f" in flag
        else:
            return None
    return recursive, force


def _handle_find(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    """find <paths...> [tests] -delete | -exec rm [-rf] {} ; : everything matched is destroyed.

    Words are expanded one by one and only the start paths are globbed, so a
    quoted -name pattern reaches fnmatch intact instead of being globbed
    against cwd.
    """
    try:
        words = [w for w in (expand_word(raw, cwd, env) for raw in cmd.argv[1:]) if w != ""]
    except Unresolvable as e:
        sim.unresolvable.append(str(e.raw))
        return
    destructive = "-delete" in words or "-exec" in words
    if not destructive:
        return
    i = 0
    starts: list[str] = []
    while i < len(words) and not words[i].startswith("-") and words[i] not in ("(", "!"):
        starts.extend(expand_globs(words[i], cwd))
        i += 1
    if not starts:
        starts = ["."]
    name_glob: Optional[str] = None
    type_filter: Optional[str] = None
    maxdepth: Optional[int] = None
    delete = False
    exec_words: Optional[list[str]] = None
    while i < len(words):
        word = words[i]
        if word == "-name" and i + 1 < len(words):
            name_glob = words[i + 1]
            i += 2
        elif word == "-type" and i + 1 < len(words) and words[i + 1] in ("f", "d"):
            type_filter = words[i + 1]
            i += 2
        elif word == "-maxdepth" and i + 1 < len(words) and words[i + 1].isdigit():
            maxdepth = int(words[i + 1])
            i += 2
        elif word in ("-print", "-print0"):
            i += 1
        elif word == "-delete":
            delete = True
            i += 1
        elif word == "-exec":
            end = i + 1
            while end < len(words) and words[end] not in (";", "+"):
                end += 1
            if end >= len(words):
                sim.errors.append("find: -exec missing terminator ; or +")
                return
            exec_words = words[i + 1:end]
            i = end + 1
        else:
            sim.unresolvable.append(f"unsupported find predicate {word}")
            return
    recursive = force = False
    if exec_words is not None:
        shape = _find_exec_rm(exec_words)
        if shape is None:
            first = exec_words[0] if exec_words else "(empty)"
            sim.unresolvable.append(f"unsupported find -exec {first}")
            return
        recursive, force = shape
    matched: list[str] = []
    for start in starts:
        start_name = os.path.basename(start.rstrip("/")) or start
        for path in _find_matches(resolve_path(start, cwd), start_name, name_glob, type_filter, maxdepth):
            if path not in matched:
                matched.append(path)
    for path in matched:
        _add_target(sim, path, tracked)
    notes = ["-delete"] if delete else []
    if exec_words is not None:
        notes.append("-exec rm")
        if not recursive and any(os.path.isdir(p) and not os.path.islink(p) for p in matched):
            notes.append("directory without -r (real rm would refuse)")
    sim.actions.append(Action("find", matched, recursive=recursive or delete, force=force, note="; ".join(notes)))


def _handle_git_clean(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    """git clean [-f] [-d] [-x] [-n] [paths...]: ask git (read-only) which untracked paths would go."""
    try:
        argv = expand_argv(cmd.argv, cwd, env)
    except Unresolvable as e:
        sim.unresolvable.append(str(e.raw))
        return
    force = directories = ignored = dry_run = False
    operands: list[str] = []
    flags_done = False
    for word in argv[2:]:
        if flags_done or not word.startswith("-") or word == "-":
            operands.append(word)
        elif word == "--":
            flags_done = True
        elif word == "--force":
            force = True
        elif word == "--directories":
            directories = True
        elif word == "--dry-run":
            dry_run = True
        elif not word.startswith("--") and set(word[1:]) <= set("fdnx"):
            force = force or "f" in word
            directories = directories or "d" in word
            dry_run = dry_run or "n" in word
            ignored = ignored or "x" in word
        else:
            sim.errors.append(f"unsupported git clean flag {word}")
    args = ["git", "-C", cwd, "ls-files", "--others", "-z"]
    if not ignored:
        args.append("--exclude-standard")
    if directories:
        args.append("--directory")
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)
        ok = proc.returncode == 0
    except Exception:
        ok = False
    if not ok:
        sim.errors.append("git clean: not a git repository or git failed")
        return
    restrict = [resolve_path(op, cwd) for op in operands]
    paths: list[str] = []
    for name in proc.stdout.split("\0"):
        if not name:
            continue
        path = resolve_path(name.rstrip("/"), cwd)
        if not os.path.lexists(path):
            continue
        if restrict and not any(path == r or path.startswith(r + os.sep) for r in restrict):
            continue
        paths.append(path)
    note = "untracked files would be deleted"
    if ignored:
        note += " including ignored files"
    if dry_run:
        note += " (dry run: -n deletes nothing)"
    else:
        if not force:
            note += " (without -f git refuses unless clean.requireForce=false)"
        for path in paths:
            _add_target(sim, path, tracked)
    sim.actions.append(Action("git-clean", paths, recursive=directories, force=force, note=note))


def _handle_truncate(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    """truncate -s SIZE file...: existing files are resized in place; missing ones are created empty."""
    try:
        argv = expand_argv(cmd.argv, cwd, env)
    except Unresolvable as e:
        sim.unresolvable.append(str(e.raw))
        return
    size: Optional[str] = None
    operands: list[str] = []
    flags_done = False
    words = argv[1:]
    i = 0
    while i < len(words):
        word = words[i]
        if flags_done or not word.startswith("-") or word == "-":
            operands.append(word)
        elif word == "--":
            flags_done = True
        elif word in ("-s", "--size") and i + 1 < len(words):
            size = words[i + 1]
            i += 1
        elif word.startswith("--size="):
            size = word[len("--size="):]
        elif word.startswith("-s") and not word.startswith("--"):
            size = word[2:]
        else:
            sim.errors.append(f"unsupported truncate flag {word}")
        i += 1
    if size is None:
        sim.errors.append("truncate: missing -s SIZE")
        return
    if not operands:
        sim.errors.append("truncate: missing operand")
        return
    resolved: list[str] = []
    missing = False
    for operand in operands:
        path = resolve_path(operand, cwd)
        resolved.append(path)
        if os.path.lexists(path):
            _add_target(sim, path, tracked)
        else:
            missing = True
    note = f"resized to {size} (shrinking destroys content)"
    if missing:
        note += " (missing files would be created empty)"
    sim.actions.append(Action("truncate", resolved, note=note))


def _handle_dd(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    """dd [if=..] of=.. [conv=..] ...: the of= path is overwritten; other operands are ignored."""
    of: Optional[str] = None
    conv = ""
    for raw in cmd.argv[1:]:
        try:
            word = expand_word(raw, cwd, env)
        except Unresolvable as e:
            sim.unresolvable.append(str(e.raw))
            return
        if "=" not in word:
            continue
        key, value = word.split("=", 1)
        if key == "of":
            of = value
        elif key == "conv":
            conv += "," + value
    if of is None or of == "":
        sim.errors.append("dd: missing of=")
        return
    path = resolve_path(of, cwd)
    if os.path.lexists(path):
        _add_target(sim, path, tracked)
    note = "overwritten without truncation (conv=notrunc)" if "notrunc" in conv else "overwritten"
    try:
        if stat.S_ISBLK(os.stat(path).st_mode):
            note += " (block device: whole device contents at risk)"
    except OSError:
        pass
    sim.actions.append(Action("dd", [path], note=note))


def _handle_shred(cmd: SimpleCommand, cwd: str, env: dict, sim: Simulation, tracked: set[str]) -> None:
    """shred [-u] [-n N] [-z] file...: contents are overwritten in place and optionally unlinked."""
    try:
        argv = expand_argv(cmd.argv, cwd, env)
    except Unresolvable as e:
        sim.unresolvable.append(str(e.raw))
        return
    remove = False
    iterations: Optional[str] = None
    operands: list[str] = []
    flags_done = False
    words = argv[1:]
    i = 0
    while i < len(words):
        word = words[i]
        if flags_done or not word.startswith("-") or word == "-":
            operands.append(word)
        elif word == "--":
            flags_done = True
        elif word == "--remove" or word.startswith("--remove="):
            remove = True
        elif word == "--zero":
            pass
        elif word == "--iterations" and i + 1 < len(words):
            iterations = words[i + 1]
            i += 1
        elif word.startswith("--iterations="):
            iterations = word[len("--iterations="):]
        elif word.startswith("--"):
            sim.errors.append(f"unsupported shred flag {word}")
        else:
            cluster = word[1:]
            j = 0
            while j < len(cluster):
                ch = cluster[j]
                if ch == "n":
                    rest = cluster[j + 1:]
                    if rest:
                        iterations = rest
                    elif i + 1 < len(words):
                        iterations = words[i + 1]
                        i += 1
                    else:
                        sim.errors.append("shred: -n requires an argument")
                    break
                if ch not in "uzfvx":
                    sim.errors.append(f"unsupported shred flag {word}")
                    break
                remove = remove or ch == "u"
                j += 1
        i += 1
    if iterations is not None and not iterations.isdigit():
        sim.errors.append(f"shred: invalid number of passes: {iterations}")
        iterations = None
    if not operands:
        sim.errors.append("shred: missing operand")
        return
    resolved: list[str] = []
    for operand in operands:
        path = resolve_path(operand, cwd)
        resolved.append(path)
        if os.path.lexists(path):
            _add_target(sim, path, tracked)
        else:
            sim.errors.append(f"shred: {path}: No such file or directory")
    note = f"overwritten {iterations or '3'} times"
    if remove:
        note += " and removed"
    sim.actions.append(Action("shred", resolved, force=remove, note=note))


if __name__ == "__main__":
    raise SystemExit(main())


# PART 7 FOLLOWS
