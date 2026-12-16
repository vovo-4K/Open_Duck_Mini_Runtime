import numpy as np

from threading import Thread
import time

try:
    from mini_bdx_runtime.imu_trim import apply_trim
except ImportError:  # allow flat imports off the package (diagnostic scripts)
    from imu_trim import apply_trim
try:
    from mini_bdx_runtime.imu_sanity import plausible
except ImportError:
    from imu_sanity import plausible
try:
    from mini_bdx_runtime.imu_device import open_imu_device
except ImportError:
    from imu_device import open_imu_device


class ImuDiag:
    """Throttled record of a lost IMU link.

    One exception, or half a second with no sample, is a failure. A message
    that is not already in the log is printed at once. A repeat of a message
    already logged waits `warn_every_s`. A good sample prints one recovery line.
    """

    def __init__(self, warn_every_s=5.0, empty_warn_s=0.5, clock=None, warn=None):
        self.warn_every_s = float(warn_every_s)
        self.empty_warn_s = float(empty_warn_s)
        self._clock = clock or time.monotonic
        self._warn = warn or (lambda msg: print(msg, flush=True))
        self.comm_errors = 0
        self.last_error = ""
        self._failing = False
        self._logged = {}
        self._empty_since = None
        self._stall_counted = False

    def note_exception(self, exc):
        self.comm_errors += 1
        self._empty_since = None
        self._stall_counted = False
        text = str(exc).strip() or type(exc).__name__
        self.last_error = text
        self._failing = True
        self._warn_limited(
            f"[IMU] communication error ({self.comm_errors}): {text}",
            "error:" + text,
        )

    def note_empty(self):
        """A missing sample. A short gap is normal; a long one is a stalled link."""
        now = self._clock()
        if self._empty_since is None:
            self._empty_since = now
            return
        silent = now - self._empty_since
        if silent < self.empty_warn_s:
            return
        if not self._stall_counted:
            self.comm_errors += 1
            self._stall_counted = True
        self.last_error = f"no sample for {silent:.1f}s"
        self._failing = True
        self._warn_limited(f"[IMU] no sample for {silent:.1f}s", "no sample")

    def note_sample(self):
        self._empty_since = None
        self._stall_counted = False
        if not self._failing:
            return
        self._warn(
            f"[IMU] communication recovered ({self.comm_errors} errors)"
        )
        self._failing = False
        self._logged.clear()

    def _warn_limited(self, message, key):
        """Print `message` now when `key` is not already in the log.
        A repeat of a key already logged waits out the throttle."""
        now = self._clock()
        seen = self._logged.get(key)
        if seen is not None and now - seen < self.warn_every_s:
            return
        self._warn(message)
        self._logged[key] = now

    def public(self):
        err = self.last_error
        if len(err) > 80:
            err = err[:79] + "…"
        return {
            "comm_errors": self.comm_errors,
            "last_error": err,
            "failing": self._failing,
        }

    def reset(self):
        self.comm_errors = 0
        self.last_error = ""
        self._failing = False
        self._logged.clear()
        self._empty_since = None
        self._stall_counted = False


class Imu:
    def __init__(
        self, sampling_freq, user_pitch_bias=0, calibrate=False, upside_down=True,
        pitch_trim=0.0, roll_trim=0.0, imu_type="bno055", device=None,
    ):
        self.sampling_freq = sampling_freq
        self.calibrate = calibrate
        # Residual mounting-tilt trim (radians) applied to accel+gyro after the axis
        # remap. Default 0 -> identity. The legacy user_pitch_bias (degrees) folds in
        # as extra pitch so the old --pitch_bias flag is no longer a no-op.
        self.pitch_trim = float(pitch_trim) + float(np.radians(user_pitch_bias))
        self.roll_trim = float(roll_trim)

        # `device` is a test seam. Production opens the chip named by imu_type.
        # The device's prepare() uploads calibration (BNO055) or exits after an
        # interactive calibration, before the reader thread starts.
        self.device = device if device is not None else open_imu_device(
            imu_type, upside_down=upside_down
        )
        self.device.prepare(calibrate=self.calibrate)

        self.x_offset = 0

        # self.tare_x()

        # Publish one complete snapshot by reference. A paused or slow walk
        # must never stop the worker from servicing the sensor.
        self._latest = (None, {
            "gyro": [0, 0, 0],
            "accelero": [0, 0, 0],
        })
        self._period = getattr(self.device, "poll_interval_s", None) or 1 / sampling_freq
        self.empty_reads = 0
        self.glitches = 0            # impossible samples dropped (see imu_sanity)
        self.diag = ImuDiag()
        Thread(target=self.imu_worker, daemon=True).start()

    def tare_x(self):
        print("Taring x ...")
        x_values = []
        num_values = 100
        ok = False
        while not ok:
            reading = self.device.read_gyro_accel()
            if reading is None:
                time.sleep(0.01)
                continue
            x_values.append(np.array(reading[1])[0])

            x_values = x_values[-num_values:]

            if len(x_values) == num_values:
                mean = np.mean(x_values)
                std = np.std(x_values)
                if std < 0.05:
                    ok = True
                    self.x_offset = mean
                    print("Tare x done")
                else:
                    print(std)

            time.sleep(0.01)

    def _publish_reading(self, gyro, accelero):
        """Turn one device sample into a snapshot, or None to drop it.
        Implausible samples increment `glitches` and are dropped."""
        if gyro is None or accelero is None:
            return None
        try:
            if gyro.any() is None or accelero.any() is None:
                return None
        except Exception:
            return None
        if not plausible(gyro, accelero):
            self.glitches += 1
            return None

        accelero = np.array(accelero, dtype=float).copy()
        gyro = np.array(gyro, dtype=float).copy()
        accelero[0] -= self.x_offset

        # Correct residual IMU mounting tilt (same rigid rotation on both accel
        # and gyro). Default trim is 0 -> this is a no-op.
        if self.pitch_trim or self.roll_trim:
            accelero = apply_trim(accelero, self.pitch_trim, self.roll_trim)
            gyro = apply_trim(gyro, self.pitch_trim, self.roll_trim)

        return {
            "gyro": gyro,
            "accelero": accelero,
        }

    def imu_worker(self):
        while True:
            s = time.monotonic()
            try:
                reading = self.device.read_gyro_accel()
            except Exception as e:
                self.diag.note_exception(e)
                time.sleep(0.02)    # a dead bus must not spin this thread
                continue

            if reading is None:
                self.empty_reads += 1
                self.diag.note_empty()
                # Do not hammer the I2C bus if a streaming device goes silent.
                time.sleep(getattr(self.device, "poll_interval_s", None) or 0.002)
                continue

            self.diag.note_sample()
            data = self._publish_reading(reading[0], reading[1])
            if data is None:
                # A corrupted sample is dropped and read again at once; the loop
                # keeps the previous sample until a good one arrives.
                if time.monotonic() - s < 0.004:
                    time.sleep(0.002)
                continue

            self._latest = (time.monotonic(), data)
            time.sleep(max(0, self._period - (time.monotonic() - s)))

    def get_data(self):
        return self._latest[1]

    def sample_age_ms(self):
        published = self._latest[0]
        if published is None:
            return None
        return round(1000 * (time.monotonic() - published))


if __name__ == "__main__":
    imu = Imu(50, upside_down=False)
    while True:
        data = imu.get_data()
        # print(data)
        print("gyro", np.around(data["gyro"], 3))
        print("accelero", np.around(data["accelero"], 3))
        print("---")
        time.sleep(1 / 25)
