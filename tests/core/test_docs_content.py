"""DocsIndex over a throwaway docs tree: frontmatter, ordering, headings, search."""

import pytest

from app.core import docs_content as dc
from app.core.docs_content import DocsIndex


def _doc(root, rel, body):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


@pytest.fixture
def docs(tmp_path, monkeypatch):
    root = tmp_path / "content"
    monkeypatch.setattr(dc, "DOCS_DIR", root)
    _doc(root, "features/voice-mode.md",
         "<!--\ntitle: Voice Mode\ndescription: Talk to agents\norder: 2\n-->\n"
         "Intro about voice.\n\n## Getting Set Up!\ntext\n### Mic (USB) options\n#### too deep\n")
    _doc(root, "features/alpha.md", "<!--\norder: 1\n-->\n# Alpha\nThe alpha feature.\n")
    # A non-numeric order must not take the whole index down.
    _doc(root, "features/bad-order.md", "<!--\ntitle: Bad Order\norder: first\n-->\nbody\n")
    _doc(root, "connectors/slack.md", "No frontmatter here. Slack slack SLACK.\n")
    _doc(root, "connectors/_index.md", "Index page\n")
    _doc(root, "unknown-category/x.md", "ignored\n")
    _doc(root, "top-level.md", "ignored\n")
    return DocsIndex()


def test_missing_docs_dir_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "DOCS_DIR", tmp_path / "nope")
    idx = DocsIndex()
    assert all(c["docs"] == [] for c in idx.list_all())
    assert idx.search("anything") == []


def test_list_all_orders_and_filters(docs):
    cats = {c["id"]: c for c in docs.list_all()}
    assert list(cats) == ["getting-started", "connectors", "features", "api-reference"]
    assert [d["slug"] for d in cats["features"]["docs"]] == ["alpha", "voice-mode", "bad-order"]
    assert {d["slug"] for d in cats["connectors"]["docs"]} == {"slack", "_index"}
    assert cats["features"]["docs"][1]["title"] == "Voice Mode"
    # Title defaults to the humanized slug.
    assert cats["features"]["docs"][0]["title"] == "Alpha"


def test_malformed_order_sorts_last(docs):
    docs.reload()
    assert docs.docs["features/bad-order"].order == 99
    assert docs.docs["features/bad-order"].title == "Bad Order"


def test_get_doc_and_headings(docs):
    doc = docs.get_doc("features", "voice-mode")
    assert doc["description"] == "Talk to agents"
    assert doc["content_markdown"].startswith("Intro about voice.")
    assert doc["sections"] == [
        {"id": "getting-set-up", "title": "Getting Set Up!", "level": 2},
        {"id": "mic-usb-options", "title": "Mic (USB) options", "level": 3},
    ]
    assert docs.get_doc("features", "missing") is None
    assert docs.get_doc("nope", "voice-mode") is None


def test_search_scores_and_snippets(docs):
    assert docs.search("") == []
    assert docs.search("   ") == []
    results = docs.search("slack")
    assert results[0]["slug"] == "slack"
    # Humanized-slug title hit (10) + three case-insensitive content hits.
    assert results[0]["score"] == 13.0
    assert results[0]["snippets"] == ["No frontmatter here. Slack slack SLACK."]

    voice = docs.search("Voice agents")
    assert voice[0]["slug"] == "voice-mode"
    # "voice": title 10 + content 1; "agents": description 5.
    assert voice[0]["score"] == 16.0
    assert docs.search("zzz-no-match") == []


def test_search_snippets_are_readable_text_not_markdown(tmp_path, monkeypatch):
    """Spotlight shows the first snippet as the row description (#1554)."""
    root = tmp_path / "content"
    monkeypatch.setattr(dc, "DOCS_DIR", root)
    _doc(root, "getting-started/cloud.md", "\n".join([
        "<!--\ntitle: AI Shuffle Cloud\n-->",
        "## Paid plans", "",
        "| Plan | Workers |", "| --- | :---: |", "| **Ultimate** | 30 |", "",
        "See [the plans](/docs/getting-started/cloud#paid-plans), `code` and <span>this</span>.",
        "- [x] ~~old~~ _new_ ![logo](/img/logo.png)", "",
        "> quoted", "", "```sh", "echo hi", "```", "",
        "[ref]: https://example.com/target",
    ]))
    index = DocsIndex()
    [hit] = index.search("Ultimate")
    assert index.docs["getting-started/cloud"].text == (
        "Paid plans Plan Workers Ultimate 30 See the plans, code and this. "
        "old new logo quoted echo hi"
    )
    # Cut between words: "echo hi" loses "hi" whole, never leaves "h".
    assert hit["snippets"] == [
        "Paid plans Plan Workers Ultimate 30 See the plans, code and this. old new logo quoted echo..."
    ]
    # Link targets are not readable text, so they don't match either.
    assert DocsIndex().search("example") == []
    assert DocsIndex().search("docs/getting-started") == []


def test_search_ranks_the_exact_phrase_first(tmp_path, monkeypatch):
    """A pasted sentence finds the page it came from above loose word matches (#1581)."""
    root = tmp_path / "content"
    monkeypatch.setattr(dc, "DOCS_DIR", root)
    _doc(root, "features/loose.md",
         "<!--\ntitle: Prompt tools\n-->\nWrite a prompt. Choose tools. Its tools write prompts. "
         "Instructions for tools and prompts, its tools, its prompt.\n")
    _doc(root, "getting-started/quick-start.md",
         "<!--\ntitle: Quick Start\n-->\n"
         + "Intro words. " * 10
         + "3. Give it a **name**, write its **prompt** (its instructions), and choose its **tools**.\n")
    query = "write its prompt (its instructions), and choose its tools"
    results = DocsIndex().search(query)
    assert [r["slug"] for r in results] == ["quick-start", "loose"]
    # The snippet shows the phrase, not the first place one of its words occurs.
    assert query in results[0]["snippets"][0].lower()
    # A phrase whose last word is still being typed counts too.
    assert DocsIndex().search("choose its too")[0]["slug"] == "quick-start"


def test_search_splits_words_as_the_docs_panel_does(tmp_path, monkeypatch):
    """Parity with the Docs panel's tokens: every occurrence of a part counts,
    a hyphen at either edge still leaves the word, and short parts don't count."""
    root = tmp_path / "content"
    monkeypatch.setattr(dc, "DOCS_DIR", root)
    _doc(root, "features/access.md", "<!--\ntitle: Access\n-->\nremote access remote\n")
    _doc(root, "features/remote.md", "<!--\ntitle: Remote\n-->\nremote access remote\n")
    _doc(root, "features/letters.md", "<!--\ntitle: Letters\n-->\nEvery letter here.\n")
    _doc(root, "features/mail.md", "<!--\ntitle: Mail\n-->\nSend mail.\n")
    # `remote` from the compound and `remote` typed again both count.
    assert [r["slug"] for r in DocsIndex().search("remote-access remote")] == ["remote", "access"]
    for query in ("remote-", "-remote"):
        assert [r["slug"] for r in DocsIndex().search(query)][:1] == ["remote"], query
    # `e-mail` counts `mail`, not `e`, which would match inside nearly every word.
    assert [r["slug"] for r in DocsIndex().search("e-mail")] == ["mail"]


def test_snippet_cuts_between_words_and_keeps_the_match():
    """Spotlight showed "...p and owner access On the desktop app..." for "request"."""
    text = ("Endpoints for owner sign-in, local installation setup and development-tool "
            "authentication. Local setup and owner access On the desktop app and a native "
            "install, requests from the same machine (loopback) on the local listener get owner access.")
    at = text.index("requests")
    snippet = dc._snippet(text, at, len("requests"))
    assert snippet.startswith("...") and snippet.endswith("...")
    body = snippet[3:-3]
    assert "requests" in body
    start = text.index(body)
    # Both edges fall between words of the original text.
    assert text[start - 1] == " " and text[start + len(body)] == " "
    # Text shorter than the window is left whole; a match at the edge has no ellipsis there.
    assert dc._snippet("Turn on remote access.", 8, 6) == "Turn on remote access."
    # One word longer than the window is never cut into: the match stays whole.
    long_word = "a" * 80
    assert dc._snippet(f"{long_word} needle {long_word}", 81, 6) == "...needle..."


def test_snippet_does_not_repeat_the_page_title_heading(tmp_path, monkeypatch):
    root = tmp_path / "content"
    monkeypatch.setattr(dc, "DOCS_DIR", root)
    _doc(root, "features/hooks.md",
         "<!--\ntitle: Hooks\n-->\n\n# Hooks\n\nHooks run your own code at key moments in a chat.\n")
    _doc(root, "features/other.md", "<!--\ntitle: Other\n-->\n# Something else\nBody about hooks.\n")
    index = DocsIndex()
    [hooks, other] = index.search("hooks")
    assert hooks["slug"] == "hooks"
    assert hooks["snippets"] == ["Hooks run your own code at key moments in a chat."]
    # A heading that is not the title is page text like any other.
    assert index.docs["features/other"].text == "Something else Body about hooks."
    # The raw page is unchanged.
    assert index.get_doc("features", "hooks")["content_markdown"].lstrip().startswith("# Hooks")


def test_search_ranks_user_guides_above_api_reference_for_the_same_match(tmp_path, monkeypatch):
    """An API page repeating a word ten times no longer outranks the guide about it."""
    root = tmp_path / "content"
    monkeypatch.setattr(dc, "DOCS_DIR", root)
    _doc(root, "api-reference/hooks.md",
         "<!--\ntitle: Hooks API\n-->\n" + "GET /api/v1/hooks lists hooks. " * 10)
    _doc(root, "features/hooks.md", "<!--\ntitle: Hooks\n-->\nHooks run your own code.\n")
    _doc(root, "api-reference/projects.md",
         "<!--\ntitle: Projects API\n-->\n" + "worktree_id selects a worktree. " * 10)
    _doc(root, "features/projects.md", "<!--\ntitle: Projects\n-->\nEach chat can have its own worktree.\n")
    _doc(root, "api-reference/sessions.md", "<!--\ntitle: Worktree sessions\n-->\nSessions.\n")
    index = DocsIndex()
    # Both titles match: the guide first, though the reference scores higher.
    assert [r["category"] for r in index.search("hooks")] == ["features", "api-reference"]
    # A title match is a better match than body text, whichever the category...
    worktree = [f"{r['category']}/{r['slug']}" for r in index.search("worktree")]
    assert worktree[0] == "api-reference/sessions"
    # ...and among body matches the guide comes before the reference.
    assert worktree[1:] == ["features/projects", "api-reference/projects"]
    # A phrase match still beats everything.
    assert index.search("selects a worktree")[0]["slug"] == "projects"
    assert index.search("selects a worktree")[0]["category"] == "api-reference"


def test_title_tier_needs_a_word_starting_with_the_term(tmp_path, monkeypatch):
    """"hook" inside "Webhook" is not a title word: Webhook must not jump the Hooks API page."""
    root = tmp_path / "content"
    monkeypatch.setattr(dc, "DOCS_DIR", root)
    _doc(root, "api-reference/hooks.md", "<!--\ntitle: Hooks API\n-->\nManage hooks.\n")
    _doc(root, "features/hooks.md", "<!--\ntitle: Hooks\n-->\nHooks run your own code.\n")
    _doc(root, "connectors/webhook.md", "<!--\ntitle: Webhook\n-->\nSend JSON to a hook path.\n")
    order = [f"{r['category']}/{r['slug']}" for r in DocsIndex().search("hook")]
    # Partial typing still finds Hooks in the title tier; Webhook drops below both.
    assert order == ["features/hooks", "api-reference/hooks", "connectors/webhook"]


def test_real_docs_rank_guides_first_with_readable_snippets():
    index = DocsIndex()
    hooks = [f"{r['category']}/{r['slug']}" for r in index.search("hooks", limit=10)]
    assert hooks.index("features/hooks") < hooks.index("api-reference/hooks")
    worktree = [r["category"] for r in index.search("worktree", limit=20)]
    first_reference = worktree.index("api-reference")
    assert "api-reference" not in worktree[:first_reference]
    assert all(c == "api-reference" for c in worktree[first_reference:])
    # An API-only word still finds its API page.
    assert index.search("paginated")[0]["category"] == "api-reference"
    for query in ("hooks", "provider", "worktree", "request path"):
        for result in index.search(query, limit=10):
            text = index.docs[f"{result['category']}/{result['slug']}"].text
            for snippet in result["snippets"]:
                body = snippet.removeprefix("...").removesuffix("...")
                start = text.index(body)
                end = start + len(body)
                assert start == 0 or text[start - 1] == " ", (query, result["slug"], snippet)
                assert end == len(text) or text[end] == " ", (query, result["slug"], snippet)
                assert not any(ch in body for ch in "|*`#") and "](" not in body, snippet
