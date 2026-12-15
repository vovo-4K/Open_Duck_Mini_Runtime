"""
Off-robot tests for DuckConfig parsing + save_config_fields (pure JSON, no hardware).

Run from this directory:  python3 test_duck_config.py
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from duck_config import (  # noqa: E402
    SERVO_BAUD,
    DuckConfig,
    configured_servo_port,
    resolve_servo_port,
    save_config_fields,
)


def _cfg(d):
    """Write dict `d` to a temp json and load it as a DuckConfig."""
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    with open(path, "w") as f:
        json.dump(d, f)
    return DuckConfig(config_json_path=path, ignore_default=True), path


def test_stability_levers_default_to_todays_behaviour():
    c, path = _cfg({})
    try:
        assert c.action_scale is None            # -> walk keeps CLI/0.25 default
        assert c.velocity_clip is False          # slew clamp off
        assert abs(c.max_motor_velocity_rad_s - 5.24) < 1e-9
        assert c.stability_governor == {}        # -> governor_from_config disabled
        assert c.imu_type == "bno055"             # missing key keeps the original chip
    finally:
        os.remove(path)


def test_imu_type_is_read_from_config():
    c, path = _cfg({"imu_type": "bno085", "joints_offsets": {"left_knee": 0.1}})
    try:
        assert c.imu_type == "bno085"
        assert c.joints_offset == {"left_knee": 0.1}
    finally:
        os.remove(path)


def test_stability_levers_parse_explicit_values():
    c, path = _cfg({
        "action_scale": 0.20,
        "velocity_clip": True,
        "max_motor_velocity_rad_s": 3.0,
        "stability_governor": {"enabled": True, "floor": 0.3},
    })
    try:
        assert abs(c.action_scale - 0.20) < 1e-9
        assert c.velocity_clip is True
        assert abs(c.max_motor_velocity_rad_s - 3.0) < 1e-9
        assert c.stability_governor["enabled"] is True
        assert abs(c.stability_governor["floor"] - 0.3) < 1e-9
    finally:
        os.remove(path)


def test_servo_port_defaults_to_usb_and_keeps_the_servo_baud():
    c, path = _cfg({})
    try:
        assert c.servo_port == "/dev/ttyACM0"
        assert c.servo_device == "/dev/ttyACM0"
        assert SERVO_BAUD == 1_000_000
    finally:
        os.remove(path)


def test_servo_port_serial0_does_not_touch_joint_offsets():
    offs = {"left_knee": 0.2, "right_ankle": -0.04}
    c, path = _cfg({"servo_port": "/dev/serial0", "joints_offsets": offs})
    try:
        assert c.servo_port == "/dev/serial0"
        assert c.servo_device == "/dev/serial0"
        assert c.joints_offset == offs
        alias, alias_path = _cfg({"servo_port": "serial0"})
        try:
            assert alias.servo_port == "/dev/serial0"
        finally:
            os.remove(alias_path)
    finally:
        os.remove(path)


def test_resolve_servo_port_names_paths_and_rejects_typos():
    assert resolve_servo_port(None) == "/dev/ttyACM0"
    assert resolve_servo_port("") == "/dev/ttyACM0"
    assert resolve_servo_port("USB") == "/dev/ttyACM0"
    assert resolve_servo_port("/dev/ttyACM0") == "/dev/ttyACM0"
    assert resolve_servo_port("serial0") == "/dev/serial0"
    assert resolve_servo_port("/dev/serial0") == "/dev/serial0"
    assert resolve_servo_port("/dev/ttyUSB0") == "/dev/ttyUSB0"
    for bad in ("banana", "/tmp/not-a-device", "../dev/serial0", "/dev/foo bar"):
        try:
            resolve_servo_port(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


def test_configured_servo_port_cli_overrides_the_file():
    c, path = _cfg({"servo_port": "/dev/serial0", "joints_offsets": {"left_knee": 0.1}})
    try:
        assert configured_servo_port(config_json_path=path) == "/dev/serial0"
        assert configured_servo_port("usb", config_json_path=path) == "/dev/ttyACM0"
        reloaded = DuckConfig(config_json_path=path, ignore_default=True)
        assert reloaded.joints_offset == {"left_knee": 0.1}
    finally:
        os.remove(path)


def test_save_config_fields_preserves_joint_offsets():
    """The critical safety property: writing a new field must NEVER disturb the
    per-joint offsets (they encode the robot's mechanical zero)."""
    offs = {"left_hip_yaw": 0.11, "right_ankle": -0.07, "neck_pitch": 0.02}
    c, path = _cfg({"joints_offsets": offs, "imu_upside_down": True})
    try:
        backup = save_config_fields({"action_scale": 0.20}, config_json_path=path)
        assert backup is not None and os.path.exists(backup)
        reloaded = DuckConfig(config_json_path=path, ignore_default=True)
        assert reloaded.joints_offset == offs          # offsets untouched
        assert reloaded.imu_upside_down is True         # other fields untouched
        assert abs(reloaded.action_scale - 0.20) < 1e-9  # new field written
        os.remove(backup)
    finally:
        os.remove(path)


def test_a_failed_write_leaves_the_existing_config_intact():
    # The config holds this duck's mechanical zero: a write that dies half way (power
    # cut, full disk, unserialisable value) must never leave a truncated file behind.
    c, path = _cfg({"joints_offsets": {"left_knee": 0.124}, "imu_upside_down": True})
    before = open(path).read()
    try:
        save_config_fields({"bad": object()}, config_json_path=path, backup=False)
    except TypeError:
        pass
    else:
        raise AssertionError("expected the unserialisable value to raise")
    assert open(path).read() == before
    leftovers = [f for f in os.listdir(os.path.dirname(path))
                 if f.startswith(os.path.basename(path) + ".tmp")]
    assert leftovers == []
    os.unlink(path)


def test_a_save_keeps_the_file_mode():
    c, path = _cfg({"web_ui": True})
    os.chmod(path, 0o640)
    save_config_fields({"web_ui": False}, config_json_path=path, backup=False)
    assert os.stat(path).st_mode & 0o777 == 0o640
    os.unlink(path)


def test_simultaneous_saves_lose_nothing_and_never_corrupt_the_file():
    """The walk saves from its control thread and from background threads."""
    import threading
    c, path = _cfg({"joints_offsets": {"left_knee": 0.1}})
    errors = []

    def save(i):
        try:
            save_config_fields({f"key{i}": i}, config_json_path=path, backup=False)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    for _ in range(30):
        threads = [threading.Thread(target=save, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == [], errors[:2]
    data = json.load(open(path))
    assert all(data[f"key{i}"] == i for i in range(8)), "an edit was lost"
    assert data["joints_offsets"] == {"left_knee": 0.1}
    os.unlink(path)


def _run():
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS  {fn.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL  {fn.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(fns) - failed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run() else 0)
