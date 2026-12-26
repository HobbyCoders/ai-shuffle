"""Pure benchmark checks: no services, database or credentials needed."""

import sys

import pytest

if sys.platform == "win32":
    pytest.skip('The sync benchmark measures with the POSIX resource module', allow_module_level=True)
import io

import pytest

from scripts.perf.sync_bench import capture_log, sanitize_log


def test_log_sanitization_covers_preview_and_enrollment_links():
    text = "http://lab/?token=fake-preview&next=/ http://lab/join?secret=fake-join\" 200"
    assert sanitize_log(text) == "http://lab/?token=[redacted]&next=/ http://lab/join?secret=[redacted]\" 200"


def test_access_announcements_and_ci_readiness_are_filtered_before_persistence():
    # scripts.devloop.Lifecycle._announce and _ci_verdict message shapes.
    lines = [
        "INFO open once in the agent browser: http://127.0.0.1:18080/api/v1/auth/preview-access?token=fake\n",
        'DEVLOOP_READY {"status": "/tmp/status.json", "ui": "http://127.0.0.1:18080/", "pid": 42, "seconds": 1.2}\n',
        "INFO fake AI: http://127.0.0.1:18081 (request log /tmp/fake.log)\n",
        "INFO peer: WSS://127.0.0.1:18082/?secret=fake\n",
        "INFO app ready in 1.2s\n",
        "ERROR request failed token=fake secret=fake\n",
    ]
    class CheckedSink(io.StringIO):
        def write(self, text):
            assert "://" not in text
            assert "fake" not in text
            return super().write(text)
    destination = CheckedSink()
    capture_log(io.StringIO("".join(lines)), destination)
    assert destination.getvalue() == (
        "INFO app ready in 1.2s\nERROR request failed token=[redacted] secret=[redacted]\n"
    )


def test_child_cannot_attach_to_unowned_app(monkeypatch):
    from scripts.perf.sync_bench import child
    monkeypatch.delenv("AI_SHUFFLE_PREVIEW", raising=False)
    monkeypatch.delenv("SYNC_BENCH_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="private devloop"):
        child()


def test_stage_totals_count_only_this_window():
    from scripts.perf.sync_bench import stage_totals
    event = {"kind": "stage", "stage": "apply", "seconds": 0.5, "ops": 100}
    events = [{**event, "t": 1.0}, {**event, "t": 2.0}, {**event, "t": 3.0},
              {"kind": "exchange", "t": 2.5, "seconds": 9}, {**event, "t": 4.0}]
    totals = stage_totals({"now": 2.0}, {"now": 4.0, "events": events})
    assert totals == {"apply": {"ms": 1000.0, "calls": 2, "ops": 200}}
