import numpy as np

from queue import Queue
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

        self.last_imu_data = {
            "gyro": [0, 0, 0],
            "accelero": [0, 0, 0],
        }
        self.imu_queue = Queue(maxsize=1)
        self.glitches = 0            # impossible samples dropped (see imu_sanity)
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
        """Turn one device sample into the queued dict, or None to drop it.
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
            s = time.time()
            try:
                reading = self.device.read_gyro_accel()
            except Exception as e:
                print("[IMU]:", e)
                continue

            if reading is None:
                time.sleep(0.002)   # never spin while the chip has no sample yet
                continue

            data = self._publish_reading(reading[0], reading[1])
            if data is None:
                # A corrupted sample is dropped and read again at once; the loop
                # keeps the previous sample (20 ms old) until a good one arrives.
                if time.time() - s < 0.004:
                    time.sleep(0.002)
                continue

            self.imu_queue.put(data)
            took = time.time() - s
            time.sleep(max(0, 1 / self.sampling_freq - took))

    def get_data(self):
        try:
            self.last_imu_data = self.imu_queue.get(False)  # non blocking
        except Exception:
            pass

        return self.last_imu_data


if __name__ == "__main__":
    imu = Imu(50, upside_down=False)
    while True:
        data = imu.get_data()
        # print(data)
        print("gyro", np.around(data["gyro"], 3))
        print("accelero", np.around(data["accelero"], 3))
        print("---")
        time.sleep(1 / 25)
