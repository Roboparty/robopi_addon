import importlib.util
import os
import pathlib
import socket
import tempfile
import threading
import time
import unittest

spec = importlib.util.spec_from_file_location('bms_gpio', pathlib.Path(__file__).resolve().parents[1] / 'scripts/robopi-bms-gpio.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class FakeOutputs:
    def __init__(self):
        self.level = 0
        self.levels = [0, 0]
        self.events = []

    def set(self, level, reason):
        self.set_levels(level, level, reason)

    def set_levels(self, b0, c2, reason):
        for index, value in enumerate((b0, c2)):
            if value is not None:
                self.levels[index] = value
        self.level = self.levels[0]
        self.events.append((tuple(self.levels), reason))


def packet(io, power=1):
    return mod.FRAME.pack(*([53.2, 0., 20., 1., 1., 1., 1.] + [0, 0, 4., 4., b'', 8, 1, 100, 1, io, power]))


class TestBms(unittest.TestCase):
    def test_states(self):
        out = FakeOutputs()
        mod.apply_frame(packet(0x10000a), out, mod.OffState())
        self.assertEqual(out.levels, [1, 0])
        out.set(1, 'disconnect')
        mod.apply_frame(packet(0x10000a), out, mod.OffState())
        self.assertEqual(out.levels, [1, 0])
        mod.apply_frame(packet(0x10000f), out, mod.OffState())
        self.assertEqual(out.levels, [1, 0])
        out.set(1, 'disconnect')
        mod.apply_frame(packet(0, 0), out, mod.OffState())
        self.assertEqual(out.levels, [1, 0])

        # 默认无签名阈值 8：连续第 8 帧才关断，第 7 帧仍保持
        state = mod.OffState()
        for i in range(1, mod.DEFAULT_OFF_FRAMES):
            mod.apply_frame(packet(0x100000, 0), out, state)
            self.assertEqual(out.level, 1, f'frame {i} must not shut off')
        mod.apply_frame(packet(0x100000, 0), out, state)  # 连续第 8 帧才关断
        self.assertEqual(out.level, 0)
        mod.apply_frame(packet(0x10000f), out, mod.OffState())
        self.assertEqual(out.levels, [1, 0])
        mod.apply_frame(packet(0x100001), out, mod.OffState())
        self.assertEqual(out.levels, [1, 0])
        with self.assertRaises(ValueError):
            mod.apply_frame(packet(0, 255), out, mod.OffState())

    def test_shutdown_signature_fast_path(self):
        # 正常关机序列：F → 5 → 连续 3 帧 0x00100000 → 关断
        out = FakeOutputs()
        state = mod.OffState()
        mod.apply_frame(packet(mod.IO_STATE_DISCHARGE), out, state, now=0.0)
        self.assertEqual(out.levels, [1, 0])
        mod.apply_frame(packet(mod.IO_STATE_SHUTDOWN_REQ), out, state, now=0.5)
        self.assertEqual(out.level, 1)  # 5 帧本身不改变 GPIO
        for i in range(1, mod.DEFAULT_OFF_FRAMES_CONFIRMED):
            mod.apply_frame(packet(0x100000, 0), out, state, now=1.0 + i)
            self.assertEqual(out.level, 1, f'armed frame {i} must not shut off yet')
        mod.apply_frame(packet(0x100000, 0), out, state, now=1.0 + 3)
        self.assertEqual(out.level, 0)  # armed 下第 3 帧即关断

    def test_shutdown_signature_requires_F_first(self):
        # 孤立的 0x00100005（前面没有 F）不武装，走保守 8 帧档
        out = FakeOutputs()
        out.set(1, 'start')  # B0 初始为高
        state = mod.OffState()
        for _ in range(mod.DEFAULT_OFF_FRAMES_CONFIRMED):
            mod.apply_frame(packet(mod.IO_STATE_SHUTDOWN_REQ), out, state, now=0.0)
        for i in range(1, mod.DEFAULT_OFF_FRAMES):
            mod.apply_frame(packet(0x100000, 0), out, state, now=0.5 + i)
            self.assertEqual(out.level, 1, f'unarmed frame {i} must not shut off')
        mod.apply_frame(packet(0x100000, 0), out, state, now=0.5 + 8)
        self.assertEqual(out.level, 0)  # 无签名时第 8 帧才关断

    def test_armed_timeout_falls_back_to_conservative(self):
        # F → 5 之后超过 armed 有效期才出现 0x00100000：签名过期，回退 8 帧档
        out = FakeOutputs()
        state = mod.OffState()
        mod.apply_frame(packet(mod.IO_STATE_DISCHARGE), out, state, now=0.0)
        mod.apply_frame(packet(mod.IO_STATE_SHUTDOWN_REQ), out, state, now=0.5)
        for i in range(1, mod.DEFAULT_OFF_FRAMES):
            mod.apply_frame(packet(0x100000, 0), out, state,
                            now=0.5 + mod.ARMED_TIMEOUT_S + i)
            self.assertEqual(out.level, 1)
        mod.apply_frame(packet(0x100000, 0), out, state,
                        now=0.5 + mod.ARMED_TIMEOUT_S + 8)
        self.assertEqual(out.level, 0)  # 超时后仍需 8 帧

    def test_armed_cancelled_by_other_valid_frame(self):
        # F → 5 → A（其他有效帧）撤销签名；重新走 F→5 才能再次武装
        out = FakeOutputs()
        state = mod.OffState()
        mod.apply_frame(packet(mod.IO_STATE_DISCHARGE), out, state, now=0.0)
        mod.apply_frame(packet(mod.IO_STATE_SHUTDOWN_REQ), out, state, now=0.5)
        mod.apply_frame(packet(mod.IO_STATE_ALT), out, state, now=1.0)
        for i in range(mod.DEFAULT_OFF_FRAMES_CONFIRMED):
            mod.apply_frame(packet(0x100000, 0), out, state, now=1.5 + i)
            self.assertEqual(out.level, 1)
        # 重新武装：F → 5 → 0x3
        mod.apply_frame(packet(mod.IO_STATE_DISCHARGE), out, state, now=5.0)
        mod.apply_frame(packet(mod.IO_STATE_SHUTDOWN_REQ), out, state, now=5.5)
        for i in range(mod.DEFAULT_OFF_FRAMES_CONFIRMED - 1):
            mod.apply_frame(packet(0x100000, 0), out, state, now=6.0 + i)
        mod.apply_frame(packet(0x100000, 0), out, state, now=6.0 + 3)
        self.assertEqual(out.level, 0)

    def test_bad_frame_keeps_signature_but_resets_count(self):
        # F → 5 → 坏帧：签名保留，计数清零 → 之后仍需完整 3 帧才关断
        out = FakeOutputs()
        state = mod.OffState()
        mod.apply_frame(packet(mod.IO_STATE_DISCHARGE), out, state, now=0.0)
        mod.apply_frame(packet(mod.IO_STATE_SHUTDOWN_REQ), out, state, now=0.5)
        with self.assertRaises(ValueError):
            mod.apply_frame(packet(0, 255), out, state, now=1.0)
        self.assertEqual(state.off_frames, 0)
        self.assertTrue(state.armed)
        mod.apply_frame(packet(0x100000, 0), out, state, now=1.5)
        mod.apply_frame(packet(0x100000, 0), out, state, now=2.0)
        self.assertEqual(out.level, 1)  # 坏帧打断了连续计数
        mod.apply_frame(packet(0x100000, 0), out, state, now=2.5)
        self.assertEqual(out.level, 0)  # armed 下仍按 3 帧判定

    def test_off_frames_resolution(self):
        old, old_c = os.environ.get(mod.ENV_OFF_FRAMES), os.environ.get(mod.ENV_OFF_FRAMES_CONFIRMED)
        try:
            os.environ.pop(mod.ENV_OFF_FRAMES, None)
            os.environ.pop(mod.ENV_OFF_FRAMES_CONFIRMED, None)
            self.assertEqual(mod.resolve_off_frames(), (mod.DEFAULT_OFF_FRAMES, 'default'))
            self.assertEqual(mod.resolve_off_frames(8), (8, 'command line'))
            os.environ[mod.ENV_OFF_FRAMES] = '7'
            self.assertEqual(mod.resolve_off_frames(),
                             (7, 'environment ' + mod.ENV_OFF_FRAMES))
            # 命令行优先于环境变量
            self.assertEqual(mod.resolve_off_frames(2), (2, 'command line'))
            os.environ[mod.ENV_OFF_FRAMES] = 'abc'
            with self.assertRaises(SystemExit):
                mod.resolve_off_frames()
            os.environ[mod.ENV_OFF_FRAMES] = '0'
            with self.assertRaises(SystemExit):
                mod.resolve_off_frames()
            with self.assertRaises(SystemExit):
                mod.resolve_off_frames(mod.MAX_OFF_FRAMES + 1)
            # confirmed 阈值：独立环境变量与默认值
            self.assertEqual(mod.resolve_off_frames(
                None, env_name=mod.ENV_OFF_FRAMES_CONFIRMED,
                default=mod.DEFAULT_OFF_FRAMES_CONFIRMED),
                (mod.DEFAULT_OFF_FRAMES_CONFIRMED, 'default'))
            os.environ[mod.ENV_OFF_FRAMES_CONFIRMED] = '5'
            self.assertEqual(mod.resolve_off_frames(
                None, env_name=mod.ENV_OFF_FRAMES_CONFIRMED,
                default=mod.DEFAULT_OFF_FRAMES_CONFIRMED),
                (5, 'environment ' + mod.ENV_OFF_FRAMES_CONFIRMED))
        finally:
            for name, val in ((mod.ENV_OFF_FRAMES, old), (mod.ENV_OFF_FRAMES_CONFIRMED, old_c)):
                if val is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = val

    def test_abi(self):
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / 'bms.hpp'
            path.write_text('#pragma pack(push, 1)\nstruct BatteryStatus {' + mod.FIELDS + '};')
            mod.validate_header(path)
            path.write_text('struct BatteryStatus { double voltage; };')
            with self.assertRaises(RuntimeError):
                mod.validate_header(path)

    def test_stream_and_no_timeout(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(pathlib.Path(folder) / 'bms.sock')
            out, stop = FakeOutputs(), threading.Event()
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(1)
            server.settimeout(3)
            worker = threading.Thread(target=mod.monitor, args=(path, out, stop.is_set, .05, .05))
            worker.start()
            conn, _ = server.accept()
            try:
                # More than 5s with a live socket MUST NOT be a disconnect.
                time.sleep(5.2)
                self.assertEqual(out.events, [])
                frame = packet(0x100000, 0)
                conn.sendall(frame[:63])
                time.sleep(.15)
                self.assertEqual(out.events, [])
                conn.sendall(frame[63:] + packet(0x10000a))
                time.sleep(.15)
                self.assertEqual(out.levels, [1, 0])
                self.assertEqual(len(out.events), 2)
                conn.close()
                deadline = time.monotonic() + 2
                while out.levels != [1, 1] and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertEqual(out.levels, [1, 1])
                conn, _ = server.accept()
                # 正常关机序列：F → 5 → 0x3，armed 快路径 3 帧即关断
                conn.sendall(packet(0x10000f))
                time.sleep(.15)
                conn.sendall(packet(0x100005))
                time.sleep(.15)
                conn.sendall(packet(0x100000, 0) * 3)
                time.sleep(.15)
                self.assertEqual(out.level, 0)
            finally:
                stop.set()
                worker.join(2)
                conn.close()
                server.close()
            self.assertFalse(worker.is_alive())

    def test_connection_failure(self):
        out, stop = FakeOutputs(), threading.Event()
        with tempfile.TemporaryDirectory() as folder:
            path = str(pathlib.Path(folder) / 'absent')
            worker = threading.Thread(target=mod.monitor, args=(path, out, stop.is_set, .05, .05))
            worker.start()
            time.sleep(.15)
            stop.set()
            worker.join(2)
            self.assertEqual(out.level, 1)


if __name__ == '__main__':
    unittest.main()
