"""No publish view builds a path under the published folder by itself: it comes from publish_paths.

This is a tripwire for the five views and for a hand-joined `publish_meta/<owner>/<vault>`, not a proof:
it sees `os.path.join/abspath/realpath` calls that name `published` or `publish_meta` (or
`published_base`/`request.`), not a path built through a variable, `pathlib` or an f-string.

The views that take a client-supplied path (upload, remove, download and the public page route) get
their file from publish_paths.resolve() and the vault's folder from publish_paths.vault_base(). This
reads web.py and fails when one of them joins a path to the published folder on its own again -- the
way every earlier traversal and name-handling hole in them started.
"""

import ast
import pathlib

WEB = pathlib.Path(__file__).resolve().parent.parent / "src" / "pumice_server" / "web.py"
VIEWS = {"publish_list_view", "publish_upload_view", "publish_remove_view", "publish_download_view", "_render_publish_page"}


def _called_name(node):
    func = node.func
    parts = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return ".".join(reversed(parts))


def _strings(node):
    return {a.value for a in ast.walk(node) if isinstance(a, ast.Constant) and isinstance(a.value, str)}


def _offences(function):
    found = []
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and _called_name(node) in {"os.path.join", "os.path.abspath", "os.path.realpath"}:
            text = ast.unparse(node)
            if "published" in _strings(node) or "published_base" in text or "request." in text:
                found.append(f"{function.name}:{node.lineno}: {text}")
    return found


def test_the_publish_views_build_no_path_under_the_published_folder_themselves():
    tree = ast.parse(WEB.read_text(encoding="utf-8"))
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in VIEWS]
    assert {f.name for f in functions} == VIEWS
    offences = [o for f in functions for o in _offences(f)]
    assert offences == []


def test_the_checker_would_see_a_path_joined_by_hand():
    for source in ("os.path.abspath(os.path.join(published_base, path))", "os.path.join(data_dir, 'published', user, vault)"):
        function = ast.parse(f"def publish_upload_view(request):\n    return {source}\n").body[0]
        assert _offences(function), source


def _metadata_joins(tree):
    found = []
    for function in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        if function.name == "publish_meta_folder":
            continue
        for node in ast.walk(function):
            # (data_dir, "publish_meta") alone is the listing of every owner's folder (a directory walk); with an
            # owner and a vault after it, it is a folder built from request input
            if (isinstance(node, ast.Call) and _called_name(node) == "os.path.join"
                    and "publish_meta" in _strings(node) and len(node.args) > 2):
                found.append(f"{function.name}:{node.lineno}")
    return found


def test_the_metadata_folder_is_built_in_one_place():
    """data_dir/publish_meta/<owner>/<vault> is joined only by publish_meta_folder(), which refuses an
    owner or vault id that isn't a plain folder name."""
    assert _metadata_joins(ast.parse(WEB.read_text(encoding="utf-8"))) == []


def test_the_metadata_checker_would_see_a_hand_joined_folder():
    tree = ast.parse("def view(request):\n    return os.path.join(data_dir, 'publish_meta', owner, vault)\n")
    assert _metadata_joins(tree)
