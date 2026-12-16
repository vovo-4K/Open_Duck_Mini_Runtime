"""Off-robot tests for the IMU device interface (run: python3 test_imu_device.py)."""
import numpy as np

import imu_device as d
import raw_imu
from imu_trim import apply_trim


def test_duck_frame_matches_the_bno055_remap():
    # Chip axes, one at a time. upside down: X=-Y, Y=-X, Z=-Z.
    assert np.allclose(d.duck_frame([1.0, 0.0, 0.0], True), [0.0, -1.0, 0.0])
    assert np.allclose(d.duck_frame([0.0, 1.0, 0.0], True), [-1.0, 0.0, 0.0])
    assert np.allclose(d.duck_frame([0.0, 0.0, 1.0], True), [0.0, 0.0, -1.0])
    # Right side up: X=-Y, Y=+X, Z=+Z.
    assert np.allclose(d.duck_frame([1.0, 0.0, 0.0], False), [0.0, 1.0, 0.0])
    assert np.allclose(d.duck_frame([0.0, 1.0, 0.0], False), [-1.0, 0.0, 0.0])
    assert np.allclose(d.duck_frame([0.0, 0.0, 1.0], False), [0.0, 0.0, 1.0])


def test_unknown_imu_type_is_rejected_without_opening_a_chip():
    for kind in ("BNO999", "lis3dh"):
        try:
            d.open_imu_device(kind)
        except ValueError as e:
            assert "unknown IMU type" in str(e)
        else:
            raise AssertionError(kind)


def test_both_chips_are_registered():
    assert d._DEVICES["bno055"] is d.Bno055Device
    assert d._DEVICES["bno085"] is d.Bno085Device
    assert d.BNO08X_REPORT_INTERVAL_US <= 20000


def test_bno055_levels_ignore_mag_but_report_it():
    assert d.bno055_cal_levels((1, 3, 2, 0)) == (3, 2, "[sys=1 mag=0 ignored]")


def test_report_accuracy_is_the_low_two_bits():
    assert d.report_accuracy(bytearray([0x02, 0, 0x03])) == 3
    assert d.report_accuracy(bytearray([0x01, 0, 0xFE])) == 2
    assert d.report_accuracy(bytearray([0x01])) is None
    assert d.report_accuracy(None) is None


def test_time_prefix_is_skipped_and_the_sensor_report_kept():
    # Health check died on KeyError: 123. The cargo from the duck is 15 bytes:
    # 0x7B plus four time bytes, then a 10-byte accelerometer report (0x01).
    cargo = bytes.fromhex("7B05000000010B0200CE00800928FF")
    lengths = {0x01: 10, 0x02: 10}
    found = list(d.sensor_reports(cargo, lengths.__getitem__))
    assert [report_id for report_id, _body in found] == [0x01]
    assert found[0][1][0] == 0x01

    gyro = bytes.fromhex("7B00000000") + bytes([0x02]) + bytes(9)
    found = list(d.sensor_reports(gyro, lengths.__getitem__))
    assert [report_id for report_id, _body in found] == [0x02]

    # An id with no length stops the walk instead of raising.
    found = list(d.sensor_reports(bytes([0x55, 0x01]), lengths.__getitem__))
    assert found == []


def test_accuracy_hook_keeps_gyro_and_accel_only():
    seen = []

    class Chip:
        def _process_report(self, report_id, report_bytes):
            seen.append(report_id)

    chip = Chip()
    store = {}
    d.capture_report_accuracy(chip, store, gyro_id=0x02, accel_id=0x01)
    chip._process_report(0x02, bytearray([0x02, 0, 0x03]))
    chip._process_report(0x01, bytearray([0x01, 0, 0x01]))
    chip._process_report(0x03, bytearray([0x03, 0, 0x03]))
    assert {key: level for key, (_, level) in store.items()} == {0x02: 3, 0x01: 1}
    assert seen == [0x02, 0x01, 0x03]


def test_address_scan_prefers_4a_then_4b():
    assert d.choose_bno08x_addresses({0x4B, 0x28}) == [0x4B]
    assert d.choose_bno08x_addresses({0x4A, 0x4B}) == [0x4A, 0x4B]
    assert d.choose_bno08x_addresses({0x28}) == []
    assert d.choose_bno08x_addresses(None) == [0x4A, 0x4B]


def test_mounted_sample_remaps_both_vectors():
    gyro, accel = d.mounted_sample([1.0, 0.0, 0.0], [0.0, 0.0, 9.8], True)
    assert np.allclose(gyro, [0.0, -1.0, 0.0])
    assert np.allclose(accel, [0.0, 0.0, -9.8])
    assert d.mounted_sample(None, [0.0, 0.0, 9.8], False) is None


def test_wait_for_gyro_accel_needs_both_at_3():
    levels = [(3, 2, "not yet"), (3, 3, "ready")]
    n = {"i": 0}

    def read():
        row = levels[n["i"]]
        n["i"] += 1
        return row

    d.wait_for_gyro_accel(read, pause_s=0)
    assert n["i"] == 2


def test_bno085_accel_medium_is_ready_and_must_hold():
    assert d.Bno085Device.calibration_targets(None) == (3, 2)
    assert d.Bno085Device.calibration_stable_s(None) == 3.0
    # The reading that hung on the duck: gyro already 3, accel stuck at 2.
    times = iter([0.0, 0.0, 1.0, 1.0, 3.0, 3.0])
    n = {"i": 0}

    def read():
        n["i"] += 1
        return 3, 2, "[saved on the chip, mag ignored]"

    d.wait_for_gyro_accel(
        read, pause_s=0, gyro_ready=3, accel_ready=2, stable_s=3.0,
        clock=lambda: next(times),
    )
    assert n["i"] == 3


def test_run_calibration_saves_then_exits():
    class Dev:
        def __init__(self):
            self.began = False
            self.saved = False
            self.n = 0

        def begin_calibration(self):
            self.began = True

        def calibration_levels(self):
            self.n += 1
            if self.n < 2:
                return 1, 0, "warming"
            return 3, 3, "ready"

        def save_calibration(self):
            self.saved = True

    dev = Dev()
    try:
        d.run_calibration(dev, pause_s=0)
    except SystemExit:
        pass
    else:
        raise AssertionError("calibration must exit the process")
    assert dev.began and dev.saved and dev.n == 2


class _Fixed(d.ImuDevice):
    def __init__(self, gyro, accel):
        super().__init__(upside_down=True)
        self.gyro = np.array(gyro, dtype=float)
        self.accel = np.array(accel, dtype=float)
        self.prepared = None

    def prepare(self, calibrate=False):
        self.prepared = calibrate

    def read_gyro_accel(self):
        return self.gyro.copy(), self.accel.copy()


def test_reader_keeps_the_device_frame_and_then_trims():
    gyro = np.array([0.2, -0.4, 0.6])
    accel = np.array([1.0, 2.0, 9.0])
    device = _Fixed(gyro, accel)
    imu = raw_imu.Imu(
        50, upside_down=True, pitch_trim=0.1, roll_trim=-0.2, device=device,
    )
    assert device.prepared is False
    sample = imu._publish_reading(gyro, accel)
    assert np.allclose(sample["gyro"], apply_trim(gyro, imu.pitch_trim, imu.roll_trim))
    assert np.allclose(sample["accelero"], apply_trim(accel, imu.pitch_trim, imu.roll_trim))
    # The device already speaks the duck frame. A second remap would flip these.
    assert not np.allclose(sample["gyro"], d.duck_frame(gyro, True))


def test_imu_link_warning_is_throttled_and_reports_recovery():
    times = [0.0]
    lines = []
    diag = raw_imu.ImuDiag(
        warn_every_s=5.0, empty_warn_s=0.5,
        clock=lambda: times[0], warn=lines.append,
    )
    diag.note_exception(OSError("remote I/O error"))
    diag.note_exception(OSError("remote I/O error"))
    assert len(lines) == 1
    assert "remote I/O error" in lines[0]
    assert diag.comm_errors == 2
    times[0] = 5.0
    diag.note_exception(OSError("remote I/O error"))
    assert len(lines) == 2
    times[0] = 6.0
    diag.note_sample()
    assert "recovered" in lines[-1]
    assert diag.public()["failing"] is False
    assert diag.public()["comm_errors"] == 3
    # A different message is not already in the log, so it is not held back.
    times[0] = 6.1
    diag.note_exception(OSError("remote I/O error"))
    diag.note_exception(OSError("Errno 121"))
    assert "Errno 121" in lines[-1]
    n = len(lines)
    times[0] = 6.2
    diag.note_exception(OSError("Errno 121"))
    assert len(lines) == n


def test_imu_link_warns_once_when_samples_stay_missing():
    times = [0.0]
    lines = []
    diag = raw_imu.ImuDiag(
        warn_every_s=5.0, empty_warn_s=0.5,
        clock=lambda: times[0], warn=lines.append,
    )
    diag.note_empty()
    times[0] = 0.2
    diag.note_empty()
    assert lines == []
    times[0] = 0.5
    diag.note_empty()
    diag.note_empty()
    assert len(lines) == 1
    assert "no sample" in lines[0]
    assert diag.public()["failing"] is True
    assert diag.public()["comm_errors"] == 1
    times[0] = 6.0
    diag.note_empty()
    assert len(lines) == 2
    assert diag.comm_errors == 1
    diag.note_sample()
    assert diag.public()["failing"] is False
    diag.reset()
    assert diag.public() == {"comm_errors": 0, "last_error": "", "failing": False}


def test_reader_drops_an_impossible_sample():
    imu = raw_imu.Imu(50, device=_Fixed([0.0, 0.0, 0.0], [0.0, 0.0, 9.8]))
    assert imu._publish_reading(np.array([0.1, 40.0, 0.0]), np.array([0.0, 0.0, 9.8])) is None
    assert imu.glitches == 1


def test_default_prepare_does_nothing():
    class Bare(d.ImuDevice):
        def read_gyro_accel(self):
            return None

    assert Bare().prepare(calibrate=True) is None


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"OK - {n} imu_device tests passed")
