"""IMU chip interface.

The walk reads gyro (rad/s) and acceleration (m/s^2) from `raw_imu.Imu`. That
class owns the thread, the glitch filter and the mounting trim. The chip behind
it only has to hand back one sample, already in the duck frame.

`duck_frame` is that frame: the same axis map the BNO055 applies in its remap
registers. A chip with no remap register (BNO085) uses the function. A chip
that remaps itself (BNO055) must not apply it a second time.

Both chips use the same 0..3 quality scale for gyro and accel. The BNO055 is
ready at 3. The BNO085 accelerometer settles at 2 and rarely reports 3.
`run_calibration` waits for that chip's bar, then asks the chip to persist.
Persisting is not shared: the BNO055 writes offset registers out to
~/imu_calib_data.pkl and the host uploads them on every start; the BNO085
writes its dynamic calibration into its own flash.
"""
import os
import pickle
import sys
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager

import numpy as np

# Calibration offsets live in HOME so they load no matter what cwd the walk is
# launched from (a relative path silently ran the IMU uncalibrated otherwise). We
# still fall back to a cwd-local file so an existing calibration keeps working.
CALIB_FILENAME = "imu_calib_data.pkl"
CALIB_PATH = os.path.join(os.path.expanduser("~"), CALIB_FILENAME)

# 100 Hz. The library default is 50 ms (20 Hz), which is slower than the walk.
BNO08X_REPORT_INTERVAL_US = 10000
BNO08X_MAX_GAP_S = 0.1  # allow jitter and split reports, never hold across a long gap
BNO08X_ADDRESSES = (0x4A, 0x4B)


def duck_frame(vector, upside_down):
    """Map a chip-frame 3-vector into the duck frame.

    Matches the BNO055 axis_remap (source axis, then sign):

    upside down:  X=-Y, Y=-X, Z=-Z
    right side up: X=-Y, Y=+X, Z=+Z
    """
    x, y, z = np.asarray(vector, dtype=float)
    if upside_down:
        return np.array([-y, -x, -z], dtype=float)
    return np.array([-y, x, z], dtype=float)


def report_accuracy(report_bytes):
    """SH-2 accuracy from an input report: byte 2, low two bits, 0..3.
    None when the buffer is too short to carry it."""
    if report_bytes is None or len(report_bytes) <= 2:
        return None
    return report_bytes[2] & 0b11


def capture_report_accuracy(chip, store, gyro_id, accel_id):
    """Remember gyro and accel accuracy bits as reports are parsed.

    The Adafruit BNO08x driver folds every report's accuracy into one
    magnetometer field, so `calibration_status` is not the gyro or the accel.
    The byte itself is still on the report. `store` is a dict of report id to
    the host receive time and the last 0..3 level.
    """
    original = chip._process_report
    watched = (gyro_id, accel_id)

    def _process_report(report_id, report_bytes):
        original(report_id, report_bytes)
        level = report_accuracy(report_bytes) if report_id in watched else None
        if level is not None:
            store[report_id] = (time.monotonic(), level)

    chip._process_report = _process_report


# SH-2 starts every channel-3 batch with a 5-byte time record. The manual's
# ids are 0xFB (base timestamp) and 0xFA (rebase). The duck sends 0x7B in
# that first byte: 0xFB with bit 7 clear. The sensor report follows in the
# same cargo, so the prefix has to be stepped over, not waited out.
_BATCH_TIME_RECORD = {0x7B: 5, 0xFB: 5, 0xFA: 5}


def sensor_reports(data, report_length, on_invalid=None):
    """Yield (report id, body) for the sensor reports in one channel-3 cargo.

    A time prefix is skipped. An id whose length is unknown ends the walk:
    the rest of the cargo cannot be aligned, and raising would kill startup
    the way the Adafruit splitter does on KeyError.
    """
    index = 0
    size = len(data)
    while index < size:
        report_id = data[index]
        length = _BATCH_TIME_RECORD.get(report_id)
        if length is None:
            try:
                length = report_length(report_id)
            except KeyError:
                length = 0
        end = index + length
        if length <= 0 or end > size:
            if on_invalid is not None:
                on_invalid()
            return
        if report_id not in _BATCH_TIME_RECORD:
            yield report_id, data[index:end]
        index = end


def ignore_unknown_reports(chip, on_invalid=None):
    """Replace the driver's packet handler so a 0x7B time prefix is skipped
    and the sensor report in the same cargo is parsed."""
    import adafruit_bno08x

    def _handle_packet(packet):
        # The driver also passes control messages here. Count parse failures
        # only for sensor batches, which start with a time record.
        data = packet.data
        sensor_batch = len(data) and data[0] in _BATCH_TIME_RECORD
        for report_id, body in sensor_reports(
            data, adafruit_bno08x._report_length, on_invalid if sensor_batch else None
        ):
            chip._process_report(report_id, body)

    chip._handle_packet = _handle_packet


def choose_bno08x_addresses(found):
    """I2C addresses to try. `found` is the set from a bus scan, or None when
    the scan itself failed (then both candidate addresses are tried)."""
    if found is None:
        return list(BNO08X_ADDRESSES)
    return [addr for addr in BNO08X_ADDRESSES if addr in found]


def bno055_cal_levels(status):
    """(gyro, accel, note) from a BNO055 calibration_status tuple.
    The tuple is (system, gyro, accel, mag). Mag is reported and not required."""
    sysc, gyroc, accelc, magc = status
    return gyroc, accelc, f"[sys={sysc} mag={magc} ignored]"


def _sample_or_none(gyro, accel):
    if gyro is None or accel is None:
        return None
    gyro = np.array(gyro, dtype=float).copy()
    accel = np.array(accel, dtype=float).copy()
    try:
        if gyro.shape != (3,) or accel.shape != (3,):
            return None
        if gyro.any() is None or accel.any() is None:
            return None
    except Exception:
        return None
    return gyro, accel


def mounted_sample(gyro, accel, upside_down):
    """A sample already mapped into the duck frame, or None."""
    if gyro is None or accel is None:
        return None
    return _sample_or_none(
        duck_frame(gyro, upside_down), duck_frame(accel, upside_down)
    )


def wait_for_gyro_accel(read_status, pause_s=0.5):
    """BNO055 reports both accuracy levels together. Ignore the magnetometer."""
    print("=== IMU calibration ===")
    print("The walk policy only uses GYRO + ACCEL, so we calibrate those and")
    print("IGNORE the magnetometer (motors disturb it and it never converges).")
    print("  GYRO  : hold the duck perfectly still for a few seconds")
    print("  ACCEL : hold it in several stable poses (each side/face down),")
    print("          pausing a couple seconds on each, until accel reaches 3")
    print("Ctrl+C aborts. Completes once gyro and accel both reach 3.")
    while True:
        gyro, accel, note = read_status()
        print(f"  status  gyro={gyro}  accel={accel}  (need gyro 3, accel 3)   {note}")
        if gyro >= 3 and accel >= 3:
            print("Gyro + accel calibrated.")
            return
        time.sleep(pause_s)


@contextmanager
def _calibration_keys():
    """Poll a real terminal without blocking I2C or disabling Ctrl+C."""
    if not sys.stdin or not sys.stdin.isatty() or os.name != "posix":
        raise SystemExit("BNO085 calibration needs an interactive terminal (use ssh -t).")

    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)

    def read_key():
        if select.select([fd], [], [], 0)[0]:
            return os.read(fd, 1).lower()
        return None

    try:
        tty.setcbreak(fd)
        yield read_key
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, original)


def run_calibration(device, pause_s=0.5):
    """Run the chip's interactive procedure, save once, then exit calibrate_imu.py."""
    device.begin_calibration()
    device.wait_for_calibration(pause_s)
    device.save_calibration()
    raise SystemExit


class ImuDevice(ABC):
    """One IMU chip. `read_gyro_accel` is in the duck frame, or None if this
    read has no sample yet."""

    def __init__(self, upside_down=True):
        self.upside_down = bool(upside_down)

    @abstractmethod
    def read_gyro_accel(self):
        """Return (gyro, accel) length-3 arrays, or None."""

    def prepare(self, calibrate=False):
        """Upload saved calibration, or run interactive calibration and exit.
        Default: the chip needs nothing from the host."""
        return None

    def begin_calibration(self):
        return None

    def calibration_levels(self):
        """(gyro_level, accel_level, note) or None between reports.
        Levels are 0..3 or None on a read error.
        """
        raise NotImplementedError

    def wait_for_calibration(self, pause_s):
        wait_for_gyro_accel(self.calibration_levels, pause_s)

    def save_calibration(self):
        return None


class Bno055Device(ImuDevice):
    """BNO055 over I2C. Axis remap is done by the chip. Gyro and accel offsets
    are written into the chip at start; the chip applies them to the registers
    the walk reads. The profile itself lives in ~/imu_calib_data.pkl."""

    def __init__(self, upside_down=True):
        super().__init__(upside_down=upside_down)
        import board
        import busio
        import adafruit_bno055

        self._bno = adafruit_bno055
        i2c = busio.I2C(board.SCL, board.SDA)
        self.chip = adafruit_bno055.BNO055_I2C(i2c)
        # NDOF so the chip's own calibration is applied to gyro and accel.
        self.chip.mode = adafruit_bno055.NDOF_MODE
        self._set_axis_remap()

    def _set_axis_remap(self):
        """Same map as duck_frame(). Applied once, inside the chip."""
        bno = self._bno
        if self.upside_down:
            self.chip.axis_remap = (
                bno.AXIS_REMAP_Y,
                bno.AXIS_REMAP_X,
                bno.AXIS_REMAP_Z,
                bno.AXIS_REMAP_NEGATIVE,
                bno.AXIS_REMAP_NEGATIVE,
                bno.AXIS_REMAP_NEGATIVE,
            )
        else:
            self.chip.axis_remap = (
                bno.AXIS_REMAP_Y,
                bno.AXIS_REMAP_X,
                bno.AXIS_REMAP_Z,
                bno.AXIS_REMAP_NEGATIVE,
                bno.AXIS_REMAP_POSITIVE,
                bno.AXIS_REMAP_POSITIVE,
            )

    def prepare(self, calibrate=False):
        if calibrate:
            run_calibration(self)
        self._load_calibration()

    def begin_calibration(self):
        self.chip.mode = self._bno.NDOF_MODE

    def calibration_levels(self):
        return bno055_cal_levels(self.chip.calibration_status)

    def save_calibration(self):
        imu_calib_data = {
            "offsets_accelerometer": self.chip.offsets_accelerometer,
            "offsets_gyroscope": self.chip.offsets_gyroscope,
            "offsets_magnetometer": self.chip.offsets_magnetometer,
        }
        for k, v in imu_calib_data.items():
            print(k, v)

        pickle.dump(imu_calib_data, open(CALIB_PATH, "wb"))
        print("Saved", CALIB_PATH)

    def _load_calibration(self):
        bno = self._bno
        calib_path = CALIB_PATH if os.path.exists(CALIB_PATH) else CALIB_FILENAME
        if os.path.exists(calib_path):
            imu_calib_data = pickle.load(open(calib_path, "rb"))
            self.chip.mode = bno.CONFIG_MODE
            time.sleep(0.1)
            self.chip.offsets_accelerometer = imu_calib_data["offsets_accelerometer"]
            self.chip.offsets_gyroscope = imu_calib_data["offsets_gyroscope"]
            self.chip.offsets_magnetometer = imu_calib_data["offsets_magnetometer"]
            self.chip.mode = bno.NDOF_MODE
            time.sleep(0.1)
            print(f"Loaded IMU calibration from {calib_path}")
        else:
            print(f"{CALIB_FILENAME} not found (looked in HOME and cwd)")
            print("Imu is running uncalibrated")

    def read_gyro_accel(self):
        # The chip already applied the axis remap. Do not call duck_frame.
        return _sample_or_none(self.chip.gyro, self.chip.acceleration)


class Bno085Device(ImuDevice):
    """BNO085 / BNO08x over I2C.

    Gyro and accel come from the calibrated reports, in rad/s and m/s^2, then
    `duck_frame` puts them in the same axes the BNO055 remap produces. There
    is no host offset file: interactive calibration arms the chip and, once
    both stages finish, saves one profile into the chip. Accel high (3)
    is rarely reported, so the automatic target is medium (2).
    """

    poll_interval_s = BNO08X_REPORT_INTERVAL_US / 1_000_000
    POSES = ("upright", "left side down", "right side down",
             "beak down", "beak up", "upside down")
    STABLE_S = 3.0

    def __init__(self, upside_down=True):
        super().__init__(upside_down=upside_down)
        import board
        import busio
        import adafruit_bno08x
        from adafruit_bno08x.i2c import BNO08X_I2C

        self._gyro_id = adafruit_bno08x.BNO_REPORT_GYROSCOPE
        self._accel_id = adafruit_bno08x.BNO_REPORT_ACCELEROMETER
        self._accuracy = {}
        self._pending = {}
        self.invalid_batches = 0

        i2c = busio.I2C(board.SCL, board.SDA)
        self.chip, self.address = self._open(i2c, BNO08X_I2C)
        ignore_unknown_reports(self.chip, self._invalid_batch)
        capture_report_accuracy(
            self.chip, self._accuracy, self._gyro_id, self._accel_id
        )
        self._enable(self._accel_id)
        self._enable(self._gyro_id)
        self._accuracy.clear()
        print(f"BNO085 opened at I2C 0x{self.address:02X}")

    def _invalid_batch(self):
        self.invalid_batches += 1

    def _open(self, i2c, cls):
        found = None
        try:
            found = set(i2c.scan())
        except Exception:
            found = None
        addresses = choose_bno08x_addresses(found)
        if not addresses:
            raise RuntimeError(
                "No BNO085 on I2C (looked for 0x4A and 0x4B). "
                f"Scan saw: {sorted(found)!r}"
            )
        errors = []
        for addr in addresses:
            try:
                return cls(i2c, address=addr), addr
            except Exception as exc:
                errors.append(f"0x{addr:02X}: {exc}")
        raise RuntimeError("BNO085 did not answer: " + "; ".join(errors))

    def _enable(self, feature_id):
        try:
            self.chip.enable_feature(feature_id, BNO08X_REPORT_INTERVAL_US)
        except TypeError:
            # Older adafruit-circuitpython-bno08x takes only the report id and
            # uses its own interval (50 ms). The walk still runs; samples are
            # just coarser.
            self.chip.enable_feature(feature_id)

    def prepare(self, calibrate=False):
        if calibrate:
            run_calibration(self)
        print("BNO085 calibration is stored on the chip (no imu_calib_data.pkl).")

    def wait_for_calibration(self, pause_s):
        print("=== BNO085 calibration (Ctrl+C to abort without saving) ===")
        with _calibration_keys() as read_key:
            print("1/2 Gyroscope — Set the duck down and keep it completely still.")
            self._wait_for_stage("gyro", 3, pause_s, read_key)
            print("2/2 Accelerometer — Hold each pose still for 2–3 seconds.")
            print("Press Enter when ready to move on. S saves now, even below target.")
            print(f"Auto-save after six confirmations and {self.STABLE_S:g}s at accel level 2 or higher.")
            self._wait_for_stage("accel", 2, pause_s, read_key)

    def _wait_for_stage(self, sensor, target, pause_s, read_key):
        """Keep polling both streams while the user decides when to move."""
        held_since = last_ready = next_print = None
        last_message = None
        confirmed = 0
        guiding = sensor == "accel"
        if guiding:
            self._prompt_pose(confirmed)
        while True:
            start = time.monotonic()
            status = self.calibration_levels()
            now = time.monotonic()
            if last_ready is not None and now - last_ready > BNO08X_MAX_GAP_S:
                held_since = None

            # Discard keys during gyro calibration so they can't skip a pose or save.
            if not guiding:
                read_key()
            if status is None:
                message = "Waiting for fresh reports"
            else:
                gyro, accel, note = status
                level = accel if guiding else gyro
                message = note if level is None else f"{sensor}={level} (target {target})"
                if guiding and level is not None:
                    key = read_key()
                    if key == b"s":
                        print(f"  Manual save requested at accel={level} (target {target}).")
                        return
                    if key in (b"\r", b"\n"):
                        confirmed = 0 if confirmed == len(self.POSES) else confirmed + 1
                        if confirmed < len(self.POSES):
                            self._prompt_pose(confirmed)
                        else:
                            print("  All poses confirmed. Waiting for target. [Enter] Repeat  [S] Save now")
                        last_message = next_print = None
                if level is None or level < target:
                    held_since = None
                else:
                    last_ready = now
                    if held_since is None:
                        held_since = now
                    held = now - held_since
                    message += f"  stable {min(held, self.STABLE_S):.1f}/{self.STABLE_S:.0f}s"
                    if held >= self.STABLE_S and (not guiding or confirmed == len(self.POSES)):
                        print(f"  {sensor} reached target.")
                        return

            if next_print is None or now >= next_print:
                if message != last_message:
                    print(f"    {message}")
                    last_message = message
                next_print = now + pause_s
            time.sleep(max(0, self.poll_interval_s - (time.monotonic() - start)))

    def _prompt_pose(self, index):
        action = "Confirm last pose" if index == len(self.POSES) - 1 else "Next pose"
        print(f"  Pose {index + 1}/{len(self.POSES)}: {self.POSES[index]}. Hold still.")
        print(f"  [Enter] {action}  [S] Save now  [Ctrl+C] Cancel")

    def begin_calibration(self):
        # Arms accel, gyro and mag calibration inside the sensor hub. The wait
        # below still ignores mag. Not called on a normal walk start: that
        # would throw away a profile already saved on the chip.
        self.chip.begin_calibration()
        self._accuracy.clear()
        self._pending.clear()

    def calibration_levels(self):
        try:
            pair = self._read_reports()
        except (OSError, RuntimeError) as exc:
            # A failed poll breaks the hold even if the driver cached good levels.
            return None, None, f"[IMU read failed: {exc}]"
        if pair is None:
            return None
        (_, gyro_c), (_, accel_c) = pair
        return gyro_c, accel_c, ""

    def save_calibration(self):
        self.chip.save_calibration_data()
        print("Saved calibration on the BNO085.")

    def _read_reports(self):
        """Only pair values backed by new reports, including split I2C batches.

        Each property can return a cached value or service both streams. Consume
        its accuracy marker immediately so a gyro that arrives during the accel
        read is picked up by the next gyro getter.
        """
        try:
            for report_id, name in ((self._gyro_id, "gyro"), (self._accel_id, "acceleration")):
                value = getattr(self.chip, name)
                marker = self._accuracy.pop(report_id, None)
                if marker is not None and value is not None:
                    received, level = marker
                    self._pending[report_id] = (received, value, level)
        except Exception:
            self._accuracy.clear()
            self._pending.clear()
            raise
        if len(self._pending) < 2:
            return None
        now = time.monotonic()
        gyro = self._pending.pop(self._gyro_id)
        accel = self._pending.pop(self._accel_id)
        if now - min(gyro[0], accel[0]) > BNO08X_MAX_GAP_S:
            return None
        return gyro[1:], accel[1:]

    def read_gyro_accel(self):
        pair = self._read_reports()
        if pair is None:
            return None
        (gyro, _), (accel, _) = pair
        return mounted_sample(gyro, accel, self.upside_down)


_DEVICES = {
    "bno055": Bno055Device,
    "bno085": Bno085Device,
}


def open_imu_device(kind="bno055", upside_down=True):
    """Open the chip named by `kind`. Unknown names raise ValueError."""
    key = str(kind or "bno055").strip().lower()
    cls = _DEVICES.get(key)
    if cls is None:
        known = ", ".join(sorted(_DEVICES))
        raise ValueError(f"unknown IMU type {kind!r} (known: {known})")
    return cls(upside_down=upside_down)
