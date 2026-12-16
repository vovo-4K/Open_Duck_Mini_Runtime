"""
Menu controls for the first-time setup wizard.

Run:  python3 scripts/test_first_time_setup.py
"""
import io
import json
import os
import pty
import signal
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import first_time_setup as setup


class _TimedOut(Exception):
    pass


def _limit(seconds):
    def handler(signum, frame):
        raise _TimedOut(f"still waiting after {seconds}s")
    signal.signal(signal.SIGALRM, handler)
    signal.alarm(seconds)


def test_arrows_and_letters_decode_to_menu_actions():
    assert setup.decode_key("\x1b[A") == "up"
    assert setup.decode_key("\x1b[B") == "down"
    assert setup.decode_key("\x1bOA") == "up"
    assert setup.decode_key("\x1bOB") == "down"
    assert setup.decode_key("\x1b[1;5A") == "up"   # modified arrow
    assert setup.decode_key("\x1b[1;5B") == "down"
    assert setup.decode_key("k") == "up"
    assert setup.decode_key("j") == "down"
    assert setup.decode_key("UP") == "up"
    assert setup.decode_key("") == "run"
    assert setup.decode_key("", empty_means="quit") == "quit"
    assert setup.decode_key("\r") == "run"
    assert setup.decode_key("s") == "skip"
    assert setup.decode_key("a") == "all"
    assert setup.decode_key("f") == "fresh"
    assert setup.decode_key("FRESH") == "fresh"
    assert setup.decode_key("q") == "quit"
    assert setup.decode_key(None) == "quit"
    assert setup.decode_key("\x03") == "quit"
    assert setup.decode_key("nope") is None
    assert "fresh start" in setup.MENU_HELP
    assert "↑↓" in setup.MENU_HELP


def test_cursor_stops_at_the_ends():
    assert setup.move_cursor(0, "up", 12) == 0
    assert setup.move_cursor(0, "down", 12) == 1
    assert setup.move_cursor(11, "down", 12) == 11
    assert setup.move_cursor(4, "up", 12) == 3
    assert setup.move_cursor(3, "sideways", 12) == 3
    assert setup.next_cursor(11, 12) == 11
    assert setup.next_cursor(2, 12) == 3


def test_resume_lands_on_the_first_step_that_is_not_passed():
    status = {s["key"]: "done" for s in setup.STEPS}
    assert setup.first_open(status) == 0
    status[setup.STEPS[0]["key"]] = "done"
    status[setup.STEPS[1]["key"]] = "done"
    status[setup.STEPS[2]["key"]] = "pending"
    assert setup.first_open(status) == 2


def test_enter_reruns_a_passed_step_and_run_remaining_does_not():
    status = {s["key"]: "done" for s in setup.STEPS}
    status[setup.STEPS[2]["key"]] = "pending"
    status[setup.STEPS[4]["key"]] = "failed"
    assert setup.steps_to_run(0, status, "run") == [0]
    assert setup.needs_rerun_confirm(status, setup.STEPS[0]["key"], "run")
    assert not setup.needs_rerun_confirm(status, setup.STEPS[2]["key"], "run")
    assert not setup.needs_rerun_confirm(status, setup.STEPS[0]["key"], "all")
    assert setup.steps_to_run(0, status, "all") == [2, 4]
    assert setup.steps_to_run(4, status, "all") == [4]
    assert setup.steps_to_run(5, status, "all") == []
    assert setup.steps_to_run(0, status, "skip") == []


def test_skip_keeps_a_passed_check_and_marks_the_rest():
    steps = [{"key": "a"}, {"key": "b"}, {"key": "c"}]
    status = {"a": "done", "b": "pending", "c": "failed"}
    assert setup.apply_skip(status, 0, steps) == 1
    assert status["a"] == "done"
    assert setup.apply_skip(status, 1, steps) == 2
    assert status["b"] == "skipped"
    assert setup.apply_skip(status, 2, steps) == 2
    assert status["c"] == "skipped"


def test_failed_rerun_clears_the_saved_pass():
    directory = tempfile.mkdtemp()
    path = os.path.join(directory, "progress.json")
    status = {}
    done = {"deps"}
    setup.record_result(status, done, "deps", False, path)
    assert status["deps"] == "failed"
    assert "deps" not in done
    assert setup.load_state(path) == set()
    setup.record_result(status, done, "deps", True, path)
    assert status["deps"] == "done"
    assert setup.load_state(path) == {"deps"}


def test_fresh_start_clears_the_checklist_and_leaves_config_alone():
    directory = tempfile.mkdtemp()
    state = os.path.join(directory, "progress.json")
    config = os.path.join(directory, "duck_config.json")
    payload = b'{"joints_offsets": {"left_hip_yaw": 0.25}, "imu_trim": {"pitch": -0.01}}'
    with open(config, "wb") as fh:
        fh.write(payload)
    done = {"deps", "imu_cal"}
    status = {s["key"]: ("done" if s["key"] in done else "failed") for s in setup.STEPS}
    setup.fresh_start(status, done, state)
    assert done == set()
    assert setup.load_state(state) == set()
    assert [status[s["key"]] for s in setup.STEPS] == ["pending"] * len(setup.STEPS)
    saved = json.load(open(state))
    assert saved["done"] == []
    with open(config, "rb") as fh:
        assert fh.read() == payload


def test_menu_can_move_back_rerun_and_reset():
    done = {"deps", "config"}
    status = {s["key"]: ("done" if s["key"] in done else "pending") for s in setup.STEPS}
    cursor = setup.first_open(status)
    assert setup.STEPS[cursor]["key"] == "motor_ids"
    cursor = setup.move_cursor(cursor, "up", len(setup.STEPS))
    cursor = setup.move_cursor(cursor, "up", len(setup.STEPS))
    assert cursor == 0
    assert setup.needs_rerun_confirm(status, "deps", "run")
    assert setup.steps_to_run(cursor, status, "run") == [0]
    remaining = setup.steps_to_run(0, status, "all")
    assert setup.STEPS[remaining[0]]["key"] == "motor_ids"
    assert "deps" not in {setup.STEPS[i]["key"] for i in remaining}
    directory = tempfile.mkdtemp()
    config = os.path.join(directory, "duck_config.json")
    with open(config, "w") as fh:
        fh.write('{"imu_trim": {"roll": 0.02}}')
    before = open(config, "rb").read()
    setup.fresh_start(status, done, os.path.join(directory, "progress.json"))
    assert done == set()
    assert all(v == "pending" for v in status.values())
    assert open(config, "rb").read() == before


def test_piped_input_accepts_up_fresh_and_enter():
    old = sys.stdin
    sys.stdin = io.StringIO("up\nF\n\n")
    try:
        assert setup.read_menu_action() == "up"
        assert setup.read_menu_action() == "fresh"
        assert setup.read_menu_action() == "run"
        assert setup.read_menu_action() == "quit"  # EOF
    finally:
        sys.stdin = old


def test_arrow_keys_are_read_whole_from_a_terminal():
    master, slave = pty.openpty()
    os.write(master, b"\x1b[A\x1b[B\x1bOA")
    old = sys.stdin
    sys.stdin = os.fdopen(slave, "r", encoding="utf-8", closefd=True)
    _limit(2)
    try:
        assert setup._read_tty_key() == "\x1b[A"
        assert setup._read_tty_key() == "\x1b[B"
        assert setup._read_tty_key() == "\x1bOA"
    finally:
        signal.alarm(0)
        sys.stdin.close()
        sys.stdin = old
        os.close(master)


def test_arrow_keypress_becomes_a_move():
    master, slave = pty.openpty()
    os.write(master, b"\x1b[B")
    old = sys.stdin
    sys.stdin = os.fdopen(slave, "r", encoding="utf-8", closefd=True)
    _limit(2)
    try:
        assert sys.stdin.isatty()
        assert setup.read_menu_action() == "down"
    finally:
        signal.alarm(0)
        sys.stdin.close()
        sys.stdin = old
        os.close(master)


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"OK - {n} tests")
