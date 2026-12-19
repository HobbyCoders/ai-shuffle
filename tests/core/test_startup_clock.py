"""The one content-free ``perf.app_startup`` line each app start logs."""
import logging
import sys

from app.core import startup


def test_phases_are_the_time_since_the_previous_mark(monkeypatch):
    ticks = iter([10.0, 10.25, 10.25, 11.0])
    monkeypatch.setattr(startup, "process_age_ms", lambda: 1500.4)
    clock = startup.StartupClock(clock=lambda: next(ticks))
    clock.mark("init_core")
    clock.mark("network_init")
    clock.mark("services")
    assert clock.phases == [("init_core", 250.0), ("network_init", 0.0), ("services", 750.0)]
    assert clock.line() == (f"perf.app_startup lifespan_ms=1000 spawn_to_lifespan_ms=1500 "
                            f"modules={len(sys.modules)} init_core=250 network_init=0 services=750")


def test_spawn_time_is_left_out_where_the_platform_has_none(monkeypatch, caplog):
    monkeypatch.setattr(startup, "process_age_ms", lambda: None)
    clock = startup.StartupClock(clock=iter([0.0, 0.002]).__next__)
    clock.mark("logging")
    with caplog.at_level(logging.INFO, logger=startup.logger.name):
        clock.log()
    assert caplog.messages == [f"perf.app_startup lifespan_ms=2 modules={len(sys.modules)} logging=2"]


def test_process_age_is_a_plausible_duration():
    age = startup.process_age_ms()
    if sys.platform.startswith("linux"):
        assert age is not None and 0 <= age < 7 * 24 * 3600 * 1000
    else:
        assert age is None
