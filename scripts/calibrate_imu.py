from mini_bdx_runtime.duck_config import DuckConfig
from mini_bdx_runtime.raw_imu import Imu

if __name__ == "__main__":
    cfg = DuckConfig(ignore_default=True)
    # upside_down stays False, as this script always did. BNO055 offsets are
    # stored in the chip's registers and do not follow the output remap.
    # BNO085 saves its profile in the chip frame; the walk remaps on read.
    imu = Imu(50, calibrate=True, upside_down=False, imu_type=cfg.imu_type)
