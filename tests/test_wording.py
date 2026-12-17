"""Organizer screens speak plainly: no bot jargon (cutoff, candidate slots, snapshot) and no example date that can be
read two ways (2026-11-02 could be 2 Nov or 11 Feb; 2026-12-31 can't). Scans the text organizers read in the files
that build their screens; docstrings, log lines, identifiers and spec keys in brackets are left alone."""
import ast
import re
from pathlib import Path

BOT = Path(__file__).resolve().parent.parent / "bot"
FILES = ("event_form.py", "events.py", "run_edit.py", "hub.py", "handlers.py", "commands.py", "openings.py")
LOG_CALLS = {"debug", "info", "warning", "error", "exception"}
JARGON = re.compile(r"\b(cutoffs?|candidates?|snapshots?)\b", re.IGNORECASE)
EXAMPLE_DATE = re.compile(r"\b\d{4}-\d\d-(\d\d)\b")
SPEC_KEY = re.compile(r"\([\w.]+\)")
IDENTIFIER = re.compile(r"^[\w.:%{}\-]+$")


def _skipped(tree):
    """Nodes whose strings aren't shown to organizers: docstrings and the arguments of logging calls."""
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                skip.add(id(first.value))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in LOG_CALLS):
            for sub in ast.walk(node):
                skip.add(id(sub))
    return skip


def organizer_strings():
    for name in FILES:
        tree = ast.parse((BOT / name).read_text())
        skip = _skipped(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                yield name, node.lineno, node.value


def bad(text):
    if IDENTIFIER.match(text.strip() or "x"):
        return False
    plain = SPEC_KEY.sub("", text)
    if JARGON.search(plain):
        return True
    return any(int(day) <= 12 for day in EXAMPLE_DATE.findall(plain))


def test_organizer_text_has_no_jargon_or_ambiguous_dates():
    problems = [f"{path}:{line}: {text!r}" for path, line, text in organizer_strings() if bad(text)]
    assert problems == [], "\n".join(problems)
