"""Tests for the stay-awake request."""

import sys

import pytest

from src import power
from src.power import ES_CONTINUOUS, ES_DISPLAY_REQUIRED, ES_SYSTEM_REQUIRED, keep_awake

HELD = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED


@pytest.mark.skipif(sys.platform != "win32", reason="needs the real Windows API")
class TestRealWindowsApi:
    """SetThreadExecutionState returns the previous state, so it can be read back."""

    def test_flags_are_held_then_cleared(self):
        with keep_awake():
            # Setting the same flags again reports what keep_awake set
            assert power._set_execution_state(HELD) == HELD
        assert power._set_execution_state(ES_CONTINUOUS) == ES_CONTINUOUS

    def test_flags_are_cleared_after_exception(self):
        with pytest.raises(RuntimeError):
            with keep_awake():
                raise RuntimeError("boom")
        assert power._set_execution_state(ES_CONTINUOUS) == ES_CONTINUOUS


class TestMocked:
    def test_requests_then_releases_on_windows(self, monkeypatch):
        calls = []
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(
            power, "_set_execution_state", lambda flags: calls.append(flags) or ES_CONTINUOUS
        )
        with keep_awake():
            assert calls == [HELD]
        assert calls == [HELD, ES_CONTINUOUS]

    @pytest.mark.parametrize("error", [None, OSError("unavailable")])
    def test_failed_request_does_not_raise(self, monkeypatch, caplog, error):
        def _fail(flags):
            if error:
                raise error
            return 0

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(power, "_set_execution_state", _fail)
        ran = False
        with keep_awake():
            ran = True
        assert ran
        assert "stay-awake" in caplog.text

    def test_does_nothing_off_windows(self, monkeypatch):
        calls = []
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(power, "_set_execution_state", calls.append)
        with keep_awake():
            pass
        assert calls == []
