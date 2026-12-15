from pypot.feetech import FeetechSTS3215IO
import argparse
import time

from mini_bdx_runtime.duck_config import SERVO_BAUD, configured_servo_port

DEFAULT_ID = 1  # A brand new motor should have id 1

parser = argparse.ArgumentParser()
parser.add_argument(
    "--port",
    default=None,
    help="Servo bus device, or usb / serial0. Default is duck_config "
    "servo_port (/dev/ttyACM0 if unset). Baud stays 1000000.",
)
parser.add_argument("--id", help="The id to set to the motor.", type=str, required=True)
args = parser.parse_args()
port = configured_servo_port(args.port)
print(f"Servo bus {port} @ {SERVO_BAUD}")
io = FeetechSTS3215IO(port, baudrate=SERVO_BAUD)

current_id = DEFAULT_ID


def scan():
    id = None
    for i in range(255):

        print(f"scanning for id {i} ...")
        try:
            io.get_present_position([i])
            id = i
            print(f"Found motor with id {id}")
            break
        except Exception:
            pass
    return id


try:
    io.get_present_position([DEFAULT_ID])
except Exception:
    print(
        f"Could not find motor with default id ({DEFAULT_ID}). Scanning for motor ..."
    )
    res = scan()
    if res is not None:
        current_id = res
    else:
        print("Could not find motor. Exiting ...")
        exit()


# print("current id: ", current_id)

kp = io.get_P_coefficient([current_id])
ki = io.get_I_coefficient([current_id])
kd = io.get_D_coefficient([current_id])
max_acceleration = io.get_maximum_acceleration([current_id])
acceleration = io.get_acceleration([current_id])
mode = io.get_mode([current_id])

# print(f"PID : {kp}, {ki}, {kd}")
# print(f"max_acceleration: {max_acceleration}")
# print(f"acceleration: {acceleration}")
# print(f"mode: {mode}")

io.set_lock({current_id: 0})
io.set_mode({current_id: 0})
io.set_maximum_acceleration({current_id: 0})
io.set_acceleration({current_id: 0})
io.set_P_coefficient({current_id: 32})
io.set_I_coefficient({current_id: 0})
io.set_D_coefficient({current_id: 0})
io.change_id({current_id: int(args.id)})

current_id = int(args.id)

time.sleep(1)

io.set_goal_position({current_id: 0})

time.sleep(1)

print("===")
print("Done configuring motor.")
print(f"Motor id: {current_id}")
print(f"P coefficient : {io.get_P_coefficient([current_id])}")
print(f"I coefficient : {io.get_I_coefficient([current_id])}")
print(f"D coefficient : {io.get_D_coefficient([current_id])}")
print(f"acceleration: {io.get_acceleration([current_id])}")
print(f"max_acceleration: {io.get_maximum_acceleration([current_id])}")
print(f"mode: {io.get_mode([current_id])}")
print("===")
