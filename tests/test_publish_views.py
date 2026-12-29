"""TDD for web.py's Publish REST/render views (publish_upload_view, publish_view) -- no HTTP-level
test existed for either before this (see 19_permalink_지원.md, pumice repo, for why: adding
`permalink` frontmatter support touches both the upload path and the render/routing path, so this
is where regression coverage for the whole Publish feature's HTTP surface starts). Same style as
test_vault_share_views.py: call the view function directly with a minimal fake request exposing
exactly what these views read (.context/.headers/.body/.registry.settings/.matchdict/
.accept_language), rather than standing up a full WSGI app -- Pyramid's own routing/permission
enforcement (unchanged code) isn't re-verified here, only the view bodies' actual behavior against
a real repository and real filesystem (via tmp_path, since these views do direct file I/O)."""

import json
import os
import time

import pytest

from pumice_server import web
from pumice_server.repository import SqlAlchemyMetadataRepository


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


class FakeContext:
    def __init__(self, owner, vault_id):
        self.owner = owner
        self.vault_id = vault_id


class FakeAcceptLanguage:
    def best_match(self, locales, default_match=None):
        return default_match


class FakeRegistry:
    def __init__(self, settings):
        self.settings = settings


class FakeRequest:
    def __init__(self, repository, data_dir, owner=None, vault_id=None,
                 headers=None, body=b"", matchdict=None, scheme="https", host="example.com",
                 json_body=None, query_string="", domain=None, params=None, identity=None,
                 method="GET"):
        self.repository = repository
        self.context = FakeContext(owner, vault_id) if owner is not None else None
        self.headers = headers or {}
        self.body = body
        self.registry = FakeRegistry({"data_dir": str(data_dir)})
        self.matchdict = matchdict or {}
        self.accept_language = FakeAcceptLanguage()
        self.scheme = scheme
        self.host = host
        self.query_string = query_string
        self.domain = domain if domain is not None else host.split(":")[0]
        self.params = params or {}
        self.identity = identity
        self.method = method
        self._json_body = json_body if json_body is not None else {}

    @property
    def json_body(self):
        return self._json_body


def upload(repo, tmp_path, owner, vault_id, path, content: bytes, permalink=None, content_hash="h",
           description=None, image=None, aliases=None):
    headers = {"obs-path": path, "obs-hash": content_hash}
    if permalink is not None:
        headers["obs-permalink"] = permalink
    if description is not None:
        headers["obs-description"] = description
    if image is not None:
        headers["obs-image"] = image
    if aliases is not None:
        headers["obs-aliases"] = json.dumps(aliases)
    request = FakeRequest(repo, tmp_path, owner=owner, vault_id=vault_id, headers=headers, body=content)
    result = web.publish_upload_view(request)
    assert result == {"ok": True}


def _serialize_published_repository_calls(repo, monkeypatch):
    """The tests' in-memory SQLite connection isn't for several threads at once (production uses
    other databases): the repository calls of the publish upload run one at a time here, which
    leaves the file-level races under test untouched."""
    import threading
    one_at_a_time = threading.Lock()
    for method in ("add_published_file", "set_published_file_aliases", "get_published_file",
                   "get_published_paths_with_odd_spelling", "get_published_file_by_permalink",
                   "remove_published_file"):
        def serialized(*args, _real=getattr(repo, method), **kwargs):
            with one_at_a_time:
                return _real(*args, **kwargs)
        monkeypatch.setattr(repo, method, serialized)


def render(repo, tmp_path, username, vault_id, path):
    request = FakeRequest(repo, tmp_path, matchdict={"username": username, "vault_id": vault_id, "path": path})
    return web.publish_view(request)


# ─── publish_upload_view ────────────────────────────────────────────────────────────────────────

def test_upload_writes_the_file_and_records_it_without_a_permalink(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello", content_hash="hash-1")

    assert repo.get_published_files("alice", "vault1") == [
        {"path": "note.md", "hash": "hash-1", "permalink": None, "description": None, "image": None}
    ]
    assert (tmp_path / "published" / "alice" / "vault1" / "note.md").read_bytes() == b"# Hello"


def test_upload_with_a_permalink_header_stores_it(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello", permalink="p/slug")

    assert repo.get_published_file_by_permalink("alice", "vault1", "p/slug") == {"path": "note.md", "hash": "h"}


def test_upload_rejects_a_request_missing_required_headers(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", headers={}, body=b"x")

    response = web.publish_upload_view(request)

    assert response.status_code == 400


# ─── publish_view: permalink routing ────────────────────────────────────────────────────────────

def test_permalink_url_renders_the_note(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "notes/a.md", b"# A", permalink="pretty/a")

    result = render(repo, tmp_path, "alice", "vault1", "pretty/a")

    assert result["title"] == "a"
    assert "A" in result["content"]


def test_original_path_url_still_works_alongside_the_permalink(repo, tmp_path):
    # Real Obsidian never redirects or blocks the original path once a permalink is set -- both
    # URLs stay simultaneously valid (see 19_permalink_지원.md).
    upload(repo, tmp_path, "alice", "vault1", "notes/a.md", b"# A", permalink="pretty/a")

    result = render(repo, tmp_path, "alice", "vault1", "notes/a.md")

    assert "A" in result["content"]


def test_a_file_with_no_permalink_is_unaffected_by_another_files_permalink(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "notes/a.md", b"# A", permalink="pretty/a")
    upload(repo, tmp_path, "alice", "vault1", "notes/b.md", b"# B")

    result = render(repo, tmp_path, "alice", "vault1", "notes/b.md")

    assert "B" in result["content"]


def test_root_path_always_shows_the_file_list_even_if_a_permalink_is_empty_string(repo, tmp_path):
    # A permalink can only reach the DB as "" via something other than the normal client (the
    # client never sends obs-permalink for a falsy value) -- but the route must never let an
    # empty-string permalink hijack the root URL regardless of how it got there, matching real
    # Obsidian's own "root path never even checks the permalink map" behavior.
    repo.add_published_file("alice", "vault1", "notes/a.md", "h", permalink="")

    result = render(repo, tmp_path, "alice", "vault1", "")

    assert result["files"] is not None


def test_unknown_permalink_404s_the_same_as_an_unknown_path(repo, tmp_path):
    response = render(repo, tmp_path, "alice", "vault1", "no/such/permalink")

    assert response.status_code == 404


# ─── publish_view: permalink-aware wikilink rewriting ───────────────────────────────────────────

def test_wikilinks_to_a_permalinked_note_use_its_pretty_url(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "target.md", b"# Target", permalink="pretty/target")
    upload(repo, tmp_path, "alice", "vault1", "source.md", b"See [[target]] for more.")

    result = render(repo, tmp_path, "alice", "vault1", "source.md")

    assert '/publish/alice/vault1/pretty/target' in result["content"]
    assert '/publish/alice/vault1/target' not in result["content"]


def test_wikilinks_to_a_note_without_a_permalink_use_the_literal_path(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "target.md", b"# Target")
    upload(repo, tmp_path, "alice", "vault1", "source.md", b"See [[target]] for more.")

    result = render(repo, tmp_path, "alice", "vault1", "source.md")

    assert '/publish/alice/vault1/target' in result["content"]


# ─── publish_view: description/image social-preview meta tags (see 20_description_image_지원.md) ─

def test_explicit_description_is_used_as_is(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello\n\nSome body text.",
           description="A custom description.")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["description"] == "A custom description."


def test_description_is_auto_generated_from_content_when_not_set(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello\n\nJust a short note.")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert "Just a short note." in result["description"]
    assert "<" not in result["description"]  # HTML tags stripped out


def test_auto_generated_description_is_truncated_for_long_content(repo, tmp_path):
    long_body = "word " * 100  # far past the 200-char limit
    upload(repo, tmp_path, "alice", "vault1", "note.md", f"# Title\n\n{long_body}".encode())

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert len(result["description"]) <= 210
    assert result["description"].endswith("...")


def test_explicit_image_path_resolves_to_an_absolute_published_url(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello", image="Attachments/cover.png")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["image"] == "https://example.com/publish/alice/vault1/Attachments/cover.png"


def test_explicit_external_image_url_is_used_as_is(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello", image="https://cdn.example.com/cover.png")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["image"] == "https://cdn.example.com/cover.png"


def test_no_image_means_no_og_image(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["image"] is None


def test_root_file_list_page_has_no_description_or_image(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello", description="d", image="i.png")

    result = render(repo, tmp_path, "alice", "vault1", "")

    assert result["description"] is None
    assert result["image"] is None


# ─── publish_view: aliases-based old-URL redirect (see 22_aliases_리다이렉트_및_파비콘_자동감지.md) ─

def test_visiting_an_old_url_registered_as_an_alias_serves_the_current_note(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "Tutorials/How to make friends.md", b"# New home",
           aliases=["Guides/Making friends"])

    result = render(repo, tmp_path, "alice", "vault1", "Guides/Making friends")

    assert "New home" in result["content"]


def test_alias_lookup_is_case_insensitive(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "target.md", b"# Target", aliases=["Guides/Old Path"])

    result = render(repo, tmp_path, "alice", "vault1", "guides/old path")

    assert "Target" in result["content"]


def test_alias_is_only_consulted_after_permalink_and_literal_path_both_miss(repo, tmp_path):
    # A literal file genuinely living at this path must win over some other file's alias
    # claiming the same string -- aliases are the last-resort fallback, not a first check.
    upload(repo, tmp_path, "alice", "vault1", "real.md", b"# Real")
    upload(repo, tmp_path, "alice", "vault1", "other.md", b"# Other", aliases=["real.md"])

    result = render(repo, tmp_path, "alice", "vault1", "real.md")

    assert "Real" in result["content"]
    assert "Other" not in result["content"]


def test_republishing_without_the_alias_stops_the_redirect(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "target.md", b"# Target", aliases=["old/path"])
    upload(repo, tmp_path, "alice", "vault1", "target.md", b"# Target")  # re-published, no aliases

    response = render(repo, tmp_path, "alice", "vault1", "old/path")

    assert response.status_code == 404


def test_removing_a_published_file_also_removes_its_aliases(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "target.md", b"# Target", aliases=["old/path"])
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                           json_body={"path": "target.md"})
    result = web.publish_remove_view(request)
    assert result == {"ok": True}

    response = render(repo, tmp_path, "alice", "vault1", "old/path")

    assert response.status_code == 404


def test_unmatched_alias_still_404s(repo, tmp_path):
    response = render(repo, tmp_path, "alice", "vault1", "no/such/alias")

    assert response.status_code == 404


# ─── publish_view: favicon auto-detection (see 22_aliases_리다이렉트_및_파비콘_자동감지.md) ────

def test_favicon_ico_produces_a_plain_icon_link(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "favicon.ico", b"fake-ico-bytes")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["favicons"] == [{"href": "/publish/alice/vault1/favicon.ico", "sizes": None}]


def test_sized_favicon_png_produces_a_sizes_attribute(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "favicon-32x32.png", b"fake-png-bytes")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["favicons"] == [{"href": "/publish/alice/vault1/favicon-32x32.png", "sizes": "32x32"}]


def test_favicon_without_the_x_dimension_still_gets_a_square_sizes_attribute(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "favicon-32.png", b"fake-png-bytes")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["favicons"] == [{"href": "/publish/alice/vault1/favicon-32.png", "sizes": "32x32"}]


def test_multiple_favicon_sizes_all_produce_links(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "favicon-32x32.png", b"a")
    upload(repo, tmp_path, "alice", "vault1", "favicon-192x192.png", b"b")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    sizes = {icon["sizes"] for icon in result["favicons"]}
    assert sizes == {"32x32", "192x192"}


def test_no_favicon_files_means_an_empty_list(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["favicons"] == []


def test_an_unrelated_png_is_not_mistaken_for_a_favicon(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "Attachments/cover.png", b"a")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["favicons"] == []


def test_root_file_list_page_also_gets_favicon_links(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "favicon.ico", b"a")

    result = render(repo, tmp_path, "alice", "vault1", "")

    assert result["favicons"] == [{"href": "/publish/alice/vault1/favicon.ico", "sizes": None}]


# ─── publish_view: publish.css/publish.js static assets (see 23_사이트_커스터마이징_정적_에셋.md) ─

def test_published_publish_css_is_linked(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "publish.css", b"body{color:red}")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["publish_css_href"] == "/publish/alice/vault1/publish.css"


def test_no_published_publish_css_means_no_link(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["publish_css_href"] is None


def test_a_publish_css_outside_the_vault_root_is_not_linked(repo, tmp_path):
    # Real Obsidian requires publish.css to be in the vault root (see Customize your site.md).
    upload(repo, tmp_path, "alice", "vault1", "Attachments/publish.css", b"body{color:red}")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["publish_css_href"] is None


def test_published_publish_js_is_never_linked_without_a_real_custom_domain(repo, tmp_path):
    # Real Obsidian only loads publish.js on a custom domain (untrusted JS on the shared
    # publish.obsidian.md origin would be a real security hole) -- pumice-server has no genuine
    # per-vault origin isolation yet (publish_customurl_view is a stub), so this must stay
    # inert rather than executing arbitrary uploaded JS on the shared origin.
    upload(repo, tmp_path, "alice", "vault1", "publish.js", b"alert(1)")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["publish_js_href"] is None


def test_root_file_list_page_also_gets_publish_css_link(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "publish.css", b"body{color:red}")

    result = render(repo, tmp_path, "alice", "vault1", "")

    assert result["publish_css_href"] == "/publish/alice/vault1/publish.css"


# ─── publish_view: first-batch site options (see 25_사이트_옵션_1차_구현.md) ────────────────

def save_options(repo, tmp_path, owner, vault_id, options):
    request = FakeRequest(repo, tmp_path, owner=owner, vault_id=vault_id, json_body={"options": options})
    result = web.publish_options_view(request)
    assert "error" not in result
    return result


def test_site_name_defaults_to_the_vault_id(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["site_name"] == "vault1"


def test_site_name_override_is_used_instead(repo, tmp_path):
    save_options(repo, tmp_path, "alice", "vault1", {"siteName": "My Cool Site"})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["site_name"] == "My Cool Site"


def test_logo_path_resolves_to_a_published_url(repo, tmp_path):
    save_options(repo, tmp_path, "alice", "vault1", {"logo": "Attachments/logo.png"})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["logo_href"] == "https://example.com/publish/alice/vault1/Attachments/logo.png"


def test_no_logo_set_means_no_logo_href(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["logo_href"] is None


def test_noindex_defaults_to_false(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["noindex"] is False


def test_noindex_can_be_enabled(repo, tmp_path):
    save_options(repo, tmp_path, "alice", "vault1", {"noindex": True})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["noindex"] is True


def test_hide_title_defaults_to_false(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["hide_title"] is False


def test_hide_title_can_be_enabled(repo, tmp_path):
    save_options(repo, tmp_path, "alice", "vault1", {"hideTitle": True})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["hide_title"] is True


def test_readable_line_length_defaults_to_true(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["readable_line_length"] is True


def test_readable_line_length_can_be_disabled(repo, tmp_path):
    save_options(repo, tmp_path, "alice", "vault1", {"readableLineLength": False})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["readable_line_length"] is False


def test_strict_line_breaks_off_by_default_collapses_single_newlines(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"line one\nline two")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert "<br" not in result["content"]


def test_strict_line_breaks_enabled_turns_single_newlines_into_br(repo, tmp_path):
    save_options(repo, tmp_path, "alice", "vault1", {"strictLineBreaks": True})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"line one\nline two")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert "<br" in result["content"]


def test_google_analytics_is_stored_but_never_rendered(repo, tmp_path):
    # Real Obsidian only activates analytics on a custom domain (same reasoning as publish.js) --
    # pumice-server has no such isolation yet, so this stays inert (see 25_사이트_옵션_1차_구현.md).
    save_options(repo, tmp_path, "alice", "vault1", {"googleAnalytics": "G-ABC123"})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert "G-ABC123" not in result["content"]
    assert "google_analytics_id" not in result or not result.get("google_analytics_id")


def test_index_file_is_served_at_the_root_when_set_and_published(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "Home.md", b"# Welcome home")
    save_options(repo, tmp_path, "alice", "vault1", {"indexFile": "Home.md"})

    result = render(repo, tmp_path, "alice", "vault1", "")

    assert result["files"] is None
    assert "Welcome home" in result["content"]


def test_index_file_falls_back_to_the_file_list_when_not_published(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")
    save_options(repo, tmp_path, "alice", "vault1", {"indexFile": "Missing.md"})

    result = render(repo, tmp_path, "alice", "vault1", "")

    assert result["files"] is not None


def test_no_index_file_set_shows_the_file_list_as_before(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "")

    assert result["files"] is not None


# ─── custom domains (see 26_커스텀_도메인_지원.md) ──────────────────────────────────────────────

def test_no_custom_domain_still_hides_publish_js_and_google_analytics(repo, tmp_path):
    # Regression guard for the previously-hardcoded _CUSTOM_DOMAINS_SUPPORTED flag.
    save_options(repo, tmp_path, "alice", "vault1", {"googleAnalytics": "G-ABC123"})
    upload(repo, tmp_path, "alice", "vault1", "publish.js", b"alert(1)")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["publish_js_href"] is None
    assert result["google_analytics"] is None


def test_custom_domain_configured_renders_publish_js_and_google_analytics(repo, tmp_path):
    repo.set_custom_domain("alice", "vault1", "notes.example.com")
    save_options(repo, tmp_path, "alice", "vault1", {"googleAnalytics": "G-ABC123"})
    upload(repo, tmp_path, "alice", "vault1", "publish.js", b"alert(1)")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["publish_js_href"] == "https://notes.example.com/publish.js"
    assert result["google_analytics"] == "G-ABC123"


def test_this_applies_even_when_visited_via_the_old_publish_path_url(repo, tmp_path):
    # Core design decision: is_custom_domain reflects the vault's own configuration, not which
    # route this particular request came in through (matches real Obsidian's isCustomDomain()).
    repo.set_custom_domain("alice", "vault1", "notes.example.com", redirect=False)
    upload(repo, tmp_path, "alice", "vault1", "publish.js", b"alert(1)")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["publish_js_href"] is not None


def test_hrefs_use_the_custom_domain_root_when_configured(repo, tmp_path):
    repo.set_custom_domain("alice", "vault1", "notes.example.com")
    upload(repo, tmp_path, "alice", "vault1", "favicon.ico", b"a")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["favicons"] == [{"href": "https://notes.example.com/favicon.ico", "sizes": None}]
    assert result["url_prefix"] == "https://notes.example.com/"


def test_wikilinks_use_the_custom_domain_root_when_configured(repo, tmp_path):
    repo.set_custom_domain("alice", "vault1", "notes.example.com")
    upload(repo, tmp_path, "alice", "vault1", "target.md", b"# Target")
    upload(repo, tmp_path, "alice", "vault1", "source.md", b"See [[target]] for more.")

    result = render(repo, tmp_path, "alice", "vault1", "source.md")

    assert 'https://notes.example.com/target' in result["content"]


def test_og_image_uses_the_custom_domain_origin_not_the_request_host(repo, tmp_path):
    # Regression test: the request may still arrive via the old /publish/{user}/{vault}/ path
    # (request.host is this server's own host there), but the vault's canonical origin is the
    # custom domain -- og:image must reflect that, not request.host.
    repo.set_custom_domain("alice", "vault1", "notes.example.com")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello", image="Attachments/cover.png")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["image"] == "https://notes.example.com/Attachments/cover.png"


def test_visiting_the_old_url_redirects_when_the_toggle_is_on(repo, tmp_path):
    repo.set_custom_domain("alice", "vault1", "notes.example.com", redirect=True)
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    response = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert response.status_code == 301
    assert response.location == "https://notes.example.com/note.md"


def test_visiting_the_old_url_does_not_redirect_when_the_toggle_is_off(repo, tmp_path):
    repo.set_custom_domain("alice", "vault1", "notes.example.com", redirect=False)
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert "Hello" in result["content"]


def test_custom_domain_view_resolves_the_owner_from_the_hostname_and_does_not_redirect(repo, tmp_path):
    repo.set_custom_domain("alice", "vault1", "notes.example.com", redirect=True)
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    request = FakeRequest(repo, tmp_path, matchdict={"path": "note.md"}, domain="notes.example.com")
    result = web.custom_domain_view(request)

    assert "Hello" in result["content"]


def test_custom_domain_view_404s_for_a_domain_that_was_just_released(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, matchdict={"path": ""}, domain="nowhere.example.com")

    response = web.custom_domain_view(request)

    assert response.status_code == 404


# ─── reverse-proxy custom domain (별도 대형 기능, 35_실제_아키텍처_전환_리버스_프록시_커스텀_도메인.md) ──

def test_parse_custom_domain_url_param_splits_hostname_and_path():
    assert web._parse_custom_domain_url_param("mysite.com/note.md") == ("mysite.com", "note.md")


def test_parse_custom_domain_url_param_with_no_path():
    assert web._parse_custom_domain_url_param("mysite.com") == ("mysite.com", "")


def test_parse_custom_domain_url_param_lowercases_and_strips_whitespace():
    assert web._parse_custom_domain_url_param("  MySite.COM/Note.md  ") == ("mysite.com", "Note.md")


def test_resolve_custom_domain_hostname_prefers_the_x_header_over_request_host(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, domain="proxy-internal.example.com",
                           headers={"x-obsidian-custom-domain": "mysite.com/sub"})

    assert web._resolve_custom_domain_hostname(request) == "mysite.com"


def test_resolve_custom_domain_hostname_falls_back_to_request_domain_without_the_header(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, domain="notes.example.com")

    assert web._resolve_custom_domain_hostname(request) == "notes.example.com"


def test_custom_domain_view_resolves_via_the_x_header_when_the_host_was_rewritten_by_a_proxy(repo, tmp_path):
    repo.set_custom_domain("alice", "vault1", "notes.example.com", redirect=False)
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    request = FakeRequest(repo, tmp_path, matchdict={"path": "note.md"}, domain="proxy-internal.example.com",
                           headers={"x-obsidian-custom-domain": "notes.example.com"})
    result = web.custom_domain_view(request)

    assert "Hello" in result["content"]


def test_publish_serve_proxy_view_resolves_the_owner_and_note_path_from_the_url_param(repo, tmp_path):
    repo.set_custom_domain("alice", "vault1", "notes.example.com", redirect=False)
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    request = FakeRequest(repo, tmp_path, params={"url": "notes.example.com/note.md"})
    result = web.publish_serve_proxy_view(request)

    assert "Hello" in result["content"]


def test_publish_serve_proxy_view_root_path_serves_the_file_listing(repo, tmp_path):
    repo.set_custom_domain("alice", "vault1", "notes.example.com", redirect=False)
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Hello")

    request = FakeRequest(repo, tmp_path, params={"url": "notes.example.com"})
    result = web.publish_serve_proxy_view(request)

    assert result["files"] == ["note.md"]


def test_publish_serve_proxy_view_404s_for_an_unregistered_domain(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, params={"url": "nowhere.example.com/note.md"})

    response = web.publish_serve_proxy_view(request)

    assert response.status_code == 404


# ─── metadata cache (28_실제_아키텍처_전환_Phase1_노트본문.md) ──────────────────────────────────

def test_upload_records_a_metadata_cache_entry_for_a_markdown_file(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n\n[[Other]]\n")

    cache = web.load_publish_meta(str(tmp_path), "alice", "vault1", "metadata_cache.json")
    assert cache["note.md"]["headings"] == [
        {"heading": "Title", "level": 1, "pos": [0, 0, 0, 0, 7, 7]}
    ]
    assert [l["link"] for l in cache["note.md"]["links"]] == ["Other"]


def test_upload_records_a_null_entry_for_a_non_markdown_file(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "image.png", b"\x89PNG")

    cache = web.load_publish_meta(str(tmp_path), "alice", "vault1", "metadata_cache.json")
    assert cache["image.png"] is None


def test_reuploading_a_file_recomputes_its_metadata_cache_entry(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# First\n")
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Second\n")

    cache = web.load_publish_meta(str(tmp_path), "alice", "vault1", "metadata_cache.json")
    assert cache["note.md"]["headings"][0]["heading"] == "Second"


def test_removing_a_file_deletes_its_metadata_cache_entry(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": "note.md"})
    result = web.publish_remove_view(request)
    assert result == {"ok": True}

    cache = web.load_publish_meta(str(tmp_path), "alice", "vault1", "metadata_cache.json")
    assert "note.md" not in cache


def test_render_cache_json_reserved_path_returns_the_metadata_cache(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    response = render(repo, tmp_path, "alice", "vault1", "_cache.json")

    assert response.content_type == "application/json"
    assert json.loads(response.body)["note.md"]["headings"][0]["heading"] == "Title"


def test_render_cache_json_merges_in_permalinks_from_the_db(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n", permalink="/pretty/")

    response = render(repo, tmp_path, "alice", "vault1", "_cache.json")

    assert json.loads(response.body)["note.md"]["permalink"] == "/pretty/"


def test_render_raw_reserved_path_returns_raw_markdown(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n\n[[Wikilink]]\n")

    response = render(repo, tmp_path, "alice", "vault1", "_raw/note.md")

    assert response.content_type == "text/markdown"
    assert response.body == b"# Title\n\n[[Wikilink]]\n"


def test_render_raw_reserved_path_404s_for_a_missing_file(repo, tmp_path):
    response = render(repo, tmp_path, "alice", "vault1", "_raw/missing.md")

    assert response.status_code == 404


def test_render_raw_reserved_path_blocks_path_traversal(repo, tmp_path):
    response = render(repo, tmp_path, "alice", "vault1", "_raw/../../etc/passwd")

    assert response.status_code == 404


def test_note_without_enabled_plugins_is_client_rendered(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n\nHello.\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["client_rendered"] is True
    assert result["path"] == "note.md"
    assert json.loads(result["preload_json"]) == {
        "url_prefix": "/publish/alice/vault1/", "path": "note.md", "sliding_window_mode": False,
    }
    # description auto-generation still relies on server-side html_content -- unaffected.
    assert result["description"] == "Title Hello."


def test_note_with_an_enabled_plugin_stays_server_rendered(repo, tmp_path):
    repo.enable_plugin("alice", "vault1", "immich", 1000)
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n\nHello.\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["client_rendered"] is False
    assert result["preload_json"] is None
    assert "Hello" in result["content"]


# ─── search (28_실제_아키텍처_전환_Phase1_노트본문.md's Phase 3 follow-up; moved server-side in
# 38_실제_아키텍처_전환_검색_그래프_실제화.md after reading real Obsidian's app.js) ───────────────

def test_upload_records_search_text_in_the_metadata_cache(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n\nFind this phrase here.\n")

    cache = web.load_publish_meta(str(tmp_path), "alice", "vault1", "metadata_cache.json")
    assert "Find this phrase here." in cache["note.md"]["searchText"]


def test_render_cache_json_no_longer_includes_search_text(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n\nFind this phrase here.\n")

    response = render(repo, tmp_path, "alice", "vault1", "_cache.json")

    assert "searchText" not in json.loads(response.body)["note.md"]


def test_extract_snippet_windows_around_the_first_match():
    text = "a" * 60 + "needle" + "b" * 60
    snippet = web._extract_snippet(text, "needle", context_chars=10)

    assert snippet == "..." + "a" * 10 + "needle" + "b" * 10 + "..."


def test_extract_snippet_omits_ellipsis_when_the_window_reaches_the_edges():
    snippet = web._extract_snippet("short text with needle here", "needle", context_chars=40)

    assert snippet == "short text with needle here"


def test_extract_snippet_falls_back_to_the_start_when_the_query_is_not_found():
    snippet = web._extract_snippet("no match in here at all", "xyz", context_chars=5)

    assert snippet == "no match i"


def test_search_note_bodies_matches_case_insensitively_and_ranks_by_occurrence_count():
    cache = {
        "one.md": {"searchText": "the quick fox"},
        "two.md": {"searchText": "FOX fox fox everywhere"},
        "three.md": {"searchText": "no match here"},
    }

    results = web._search_note_bodies(cache, "fox")

    assert [r["path"] for r in results] == ["two.md", "one.md"]
    assert results[0]["snippet"]


def test_search_note_bodies_skips_non_markdown_and_null_entries():
    cache = {"image.png": {"searchText": "fox"}, "gone.md": None, "note.md": {"searchText": "fox"}}

    results = web._search_note_bodies(cache, "fox")

    assert [r["path"] for r in results] == ["note.md"]


def test_search_note_bodies_returns_nothing_for_an_empty_query():
    assert web._search_note_bodies({"note.md": {"searchText": "fox"}}, "   ") == []


def test_search_note_bodies_caps_results_at_the_limit():
    cache = {f"note{i}.md": {"searchText": "fox"} for i in range(5)}

    results = web._search_note_bodies(cache, "fox", limit=3)

    assert len(results) == 3


def render_search(repo, tmp_path, username, vault_id, query, method="POST"):
    request = FakeRequest(
        repo, tmp_path, matchdict={"username": username, "vault_id": vault_id, "path": "_search"},
        json_body={"query": query}, method=method,
    )
    return web.publish_view(request)


def test_render_search_reserved_path_matches_note_bodies(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n\nFind this phrase here.\n")

    response = render_search(repo, tmp_path, "alice", "vault1", "phrase")

    results = json.loads(response.body)["results"]
    assert results[0]["path"] == "note.md"
    assert "phrase" in results[0]["snippet"]


def test_render_search_reserved_path_requires_post(repo, tmp_path):
    response = render_search(repo, tmp_path, "alice", "vault1", "phrase", method="GET")

    assert response.status_code == 405


def test_render_search_reserved_path_empty_query_returns_empty_results(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n\nHello.\n")

    response = render_search(repo, tmp_path, "alice", "vault1", "")

    assert json.loads(response.body)["results"] == []


def test_show_search_defaults_to_true(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["show_search"] is True


def test_show_search_reflects_a_saved_false_value(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "options.json", {"showSearch": False})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["show_search"] is False


def test_root_file_listing_page_still_gets_a_preload_script_for_search(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    result = render(repo, tmp_path, "alice", "vault1", "")

    assert result["files"] is not None
    assert json.loads(result["preload_json"]) == {"url_prefix": "/publish/alice/vault1/", "path": None}


# ─── navigation sidebar + sliding window (28_실제_아키텍처_전환_Phase1_노트본문.md's Phase 5) ────

def test_navigation_tree_groups_nested_files_under_their_top_level_folder(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "Home.md", b"# Home\n")
    upload(repo, tmp_path, "alice", "vault1", "Notes/A.md", b"# A\n")
    upload(repo, tmp_path, "alice", "vault1", "Notes/B.md", b"# B\n")

    result = render(repo, tmp_path, "alice", "vault1", "Home.md")

    tree = {entry["display"]: entry for entry in result["navigation_tree"]}
    assert tree["Home"]["type"] == "file"
    assert tree["Home"]["href"] == "/publish/alice/vault1/Home.md"
    assert tree["Notes"]["type"] == "folder"
    assert sorted(c["display"] for c in tree["Notes"]["children"]) == ["A", "B"]


def test_navigation_tree_respects_ordering_and_hidden_items(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "A.md", b"# A\n")
    upload(repo, tmp_path, "alice", "vault1", "B.md", b"# B\n")
    upload(repo, tmp_path, "alice", "vault1", "C.md", b"# C\n")
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "options.json", {
        "navigationOrdering": ["C.md", "A.md"], "navigationHiddenItems": ["B.md"],
    })

    result = render(repo, tmp_path, "alice", "vault1", "A.md")

    assert [e["display"] for e in result["navigation_tree"]] == ["C", "A"]


def test_show_navigation_and_show_search_default_to_expected_values(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["show_navigation"] is False
    assert result["show_search"] is True


def test_note_preload_json_carries_sliding_window_mode(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "options.json", {"slidingWindowMode": True})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert json.loads(result["preload_json"])["sliding_window_mode"] is True


# ─── theme switching (별도 대형 기능, 33_실제_아키텍처_전환_테마_전환.md) ────────────────────────

def test_theme_defaults_to_dark_preserving_the_existing_look(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["theme_attr"] == "dark"
    assert result["show_theme_toggle"] is False


def test_theme_attr_reflects_a_saved_light_default(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "options.json", {"defaultTheme": "light"})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["theme_attr"] == "light"


def test_theme_attr_is_none_for_system_so_the_page_defers_to_prefers_color_scheme(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "options.json", {"defaultTheme": "system"})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["theme_attr"] is None


def test_show_theme_toggle_reflects_a_saved_true_value(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "options.json", {"showThemeToggle": True})
    upload(repo, tmp_path, "alice", "vault1", "note.md", b"# Title\n")

    result = render(repo, tmp_path, "alice", "vault1", "note.md")

    assert result["show_theme_toggle"] is True


# ─── Site collaboration (별도 대형 기능, 36_실제_아키텍처_전환_Site_collaboration.md) ───────────

def test_extract_target_owner_from_params():
    request = FakeRequest(None, "/tmp", params={"owner": "alice"})
    assert web._extract_target_owner(request) == "alice"


def test_extract_target_owner_from_header():
    request = FakeRequest(None, "/tmp", headers={"obs-owner": "alice"})
    assert web._extract_target_owner(request) == "alice"


def test_extract_target_owner_from_json_body():
    request = FakeRequest(None, "/tmp", body=b"{}", json_body={"owner": "alice"})
    assert web._extract_target_owner(request) == "alice"


def test_extract_target_owner_absent_returns_none():
    request = FakeRequest(None, "/tmp")
    assert web._extract_target_owner(request) is None


def test_is_accepted_publish_collaborator_true_when_accepted_and_username_matches(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [
        {"uid": "u1", "email": "bob@example.com", "accepted": True, "accepted_by_username": "bob"},
    ])
    request = FakeRequest(repo, tmp_path)

    assert web._is_accepted_publish_collaborator(request, "alice", "vault1", "bob") is True


def test_is_accepted_publish_collaborator_false_when_not_accepted(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [
        {"uid": "u1", "email": "bob@example.com", "accepted": False},
    ])
    request = FakeRequest(repo, tmp_path)

    assert web._is_accepted_publish_collaborator(request, "alice", "vault1", "bob") is False


def test_is_accepted_publish_collaborator_false_for_a_different_username(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [
        {"uid": "u1", "email": "bob@example.com", "accepted": True, "accepted_by_username": "bob"},
    ])
    request = FakeRequest(repo, tmp_path)

    assert web._is_accepted_publish_collaborator(request, "alice", "vault1", "carol") is False


def test_is_accepted_publish_collaborator_false_with_no_shares_at_all(repo, tmp_path):
    request = FakeRequest(repo, tmp_path)
    assert web._is_accepted_publish_collaborator(request, "alice", "vault1", "bob") is False


# ─── VaultContext ACL (site collaboration) ──────────────────────────────────────────────────────

def test_vault_context_self_owned_grants_both_permissions(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, matchdict={"vault_id": "vault1"}, identity={"username": "alice"})

    context = web.VaultContext(request)

    assert context.owner == "alice"
    assert (web.Allow, "user:alice", "vault-access") in context.__acl__
    assert (web.Allow, "user:alice", "publish-access") in context.__acl__


def test_vault_context_unauthenticated_has_no_acl(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, matchdict={"vault_id": "vault1"}, identity=None)

    context = web.VaultContext(request)

    assert context.owner is None
    assert context.__acl__ == []


def test_vault_context_accepted_collaborator_gets_only_publish_access(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [
        {"uid": "u1", "email": "bob@example.com", "accepted": True, "accepted_by_username": "bob"},
    ])
    request = FakeRequest(repo, tmp_path, matchdict={"vault_id": "vault1"},
                           identity={"username": "bob"}, headers={"obs-owner": "alice"})

    context = web.VaultContext(request)

    assert context.owner == "alice"
    assert (web.Allow, "user:bob", "publish-access") in context.__acl__
    assert not any(entry[2] == "vault-access" for entry in context.__acl__)


def test_vault_context_unaccepted_target_owner_gets_empty_acl(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, matchdict={"vault_id": "vault1"},
                           identity={"username": "bob"}, headers={"obs-owner": "alice"})

    context = web.VaultContext(request)

    assert context.owner == "alice"
    assert context.__acl__ == []


def test_vault_context_target_owner_equal_to_self_behaves_as_self_owned(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, matchdict={"vault_id": "vault1"},
                           identity={"username": "alice"}, headers={"obs-owner": "alice"})

    context = web.VaultContext(request)

    assert context.owner == "alice"
    assert (web.Allow, "user:alice", "vault-access") in context.__acl__


# ─── publish_share_accept_view (site collaboration) ─────────────────────────────────────────────

def test_publish_share_accept_marks_accepted_and_records_username_on_email_match(repo, tmp_path):
    repo.create_user("bob", "hash", email="bob@example.com")
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [
        {"uid": "u1", "email": "bob@example.com", "accepted": False, "invite_code": "code123"},
    ])
    request = FakeRequest(repo, tmp_path, json_body={"code": "code123"}, identity={"username": "bob"})

    result = web.publish_share_accept_view(request)

    assert result == {"ok": True}
    shares = web.load_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [])
    assert shares[0]["accepted"] is True
    assert shares[0]["accepted_by_username"] == "bob"


def test_publish_share_accept_rejects_a_mismatched_email(repo, tmp_path):
    repo.create_user("carol", "hash", email="carol@example.com")
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [
        {"uid": "u1", "email": "bob@example.com", "accepted": False, "invite_code": "code123"},
    ])
    request = FakeRequest(repo, tmp_path, json_body={"code": "code123"}, identity={"username": "carol"})

    response = web.publish_share_accept_view(request)

    assert response.status_code == 403
    shares = web.load_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [])
    assert shares[0]["accepted"] is False


def test_publish_share_accept_404s_for_an_unknown_code(repo, tmp_path):
    repo.create_user("bob", "hash", email="bob@example.com")
    request = FakeRequest(repo, tmp_path, json_body={"code": "nope"}, identity={"username": "bob"})

    response = web.publish_share_accept_view(request)

    assert response.status_code == 404


# ─── publish_share_mine_view (site collaboration) ───────────────────────────────────────────────

def test_publish_share_mine_lists_accepted_sites_across_owners(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [
        {"uid": "u1", "email": "bob@example.com", "accepted": True, "accepted_by_username": "bob"},
    ])
    web.save_publish_meta(str(tmp_path), "carol", "vault2", "shares.json", [
        {"uid": "u2", "email": "bob@example.com", "accepted": True, "accepted_by_username": "bob"},
    ])
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "options.json", {"siteName": "Alice's Notes"})
    request = FakeRequest(repo, tmp_path, identity={"username": "bob"})

    result = web.publish_share_mine_view(request)

    sites = {(s["owner"], s["vault_id"]) for s in result["sites"]}
    assert sites == {("alice", "vault1"), ("carol", "vault2")}
    alice_site = next(s for s in result["sites"] if s["owner"] == "alice")
    assert alice_site["site_name"] == "Alice's Notes"


def test_publish_share_mine_excludes_pending_and_other_users_shares(repo, tmp_path):
    web.save_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", [
        {"uid": "u1", "email": "bob@example.com", "accepted": False},
        {"uid": "u2", "email": "carol@example.com", "accepted": True, "accepted_by_username": "carol"},
    ])
    request = FakeRequest(repo, tmp_path, identity={"username": "bob"})

    result = web.publish_share_mine_view(request)

    assert result["sites"] == []


# ─── a sibling vault whose folder name starts with this vault's name ─────────────────────────────

def _sibling_vault_note(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "mine.md", b"# Mine")
    upload(repo, tmp_path, "alice", "vault10", "theirs.md", b"# Theirs")
    return tmp_path / "published" / "alice" / "vault10" / "theirs.md"


def test_remove_never_deletes_a_file_of_a_sibling_vault_sharing_the_name_prefix(repo, tmp_path, monkeypatch):
    theirs = _sibling_vault_note(repo, tmp_path)
    cleaned = []
    monkeypatch.setattr(repo, "remove_published_file", lambda *a: cleaned.append(a))
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                          json_body={"path": "../vault10/theirs.md"})
    assert web.publish_remove_view(request) == {"ok": True}
    assert theirs.exists()
    # only this vault's own row under that exact string is cleared, never the sibling vault's
    assert cleaned == [("alice", "vault1", "../vault10/theirs.md")]


@pytest.mark.parametrize("path", [".", "a/.."])
def test_remove_touches_no_file_for_the_vaults_own_folder(repo, tmp_path, path):
    upload(repo, tmp_path, "alice", "vault1", "mine.md", b"# Mine")
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": path})
    assert web.publish_remove_view(request) == {"ok": True}
    assert (tmp_path / "published" / "alice" / "vault1" / "mine.md").exists()


def test_remove_clears_a_stale_row_stored_under_a_path_outside_the_vault(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "mine.md", b"# Mine")
    repo.add_published_file("alice", "vault1", "../vault10/x.md", "h")
    repo.set_published_file_aliases("alice", "vault1", "../vault10/x.md", ["old/x"])
    assert web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                               json_body={"path": "../vault10/x.md"})) == {"ok": True}
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["mine.md"]
    assert repo.get_published_file_by_alias("alice", "vault1", "old/x") is None


def test_upload_never_writes_into_a_sibling_vault_sharing_the_name_prefix(repo, tmp_path):
    theirs = _sibling_vault_note(repo, tmp_path)
    before = theirs.read_bytes()
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                          headers={"obs-path": "../vault10/theirs.md", "obs-hash": "h"}, body=b"# Overwritten")
    response = web.publish_upload_view(request)
    assert response.status_code == 400
    assert theirs.read_bytes() == before


@pytest.mark.parametrize("path", [".", "a/.."])
def test_upload_refuses_the_vaults_own_folder_as_a_file(repo, tmp_path, path):
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                          headers={"obs-path": path, "obs-hash": "h"}, body=b"x")
    response = web.publish_upload_view(request)
    assert response.status_code == 400
    assert not (tmp_path / "published" / "alice" / "vault1").is_file()


def test_render_never_serves_a_file_of_a_sibling_vault_sharing_the_name_prefix(repo, tmp_path):
    _sibling_vault_note(repo, tmp_path)
    response = render(repo, tmp_path, "alice", "vault1", "../vault10/theirs.md")
    assert not (isinstance(response, dict) and "Theirs" in response.get("content", ""))
    assert getattr(response, "status_code", 404) in (403, 404)


def _download(repo, tmp_path, vault_id, path):
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id=vault_id, json_body={"path": path})
    return web.publish_download_view(request)


def test_download_never_serves_a_file_of_a_sibling_vault_sharing_the_name_prefix(repo, tmp_path):
    _sibling_vault_note(repo, tmp_path)
    response = _download(repo, tmp_path, "vault1", "../vault10/theirs.md")
    assert response.status_code == 403
    assert b"Theirs" not in response.body


def test_raw_never_serves_a_file_of_a_sibling_vault_sharing_the_name_prefix(repo, tmp_path):
    _sibling_vault_note(repo, tmp_path)
    response = render(repo, tmp_path, "alice", "vault1", "_raw/../vault10/theirs.md")
    assert response.status_code == 404
    assert b"Theirs" not in response.body


def test_an_alias_pointing_into_a_sibling_vault_isnt_followed(repo, tmp_path):
    _sibling_vault_note(repo, tmp_path)
    repo.set_published_file_aliases("alice", "vault1", "../vault10/theirs.md", ["old/theirs"])
    response = render(repo, tmp_path, "alice", "vault1", "old/theirs")
    assert not (isinstance(response, dict) and "Theirs" in response.get("content", ""))
    assert getattr(response, "status_code", 404) == 404


def test_requests_naming_the_vaults_own_folder_get_an_invalid_path_error(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "mine.md", b"# Mine")
    response = web.publish_upload_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                   headers={"obs-path": ".", "obs-hash": "h"}, body=b"x"))
    assert response.status_code == 400
    assert json.loads(response.body)["error"] == "Invalid path"
    traversal = web.publish_upload_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                    headers={"obs-path": "../vault10/x.md", "obs-hash": "h"}, body=b"x"))
    assert json.loads(traversal.body)["error"] == "Path traversal detected"


def _folder_note(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "notes/a.md", b"# A")
    return tmp_path / "published" / "alice" / "vault1" / "notes"


def test_remove_of_a_folder_touches_no_file_but_clears_a_stale_row_stored_under_that_name(repo, tmp_path):
    folder = _folder_note(repo, tmp_path)
    repo.add_published_file("alice", "vault1", "notes", "h")  # "notes" was a file once
    assert web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                               json_body={"path": "notes"})) == {"ok": True}
    assert (folder / "a.md").exists()
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["notes/a.md"]


def test_download_raw_and_render_answer_404_for_a_folder(repo, tmp_path):
    _folder_note(repo, tmp_path)
    assert _download(repo, tmp_path, "vault1", "notes").status_code == 404
    assert render(repo, tmp_path, "alice", "vault1", "_raw/notes").status_code == 404
    assert render(repo, tmp_path, "alice", "vault1", "notes").status_code == 404


def test_a_page_that_cant_be_read_doesnt_echo_the_server_path(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "a.md", b"# A")
    real_open = open

    def fail_for_notes(file, mode="r", *a, **k):
        if str(file).endswith("a.md") and "r" in mode and "b" not in mode:
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", fail_for_notes)
    response = render(repo, tmp_path, "alice", "vault1", "a.md")
    assert response.status_code == 500
    assert str(tmp_path) not in response.text


def test_upload_to_an_existing_folder_or_through_an_existing_file_answers_400(repo, tmp_path):
    _folder_note(repo, tmp_path)
    upload(repo, tmp_path, "alice", "vault1", "a.md", b"# A")
    for target in ("notes", "a.md/b.md"):
        response = web.publish_upload_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                       headers={"obs-path": target, "obs-hash": "h"}, body=b"x"))
        assert response.status_code == 400, target
        assert str(tmp_path) not in response.text
    assert (tmp_path / "published" / "alice" / "vault1" / "a.md").read_bytes() == b"# A"


def test_download_and_render_answer_403_for_the_vaults_own_folder(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "mine.md", b"# Mine")
    assert _download(repo, tmp_path, "vault1", "a/..").status_code == 403
    assert render(repo, tmp_path, "alice", "vault1", "a/..").status_code == 403


def test_an_unknown_page_doesnt_reflect_the_requested_path(repo, tmp_path):
    response = render(repo, tmp_path, "alice", "vault1", "<img src=x onerror=alert(1)>")
    assert response.status_code == 404
    assert "<img" not in response.text


def test_failed_publish_requests_dont_echo_the_server_error(repo, tmp_path, monkeypatch):
    real_add = repo.add_published_file
    monkeypatch.setattr(repo, "add_published_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(f"disk {tmp_path} full")))
    up = web.publish_upload_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                             headers={"obs-path": "a.md", "obs-hash": "h"}, body=b"x"))
    monkeypatch.setattr(repo, "remove_published_file", lambda *a: (_ for _ in ()).throw(RuntimeError(f"disk {tmp_path} full")))
    rm = web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": "a.md"}))
    real_add("alice", "vault1", "a.md", "h")  # a published file, so that the download gets as far as the disk
    monkeypatch.setattr(web.os.path, "isfile", lambda p: (_ for _ in ()).throw(RuntimeError(f"disk {tmp_path} full")))
    dl = _download(repo, tmp_path, "vault1", "a.md")
    for response in (up, rm, dl):
        assert response.status_code == 500
        assert str(tmp_path) not in response.text


def test_upload_and_remove_use_one_spelling_for_a_file(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "x/../b.md", b"# B")
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["b.md"]
    upload(repo, tmp_path, "alice", "vault1", "./b.md", b"# B again")
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["b.md"]
    assert web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                               json_body={"path": "./b.md"})) == {"ok": True}
    assert repo.get_published_files("alice", "vault1") == []
    assert not (tmp_path / "published" / "alice" / "vault1" / "b.md").exists()


def test_remove_by_another_spelling_clears_a_row_stored_under_the_sent_one(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "b.md", b"# B")
    repo.add_published_file("alice", "vault1", "./b.md", "h")  # as an older upload would have stored it
    assert web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                               json_body={"path": "./b.md"})) == {"ok": True}
    assert repo.get_published_files("alice", "vault1") == []


def test_a_stray_file_where_the_vaults_folder_belongs_is_moved_aside_on_upload(repo, tmp_path):
    base = tmp_path / "published" / "alice" / "vault1"
    base.parent.mkdir(parents=True)
    base.write_bytes(b"left by the old '.' upload")
    upload(repo, tmp_path, "alice", "vault1", "a.md", b"# A")
    assert (base / "a.md").read_bytes() == b"# A"
    [aside] = [p for p in base.parent.iterdir() if p.name.startswith("vault1.not-a-folder-")]
    assert aside.read_bytes() == b"left by the old '.' upload"


def test_list_doesnt_echo_the_server_error(repo, tmp_path, monkeypatch):
    boom = lambda *a, **k: (_ for _ in ()).throw(RuntimeError(f"disk {tmp_path} full"))
    monkeypatch.setattr(repo, "get_published_files", boom)
    listing = web.publish_list_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1"))
    assert listing.status_code == 500 and str(tmp_path) not in listing.text


def test_list_reports_no_file_for_a_stale_row_outside_the_vault(repo, tmp_path):
    _sibling_vault_note(repo, tmp_path)
    repo.add_published_file("alice", "vault1", "../vault10/theirs.md", "h")
    listing = web.publish_list_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1"))
    [stale] = [f for f in listing["files"] if f["path"] == "../vault10/theirs.md"]
    assert (stale["size"], stale["mtime"], stale["ctime"]) == (0, 0, 0)


def test_remove_clears_every_stored_spelling_of_the_file(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "b.md", b"# B")
    repo.add_published_file("alice", "vault1", "./b.md", "h")
    repo.add_published_file("alice", "vault1", "x/../b.md", "h")
    repo.set_published_file_aliases("alice", "vault1", "x/../b.md", ["old/b"])
    web._ODD_SPELLING_FREE.pop(repo, None)  # the legacy rows were there before this server started
    assert web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                               json_body={"path": "b.md"})) == {"ok": True}
    assert repo.get_published_files("alice", "vault1") == []
    assert repo.get_published_file_by_alias("alice", "vault1", "old/b") is None


@pytest.mark.parametrize("body", [{"path": 5}, {"path": ["a.md"]}, {"path": "a\x00b.md"}])
def test_remove_and_download_answer_400_for_a_path_that_isnt_a_path(repo, tmp_path, body):
    rm = web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body=body))
    assert rm.status_code == 400
    assert _download(repo, tmp_path, "vault1", body["path"]).status_code == 400


def test_remove_and_download_answer_400_for_a_body_that_isnt_a_json_object(repo, tmp_path):
    class BadBody(FakeRequest):
        @property
        def json_body(self):
            raise ValueError("no JSON")

    assert web.publish_remove_view(BadBody(repo, tmp_path, owner="alice", vault_id="vault1")).status_code == 400
    assert web.publish_download_view(BadBody(repo, tmp_path, owner="alice", vault_id="vault1")).status_code == 400
    listy = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body=["a.md"])
    assert web.publish_remove_view(listy).status_code == 400


def test_upload_answers_400_for_a_path_with_a_nul(repo, tmp_path):
    response = web.publish_upload_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                   headers={"obs-path": "a%00b.md", "obs-hash": "h"}, body=b"x"))
    assert response.status_code == 400


def test_a_refused_remove_logs_the_path_without_letting_it_forge_log_lines(repo, tmp_path, caplog):
    with caplog.at_level("WARNING"):
        web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                            json_body={"path": "../x\n2026-12-29 ERROR forged"}))
    assert caplog.records and all("\n" not in r.getMessage() for r in caplog.records)


def test_an_upload_under_a_non_canonical_spelling_clears_the_other_spellings_an_older_upload_stored(repo, tmp_path):
    repo.add_published_file("alice", "vault1", "./b.md", "h")
    repo.add_published_file("alice", "vault1", "x/../b.md", "h")
    repo.set_published_file_aliases("alice", "vault1", "./b.md", ["old/b"])
    upload(repo, tmp_path, "alice", "vault1", "y/../b.md", b"# B")
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["b.md"]
    assert repo.get_published_file_by_alias("alice", "vault1", "old/b") is None


def test_odd_spellings_are_found_in_the_database_not_by_reading_every_row(repo):
    for p in ("a.md", "dir/b.md", "dir./c.md", "./d.md", "x/../e.md", "f//g.md", "/h.md", "i/", ".", "..", "j/..", "k/."):
        repo.add_published_file("alice", "vault1", p, "h")
    repo.add_published_file("alice", "vault2", "./other.md", "h")
    odd = set(repo.get_published_paths_with_odd_spelling("alice", "vault1"))
    assert {"./d.md", "x/../e.md", "f//g.md", "/h.md", "i/", ".", "..", "j/..", "k/."} <= odd
    assert not ({"a.md", "dir/b.md"} & odd)
    assert "./other.md" not in odd  # another vault's


def test_a_name_too_long_for_the_disk_answers_400(repo, tmp_path):
    response = web.publish_upload_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                   headers={"obs-path": "a" * 300 + ".md", "obs-hash": "h"}, body=b"x"))
    assert response.status_code == 400


def test_two_uploads_racing_to_move_a_stray_file_aside_both_keep_their_file(repo, tmp_path, monkeypatch):
    import threading
    import time as time_module
    base = tmp_path / "published" / "alice" / "vault1"
    base.parent.mkdir(parents=True)
    base.write_bytes(b"stray")
    real_replace, calls = web.os.replace, []

    def slow_first_move(src, dst):
        calls.append(src)
        if len(calls) == 1:
            time_module.sleep(0.4)  # a second upload arrives while the first is moving the file
        real_replace(src, dst)

    monkeypatch.setattr(web.os, "replace", slow_first_move)
    _serialize_published_repository_calls(repo, monkeypatch)
    threads = [threading.Thread(target=upload, args=(repo, tmp_path, "alice", "vault1", name, b"# " + name.encode()))
               for name in ("a.md", "b.md")]
    threads[0].start()
    time_module.sleep(0.15)
    threads[1].start()
    for t in threads:
        t.join(5)
    assert (base / "a.md").exists() and (base / "b.md").exists()
    assert len([p for p in base.parent.iterdir() if p.name.startswith("vault1.not-a-folder-")]) == 1


def test_a_path_in_a_log_line_cant_forge_another_line(repo, tmp_path, caplog):
    with caplog.at_level("INFO"):
        upload(repo, tmp_path, "alice", "vault1", "x.md%0A2026-12-29 INFO forged", b"# X")
        render(repo, tmp_path, "alice", "vault1", "x.md\n2026-12-29 INFO forged")
    assert caplog.records and all("\n" not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("body", [None, [], "slug"])
def test_the_public_site_lookup_answers_400_for_a_body_that_isnt_a_json_object(repo, tmp_path, body):
    request = FakeRequest(repo, tmp_path)
    request._json_body = body  # FakeRequest turns a None argument into {}
    response = web.publish_site_view(request)
    assert response.status_code == 400  # "Missing slug", not the 500 it used to be


def test_a_canonical_upload_asks_for_other_spellings_once_per_vault(repo, tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(repo, "get_published_paths_with_odd_spelling", lambda *a: asked.append(a) or [])
    web._ODD_SPELLING_FREE.pop(repo, None)
    upload(repo, tmp_path, "alice", "vault1", "b.md", b"# B")
    upload(repo, tmp_path, "alice", "vault1", "c.md", b"# C")
    assert len(asked) == 1


def test_a_lone_surrogate_path_answers_400(repo, tmp_path):
    assert web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                               json_body={"path": "\ud800"})).status_code == 400
    assert _download(repo, tmp_path, "vault1", "\ud800").status_code == 400


def test_the_slug_lookup_refuses_an_id_that_leaves_the_owners_folder(repo, tmp_path):
    secret = tmp_path / "publish_meta" / "bob" / "vault1"
    secret.mkdir(parents=True)
    (secret / "site.json").write_text(json.dumps({"slug": "bobs-secret"}))
    for ids in ("vault1", {"a": 1}):
        request = FakeRequest(repo, tmp_path, identity={"username": "alice"}, json_body={"ids": ids})
        assert web.publish_slugs_view(request).status_code == 400, ids
    # a bad entry is answered as itself with no lookup, and the others are still served
    mixed = web.publish_slugs_view(FakeRequest(repo, tmp_path, identity={"username": "alice"},
                                               json_body={"ids": ["../bob/vault1", "a/b", "..", "", 5, "vault1"]}))
    assert mixed == {"../bob/vault1": "../bob/vault1", "a/b": "a/b", "..": "..", "": "", "vault1": "vault1"}
    assert "bobs-secret" not in json.dumps(mixed)
    assert not (tmp_path / "publish_meta" / "bob" / "vault1" / "x").exists()
    ok = web.publish_slugs_view(FakeRequest(repo, tmp_path, identity={"username": "alice"}, json_body={"ids": ["vault1"]}))
    assert ok == {"vault1": "vault1"}


def test_a_page_request_with_a_nul_in_the_path_is_a_404_before_any_lookup(repo, tmp_path, monkeypatch):
    looked_up = []
    monkeypatch.setattr(repo, "get_published_file_by_permalink", lambda *a: looked_up.append(a))
    response = render(repo, tmp_path, "alice", "vault1", "a\x00b")
    assert response.status_code == 404 and looked_up == []


def test_a_stray_file_that_cant_be_moved_is_a_server_error_but_one_moved_by_another_process_is_not(repo, tmp_path, monkeypatch):
    base = tmp_path / "published" / "alice" / "vault1"
    base.parent.mkdir(parents=True)
    base.write_bytes(b"stray")
    real_replace = web.os.replace

    def other_process_got_there_first(src, dst):
        real_replace(src, dst)
        if "not-a-folder" in str(dst):  # only the move of the stray file
            raise FileNotFoundError(src)

    monkeypatch.setattr(web.os, "replace", other_process_got_there_first)
    upload(repo, tmp_path, "alice", "vault1", "a.md", b"# A")  # carries on
    assert (base / "a.md").exists()

    base2 = tmp_path / "published" / "alice" / "vault2"
    base2.write_bytes(b"stray")
    def read_only(src, dst):
        if "not-a-folder" in str(dst):
            raise PermissionError("read-only")
        return real_replace(src, dst)

    monkeypatch.setattr(web.os, "replace", read_only)
    response = web.publish_upload_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault2",
                                                   headers={"obs-path": "a.md", "obs-hash": "h"}, body=b"x"))
    assert response.status_code == 500


def test_the_list_shows_one_entry_per_file_under_its_canonical_spelling(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "b.md", b"# B")
    repo.add_published_file("alice", "vault1", "./b.md", "legacy")
    repo.add_published_file("alice", "vault1", "x/../c.md", "legacy-c")  # only a legacy row for c.md
    (tmp_path / "published" / "alice" / "vault1" / "c.md").write_bytes(b"# C")
    listing = web.publish_list_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1"))
    entries = {f["path"]: f for f in listing["files"]}
    assert sorted(entries) == ["b.md", "c.md"]
    assert entries["b.md"]["hash"] == "h"  # the canonical row wins, not the legacy one
    assert entries["c.md"]["hash"] == "legacy-c" and entries["c.md"]["size"] == 3


def test_a_refused_upload_leaves_no_empty_folders_behind(repo, tmp_path):
    response = web.publish_upload_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                   headers={"obs-path": "newdir/sub/" + "a" * 300 + ".md", "obs-hash": "h"}, body=b"x"))
    assert response.status_code == 400
    assert not (tmp_path / "published" / "alice" / "vault1" / "newdir").exists()


# ─── ids that aren't plain folder names ──────────────────────────────────────────────────────────

def _vault_context(repo, tmp_path, **kwargs):
    return web.VaultContext(FakeRequest(repo, tmp_path, identity={"username": "alice"}, **kwargs))


def test_a_vault_id_that_isnt_a_plain_folder_name_gets_no_permission(repo, tmp_path):
    for bad in ("../bob/vault1", "a/b", "..", "."):
        for source in ({"headers": {"obs-id": bad}}, {"params": {"vault_id": bad}}, {"matchdict": {"vault_id": bad}}):
            assert _vault_context(repo, tmp_path, **source).__acl__ == [], (bad, source)
    ok = _vault_context(repo, tmp_path, headers={"obs-id": "Obsidian Vault"})
    assert {perm for _, _, perm in ok.__acl__} == {"vault-access", "publish-access"}


def test_an_authenticated_publish_request_for_another_owners_folder_is_never_authorized(repo, tmp_path):
    _sibling_vault_note(repo, tmp_path)
    context = _vault_context(repo, tmp_path, headers={"obs-id": "../../alice/vault10"})
    assert context.__acl__ == []  # a 403 before any view body runs


def test_the_public_page_refuses_an_owner_or_vault_that_leaves_the_published_folder(repo, tmp_path):
    secret = tmp_path / "published" / "bob" / "secretvault"
    secret.mkdir(parents=True)
    (secret / "note.md").write_text("bob's secret")
    for owner, vault, path in (("alice", "..", "_raw/bob/secretvault/note.md"),
                               ("..", "..", "_raw/published/bob/secretvault/note.md"),
                               ("alice", "../bob", "_raw/secretvault/note.md"),
                               ("alice/..", "x", "_raw/y")):
        response = render(repo, tmp_path, owner, vault, path)
        assert response.status_code == 404, (owner, vault)
        assert b"secret" not in response.body


def test_the_slug_lookup_creates_no_folders_and_takes_a_limited_number_of_ids(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, identity={"username": "alice"}, json_body={"ids": ["never-published"]})
    assert web.publish_slugs_view(request) == {"never-published": "never-published"}
    assert not (tmp_path / "publish_meta").exists()
    many = FakeRequest(repo, tmp_path, identity={"username": "alice"},
                       json_body={"ids": [f"v{i}" for i in range(web.MAX_SLUG_LOOKUP_IDS + 1)]})
    assert web.publish_slugs_view(many).status_code == 400
    assert not (tmp_path / "publish_meta").exists()


def test_the_list_reports_no_file_for_a_row_that_is_now_a_folder(repo, tmp_path):
    folder = _folder_note(repo, tmp_path)
    repo.add_published_file("alice", "vault1", "notes", "h")
    listing = web.publish_list_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1"))
    [row] = [f for f in listing["files"] if f["path"] == "notes"]
    assert (row["size"], row["mtime"], row["ctime"]) == (0, 0, 0)
    assert folder.is_dir()


def test_an_upload_whose_new_folder_was_removed_by_a_concurrent_refusal_is_tried_again(repo, tmp_path, monkeypatch):
    real_makedirs, calls = web.os.makedirs, []

    def folder_taken_away_after_creation(path, *a, **k):
        real_makedirs(path, *a, **k)
        if str(path).endswith("vault1/new"):
            calls.append(path)
            if len(calls) == 1:
                web.os.rmdir(path)  # a refused upload's rollback removed it just now

    monkeypatch.setattr(web.os, "makedirs", folder_taken_away_after_creation)
    upload(repo, tmp_path, "alice", "vault1", "new/b.md", b"# B")
    assert (tmp_path / "published" / "alice" / "vault1" / "new" / "b.md").read_bytes() == b"# B"
    assert len(calls) == 2


def test_the_odd_spelling_lookup_is_part_of_every_repository():
    from pumice_server.repository import MetadataRepository
    assert "get_published_paths_with_odd_spelling" in MetadataRepository.__abstractmethods__


# ─── what the database can't store, checked before the file is written ───────────────────────────

def _upload_with(repo, tmp_path, path, **headers):
    return web.publish_upload_view(FakeRequest(
        repo, tmp_path, owner="alice", vault_id="vault1", body=b"# x",
        headers={"obs-path": path, "obs-hash": "h", **headers}))


def _is_400(response):
    return getattr(response, "status_code", 200) == 400


def test_an_upload_the_database_cant_store_is_refused_before_the_file_is_written(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repo, "max_path_chars", 500, raising=False)  # SQLite holds any length; the others don't
    base = tmp_path / "published" / "alice" / "vault1"
    too_long = "/".join(["d" * 40] * 20) + "/n.md"  # 800+ characters, every name within the disk's limit
    for path, extra in ((too_long, {}), ("ok.md", {"obs-permalink": "x" * 501}), ("ok.md", {"obs-permalink": "a\x00b"}),
                        ("ok.md", {"obs-image": "i" * 1001}), ("ok.md", {"obs-description": "a\x00b"})):
        assert _is_400(_upload_with(repo, tmp_path, path, **extra)), (path[:20], list(extra))
    assert not base.exists() or not [p for p in base.rglob("*") if p.is_file()]
    assert repo.get_published_files("alice", "vault1") == []


def test_a_row_that_cant_be_stored_leaves_no_file_behind(repo, tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("value too long")
    monkeypatch.setattr(repo, "add_published_file", refuse)
    assert getattr(_upload_with(repo, tmp_path, "new.md"), "status_code", 200) == 500
    assert not (tmp_path / "published" / "alice" / "vault1" / "new.md").exists()
    # an overwrite keeps the file that was already published
    published = tmp_path / "published" / "alice" / "vault1"
    published.mkdir(parents=True, exist_ok=True)
    (published / "old.md").write_text("kept")
    _upload_with(repo, tmp_path, "old.md")
    assert (published / "old.md").exists()


def test_a_path_with_a_trailing_space_is_refused_where_the_database_pads(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repo, "pads_trailing_spaces", True, raising=False)
    assert _is_400(_upload_with(repo, tmp_path, "b.md "))
    removed = web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                  json_body={"path": "b.md "}))
    assert _is_400(removed)
    monkeypatch.setattr(repo, "pads_trailing_spaces", False, raising=False)
    assert _upload_with(repo, tmp_path, "b.md ") == {"ok": True}


def test_ids_ending_in_a_space_get_no_permission_where_the_database_pads(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repo, "pads_key_spaces", True, raising=False)
    assert _vault_context(repo, tmp_path, headers={"obs-id": "vault1 "}).__acl__ == []
    assert render(repo, tmp_path, "alice ", "vault1", "x.md").status_code == 404
    assert _vault_context(repo, tmp_path, headers={"obs-id": "vault1"}).__acl__ != []


def test_a_collaborator_lookup_never_opens_files_outside_the_meta_folder(repo, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(web, "_is_accepted_publish_collaborator", lambda *a, **k: opened.append(a) or True)
    context = _vault_context(repo, tmp_path, headers={"obs-id": "y", "obs-owner": "../../x"})
    assert context.__acl__ == [] and opened == []


def test_a_name_too_long_for_any_disk_answers_400_on_remove_and_download(repo, tmp_path):
    name = "a" * 300 + ".md"
    removed = web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": name}))
    assert _is_400(removed)
    downloaded = web.publish_download_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": name}))
    assert _is_400(downloaded)


def test_another_spelling_of_the_same_file_is_not_reported_as_a_permalink_collision(repo, tmp_path, caplog):
    repo.add_published_file("alice", "vault1", "./b.md", "h", permalink="x")
    with caplog.at_level("WARNING"):
        _upload_with(repo, tmp_path, "a/../b.md", **{"obs-permalink": "x"})
    assert "permalink collision" not in caplog.text
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["b.md"]


def test_a_removal_asks_for_odd_spellings_only_while_a_vault_has_some(repo, tmp_path, monkeypatch):
    calls = []
    real = repo.get_published_paths_with_odd_spelling
    monkeypatch.setattr(repo, "get_published_paths_with_odd_spelling", lambda *a: calls.append(a) or real(*a))
    web._ODD_SPELLING_FREE.pop(repo, None)
    for name in ("one.md", "two.md", "three.md"):
        web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": name}))
    assert len(calls) == 1


# ─── eleventh round ──────────────────────────────────────────────────────────────────────────────

def test_an_alias_that_cant_be_stored_is_refused_before_the_file_is_written(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repo, "max_path_bytes", 1000, raising=False)
    published = tmp_path / "published" / "alice" / "vault1"
    for aliases in (["\ud800"], ["\u0130" * 600], ["a\x00b"]):  # "İ".lower() is two characters
        response = _upload_with(repo, tmp_path, "new.md", **{"obs-aliases": json.dumps(aliases)})
        assert _is_400(response), aliases
    assert not (published / "new.md").exists()


def test_a_hash_longer_than_its_column_is_refused_and_keeps_the_published_file(repo, tmp_path):
    published = tmp_path / "published" / "alice" / "vault1"
    published.mkdir(parents=True)
    (published / "old.md").write_text("kept")
    assert _is_400(_upload_with(repo, tmp_path, "old.md", **{"obs-hash": "h" * 65}))
    assert (published / "old.md").read_text() == "kept"


def test_a_row_that_cant_be_stored_leaves_no_new_folders_behind(repo, tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("value too long")
    monkeypatch.setattr(repo, "add_published_file", refuse)
    assert getattr(_upload_with(repo, tmp_path, "deep/new/dir/x.md"), "status_code", 200) == 500
    assert not (tmp_path / "published" / "alice" / "vault1" / "deep").exists()


def test_a_refused_upload_doesnt_move_a_stray_file_aside(repo, tmp_path):
    stray = tmp_path / "published" / "alice" / "vault1"
    stray.parent.mkdir(parents=True)
    stray.write_text("stray")
    assert _is_400(_upload_with(repo, tmp_path, "ok.md", **{"obs-permalink": "x" * 501}))
    assert stray.is_file()  # still where it was: nothing was published
    assert _upload_with(repo, tmp_path, "ok.md") == {"ok": True}
    assert stray.is_dir()


def test_a_request_without_a_vault_id_gets_no_permission_on_any_vault_route(repo, tmp_path):
    context = _vault_context(repo, tmp_path)
    assert context.vault_id == "" and context.__acl__ == []  # a 403: no folder under publish_meta/<owner> is written
    assert _vault_context(repo, tmp_path, headers={"obs-id": "../x"}).__acl__ == []


def test_a_remove_naming_no_file_is_refused_too_where_the_database_pads(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repo, "pads_trailing_spaces", True, raising=False)
    repo.add_published_file("alice", "vault1", "../x", "h")
    response = web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": "../x "}))
    assert _is_400(response)
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["../x"]


# ─── twelfth round ───────────────────────────────────────────────────────────────────────────────

def test_a_request_without_a_vault_id_publishes_nothing_in_the_owners_other_vaults(repo, tmp_path):
    other = tmp_path / "published" / "alice" / "other-vault"
    other.mkdir(parents=True)
    (other / "x.md").write_text("kept")
    uploaded = web.publish_upload_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="",
                                                   headers={"obs-path": "other-vault/y.md", "obs-hash": "h"}, body=b"y"))
    removed = web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="", json_body={"path": "other-vault/x.md"}))
    downloaded = web.publish_download_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="", json_body={"path": "other-vault/x.md"}))
    listed = web.publish_list_view(FakeRequest(repo, tmp_path, owner="alice", vault_id=""))
    assert [r.status_code for r in (uploaded, removed, downloaded, listed)] == [400, 400, 400, 400]
    assert (other / "x.md").read_text() == "kept" and not (other / "y.md").exists()
    assert repo.get_published_files("alice", "") == []


def test_a_write_that_fails_midway_leaves_no_partial_file_and_keeps_the_old_one(repo, tmp_path, monkeypatch):
    published = tmp_path / "published" / "alice" / "vault1"
    published.mkdir(parents=True)
    (published / "old.md").write_text("kept")
    real_open = open

    def disk_full(path, mode="r", *a, **k):
        handle = real_open(path, mode, *a, **k)
        if "wb" in mode and ".upload-" in str(path):
            handle.write(b"par")
            handle.close()
            raise OSError(28, "No space left on device")
        return handle

    monkeypatch.setattr("builtins.open", disk_full)
    for name in ("old.md", "new/a.md"):
        assert getattr(_upload_with(repo, tmp_path, name), "status_code", 200) == 500
    monkeypatch.undo()
    assert (published / "old.md").read_text() == "kept"
    assert not (published / "new").exists()
    assert [p.name for p in published.rglob("*") if p.name.startswith(".upload-")] == []


def test_a_failed_insert_of_one_upload_doesnt_delete_the_file_a_concurrent_upload_published(repo, tmp_path, monkeypatch):
    import threading
    import time as time_module
    real_add, calls = repo.add_published_file, []

    def first_fails_after_the_second_wrote(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            time_module.sleep(0.3)  # the other upload gets its chance to write now (it must wait for us)
            raise RuntimeError("transient")
        return real_add(*args, **kwargs)

    monkeypatch.setattr(repo, "add_published_file", first_fails_after_the_second_wrote)
    results = []
    first = threading.Thread(target=lambda: results.append(_upload_with(repo, tmp_path, "a.md")))
    first.start()
    time_module.sleep(0.1)
    second = threading.Thread(target=lambda: results.append(_upload_with(repo, tmp_path, "a.md")))
    second.start()
    first.join(5), second.join(5)
    assert (tmp_path / "published" / "alice" / "vault1" / "a.md").exists()
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["a.md"]


def test_removing_a_file_a_concurrent_removal_already_deleted_still_clears_its_rows(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "gone.md", b"# G")
    real_remove = web.os.remove

    def already_gone(path, *a, **k):
        real_remove(path, *a, **k)
        raise FileNotFoundError(path)

    monkeypatch.setattr(web.os, "remove", already_gone)
    response = web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": "gone.md"}))
    assert response == {"ok": True}
    assert repo.get_published_files("alice", "vault1") == []


# ─── thirteenth round ────────────────────────────────────────────────────────────────────────────

def _published(tmp_path):
    return tmp_path / "published" / "alice" / "vault1"


def test_a_failed_insert_on_an_overwrite_keeps_the_old_file_and_row(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "n.md", b"# old")
    old_row = repo.get_published_files("alice", "vault1")
    monkeypatch.setattr(repo, "add_published_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("connection dropped")))
    assert getattr(_upload_with(repo, tmp_path, "n.md", **{"obs-hash": "H2"}), "status_code", 200) == 500
    assert (_published(tmp_path) / "n.md").read_bytes() == b"# old"
    assert repo.get_published_files("alice", "vault1") == old_row


def test_a_failed_insert_leaves_a_stale_file_without_a_row_as_it_was(repo, tmp_path, monkeypatch):
    stale = _published(tmp_path) / "stale.md"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"# stale")
    monkeypatch.setattr(repo, "add_published_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert getattr(_upload_with(repo, tmp_path, "stale.md"), "status_code", 200) == 500
    assert stale.read_bytes() == b"# stale"  # the new bytes were never put in place


def test_the_row_and_its_aliases_are_stored_together_or_not_at_all(repo, tmp_path, monkeypatch):
    def alias_write_fails(*args, **kwargs):
        raise RuntimeError("deadlock victim")
    monkeypatch.setattr(repo, "_replace_published_file_aliases", alias_write_fails)
    response = _upload_with(repo, tmp_path, "x.md", **{"obs-aliases": json.dumps(["alt"]), "obs-permalink": "p"})
    assert getattr(response, "status_code", 200) == 500
    assert repo.get_published_files("alice", "vault1") == []
    assert repo.get_published_file_by_permalink("alice", "vault1", "p") is None
    assert not (_published(tmp_path) / "x.md").exists()


def test_a_file_that_cant_be_placed_leaves_no_row_and_no_folders(repo, tmp_path, monkeypatch):
    def refuse(temp, dest):
        raise PermissionError("read-only")
    monkeypatch.setattr(web, "_place_published_file", refuse)
    assert getattr(_upload_with(repo, tmp_path, "deep/new/x.md"), "status_code", 200) == 500
    assert repo.get_published_files("alice", "vault1") == []
    assert not (_published(tmp_path) / "deep").exists()
    assert not list((tmp_path / "publish_uploads").glob(".upload-*"))


def test_the_file_being_written_is_outside_every_served_folder(repo, tmp_path, monkeypatch):
    seen = []
    real_place = web._place_published_file
    monkeypatch.setattr(web, "_place_published_file", lambda temp, dest: (seen.append(temp), real_place(temp, dest)))
    upload(repo, tmp_path, "alice", "vault1", "a.md", b"# A")
    [temp] = seen
    assert not temp.startswith(str(tmp_path / "published")) and ".upload-" in temp
    assert not list((tmp_path / "publish_uploads").glob(".upload-*"))


def test_staged_files_a_killed_process_left_behind_are_swept(tmp_path):
    folder = tmp_path / "publish_uploads"
    folder.mkdir()
    old, fresh = folder / ".upload-old", folder / ".upload-fresh"
    old.write_bytes(b"x"), fresh.write_bytes(b"y")
    long_ago = time.time() - 3 * 86400
    os.utime(old, (long_ago, long_ago))
    web._LAST_UPLOAD_SWEEP.clear()
    web._sweep_stale_uploads(str(folder))
    assert not old.exists() and fresh.exists()


def test_a_vault_whose_only_matches_are_plain_names_is_not_asked_again(repo, tmp_path, monkeypatch):
    repo.add_published_file("alice", "vault1", "Dr./x.md", "h")  # matches "%./%", but is a plain name
    calls = []
    real = repo.get_published_paths_with_odd_spelling
    monkeypatch.setattr(repo, "get_published_paths_with_odd_spelling", lambda *a: calls.append(a) or real(*a))
    web._ODD_SPELLING_FREE.pop(repo, None)
    for name in ("one.md", "two.md"):
        web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": name}))
    assert len(calls) == 1


def test_a_publish_upload_doesnt_wait_for_a_sync_lock_on_the_same_path(repo, tmp_path):
    import threading
    from pumice_server import path_locks
    done = []
    with path_locks.path_lock("alice", "vault1", "a.md"):  # the sync service's lock on its own copy of the file
        worker = threading.Thread(target=lambda: done.append(_upload_with(repo, tmp_path, "a.md")))
        worker.start()
        worker.join(3)
        assert done == [{"ok": True}]


def test_uploads_of_different_paths_at_once_all_keep_their_metadata_entry(repo, tmp_path, monkeypatch):
    import threading
    _serialize_published_repository_calls(repo, monkeypatch)
    names = [f"n{i}.md" for i in range(10)]
    threads = [threading.Thread(target=_upload_with, args=(repo, tmp_path, name)) for name in names]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    cache = json.loads((tmp_path / "publish_meta" / "alice" / "vault1" / "metadata_cache.json").read_text())
    assert sorted(cache) == sorted(names)


# ─── fourteenth round ────────────────────────────────────────────────────────────────────────────

def test_a_failed_upload_leaves_the_legacy_rows_as_they_were(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "b.md", b"# B")
    repo.add_published_file("alice", "vault1", "./b.md", "h", permalink="old-url")
    web._ODD_SPELLING_FREE.pop(repo, None)
    monkeypatch.setattr(repo, "add_published_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert getattr(_upload_with(repo, tmp_path, "a/../b.md"), "status_code", 200) == 500
    assert "./b.md" in [f["path"] for f in repo.get_published_files("alice", "vault1")]


def test_a_canonical_reupload_clears_the_legacy_row_with_its_old_permalink_and_aliases(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "b.md", b"# B")
    repo.add_published_file("alice", "vault1", "./b.md", "h", permalink="old-url")
    repo.set_published_file_aliases("alice", "vault1", "./b.md", ["Old Name"])
    web._ODD_SPELLING_FREE.pop(repo, None)
    assert _upload_with(repo, tmp_path, "b.md", **{"obs-permalink": "new-url"}) == {"ok": True}
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["b.md"]
    assert repo.get_published_file_by_permalink("alice", "vault1", "old-url") is None
    assert repo.get_published_file_by_alias("alice", "vault1", "old name") is None


def test_an_upload_works_when_published_is_a_filesystem_of_its_own(repo, tmp_path, monkeypatch):
    import errno
    real_replace = web.os.replace

    def other_filesystem(src, dst):
        if "publish_uploads" in str(src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst)

    monkeypatch.setattr(web.os, "replace", other_filesystem)
    assert _upload_with(repo, tmp_path, "d/a.md") == {"ok": True}
    assert (_published(tmp_path) / "d" / "a.md").read_bytes() == b"# x"
    assert not list((tmp_path / "publish_uploads").glob(".upload-*"))
    assert not [p for p in _published(tmp_path).rglob(".upload-*")]


def test_a_cache_file_that_cant_be_read_is_kept_aside_not_replaced_silently(repo, tmp_path, caplog):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "metadata_cache.json").write_text('{"a.md": {"x"')  # cut short by a crash
    with caplog.at_level("ERROR"):
        _upload_with(repo, tmp_path, "new.md")
    assert list(folder.glob("metadata_cache.json.corrupt-*"))[0].read_text() == '{"a.md": {"x"'
    assert "can't be read" in caplog.text
    assert sorted(json.loads((folder / "metadata_cache.json").read_text())) == ["new.md"]


def test_the_metadata_cache_of_two_vaults_doesnt_share_a_lock(repo, tmp_path):
    assert web._metadata_cache_lock("alice", "v1") is web._metadata_cache_lock("alice", "v1")
    assert web._metadata_cache_lock("alice", "v1") is not web._metadata_cache_lock("alice", "v2")


# ─── fifteenth round ─────────────────────────────────────────────────────────────────────────────

def test_a_permalink_or_alias_longer_than_a_disk_name_is_still_served(repo, tmp_path):
    long_permalink = "가" * 90  # 270 bytes: a database key, not a file name
    long_alias = "나" * 90
    upload(repo, tmp_path, "alice", "vault1", "notes/a.md", b"# A", permalink=long_permalink,
           aliases=[long_alias])
    assert render(repo, tmp_path, "alice", "vault1", long_permalink)["title"] == "a"
    assert getattr(render(repo, tmp_path, "alice", "vault1", "다" * 90), "status_code", 200) == 404
    assert getattr(render(repo, tmp_path, "alice", "vault1", "x\x00y"), "status_code", 200) == 404


def test_a_cache_file_that_cant_be_opened_is_not_renamed_as_corrupt(repo, tmp_path, monkeypatch):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "metadata_cache.json").write_text('{"keep.md": null}')
    real_open = open

    def too_many_open_files(path, *args, **kwargs):
        if str(path).endswith("metadata_cache.json"):
            raise OSError(24, "Too many open files")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", too_many_open_files)
    assert _upload_with(repo, tmp_path, "new.md") == {"ok": True}  # published; only the derived cache wasn't refreshed
    monkeypatch.undo()
    assert not list(folder.glob("*.corrupt-*"))
    assert json.loads((folder / "metadata_cache.json").read_text()) == {"keep.md": None}


def test_a_staged_file_that_cant_be_removed_after_the_cross_device_copy_keeps_the_row(repo, tmp_path, monkeypatch):
    import errno
    real_replace, real_remove = web.os.replace, web.os.remove

    def other_filesystem(src, dst):
        if "publish_uploads" in str(src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst)

    def temp_cant_be_removed(path, *a, **k):
        if "publish_uploads" in str(path):
            raise PermissionError("denied")
        return real_remove(path, *a, **k)

    monkeypatch.setattr(web.os, "replace", other_filesystem)
    monkeypatch.setattr(web.os, "remove", temp_cant_be_removed)
    assert _upload_with(repo, tmp_path, "a.md") == {"ok": True}
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["a.md"]
    assert (_published(tmp_path) / "a.md").exists()


# ─── sixteenth round ─────────────────────────────────────────────────────────────────────────────

def test_the_retry_after_a_vanished_folder_also_handles_a_separate_mount(repo, tmp_path, monkeypatch):
    import errno
    real_replace, calls = web.os.replace, []

    def vanished_then_cross_device(src, dst):
        if "publish_uploads" in str(src):
            calls.append(src)
            if len(calls) == 1:
                raise FileNotFoundError(src)
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst)

    monkeypatch.setattr(web.os, "replace", vanished_then_cross_device)
    assert _upload_with(repo, tmp_path, "x/a.md") == {"ok": True}
    assert (_published(tmp_path) / "x" / "a.md").read_bytes() == b"# x"


def test_a_metadata_cache_that_cant_be_updated_doesnt_fail_a_published_upload(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_update_metadata_cache_entry", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    assert _upload_with(repo, tmp_path, "a.md") == {"ok": True}
    assert [f["path"] for f in repo.get_published_files("alice", "vault1")] == ["a.md"]


def test_a_cache_nested_too_deep_is_kept_aside_like_any_unparseable_one(repo, tmp_path):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "metadata_cache.json").write_text("[" * 100000)
    assert _upload_with(repo, tmp_path, "a.md") == {"ok": True}
    assert len(list(folder.glob("metadata_cache.json.corrupt-*"))) == 1
    assert sorted(json.loads((folder / "metadata_cache.json").read_text())) == ["a.md"]


def test_a_removal_leaves_an_unparseable_cache_where_it_is(repo, tmp_path):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "metadata_cache.json").write_text('{"cut')
    web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": "nothing.md"}))
    assert (folder / "metadata_cache.json").read_text() == '{"cut'
    assert not list(folder.glob("*.corrupt-*"))


# ─── seventeenth round ───────────────────────────────────────────────────────────────────────────

def test_a_failing_legacy_row_cleanup_doesnt_leave_the_new_row_next_to_the_old_file(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "b.md", b"# old")
    repo.add_published_file("alice", "vault1", "./b.md", "legacy")
    web._ODD_SPELLING_FREE.pop(repo, None)
    real_remove = repo.remove_published_file
    monkeypatch.setattr(repo, "remove_published_file",
                        lambda owner, vault, path: (_ for _ in ()).throw(RuntimeError("blip")) if path == "./b.md" else real_remove(owner, vault, path))
    assert _upload_with(repo, tmp_path, "b.md", **{"obs-hash": "H2"}) == {"ok": True}
    assert (_published(tmp_path) / "b.md").read_bytes() == b"# x"  # replaced, as its row says


def test_a_removal_finishes_when_the_metadata_cache_cant_be_updated(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "b.md", b"# B")
    monkeypatch.setattr(web, "_remove_metadata_cache_entry", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    response = web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": "b.md"}))
    assert response == {"ok": True}
    assert repo.get_published_files("alice", "vault1") == [] and not (_published(tmp_path) / "b.md").exists()


def test_a_description_beyond_a_text_column_is_refused_before_the_file_is_written(repo, tmp_path):
    response = _upload_with(repo, tmp_path, "d.md", **{"obs-description": "x" * 70000})
    assert _is_400(response)
    assert not (_published(tmp_path) / "d.md").exists()
    assert _upload_with(repo, tmp_path, "d.md", **{"obs-description": "x" * 60000}) == {"ok": True}


def test_a_site_file_of_the_wrong_json_type_reads_as_empty(repo, tmp_path):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "site.json").write_text("[]")
    (folder / "shares.json").write_text("null")
    assert web.load_publish_meta(str(tmp_path), "alice", "vault1", "site.json", {}) == {}
    assert web.load_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", []) == []
    assert web.publish_slugs_view(FakeRequest(repo, tmp_path, identity={"username": "alice"},
                                              json_body={"ids": ["vault1"]})) == {"vault1": "vault1"}


def test_the_stale_upload_sweep_runs_at_most_every_ten_minutes(tmp_path):
    folder = tmp_path / "publish_uploads"
    folder.mkdir()
    old = folder / ".upload-old"
    old.write_bytes(b"x")
    long_ago = time.time() - 3 * 86400
    os.utime(old, (long_ago, long_ago))
    web._LAST_UPLOAD_SWEEP[str(folder)] = time.time()  # just swept
    web._sweep_stale_uploads(str(folder))
    assert old.exists()
    web._LAST_UPLOAD_SWEEP.clear()
    web._sweep_stale_uploads(str(folder))
    assert not old.exists()


# ─── eighteenth round ────────────────────────────────────────────────────────────────────────────

def test_a_published_json_file_naming_an_owner_isnt_read_as_routing(repo, tmp_path):
    body = json.dumps({"owner": "bob", "vault_id": "someone-elses", "id": "x"}).encode()
    request = FakeRequest(repo, tmp_path, identity={"username": "alice"}, body=body,
                          headers={"obs-path": "data.json", "obs-hash": "h"})
    context = web.VaultContext(request)
    assert context.owner == "alice" and context.vault_id == ""  # the id must come from the headers
    request = FakeRequest(repo, tmp_path, identity={"username": "alice"}, body=body,
                          headers={"obs-id": "vault1", "obs-path": "data.json", "obs-hash": "h"})
    context = web.VaultContext(request)
    assert context.owner == "alice" and context.vault_id == "vault1" and context.__acl__
    # a removal's JSON body is still routing information, as before
    removal = FakeRequest(repo, tmp_path, identity={"username": "alice"}, body=b'{"vault_id": "vault1", "path": "a.md"}',
                          json_body={"vault_id": "vault1", "path": "a.md"})
    assert web.VaultContext(removal).vault_id == "vault1"


def test_a_failed_final_rename_of_an_overwrite_puts_the_old_row_and_aliases_back(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "a.md", b"# old", permalink="old-url", aliases=["Old Name"], description="old")
    before = repo.get_published_file("alice", "vault1", "a.md")
    monkeypatch.setattr(web, "_place_published_file", lambda temp, dest: (_ for _ in ()).throw(OSError(28, "No space left")))
    response = _upload_with(repo, tmp_path, "a.md", **{"obs-hash": "H2", "obs-permalink": "new-url",
                                                       "obs-aliases": json.dumps(["New"])})
    assert getattr(response, "status_code", 200) == 500
    assert repo.get_published_file("alice", "vault1", "a.md") == before
    assert repo.get_published_file_by_permalink("alice", "vault1", "new-url") is None
    assert (_published(tmp_path) / "a.md").read_bytes() == b"# old"


def test_a_staged_file_in_the_served_tree_is_never_listed_or_served(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "a.md", b"# A")
    leftover = _published(tmp_path) / ".upload-deadbeef"
    leftover.write_bytes(b"half a copy")
    assert getattr(render(repo, tmp_path, "alice", "vault1", "_raw/.upload-deadbeef"), "status_code", 200) == 404
    listing = render(repo, tmp_path, "alice", "vault1", "")
    assert ".upload-deadbeef" not in json.dumps(listing, default=str)


def test_the_body_is_read_before_the_path_is_locked(repo, tmp_path, monkeypatch):
    import contextlib
    held, body_read_while_held = [], []

    @contextlib.contextmanager
    def recording_lock(*args):
        held.append(True)
        try:
            yield
        finally:
            held.clear()

    class RecordingRequest(FakeRequest):
        @property
        def body(self):
            body_read_while_held.append(bool(held))
            return b"# x"

        @body.setter
        def body(self, value):
            pass

    monkeypatch.setattr(web.path_locks, "path_lock", recording_lock)
    request = RecordingRequest(repo, tmp_path, owner="alice", vault_id="vault1", headers={"obs-path": "a.md", "obs-hash": "h"})
    assert web.publish_upload_view(request) == {"ok": True}
    assert body_read_while_held and not any(body_read_while_held)


def test_the_cache_lock_of_a_vault_nobody_uses_any_more_is_dropped():
    import gc
    with web._metadata_cache_lock("zed", "gone"):
        assert ("zed", "gone") in web._METADATA_CACHE_LOCKS
    gc.collect()
    assert ("zed", "gone") not in web._METADATA_CACHE_LOCKS


# ─── nineteenth round ────────────────────────────────────────────────────────────────────────────

def test_an_uploads_form_encoded_body_isnt_read_as_routing(repo, tmp_path):
    request = FakeRequest(repo, tmp_path, identity={"username": "alice"}, body=b"owner=bob&vault_id=zzz",
                          headers={"obs-id": "vault1", "obs-path": "a.md", "obs-hash": "h"},
                          params={"owner": "bob", "vault_id": "zzz"})  # what WebOb's params shows for a form body
    request.GET = {}  # the query string: empty
    context = web.VaultContext(request)
    assert context.owner == "alice" and context.vault_id == "vault1" and context.__acl__
    request.GET = {"vault_id": "from-query"}
    assert web.VaultContext(request).vault_id == "from-query"


def test_a_staged_file_name_is_never_uploaded_downloaded_or_rendered(repo, tmp_path):
    assert _is_400(_upload_with(repo, tmp_path, "dir/.upload-abc123"))
    leftover = _published(tmp_path) / "dir" / ".upload-abc123"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"half a copy")
    assert _download(repo, tmp_path, "vault1", "dir/.upload-abc123").status_code == 404  # no row: not published
    assert getattr(render(repo, tmp_path, "alice", "vault1", "dir/.upload-abc123"), "status_code", 200) == 404


def test_a_stale_row_outside_the_vault_doesnt_keep_the_vault_from_being_marked_free(repo, tmp_path, monkeypatch):
    repo.add_published_file("alice", "vault1", "../vault10/x.md", "h")
    calls = []
    real = repo.get_published_paths_with_odd_spelling
    monkeypatch.setattr(repo, "get_published_paths_with_odd_spelling", lambda *a: calls.append(a) or real(*a))
    web._ODD_SPELLING_FREE.pop(repo, None)
    for name in ("one.md", "two.md"):
        web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": name}))
    assert len(calls) == 1


def test_a_failed_rename_gives_a_taken_over_alias_back_to_its_file(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "x.md", b"# X", aliases=["foo"])
    upload(repo, tmp_path, "alice", "vault1", "y.md", b"# Y")
    monkeypatch.setattr(web, "_place_published_file", lambda temp, dest: (_ for _ in ()).throw(OSError(28, "No space left")))
    assert getattr(_upload_with(repo, tmp_path, "y.md", **{"obs-aliases": json.dumps(["Foo"])}), "status_code", 200) == 500
    assert repo.get_published_file_by_alias("alice", "vault1", "foo") == "x.md"


def test_the_staged_file_and_its_folder_are_synced_before_the_row_is_relied_on(repo, tmp_path, monkeypatch):
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    assert _upload_with(repo, tmp_path, "d/a.md") == {"ok": True}
    assert len(synced) >= 2  # the file's data, then the folder that now holds it


# ─── twentieth round ─────────────────────────────────────────────────────────────────────────────

def test_a_trailing_slash_doesnt_get_past_the_staged_name_check(repo, tmp_path):
    leftover = _published(tmp_path) / "notes" / ".upload-ab12"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"an unpublished note")
    for path in ("notes/.upload-ab12/", "notes/.upload-ab12/.", "notes/x/../.upload-ab12"):
        assert _is_400(_upload_with(repo, tmp_path, path)), path
        assert _download(repo, tmp_path, "vault1", path).status_code == 404, path
        assert getattr(render(repo, tmp_path, "alice", "vault1", path), "status_code", 200) == 404, path
    assert repo.get_published_files("alice", "vault1") == []


def test_a_row_that_starts_with_the_staging_prefix_can_still_be_removed(repo, tmp_path):
    repo.add_published_file("alice", "vault1", ".upload-old.md", "h")  # published before the prefix was reserved
    response = web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                   json_body={"path": ".upload-old.md"}))
    assert response == {"ok": True} and repo.get_published_files("alice", "vault1") == []


def test_the_metadata_cache_is_refreshed_inside_the_path_lock_and_not_for_a_file_that_is_gone(repo, tmp_path, monkeypatch):
    import contextlib
    held, seen = [], []

    @contextlib.contextmanager
    def recording_lock(*args):
        held.append(True)
        try:
            yield
        finally:
            held.clear()

    real_update = web._update_metadata_cache_entry
    monkeypatch.setattr(web.path_locks, "path_lock", recording_lock)
    monkeypatch.setattr(web, "_update_metadata_cache_entry", lambda *a, **k: (seen.append(bool(held)), real_update(*a, **k))[1])
    assert _upload_with(repo, tmp_path, "a.md") == {"ok": True}
    assert seen == [True]
    # a removal that got in between the placing and the refresh must not bring the entry back
    web._update_metadata_cache_entry(str(tmp_path), "alice", "vault1", "gone.md", str(_published(tmp_path) / "gone.md"))
    cache = json.loads((tmp_path / "publish_meta" / "alice" / "vault1" / "metadata_cache.json").read_text())
    assert "gone.md" not in cache and "a.md" in cache


def test_an_uploads_routing_doesnt_touch_the_form_parameters_when_the_query_is_enough(repo, tmp_path):
    class Exploding(dict):
        def get(self, *args, **kwargs):
            raise AssertionError("request.params was parsed")

    request = FakeRequest(repo, tmp_path, identity={"username": "alice"},
                          headers={"obs-id": "vault1", "obs-path": "a.md", "obs-hash": "h"})
    request.params = Exploding()
    request.GET = {}
    assert web.VaultContext(request).vault_id == "vault1"


# ─── twenty-first round ──────────────────────────────────────────────────────────────────────────

def test_a_removal_between_the_read_and_the_cache_write_doesnt_bring_the_entry_back(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "big.md", b"# Big")
    real_extract = web.extract_metadata_cache_entry

    def removal_lands_while_the_note_is_parsed(raw):
        entry = real_extract(raw)
        web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": "big.md"}))
        return entry

    monkeypatch.setattr(web, "extract_metadata_cache_entry", removal_lands_while_the_note_is_parsed)
    web._update_metadata_cache_entry(str(tmp_path), "alice", "vault1", "big.md", str(_published(tmp_path) / "big.md"))
    cache = json.loads((tmp_path / "publish_meta" / "alice" / "vault1" / "metadata_cache.json").read_text())
    assert "big.md" not in cache


def test_the_copy_made_on_a_separate_mount_is_synced_before_it_is_renamed(repo, tmp_path, monkeypatch):
    import errno
    real_replace, order = web.os.replace, []
    real_fsync = os.fsync

    def other_filesystem(src, dst):
        if "publish_uploads" in str(src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        order.append(("replace", os.path.basename(str(src))))
        return real_replace(src, dst)

    monkeypatch.setattr(web.os, "replace", other_filesystem)
    monkeypatch.setattr(os, "fsync", lambda fd: (order.append(("fsync",)), real_fsync(fd))[1])
    assert _upload_with(repo, tmp_path, "a.md") == {"ok": True}
    kinds = [item[0] for item in order]
    assert kinds.index("fsync", kinds.index("fsync") + 1) < kinds.index("replace")  # staged fsync, copy fsync, then the rename


def test_a_vault_folder_that_is_a_link_to_a_file_is_moved_aside_too(repo, tmp_path):
    target = tmp_path / "somewhere.txt"
    target.write_text("stray")
    link = _published(tmp_path)
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    assert _upload_with(repo, tmp_path, "a.md") == {"ok": True}
    assert link.is_dir() and (link / "a.md").exists() and target.read_text() == "stray"


def test_one_sweep_entry_that_cant_be_removed_doesnt_stop_the_others(tmp_path, monkeypatch):
    folder = tmp_path / "publish_uploads"
    folder.mkdir()
    long_ago = time.time() - 3 * 86400
    for name in (".upload-a", ".upload-b", ".upload-c"):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (long_ago, long_ago))
    real_remove = os.remove
    monkeypatch.setattr(os, "remove", lambda p, *a, **k: (_ for _ in ()).throw(PermissionError("denied")) if str(p).endswith(".upload-a") else real_remove(p, *a, **k))
    web._LAST_UPLOAD_SWEEP.clear()
    web._sweep_stale_uploads(str(folder))
    assert sorted(p.name for p in folder.iterdir()) == [".upload-a"]


def test_a_rollback_doesnt_take_an_alias_back_from_a_file_that_claimed_it_meanwhile(repo, tmp_path, monkeypatch):
    upload(repo, tmp_path, "alice", "vault1", "a.md", b"# A", aliases=["x"])
    upload(repo, tmp_path, "alice", "vault1", "b.md", b"# B")
    real_add = repo.add_published_file
    calls = []

    def other_upload_claims_x_after_the_commit(*args, **kwargs):
        real_add(*args, **kwargs)
        calls.append(args[2])
        if len(calls) == 1:  # a's upload has committed; b now claims "x" (a different path lock)
            repo.set_published_file_aliases("alice", "vault1", "b.md", ["x"])

    monkeypatch.setattr(repo, "add_published_file", other_upload_claims_x_after_the_commit)
    monkeypatch.setattr(web, "_place_published_file", lambda temp, dest: (_ for _ in ()).throw(OSError(28, "No space left")))
    assert getattr(_upload_with(repo, tmp_path, "a.md", **{"obs-aliases": json.dumps(["y"])}), "status_code", 200) == 500
    assert repo.get_published_file_by_alias("alice", "vault1", "x") == "b.md"


# ─── what is published is what has a row ─────────────────────────────────────────────────────────

def _file_without_a_row(tmp_path, rel="orphan.md", content=b"# Unpublished"):
    path = _published(tmp_path) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_a_file_on_the_disk_without_a_row_is_not_served_by_any_route(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "real.md", b"# Real")
    _file_without_a_row(tmp_path)
    _file_without_a_row(tmp_path, "sub/hidden.md")
    for path in ("orphan.md", "orphan", "sub/hidden.md", "_raw/orphan.md", "_raw/sub/hidden.md"):
        assert getattr(render(repo, tmp_path, "alice", "vault1", path), "status_code", 200) == 404, path
    assert _download(repo, tmp_path, "vault1", "orphan.md").status_code == 404
    assert _download(repo, tmp_path, "vault1", "sub/hidden.md").status_code == 404
    assert render(repo, tmp_path, "alice", "vault1", "_raw/real.md").body == b"# Real"
    assert _download(repo, tmp_path, "vault1", "real.md").body == b"# Real"


def test_the_root_listing_shows_the_rows_not_the_files_found_on_the_disk(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "real.md", b"# Real")
    _file_without_a_row(tmp_path)
    repo.add_published_file("alice", "vault1", "row-without-a-file.md", "h")
    listing = render(repo, tmp_path, "alice", "vault1", "")
    assert listing["files"] == ["real.md"]


def test_a_file_whose_only_row_is_an_older_spelling_is_still_served(repo, tmp_path):
    _file_without_a_row(tmp_path, "b.md", b"# B")
    repo.add_published_file("alice", "vault1", "./b.md", "h")  # as an older upload stored it
    web._ODD_SPELLING_FREE.pop(repo, None)
    assert _download(repo, tmp_path, "vault1", "b.md").body == b"# B"
    assert render(repo, tmp_path, "alice", "vault1", "_raw/b.md").body == b"# B"
    assert render(repo, tmp_path, "alice", "vault1", "b.md")["title"] == "b"


def test_the_cache_and_the_search_list_only_files_that_have_a_row(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "kept.md", b"# Kept\n\nneedle")
    meta = tmp_path / "publish_meta" / "alice" / "vault1" / "metadata_cache.json"
    cache = json.loads(meta.read_text())
    cache["removed.md"] = {**cache["kept.md"], "searchText": "needle in a removed note"}
    meta.write_text(json.dumps(cache))
    served = json.loads(render(repo, tmp_path, "alice", "vault1", "_cache.json").body)
    assert sorted(served) == ["kept.md"]
    found = json.loads(render_search(repo, tmp_path, "alice", "vault1", "needle", "POST").body)["results"]
    assert [r.get("path") or r.get("file") for r in found] == ["kept.md"]


def test_a_removal_and_an_upload_of_a_path_take_the_same_lock(repo, tmp_path, monkeypatch):
    import contextlib
    taken = []

    @contextlib.contextmanager
    def recording_lock(owner, vault, *paths):
        taken.append((owner, vault, paths))
        yield

    monkeypatch.setattr(web.path_locks, "path_lock", recording_lock)
    _upload_with(repo, tmp_path, "a/../b.md")
    web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"path": "./b.md"}))
    assert taken == [("alice", "publish/vault1", ("b.md",)), ("alice", "publish/vault1", ("./b.md", "b.md"))]


# ─── older spellings, links and the other round-22 findings ──────────────────────────────────────

def test_a_note_an_older_upload_stored_as_dot_slash_keeps_its_metadata_search_and_page_details(repo, tmp_path):
    _file_without_a_row(tmp_path, "notes/a.md", b"# A\n\nneedle in a legacy note")
    repo.add_published_file("alice", "vault1", "./notes/a.md", "h", permalink="legacy-a",
                            description="written by hand", image="cover.png")
    meta = tmp_path / "publish_meta" / "alice" / "vault1"
    meta.mkdir(parents=True)
    (meta / "metadata_cache.json").write_text(json.dumps({"./notes/a.md": {"tags": [], "searchText": "needle in a legacy note"}}))
    served = json.loads(render(repo, tmp_path, "alice", "vault1", "_cache.json").body)
    assert list(served) == ["notes/a.md"] and served["notes/a.md"]["permalink"] == "legacy-a"
    found = json.loads(render_search(repo, tmp_path, "alice", "vault1", "needle", "POST").body)["results"]
    assert len(found) == 1
    page = render(repo, tmp_path, "alice", "vault1", "legacy-a")
    assert page["description"] == "written by hand"


def test_a_row_that_names_a_file_starting_with_the_staging_prefix_is_served(repo, tmp_path):
    _file_without_a_row(tmp_path, ".upload-notes.md", b"# A real older file")
    repo.add_published_file("alice", "vault1", ".upload-notes.md", "h")
    assert _download(repo, tmp_path, "vault1", ".upload-notes.md").body == b"# A real older file"
    assert render(repo, tmp_path, "alice", "vault1", "_raw/.upload-notes.md").body == b"# A real older file"
    assert render(repo, tmp_path, "alice", "vault1", ".upload-notes.md")["title"] == ".upload-notes"


def test_the_extension_fallback_and_the_list_dont_follow_a_link_out_of_the_vault(repo, tmp_path):
    secret = tmp_path / "secret.md"
    secret.write_text("# Outside")
    published = _published(tmp_path)
    published.mkdir(parents=True)
    os.symlink(secret, published / "note.md")
    repo.add_published_file("alice", "vault1", "note.md", "h")
    assert getattr(render(repo, tmp_path, "alice", "vault1", "note"), "status_code", 200) == 404
    listing = web.publish_list_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1"))
    assert [(f["path"], f["size"]) for f in listing["files"]] == [("note.md", 0)]


def test_the_sweep_time_is_kept_per_staging_folder(tmp_path):
    long_ago = time.time() - 3 * 86400
    folders = []
    for name in ("one", "two"):
        folder = tmp_path / name / "publish_uploads"
        folder.mkdir(parents=True)
        old = folder / ".upload-old"
        old.write_bytes(b"x")
        os.utime(old, (long_ago, long_ago))
        folders.append((folder, old))
    web._LAST_UPLOAD_SWEEP.clear()
    for folder, _ in folders:
        web._sweep_stale_uploads(str(folder))
    assert not any(old.exists() for _, old in folders)


# ─── round 23 ────────────────────────────────────────────────────────────────────────────────────

def test_a_trailing_space_path_is_not_served_through_the_padded_row_of_its_neighbour(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repo, "pads_key_spaces", True, raising=False)
    monkeypatch.setattr(repo, "pads_trailing_spaces", True, raising=False)
    _file_without_a_row(tmp_path, "x.md ", b"# leftover")
    real_get = repo.get_published_file
    monkeypatch.setattr(repo, "get_published_file", lambda o, v, p: real_get(o, v, p.rstrip(" ")))  # padded comparison
    repo.add_published_file("alice", "vault1", "x.md", "h")
    assert _download(repo, tmp_path, "vault1", "x.md ").status_code == 404
    assert render(repo, tmp_path, "alice", "vault1", "_raw/x.md ").status_code == 404


def test_a_password_file_of_the_wrong_kind_doesnt_leave_the_site_open(tmp_path):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    for text in ('{"a": 1}', "{}", "not json"):
        (folder / "passwords.json").write_text(text)
        with pytest.raises(ValueError):
            web.load_publish_meta(str(tmp_path), "alice", "vault1", "passwords.json", [])
    (folder / "site.json").write_text("[]")
    assert web.load_publish_meta(str(tmp_path), "alice", "vault1", "site.json", {}) == {}  # other files still read as empty


def test_the_odd_spelling_free_flag_expires(repo, tmp_path, monkeypatch):
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1")
    base = str(_published(tmp_path))
    assert web._other_publish_spellings(request, base, "alice", "vault1", "b.md") == []
    repo.add_published_file("alice", "vault1", "./b.md", "h")  # an older worker wrote it
    assert web._other_publish_spellings(request, base, "alice", "vault1", "b.md") == []  # still cached
    monkeypatch.setattr(web, "_ODD_SPELLING_FREE_SECONDS", 0.0)
    assert web._other_publish_spellings(request, base, "alice", "vault1", "b.md") == ["./b.md"]


def test_the_cache_entry_under_the_canonical_spelling_wins_over_a_stale_one(tmp_path):
    cache = {"b.md": {"n": "new"}, "./b.md": {"n": "stale"}}
    assert web._canonical_keys(str(tmp_path), cache) == {"b.md": {"n": "new"}}
    assert web._canonical_keys(str(tmp_path), dict(reversed(list(cache.items())))) == {"b.md": {"n": "new"}}


def test_an_index_file_option_typed_with_a_dot_slash_still_selects_the_index_page(repo, tmp_path):
    upload(repo, tmp_path, "alice", "vault1", "home.md", b"# Home")
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    (folder / "options.json").write_text(json.dumps({"indexFile": "./home.md"}))
    page = render(repo, tmp_path, "alice", "vault1", "")
    assert page["path"] == "home.md"


def test_a_damaged_password_file_is_kept_aside_when_the_owner_sets_a_password(repo, tmp_path):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "passwords.json").write_text("")
    listed = web.publish_password_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={}))
    assert listed.status_code == 500  # the list fails closed, like the sites it protects
    assert web.publish_password_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                 json_body={"name": "n", "pw": "p"})) == {"ok": True}
    assert json.loads((folder / "passwords.json").read_text()) == [{"name": "n", "pw": "p"}]
    assert len(list(folder.glob("passwords.json.corrupt-*"))) == 1


def test_a_damaged_shares_file_is_kept_aside_not_silently_replaced(repo, tmp_path):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "shares.json").write_text('{"a": 1}')
    web.publish_share_invite_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                              json_body={"email": "bob@example.com"}))
    assert len(json.loads((folder / "shares.json").read_text())) == 1
    assert len(list(folder.glob("shares.json.corrupt-*"))) == 1


def test_deleting_a_password_from_a_damaged_file_doesnt_leave_the_site_without_one(repo, tmp_path):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "passwords.json").write_text("")
    response = web.publish_password_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"del": "x"}))
    assert response.status_code == 500
    assert (folder / "passwords.json").read_text() == "" and not list(folder.glob("*.corrupt-*"))


def test_the_options_and_slug_views_keep_a_damaged_file_aside_and_still_succeed(repo, tmp_path):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "options.json").write_text("[1]")
    (folder / "site.json").write_text("")
    saved = web.publish_options_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                                 json_body={"options": {"siteName": "S"}}))
    assert saved["options"]["siteName"] == "S"
    assert web.publish_slug_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                             json_body={"slug": "s", "host": "h"})) == {"ok": True}
    assert json.loads((folder / "options.json").read_text())["siteName"] == "S"
    assert json.loads((folder / "site.json").read_text())["slug"] == "s"
    assert len(list(folder.glob("options.json.corrupt-*"))) == 1 and len(list(folder.glob("site.json.corrupt-*"))) == 1


def test_a_damaged_file_that_cant_be_kept_aside_is_not_overwritten(tmp_path, monkeypatch):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "shares.json").write_text("{")
    monkeypatch.setattr(web.os, "link", lambda *a: (_ for _ in ()).throw(PermissionError("read-only")))
    monkeypatch.setattr(web.shutil, "copy2", lambda *a: (_ for _ in ()).throw(PermissionError("read-only")))
    with pytest.raises(PermissionError):
        web.load_publish_meta_for_update(str(tmp_path), "alice", "vault1", "shares.json", [])
    assert (folder / "shares.json").read_text() == "{"


def test_a_file_repaired_by_another_request_in_the_meantime_is_not_moved_aside(tmp_path, monkeypatch):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    path = folder / "passwords.json"
    path.write_text("")
    real = web._parsed_as
    calls = []

    def repaired_after_the_first_read(file, default):
        calls.append(file)
        try:
            return real(file, default)
        finally:
            if len(calls) == 1:
                path.write_text('[{"name": "a", "pw": "b"}]')  # the other request's repair

    monkeypatch.setattr(web, "_parsed_as", repaired_after_the_first_read)
    assert web.load_publish_meta_for_update(str(tmp_path), "alice", "vault1", "passwords.json", []) == [{"name": "a", "pw": "b"}]
    assert not list(folder.glob("*.corrupt-*"))


def test_the_damaged_password_file_stays_in_place_until_the_new_list_replaces_it(tmp_path, monkeypatch):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "passwords.json").write_text("")
    web.load_publish_meta_for_update(str(tmp_path), "alice", "vault1", "passwords.json", [])
    assert (folder / "passwords.json").exists()  # never missing: a missing file would read as "no passwords"
    assert len(list(folder.glob("passwords.json.corrupt-*"))) == 1
    with pytest.raises(ValueError):
        web.load_publish_meta(str(tmp_path), "alice", "vault1", "passwords.json", [])  # still fails closed until saved


def test_a_list_of_the_wrong_items_counts_as_damaged(tmp_path):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    for name in ("passwords.json", "shares.json"):
        (folder / name).write_text('["x", 1]')
    with pytest.raises(ValueError):
        web.load_publish_meta(str(tmp_path), "alice", "vault1", "passwords.json", [])
    assert web.load_publish_meta(str(tmp_path), "alice", "vault1", "shares.json", []) == []
    assert web.load_publish_meta_for_update(str(tmp_path), "alice", "vault1", "shares.json", []) == []
    assert len(list(folder.glob("shares.json.corrupt-*"))) == 1


def test_a_damaged_cache_that_cant_be_kept_aside_is_not_overwritten(tmp_path, monkeypatch):
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    folder.mkdir(parents=True)
    (folder / "metadata_cache.json").write_text("{")
    monkeypatch.setattr(web.os, "link", lambda *a: (_ for _ in ()).throw(PermissionError("read-only")))
    monkeypatch.setattr(web.shutil, "copy2", lambda *a: (_ for _ in ()).throw(PermissionError("read-only")))
    with pytest.raises(PermissionError):
        web._load_metadata_cache_for_update(str(tmp_path), "alice", "vault1")
    assert (folder / "metadata_cache.json").read_text() == "{"


def test_the_metadata_helpers_refuse_an_owner_or_vault_that_is_not_a_plain_folder_name(tmp_path):
    for owner, vault in (("..", "v"), ("alice", ".."), ("alice", "../bob/v"), ("a/b", "v")):
        with pytest.raises(web.InvalidPublishPath):
            web.load_publish_meta(str(tmp_path), owner, vault, "site.json", {})
        with pytest.raises(web.InvalidPublishPath):
            web.save_publish_meta(str(tmp_path), owner, vault, "site.json", {})
    assert not (tmp_path / "publish_meta").exists()


def test_two_copies_of_a_damaged_file_in_one_millisecond_dont_fail(tmp_path, monkeypatch):
    path = tmp_path / "passwords.json"
    path.write_text("")
    monkeypatch.setattr(web.time, "time", lambda: 1700000000.0)
    first = web._keep_a_copy(str(path))
    assert web._keep_a_copy(str(path)) == first


def test_the_no_odd_spellings_memo_is_bounded(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_ODD_SPELLING_FREE_MAX", 5)
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1")
    base = str(_published(tmp_path))
    for i in range(50):
        web._other_publish_spellings(request, base, f"u{i}", f"v{i}", "a.md")
    assert len(web._ODD_SPELLING_FREE[repo]) <= 5


def test_refreshing_an_expired_memo_entry_doesnt_wipe_the_live_ones(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_ODD_SPELLING_FREE_MAX", 3)
    monkeypatch.setattr(web, "_ODD_SPELLING_FREE_SECONDS", 1000.0)
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1")
    base = str(_published(tmp_path))
    for i in range(3):
        web._other_publish_spellings(request, base, f"u{i}", "v", "a.md")
    free = web._ODD_SPELLING_FREE[repo]
    free[("u0", "v")] -= 5000  # expired
    web._other_publish_spellings(request, base, "u0", "v", "a.md")  # refreshes its own entry
    assert set(free) == {("u0", "v"), ("u1", "v"), ("u2", "v")}


def test_removing_a_folder_also_clears_the_row_of_the_file_it_replaced(repo, tmp_path):
    repo.add_published_file("alice", "vault1", "sub", "h", aliases=["old-sub"])
    (_published(tmp_path) / "sub").mkdir(parents=True)
    assert web.publish_remove_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1",
                                               json_body={"path": "sub/"})) == {"ok": True}
    assert repo.get_published_files("alice", "vault1") == []
    assert (_published(tmp_path) / "sub").is_dir()


def test_a_full_memo_drops_only_its_older_half(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_ODD_SPELLING_FREE_MAX", 4)
    request = FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1")
    base = str(_published(tmp_path))
    for i in range(4):
        web._other_publish_spellings(request, base, f"u{i}", "v", "a.md")
    web._other_publish_spellings(request, base, "new", "v", "a.md")
    assert set(web._ODD_SPELLING_FREE[repo]) == {("u2", "v"), ("u3", "v"), ("new", "v")}


def test_the_owners_list_resolves_the_base_once(repo, tmp_path, monkeypatch):
    for name in ("a.md", "b.md", "c.md"):
        upload(repo, tmp_path, "alice", "vault1", name, b"# x")
    calls = []
    real = web.publish_paths.link_free_base
    monkeypatch.setattr(web.publish_paths, "link_free_base", lambda base: calls.append(base) or real(base))
    listing = web.publish_list_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1"))
    assert [f["path"] for f in listing["files"]] == ["a.md", "b.md", "c.md"] and len(calls) == 1


def test_two_share_invites_at_once_are_both_kept(repo, tmp_path):
    import threading
    folder = tmp_path / "publish_meta" / "alice" / "vault1"
    real_save = web.save_publish_meta
    barrier = threading.Barrier(2, timeout=0.5)

    def slow_save(data_dir, owner, vault, name, data):
        try:
            barrier.wait()  # both would have read the same (empty) list by now, if nothing serialized them
        except threading.BrokenBarrierError:
            pass
        return real_save(data_dir, owner, vault, name, data)

    results = []

    def invite(email):
        results.append(web.publish_share_invite_view(FakeRequest(repo, tmp_path, owner="alice", vault_id="vault1", json_body={"email": email})))

    web.save_publish_meta, original = slow_save, web.save_publish_meta
    try:
        threads = [threading.Thread(target=invite, args=(e,)) for e in ("a@example.com", "b@example.com")]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        web.save_publish_meta = original
    assert sorted(s["email"] for s in json.loads((folder / "shares.json").read_text())) == ["a@example.com", "b@example.com"]
