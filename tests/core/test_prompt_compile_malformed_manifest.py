"""A malformed project manifest never drops the compiled prompt (#1763).

``{"scripts": true}`` in package.json used to raise out of fluid's
environment probe; the adapter then fell back to the raw profile text, so the
agent ran with no environment block and none of the app's guidance blocks.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import app.core.provider.harness_adapter as ha
from app.core.provider.types import SessionOptions


@pytest.fixture
def project(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("FLUID_GUIDANCE_HOME", str(home))
    root = tmp_path / "project"
    root.mkdir()
    (root / "package.json").write_text('{"scripts": true}')
    return root


def test_delegated_compile_keeps_environment_and_guidance(project):
    options = SessionOptions(model="fake", cwd=str(project))
    text = ha.HarnessAdapter._compile_prompt("AGENT", None, options)
    assert text != "AGENT"  # not the raw-profile fallback
    assert "# Environment" in text and "Project manifests: package.json" in text
    assert ha.PEER_MESSAGE_BLOCK in text


def test_native_compile_keeps_every_section(project):
    options = SessionOptions(model="fake", cwd=str(project))
    compiled = ha.HarnessAdapter._compile_prompt_sections("AGENT", None, options, native=True)
    assert compiled is not None
    kinds = [section.kind for section in compiled.sections]
    assert "environment" in kinds and "extra" in kinds
