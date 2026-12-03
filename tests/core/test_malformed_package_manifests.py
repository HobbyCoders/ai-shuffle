"""A malformed package manifest in a checkout never raises out of a reader.

A worker launch reads the new checkout's ``package.json`` and lockfile after
the checkout cleanup guard: the runtime receipt picks ``npm ci`` with or
without ``svelte-kit sync``, and node provisioning decides whether to link or
install. Any JSON shape, or JSON nested deeper than the parser's recursion
limit, must fall back to the plain answer instead of failing the launch and
leaving its branch and worktree behind.
"""
from __future__ import annotations

import pytest

import app.core.checkout_manager as cm
import app.core.worker_runtime as wr

# The shapes the environment probe test covers, plus closed nesting deeper than
# the JSON parser's recursion limit: a valid file under the receipt's 64 KiB
# read cap that json.loads cannot parse without RecursionError.
MALFORMED = [
    '{"dependencies": true}',
    '{"dependencies": ["@sveltejs/kit"]}',
    '{"dependencies": 5}',
    '{"devDependencies": "@sveltejs/kit"}',
    '{"dependencies": {"a": 5, "b": null, "c": {"nested": [1]}}}',
    '{"version": {"major": 3}}',
    '{"packages": ["node_modules/a"]}',
    "[1, 2]",
    '"just a string"',
    "null",
    "[" * 200_000,
    "[" * 20_000 + "]" * 20_000,
    '{"a":' * 10_000 + "1" + "}" * 10_000,
    "{not json",
]


@pytest.fixture
def no_git(monkeypatch):
    monkeypatch.setattr(wr, "_local_setting", lambda _path, _key: "")


@pytest.mark.parametrize("text", MALFORMED)
def test_runtime_receipt_keeps_plain_npm_ci(tmp_path, no_git, text):
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "package.json").write_text(text, encoding="utf-8")
    receipt = wr.runtime_receipt(str(tmp_path), str(tmp_path))
    assert receipt["frontend_monitor_inputs"] == [{"command": "npm ci", "cwd": str(tmp_path)}]


def test_runtime_receipt_still_adds_sync_for_a_kit_app(tmp_path, no_git):
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        '{"devDependencies": {"@sveltejs/kit": "^2"}}', encoding="utf-8")
    receipt = wr.runtime_receipt(str(tmp_path), str(tmp_path))
    assert receipt["frontend_monitor_inputs"][0]["command"] == "npm ci && npx svelte-kit sync"


@pytest.mark.parametrize("text", MALFORMED)
def test_sveltekit_package_probe_is_false(tmp_path, text):
    (tmp_path / "package.json").write_text(text, encoding="utf-8")
    assert cm._is_sveltekit_package(tmp_path) is False


@pytest.mark.parametrize("text", MALFORMED)
def test_installed_sveltekit_manifest_probe_is_false(tmp_path, text):
    modules = tmp_path / "node_modules"
    kit = modules / "@sveltejs" / "kit"
    kit.mkdir(parents=True)
    (kit / "package.json").write_text(text, encoding="utf-8")
    assert cm._keeps_generated_types_in_node_modules(modules) is False


@pytest.mark.parametrize("text", MALFORMED)
def test_unreadable_branch_lockfile_keeps_the_link_decision(tmp_path, text):
    source_modules = tmp_path / "source" / "node_modules"
    source_modules.mkdir(parents=True)
    (source_modules / "marker.txt").write_text("installed", encoding="utf-8")
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "package-lock.json").write_text(text, encoding="utf-8")
    verdict, _reason = cm._installed_tree_verdict(source_modules, dest)
    assert verdict == "unknown"
