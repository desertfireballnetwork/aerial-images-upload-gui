"""Unit tests for UploadManager._adjust_worker_count (no QThread started)."""

import asyncio
import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock
import pytest
from unittest.mock import MagicMock, patch
from src.upload_manager import UploadManager
from src.stats_tracker import StatsTracker


@pytest.fixture()
def manager(mock_state_manager, stats_tracker):
    """An UploadManager ready for direct method calls (thread never started)."""
    m = UploadManager(
        upload_key="test-key",
        state_manager=mock_state_manager,
        stats_tracker=stats_tracker,
    )
    # Make measurement window immediate so tests don't have to wait
    m.MEASUREMENT_INTERVAL = 0
    return m


def _force_last_measurement(manager, seconds_ago: float = 60.0):
    """Set last_measurement_time far enough in the past to trigger a measurement."""
    manager.last_measurement_time = time.time() - seconds_ago


# ---------------------------------------------------------------------------
# set_manual_workers / set_auto_optimize
# ---------------------------------------------------------------------------


class TestWorkerConfiguration:
    def test_set_manual_workers_clamps_to_min(self, manager):
        manager.set_manual_workers(0)
        assert manager.current_workers == UploadManager.MIN_WORKERS

    def test_set_manual_workers_clamps_to_max(self, manager):
        manager.set_manual_workers(999)
        assert manager.current_workers == UploadManager.MAX_WORKERS

    def test_set_manual_workers_disables_auto_optimize(self, manager):
        manager.set_manual_workers(4)
        assert manager.auto_optimize is False
        assert manager.current_workers == 4

    def test_set_auto_optimize_true_resets_to_default(self, manager):
        manager.set_manual_workers(7)
        manager.set_auto_optimize(True)
        assert manager.auto_optimize is True
        assert manager.current_workers == UploadManager.DEFAULT_WORKERS

    def test_set_auto_optimize_false_uses_manual_workers(self, manager):
        manager.manual_workers = 5
        manager.set_auto_optimize(False)
        assert manager.auto_optimize is False
        assert manager.current_workers == 5


# ---------------------------------------------------------------------------
# _adjust_worker_count
# ---------------------------------------------------------------------------


class TestAdjustWorkerCount:
    def test_no_op_when_auto_optimize_disabled(self, manager):
        manager.set_manual_workers(2)
        initial = manager.current_workers
        manager._adjust_worker_count()
        assert manager.current_workers == initial

    def test_no_op_when_not_enough_time_elapsed(self, manager):
        manager.MEASUREMENT_INTERVAL = 9999
        manager.last_measurement_time = time.time()  # just now
        initial = manager.current_workers
        manager._adjust_worker_count()
        assert manager.current_workers == initial

    def test_first_call_records_measurement_no_change(self, manager):
        """First call has no prior throughput reference — should NOT change worker count."""
        manager.last_throughput = 0
        _force_last_measurement(manager)
        manager.stats_tracker.total_bytes_uploaded = 1024 * 100
        initial = manager.current_workers

        manager._adjust_worker_count()

        assert manager.current_workers == initial

    def test_throughput_improvement_increases_workers(self, manager):
        """When throughput improves >10%, worker count should increment."""
        manager.last_throughput = 1_000_000  # 1 MB/s baseline
        _force_last_measurement(manager)
        # Simulate 2 MB/s this interval → 100% improvement
        manager.stats_tracker.total_bytes_uploaded = 2_000_000
        manager.last_measurement_bytes = 0
        manager.last_measurement_time = time.time() - 1.0  # 1-second window

        signals = []
        manager.worker_count_changed.connect(lambda n: signals.append(n))

        manager._adjust_worker_count()

        assert manager.current_workers == UploadManager.DEFAULT_WORKERS + 1
        assert signals == [UploadManager.DEFAULT_WORKERS + 1]

    def test_throughput_degradation_decreases_workers(self, manager):
        """When throughput degrades >10%, worker count should decrement."""
        manager.last_throughput = 2_000_000  # 2 MB/s baseline
        manager.current_workers = 5
        _force_last_measurement(manager)
        # Simulate 1 MB/s this interval → 50% degradation
        manager.stats_tracker.total_bytes_uploaded = 1_000_000
        manager.last_measurement_bytes = 0
        manager.last_measurement_time = time.time() - 1.0

        signals = []
        manager.worker_count_changed.connect(lambda n: signals.append(n))

        manager._adjust_worker_count()

        assert manager.current_workers == 4
        assert signals == [4]

    def test_worker_count_does_not_exceed_max(self, manager):
        """Worker count should never exceed MAX_WORKERS."""
        manager.current_workers = UploadManager.MAX_WORKERS
        manager.last_throughput = 1_000_000
        _force_last_measurement(manager)
        manager.stats_tracker.total_bytes_uploaded = 5_000_000
        manager.last_measurement_bytes = 0
        manager.last_measurement_time = time.time() - 1.0

        manager._adjust_worker_count()

        assert manager.current_workers == UploadManager.MAX_WORKERS

    def test_worker_count_does_not_go_below_min(self, manager):
        """Worker count should never drop below MIN_WORKERS."""
        manager.current_workers = UploadManager.MIN_WORKERS
        manager.last_throughput = 2_000_000
        _force_last_measurement(manager)
        manager.stats_tracker.total_bytes_uploaded = 100  # near-zero throughput
        manager.last_measurement_bytes = 0
        manager.last_measurement_time = time.time() - 1.0

        manager._adjust_worker_count()

        assert manager.current_workers == UploadManager.MIN_WORKERS

    def test_small_throughput_change_does_not_adjust(self, manager):
        """A change within the improvement threshold leaves worker count unchanged."""
        manager.last_throughput = 1_000_000
        _force_last_measurement(manager)
        # 1.05 MB/s → 5% improvement (below 10% threshold)
        manager.stats_tracker.total_bytes_uploaded = 1_050_000
        manager.last_measurement_bytes = 0
        manager.last_measurement_time = time.time() - 1.0
        initial = manager.current_workers

        manager._adjust_worker_count()

        assert manager.current_workers == initial

    def test_measurement_state_updated_after_call(self, manager):
        """After calling _adjust_worker_count, last_measurement_time and bytes are updated."""
        _force_last_measurement(manager)
        manager.stats_tracker.total_bytes_uploaded = 500_000

        manager._adjust_worker_count()

        assert manager.last_measurement_bytes == 500_000
        assert manager.last_measurement_time == pytest.approx(time.time(), abs=1.0)


# ---------------------------------------------------------------------------
# _is_permanent_failure
# ---------------------------------------------------------------------------


class TestIsPermanentFailure:
    def test_http_400_is_permanent(self, manager):
        assert manager._is_permanent_failure("HTTP 400: Bad Request") is True

    def test_http_404_is_permanent(self, manager):
        assert manager._is_permanent_failure("HTTP 404: Not Found") is True

    def test_http_403_is_permanent(self, manager):
        assert manager._is_permanent_failure("HTTP 403: Forbidden") is True

    def test_http_422_is_permanent(self, manager):
        assert manager._is_permanent_failure("HTTP 422: Unprocessable Entity") is True

    def test_http_500_is_not_permanent(self, manager):
        assert manager._is_permanent_failure("HTTP 500: Internal Server Error") is False

    def test_http_502_is_not_permanent(self, manager):
        assert manager._is_permanent_failure("HTTP 502: Bad Gateway") is False

    def test_network_error_is_not_permanent(self, manager):
        assert manager._is_permanent_failure("connection refused") is False

    def test_error_body_is_not_permanent(self, manager):
        assert manager._is_permanent_failure("ERROR - something") is False


@pytest.mark.asyncio
async def test_upload_single_image_uses_image_upload_key(tmp_path, manager):
    """Upload/check calls must use the per-image upload_key from DB row data."""
    image_file = tmp_path / "img.jpg"
    image_file.write_bytes(b"abc")

    image_data = {
        "id": 1,
        "filename": "img.jpg",
        "staging_path": str(image_file),
        "image_type": "survey",
        "upload_key": "survey-key-row",
        "file_size": 3,
    }

    client = MagicMock()
    client.check_image_uploaded = AsyncMock(return_value=False)
    client.upload_image = AsyncMock(return_value=(True, "SUCCESS"))

    result = await manager._upload_single_image(client, image_data)

    assert result is True
    client.check_image_uploaded.assert_called_once_with("survey-key-row", "img.jpg")
    client.upload_image.assert_called_once()
    call_args = client.upload_image.call_args.args
    assert call_args[0] == "survey-key-row"
    assert call_args[1] == "survey"
    assert isinstance(call_args[2], Path)


@pytest.mark.asyncio
async def test_upload_single_image_missing_upload_key_fails_fast(tmp_path, manager):
    """Legacy rows without upload_key are failed without any API calls."""
    image_file = tmp_path / "img.jpg"
    image_file.write_bytes(b"abc")

    image_data = {
        "id": 2,
        "filename": "img.jpg",
        "staging_path": str(image_file),
        "image_type": "survey",
        "upload_key": "",
        "file_size": 3,
    }

    client = MagicMock()
    client.check_image_uploaded = AsyncMock()
    client.upload_image = AsyncMock()

    result = await manager._upload_single_image(client, image_data)

    assert result is False
    assert client.check_image_uploaded.call_count == 0
    assert client.upload_image.call_count == 0


# ---------------------------------------------------------------------------
# delete_staging_after_upload
# ---------------------------------------------------------------------------


def _image_data(image_file: Path, image_id: int = 1) -> dict:
    return {
        "id": image_id,
        "filename": image_file.name,
        "staging_path": str(image_file),
        "image_type": "survey",
        "upload_key": "survey-key-row",
        "file_size": image_file.stat().st_size,
    }


class TestDeleteStagingAfterUpload:
    def test_default_flag_is_false(self, manager):
        assert manager.delete_staging_after_upload is False

    @pytest.mark.asyncio
    async def test_success_keeps_staging_file_by_default(self, tmp_path, manager):
        image_file = tmp_path / "keep.jpg"
        image_file.write_bytes(b"abc")

        client = MagicMock()
        client.check_image_uploaded = AsyncMock(return_value=False)
        client.upload_image = AsyncMock(return_value=(True, "SUCCESS"))

        result = await manager._upload_single_image(client, _image_data(image_file))

        assert result is True
        assert image_file.exists()

    @pytest.mark.asyncio
    async def test_success_deletes_staging_file_when_flag_true(
        self, tmp_path, mock_state_manager, stats_tracker
    ):
        image_file = tmp_path / "delete.jpg"
        image_file.write_bytes(b"abc")

        m = UploadManager(
            upload_key="test-key",
            state_manager=mock_state_manager,
            stats_tracker=stats_tracker,
            delete_staging_after_upload=True,
        )

        client = MagicMock()
        client.check_image_uploaded = AsyncMock(return_value=False)
        client.upload_image = AsyncMock(return_value=(True, "SUCCESS"))

        result = await m._upload_single_image(client, _image_data(image_file))

        assert result is True
        assert not image_file.exists()

    @pytest.mark.asyncio
    async def test_already_uploaded_keeps_staging_file_by_default(self, tmp_path, manager):
        image_file = tmp_path / "already.jpg"
        image_file.write_bytes(b"abc")

        client = MagicMock()
        client.check_image_uploaded = AsyncMock(return_value=True)
        client.upload_image = AsyncMock()

        result = await manager._upload_single_image(client, _image_data(image_file))

        assert result is True
        assert image_file.exists()
        assert client.upload_image.call_count == 0

    @pytest.mark.asyncio
    async def test_already_uploaded_deletes_staging_file_when_flag_true(
        self, tmp_path, mock_state_manager, stats_tracker
    ):
        image_file = tmp_path / "already-delete.jpg"
        image_file.write_bytes(b"abc")

        m = UploadManager(
            upload_key="test-key",
            state_manager=mock_state_manager,
            stats_tracker=stats_tracker,
            delete_staging_after_upload=True,
        )

        client = MagicMock()
        client.check_image_uploaded = AsyncMock(return_value=True)
        client.upload_image = AsyncMock()

        result = await m._upload_single_image(client, _image_data(image_file))

        assert result is True
        assert not image_file.exists()
        assert client.upload_image.call_count == 0


# ---------------------------------------------------------------------------
# Retry schedule
# ---------------------------------------------------------------------------

TRANSIENT_WAITS = [2, 8, 32, 128, 512, 2048, 8192, 32768]
OTHER_WAITS = [2, 8, 32, 128]


@pytest.fixture()
def image_file(tmp_path):
    f = tmp_path / "img.jpg"
    f.write_bytes(b"abc")
    return f


@pytest.fixture()
def recorded_waits(manager, monkeypatch):
    """Replace real waiting with a record of the requested delays."""
    waits = []

    async def _record(delay):
        waits.append(delay)
        return True

    monkeypatch.setattr(manager, "_backoff", _record)
    return waits


def _client(**upload_image_kwargs):
    client = MagicMock()
    client.check_image_uploaded = AsyncMock(return_value=False)
    client.upload_image = AsyncMock(**upload_image_kwargs)
    return client


class TestRetrySchedule:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "message, expected_waits",
        [
            ("HTTP 500: Internal Server Error", TRANSIENT_WAITS),
            ("HTTP 503: Service Unavailable", TRANSIENT_WAITS),
            ("Network error: dropped", TRANSIENT_WAITS),
            ("Network error: TimeoutError", TRANSIENT_WAITS),
            ("ERROR - something", OTHER_WAITS),
            ("[Errno 2] No such file or directory", OTHER_WAITS),
            ("HTTP 404: Not Found", []),
        ],
    )
    async def test_waits_until_exhausted(
        self, manager, image_file, recorded_waits, message, expected_waits
    ):
        failures = []
        manager.upload_failed.connect(lambda name, error: failures.append((name, error)))
        client = _client(return_value=(False, message))

        assert await manager._upload_single_image(client, _image_data(image_file)) is False

        assert recorded_waits == expected_waits
        assert client.upload_image.await_count == len(expected_waits) + 1
        assert failures == [("img.jpg", message)]

    @pytest.mark.asyncio
    async def test_mixed_failures_use_separate_counters(self, manager, image_file, recorded_waits):
        """Network and 5xx failures share one schedule; other failures don't advance it."""
        client = _client(
            side_effect=[
                (False, "Network error: dropped"),
                (False, "HTTP 503: Service Unavailable"),
                (False, "ERROR - something"),
                (False, "HTTP 500: Internal Server Error"),
                (True, "SUCCESS"),
            ]
        )

        assert await manager._upload_single_image(client, _image_data(image_file)) is True
        assert recorded_waits == [2, 8, 2, 32]

    @pytest.mark.asyncio
    async def test_unexpected_exception_is_retried(self, manager, image_file, recorded_waits):
        client = _client(side_effect=[RuntimeError("boom"), (True, "SUCCESS")])

        assert await manager._upload_single_image(client, _image_data(image_file)) is True
        assert recorded_waits == [2]


class TestBackoff:
    @pytest.mark.asyncio
    async def test_waits_full_delay(self, manager):
        started = time.monotonic()
        assert await manager._backoff(0.2) is True
        assert time.monotonic() - started >= 0.2

    @pytest.mark.asyncio
    async def test_stop_ends_wait_early(self, manager):
        waiting = asyncio.create_task(manager._backoff(3600))
        await asyncio.sleep(0.05)
        manager.stop()
        assert await asyncio.wait_for(waiting, timeout=5) is False

    @pytest.mark.asyncio
    async def test_retry_is_held_while_paused(self, manager):
        manager.PAUSE_POLL_INTERVAL = 0.01
        manager.pause()
        waiting = asyncio.create_task(manager._backoff(0))
        await asyncio.sleep(0.1)
        assert not waiting.done()
        manager.resume()
        assert await asyncio.wait_for(waiting, timeout=5) is True


# ---------------------------------------------------------------------------
# _upload_loop / run
# ---------------------------------------------------------------------------


@pytest.fixture()
def fake_api(monkeypatch):
    """Replace APIClient with a mock whose uploads succeed."""
    client = _client(return_value=(True, "SUCCESS"))
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr("src.upload_manager.APIClient", lambda base_url: context)
    return client


@pytest.fixture()
def staged_images(mock_state_manager, tmp_path):
    for i in range(3):
        f = tmp_path / f"img_{i}.jpg"
        f.write_bytes(b"abc")
        mock_state_manager.add_image(
            filename=f.name,
            staging_path=str(f),
            upload_key="survey-key-row",
            image_type="survey",
            file_size=3,
        )


@pytest.mark.asyncio
async def test_batch_finishes_after_worker_count_is_lowered(
    manager, mock_state_manager, fake_api, staged_images
):
    """Auto-optimise lowering the count mid-batch must not leave workers waiting forever."""
    manager.MEASUREMENT_INTERVAL = 30  # only the adjustment forced below takes effect
    manager.PROGRESS_TICK_INTERVAL = 0.01
    manager.last_measurement_time = time.time()
    finished = []
    manager.finished.connect(lambda: finished.append(True))

    async def _upload(*_args):
        if manager.current_workers == UploadManager.DEFAULT_WORKERS:
            _force_last_measurement(manager)
            manager.last_throughput = 1e12
            manager._adjust_worker_count()
        return True, "SUCCESS"

    fake_api.upload_image.side_effect = _upload

    await asyncio.wait_for(manager._upload_loop(), timeout=10)

    assert manager.current_workers == UploadManager.DEFAULT_WORKERS - 1
    assert finished == [True]
    assert mock_state_manager.get_image_counts()["uploaded"] == 3


class TestRunKeepsAwake:
    @pytest.fixture()
    def awake_events(self, monkeypatch):
        """Record entry to and exit from keep_awake with the calling thread."""
        events = []

        @contextmanager
        def _recorder():
            events.append(("held", threading.get_ident()))
            try:
                yield
            finally:
                events.append(("released", threading.get_ident()))

        monkeypatch.setattr("src.upload_manager.keep_awake", _recorder)
        return events

    @pytest.mark.parametrize("outcome", ["finish", "stop", "crash"])
    def test_held_during_upload_and_released(
        self, manager, fake_api, staged_images, awake_events, outcome
    ):
        manager.PROGRESS_TICK_INTERVAL = 0.01
        held_during_upload = []

        async def _upload(*_args):
            held_during_upload.append([name for name, _ in awake_events] == ["held"])
            if outcome == "stop":
                manager.stop()
            return True, "SUCCESS"

        fake_api.upload_image.side_effect = _upload
        if outcome == "crash":
            manager.state_manager = MagicMock()
            manager.state_manager.reset_stuck_uploading.side_effect = RuntimeError("boom")

        worker = threading.Thread(target=manager.run, daemon=True)
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive()

        assert [name for name, _ in awake_events] == ["held", "released"]
        assert {ident for _, ident in awake_events} == {worker.ident}
        if outcome != "crash":
            assert held_during_upload and all(held_during_upload)


class TestSuspendGapLog:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("jump, expect_warning", [(600, True), (0, False)])
    async def test_clock_jump_between_ticks(
        self, manager, fake_api, staged_images, monkeypatch, caplog, jump, expect_warning
    ):
        """A 10-minute jump while uploading is logged; normal ticks are not."""
        manager.set_manual_workers(1)
        manager.PROGRESS_TICK_INTERVAL = 0.01
        offset = [0]
        fake_time = MagicMock(wraps=time)
        fake_time.time.side_effect = lambda: time.time() + offset[0]
        monkeypatch.setattr("src.upload_manager.time", fake_time)

        async def _upload(*_args):
            offset[0] = jump
            await asyncio.sleep(0.05)
            return True, "SUCCESS"

        fake_api.upload_image.side_effect = _upload

        with caplog.at_level(logging.WARNING, logger="src.upload_manager"):
            await asyncio.wait_for(manager._upload_loop(), timeout=10)

        assert ("may have been asleep" in caplog.text) is expect_warning
