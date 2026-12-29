"""Nothing in the server takes a path lock inside a block that holds one.

Two threads that each hold a path and wait for the other's can deadlock; that needs a nested
acquisition, so every caller takes all the paths it needs in ONE call (there is no runtime cycle
detector). This pins that for the direct case by reading the source: a `with` block on
`path_lock(...)` / `_merge_lock(...)` whose body again takes a path lock, or one `with` statement that
lists two of them (`with path_lock(a), path_lock(b):`), plain or async. A call into another function
that locks is not seen here; it was checked once by running the whole suite under a temporary
detector that raised on every nested acquisition (none occurred, the detector is not kept).
"""

import ast
import pathlib

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "pumice_server"
LOCKERS = {"path_lock", "_merge_lock"}


def _is_lock_call(node) -> bool:
    return isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) in LOCKERS


def _nested_in(block_body) -> list:
    return [n for stmt in block_body for n in ast.walk(stmt) if _is_lock_call(n)]


def test_no_path_lock_block_takes_another_path_lock():
    offenders = []
    for path in sorted(SRC.glob("*.py")):
        if path.name == "path_locks.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.With, ast.AsyncWith)):
                locking = [item for item in node.items if _is_lock_call(item.context_expr)]
                if locking:
                    offenders += [f"{path.name}:{n.lineno}" for n in _nested_in(node.body)]
                    offenders += [f"{path.name}:{item.context_expr.lineno}" for item in locking[1:]]
    assert offenders == []


def test_the_check_sees_two_locks_in_one_with_statement_and_async_blocks():
    for source in ("with path_lock(a), path_lock(b):\n    pass\n",
                   "async def f():\n    async with path_lock(a):\n        with path_lock(b):\n            pass\n"):
        found = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.With, ast.AsyncWith)):
                locking = [i for i in node.items if _is_lock_call(i.context_expr)]
                if locking:
                    found += _nested_in(node.body) + locking[1:]
        assert len(found) == 1, source


def test_the_detector_would_see_a_nested_block():
    tree = ast.parse("with path_lock(a):\n    with path_lock(b):\n        pass\n")
    outer = tree.body[0]
    assert len(_nested_in(outer.body)) == 1
