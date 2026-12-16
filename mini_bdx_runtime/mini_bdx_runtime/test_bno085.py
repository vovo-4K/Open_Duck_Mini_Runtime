"""Off-robot BNO085 regression tests. Run with python3 test_bno085.py."""
import io
import os
import sys
import threading
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

import imu_device as d
import raw_imu


class Chip:
    """A property read can deliver a batch, raise, or return a cached value."""

    def __init__(self, bus, address):
        self.address = address
        self.enabled = []
        self.saved = False
        self.values = {1: (0, 0, 9.81), 2: (0, 0, 0)}
        self.poll = lambda: None
        self.poll_accel = lambda: None

    def enable_feature(self, feature, interval):
        self.enabled.append((feature, interval))

    def _process_report(self, report_id, body):
        self.values[report_id] = (body[4], 0, 0)

    def batch(self, *reports):
        data = bytes.fromhex("FB00000000") + b"".join(reports)
        self._handle_packet(SimpleNamespace(data=data))

    @property
    def gyro(self):
        self.poll()
        return self.values[2]

    @property
    def acceleration(self):
        self.poll_accel()
        return self.values[1]

    def begin_calibration(self):
        pass

    def save_calibration_data(self):
        self.saved = True


def report(sensor, level, value):
    return bytes([sensor, 0, level, 0, value]) + bytes(5)


def device():
    driver = SimpleNamespace(BNO_REPORT_ACCELEROMETER=1, BNO_REPORT_GYROSCOPE=2,
                             _report_length={1: 10, 2: 10}.__getitem__)
    modules = {
        "board": SimpleNamespace(SCL=0, SDA=1),
        "busio": SimpleNamespace(I2C=lambda *_: SimpleNamespace(scan=lambda: [0x4B])),
        "adafruit_bno08x": driver,
        "adafruit_bno08x.i2c": SimpleNamespace(BNO08X_I2C=Chip),
    }
    with patch.dict(sys.modules, modules):
        return d.Bno085Device(upside_down=False)


def test_worker_keeps_reading_without_a_consumer():
    dev = device()
    assert dev.chip.address == 0x4B
    assert dev.chip.enabled == [(1, 10000), (2, 10000)]
    done = threading.Event()
    reads = []

    def poll():
        if len(reads) == 5:
            done.set()
            raise SystemExit  # end the test worker
        reads.append(1)
        dev.chip.batch(report(1, 2, 9), report(2, 3, len(reads)))

    dev.chip.poll = poll
    imu = raw_imu.Imu(50, device=dev)
    assert imu._period == 0.01
    assert done.wait(timeout=1), "worker blocked waiting for get_data()"
    assert np.allclose(imu.get_data()["gyro"], [0, 5, 0])
    assert np.allclose(imu.get_data()["accelero"], [0, 9, 0])
    assert imu.sample_age_ms() >= 0


def test_split_reports_and_cached_values():
    dev = device()
    assert dev.read_gyro_accel() is None
    dev.chip.batch(report(1, 2, 9))
    assert dev.read_gyro_accel() is None
    dev.chip.batch(report(2, 3, 5))
    gyro, accel = dev.read_gyro_accel()
    assert np.allclose(gyro, [0, 5, 0])
    assert np.allclose(accel, [0, 9, 0])
    assert dev.read_gyro_accel() is None


def test_gyro_arriving_in_accel_getter_is_used_on_next_poll():
    dev = device()
    dev.chip.poll_accel = lambda: dev.chip.batch(report(1, 2, 9), report(2, 3, 5))
    assert dev.read_gyro_accel() is None
    dev.chip.poll_accel = lambda: None
    gyro, accel = dev.read_gyro_accel()
    assert np.allclose(gyro, [0, 5, 0])
    assert np.allclose(accel, [0, 9, 0])


def test_invalid_batch_keeps_valid_prefix_and_counts_drop():
    dev = device()
    dev.chip.batch(report(1, 2, 9), bytes([2, 1]))
    dev.chip.batch(bytes([0x55]))
    assert dev.invalid_batches == 2
    assert dev.read_gyro_accel() is None
    dev.chip.batch(report(2, 3, 4))
    assert dev.read_gyro_accel() is not None


def test_read_failure_reaches_diagnostics_and_invalidates_partial_pair():
    dev = device()
    dev.chip.batch(report(1, 2, 9))
    assert dev.read_gyro_accel() is None
    calls = iter([RuntimeError("packet read failed"), None, SystemExit()])

    def poll():
        error = next(calls)
        if error is not None:
            raise error
        dev.chip.batch(report(2, 3, 4))

    dev.chip.poll = poll
    with patch.object(raw_imu, "Thread"):
        imu = raw_imu.Imu(50, device=dev)
    try:
        imu.imu_worker()
    except SystemExit:
        pass
    assert imu.diag.comm_errors == 1
    assert imu.diag.last_error == "packet read failed"
    assert imu.empty_reads == 1
    assert imu.sample_age_ms() is None


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        assert self.now < 45, "calibration never finished"


def test_stale_gyro_cannot_be_paired_with_new_acceleration():
    dev = device()
    clock = Clock()
    with patch.object(d, "time", clock):
        dev.chip.batch(report(2, 3, 1))
        clock.sleep(0.5)
        dev.chip.batch(report(1, 2, 9))
        assert dev.read_gyro_accel() is None


def test_calibration_restarts_hold_after_read_error():
    dev = device()
    clock = Clock()
    failed = False

    def poll():
        nonlocal failed
        if not failed and clock.now >= 2.5:
            failed = True
            raise OSError(121, "remote I/O error")
        dev.chip.batch(report(1, 2, 9), report(2, 3, 1))

    dev.chip.poll = poll
    calibrate(dev, clock)
    assert failed
    assert 35.5 <= clock.now < 35.7  # gyro restarts, then six 5s poses


def test_calibration_restarts_hold_after_cached_reports():
    dev = device()
    clock = Clock()
    polls = []

    def poll():
        polls.append(clock.now)
        if 2 <= clock.now < 3:
            return  # both getters still have cached good values
        dev.chip.batch(report(1, 2, 9), report(2, 3, 1))

    dev.chip.poll = poll
    calibrate(dev, clock)
    assert 36 <= clock.now < 36.2
    assert len(polls) >= 3600


def calibrate(dev, clock, stdin=None):
    output = io.StringIO()
    with patch.object(d, "time", clock), patch.object(sys, "stdin", stdin), redirect_stdout(output):
        try:
            dev.prepare(calibrate=True)
        except SystemExit as exc:
            assert exc.code in (0, None)
        else:
            raise AssertionError("calibration must exit")
    assert dev.chip.saved
    return output.getvalue()


def test_stages_independent_and_all_six_prompts_before_automatic_save():
    dev = device()
    clock = Clock()

    def poll():
        # The two targets are never reached at the same time.
        gyro, accel = (3, 0) if clock.now < 3.1 else (1, 2)
        dev.chip.batch(report(1, accel, 9), report(2, gyro, 1))

    dev.chip.poll = poll
    log = calibrate(dev, clock, io.StringIO("s"))
    assert log.index("1/2 Gyroscope") < log.index("2/2 Accelerometer") < log.index("Pose 1/6")
    assert log.count("Pose ") == 6 and "Press S" not in log
    for i, pose in enumerate(dev.POSES, 1):
        assert f"Pose {i}/6: {pose}" in log
    assert 33 <= clock.now < 33.2


def test_accel_hold_restarts_after_error_or_gap_and_prompts_repeat():
    for fault in ("error", "gap", "low"):
        dev = device()
        clock = Clock()

        def poll():
            if 32 <= clock.now < 33:
                if fault == "error":
                    raise RuntimeError("read failed")
                if fault == "gap":
                    return
                dev.chip.batch(report(1, 1, 9), report(2, 3, 1))
            else:
                dev.chip.batch(report(1, 2, 9), report(2, 3, 1))

        dev.chip.poll = poll
        log = calibrate(dev, clock)
        assert log.count("Pose 1/6") == 2
        assert 36 <= clock.now < 36.1


def test_terminal_save_below_target_and_abort_restore_settings():
    if os.name != "posix":
        return
    import termios

    for abort in (False, True):
        dev = device()
        clock = Clock()
        master, slave = os.openpty()
        with os.fdopen(master, "wb", buffering=0) as keyboard, os.fdopen(slave) as terminal:
            original = termios.tcgetattr(slave)
            sent = False

            def poll():
                nonlocal sent
                if clock.now > 4 and not sent:
                    sent = True
                    if abort:
                        raise KeyboardInterrupt
                    keyboard.write(b"xS")  # no Enter
                    raise OSError("no fresh sample")
                if sent and clock.now < 4.5:
                    return
                dev.chip.batch(report(1, 1, 9), report(2, 3, 1))

            dev.chip.poll = poll
            try:
                log = calibrate(dev, clock, terminal)
            except KeyboardInterrupt:
                assert abort and not dev.chip.saved
            else:
                assert "[S] Save now" in log
                assert not abort and "Manual save requested at accel=1" in log
                assert 4.5 <= clock.now < 4.6
            assert termios.tcgetattr(slave) == original


if __name__ == "__main__":
    tests = [fn for name, fn in globals().items() if name.startswith("test_")]
    for test in tests:
        test()
    print(f"OK - {len(tests)} BNO085 tests passed")
