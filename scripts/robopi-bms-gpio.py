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

# io_state 取值（TWS 协议低 4 位为 IO 位图，bit20 独立标志）。
IO_STATE_OFF = 0x00100000        # 电池已下发关断
IO_STATE_SHUTDOWN_REQ = 0x00100005  # 下电流程已发起（长按关机过渡态）
IO_STATE_DISCHARGE = 0x0010000F  # 正常放电
IO_STATE_ALT = 0x0010000A        # 另一个正常态

# 关断帧数两档阈值：
# - 无签名（0x00100000 单独出现）：连续 DEFAULT_OFF_FRAMES 帧才拉低 B0，防误关断。
# - 有签名（先见 0x0010000F，再见 0x00100005）：真实关机时 0x00100000 窗口只有约
#   3 帧，凑满 DEFAULT_OFF_FRAMES_CONFIRMED 帧即拉低 B0，保证长按关机能下电。
# 两者都可动态调整：环境变量 BMS_GPIO_OFF_FRAMES / BMS_GPIO_OFF_FRAMES_CONFIRMED
# 或命令行 --off-frames / --off-frames-confirmed（1-60），命令行优先于环境变量。
# 服务通过 /etc/default/robopi-bms-gpio 注入环境变量。
DEFAULT_OFF_FRAMES = 8
DEFAULT_OFF_FRAMES_CONFIRMED = 3
ENV_OFF_FRAMES = 'BMS_GPIO_OFF_FRAMES'
ENV_OFF_FRAMES_CONFIRMED = 'BMS_GPIO_OFF_FRAMES_CONFIRMED'
MIN_OFF_FRAMES, MAX_OFF_FRAMES = 1, 60
# armed 有效期：自读到 0x00100005 帧起算。帧率约 1 帧/秒，真实关机序列约 4 帧内
# 完成；超过该时间仍未等到 0x00100000，则视为签名过期，回退到保守阈值档。
ARMED_TIMEOUT_S = 10.0


def resolve_off_frames(cli_value=None, env_name=ENV_OFF_FRAMES, default=DEFAULT_OFF_FRAMES):
    """CLI argument wins over the environment variable; env wins over the default."""
    raw = cli_value
    source = 'command line'
    if raw is None:
        raw = os.environ.get(env_name)
        source = f'environment {env_name}'
    if raw is None:
        return default, 'default'
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise SystemExit(f'invalid {source} off-frames value: {raw!r}')
    if not MIN_OFF_FRAMES <= value <= MAX_OFF_FRAMES:
        raise SystemExit(
            f'{source} off-frames value {value} out of range '
            f'[{MIN_OFF_FRAMES}, {MAX_OFF_FRAMES}]')
    return value, source


class OffState:
    """Per-connection shutdown state: consecutive off-frame count plus the
    F→5 (discharge→shutdown-request) signature used to arm the fast path."""

    __slots__ = ('off_frames', 'normal_ctx', 'armed', 'armed_at')

    def __init__(self):
        self.off_frames = 0      # 连续 io_state=OFF 的帧数
        self.normal_ctx = False  # 最近见过正常放电帧 0x0010000F
        self.armed = False       # 已读到 0x00100005，等待 0x00100000 序列
        self.armed_at = None     # armed 生效时刻（monotonic 秒）

    def reset(self):
        """Full reset: used on socket (re)connect and any disconnect path."""
        self.off_frames = 0
        self.normal_ctx = False
        self.armed = False
        self.armed_at = None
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


def apply_frame(frame, outputs, state, off_frames_required=None,
                confirmed_required=None, now=None):
    """Feed one valid frame into the shutdown state machine.

    Returns (io_state, power_on); mutates `state` in place.
    """
    values = FRAME.unpack(frame)
    if values[-1] not in (0, 1) or not all(math.isfinite(x) for x in values[:7]):
        raise ValueError('Invalid BatteryStatus frame; GPIO unchanged')
    if off_frames_required is None:
        off_frames_required = DEFAULT_OFF_FRAMES
    if confirmed_required is None:
        confirmed_required = DEFAULT_OFF_FRAMES_CONFIRMED
    if now is None:
        now = time.monotonic()
    io_state, power_on = values[-2:]
    threshold = off_frames_required

    if io_state == IO_STATE_DISCHARGE:
        # 正常放电：B0 高；重建签名上下文，撤销 armed（F 再次出现 = 关机被取消
        # 或尚未开始，之后的新 0x00100005 才能重新武装）。
        state.normal_ctx = True
        state.armed = False
        state.armed_at = None
        state.off_frames = 0
        b0 = 1
    elif io_state == IO_STATE_SHUTDOWN_REQ:
        # 下电流程已发起：仅在刚见过正常放电帧时生效（F→5 签名）。
        # 孤立的 0x00100005（前面没有 F）不武装，走保守阈值。
        state.off_frames = 0
        if state.normal_ctx:
            state.armed = True
            state.armed_at = now
        b0 = None
    elif io_state == IO_STATE_OFF:
        state.off_frames += 1
        armed_now = (state.armed and state.armed_at is not None
                     and (now - state.armed_at) <= ARMED_TIMEOUT_S)
        if armed_now:
            threshold = confirmed_required
        else:
            # armed 过期或不存在：回退保守阈值，并清除签名（宁可慢不可误）。
            state.armed = False
            state.armed_at = None
            threshold = off_frames_required
        # 未凑满连续帧数前保持 B0，不关断。
        b0 = 0 if state.off_frames >= threshold else None
    else:
        # 其他有效帧（含 0x0010000A）：签名中断，一切重来（宁可慢不可误）。
        state.armed = False
        state.armed_at = None
        state.normal_ctx = False
        state.off_frames = 0
        b0 = 1 if io_state == IO_STATE_ALT else None
    mark = '/armed' if threshold == confirmed_required and io_state == IO_STATE_OFF else ''
    outputs.set_levels(b0, 0, f'valid battery data io_state=0x{io_state:08X} off_frames={state.off_frames}/{threshold}{mark}')
    return io_state, power_on


def monitor(path, outputs, stopping, retry=1.0, poll=0.5,
            off_frames_required=None, confirmed_required=None):
    last_status = None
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
            # 断开已把 B0 拉高，关断计数与 F→5 签名状态每次重连全部清零。
            state = OffState()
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
                        io_state, power_on = apply_frame(
                            pending, outputs, state,
                            off_frames_required=off_frames_required,
                            confirmed_required=confirmed_required)
                    except ValueError as exc:
                        # 坏帧只清零计数，保留 F→5 签名状态（宁可晚关断也不误关），
                        # GPIO 不动。
                        state.off_frames = 0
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
                        help=f'consecutive io_state=0x00100000 frames required without the shutdown signature '
                             f'(default: ${ENV_OFF_FRAMES} or {DEFAULT_OFF_FRAMES}, range {MIN_OFF_FRAMES}-{MAX_OFF_FRAMES})')
    parser.add_argument('--off-frames-confirmed', type=int, default=None, metavar='N',
                        help=f'consecutive off frames required after the F(0x0010000F)->5(0x00100005) shutdown signature '
                             f'(default: ${ENV_OFF_FRAMES_CONFIRMED} or {DEFAULT_OFF_FRAMES_CONFIRMED}, range {MIN_OFF_FRAMES}-{MAX_OFF_FRAMES})')
    args = parser.parse_args()
    off_frames_required, off_frames_source = resolve_off_frames(args.off_frames)
    confirmed_required, confirmed_source = resolve_off_frames(
        args.off_frames_confirmed, env_name=ENV_OFF_FRAMES_CONFIRMED,
        default=DEFAULT_OFF_FRAMES_CONFIRMED)
    print(f'off_frames_required={off_frames_required} (from {off_frames_source})', flush=True)
    print(f'off_frames_confirmed={confirmed_required} (from {confirmed_source})', flush=True)
    print(f'armed_timeout={ARMED_TIMEOUT_S:.0f}s', flush=True)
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
                    off_frames_required=off_frames_required,
                    confirmed_required=confirmed_required)


if __name__ == '__main__':
    main()
