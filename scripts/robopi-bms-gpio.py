#!/usr/bin/python3
"""Read-only TWS socket client; exclusively control the two battery LED outputs."""
import argparse
import contextlib
import fcntl
import math
import os
import re
import signal
import socket
import struct
import time
from pathlib import Path

ROBOOS_PREFIX = Path(os.environ.get("ROBOOS_PREFIX") or Path(__file__).resolve().parent.parent)

# Packed BatteryStatus ABI deployed on RoboPi (little endian, 126 bytes).
# The older 121-byte ABI has the same package version and is NOT compatible.
FRAME = struct.Struct('<7dIH2d33sHHHIIB')
# 连续收到该数量的 io_state=0x00100000 有效帧才关断小电池（B0 拉低）。
# 默认 8；可动态调整：环境变量 BMS_GPIO_OFF_FRAMES 或命令行 --off-frames N（1-60），
# 命令行优先于环境变量。服务通过 /etc/default/robopi-bms-gpio 注入环境变量。
DEFAULT_OFF_FRAMES = 8
ENV_OFF_FRAMES = 'BMS_GPIO_OFF_FRAMES'
MIN_OFF_FRAMES, MAX_OFF_FRAMES = 1, 60


def resolve_off_frames(cli_value=None):
    """CLI argument wins over the environment variable; env wins over the default."""
    raw = cli_value
    source = 'command line'
    if raw is None:
        raw = os.environ.get(ENV_OFF_FRAMES)
        source = f'environment {ENV_OFF_FRAMES}'
    if raw is None:
        return DEFAULT_OFF_FRAMES, 'default'
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise SystemExit(f'invalid {source} off-frames value: {raw!r}')
    if not MIN_OFF_FRAMES <= value <= MAX_OFF_FRAMES:
        raise SystemExit(
            f'{source} off-frames value {value} out of range '
            f'[{MIN_OFF_FRAMES}, {MAX_OFF_FRAMES}]')
    return value, source
FIELDS = ('double voltage; double current; double temperature; double percentage; '
          'double charge; double capacity; double design_capacity; '
          'uint32_t protect_status; uint16_t work_state; double max_cell_voltage; '
          'double min_cell_voltage; char serial_number[33]; uint16_t sw_version; '
          'uint16_t hw_version; uint16_t soh; uint32_t cycles; '
          'uint32_t io_state; uint8_t power_on;')


def validate_header(path):
    with open(path, encoding='utf-8') as src:
        text = src.read()
    text = re.sub(r'/\*.*?\*/|//[^\n]*', '', text, flags=re.S)
    found = re.search(r'struct\s+BatteryStatus\s*\{([^}]+)\}', text)
    normalize = lambda s: re.sub(r'\s+', '', s)
    if (not found or normalize(found[1]) != normalize(FIELDS)
            or '#pragmapack(push,1)' not in normalize(text)):
        raise RuntimeError('Unsupported BMS ABI: need packed 126-byte BatteryStatus with io_state/power_on')


class Outputs:
    def __init__(self, paths):
        self.fds = []
        self.levels = [None, None]
        try:
            for path in paths:
                self.fds.append(os.open(path, os.O_WRONLY | os.O_CLOEXEC))
        except BaseException:
            self.close()
            raise

    def set(self, level, reason):
        self.set_levels(level, level, reason)

    def set_levels(self, b0, c2, reason):
        # Reassert on each event: sysfs LED files cannot enforce exclusive ownership.
        for index, (fd, level) in enumerate(zip(self.fds, (b0, c2))):
            if level is None:
                continue  # Unknown BMS state: preserve this output.
            os.lseek(fd, 0, os.SEEK_SET)
            if os.write(fd, b'1\n' if level else b'0\n') != 2:
                raise OSError('Short GPIO brightness write')
            if level != self.levels[index]:
                pin = ('GPIO1_B0', 'GPIO0_C2')[index]
                print(f'{pin}={level}: {reason}', flush=True)
            self.levels[index] = level

    def close(self):
        # Closing sysfs descriptors does not change the latched output.
        for fd in self.fds:
            os.close(fd)
        self.fds = []


def apply_frame(frame, outputs, off_frames=0, off_frames_required=None):
    values = FRAME.unpack(frame)
    if values[-1] not in (0, 1) or not all(math.isfinite(x) for x in values[:7]):
        raise ValueError('Invalid BatteryStatus frame; GPIO unchanged')
    if off_frames_required is None:
        off_frames_required = DEFAULT_OFF_FRAMES
    io_state, power_on = values[-2:]
    if io_state == 0x00100000:
        off_frames += 1
        # 未凑满连续帧数前保持 B0，不关断。
        b0 = 0 if off_frames >= off_frames_required else None
    else:
        off_frames = 0
        b0 = 1 if io_state in (0x0010000A, 0x0010000F) else None
    outputs.set_levels(b0, 0, f'valid battery data io_state=0x{io_state:08X} off_frames={off_frames}/{off_frames_required}')
    return io_state, power_on, off_frames


def monitor(path, outputs, stopping, retry=1.0, poll=0.5, off_frames_required=None):
    last_status = None
    if off_frames_required is None:
        off_frames_required = DEFAULT_OFF_FRAMES
    while not stopping():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(poll)
            try:
                client.connect(path)
            except socket.timeout:
                # Timeout is NOT proof of disconnection and must not change GPIO.
                time.sleep(retry)
                continue
            except OSError as exc:
                outputs.set(1, f'socket connection failed: {exc}')
                time.sleep(retry)
                continue
            print(f'Connected: {path}; waiting for complete frames', flush=True)
            off_frames = 0  # 断开已把 B0 拉高，连续关断帧计数每次重连清零。
            pending = b''
            while not stopping():
                try:
                    part = client.recv(FRAME.size - len(pending))
                except socket.timeout:
                    continue  # No stale-data timeout policy, as explicitly requested.
                except OSError as exc:
                    outputs.set(1, f'socket receive failed: {exc}')
                    break
                if not part:
                    outputs.set(1, 'socket EOF/disconnected')
                    break
                pending += part
                if len(pending) == FRAME.size:
                    try:
                        io_state, power_on, off_frames = apply_frame(
                            pending, outputs, off_frames, off_frames_required)
                    except ValueError as exc:
                        # 坏帧一律清零计数（宁可晚关断也不误关），GPIO 不动。
                        off_frames = 0
                        print(f'{exc}; off_frames reset', flush=True)
                    else:
                        status = (io_state, power_on)
                        if status != last_status:
                            print(f'io_state=0x{io_state:08X} power_on={power_on}', flush=True)
                            last_status = status
                    pending = b''
        if not stopping():
            time.sleep(retry)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--socket', default='/tmp/bms.sock')
    parser.add_argument('--header', default=str(ROBOOS_PREFIX / 'include/bms_driver.hpp'))
    parser.add_argument('--out1', default='/sys/class/leds/dual_battery_b0/brightness')
    parser.add_argument('--out2', default='/sys/class/leds/dual_battery_c2/brightness')
    parser.add_argument('--check', action='store_true', help='validate ABI and paths without GPIO writes')
    parser.add_argument('--off-frames', type=int, default=None, metavar='N',
                        help=f'consecutive io_state=0x00100000 frames required before pulling B0 low '
                             f'(default: ${ENV_OFF_FRAMES} or {DEFAULT_OFF_FRAMES}, range {MIN_OFF_FRAMES}-{MAX_OFF_FRAMES})')
    args = parser.parse_args()
    off_frames_required, off_frames_source = resolve_off_frames(args.off_frames)
    print(f'off_frames_required={off_frames_required} (from {off_frames_source})', flush=True)
    validate_header(args.header)
    for path in (args.out1, args.out2):
        if not os.path.exists(path):
            raise RuntimeError(f'Missing output: {path}')
    if args.check:
        print('ABI=126 bytes; both output paths exist; no GPIO writes performed')
        return
    os.makedirs('/run/roboparty', exist_ok=True)
    with open('/run/roboparty/bms-gpio.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stopped = False

        def stop(_sig, _frame):
            nonlocal stopped
            stopped = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        with contextlib.closing(Outputs((args.out1, args.out2))) as outputs:
            outputs.set_levels(1, 0, 'startup: B0 high until explicit battery-off state')
            monitor(args.socket, outputs, lambda: stopped,
                    off_frames_required=off_frames_required)


if __name__ == '__main__':
    main()
