import importlib.util
import json
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[1] / "scripts/robopi-joy-relay.py"
spec = importlib.util.spec_from_file_location("joy_relay", path)
joy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(joy)


def frame(lx=0, a="up", lt=1):
    axes = dict.fromkeys(joy.AXES, 0)
    axes.update(lx=lx, lt=lt, rt=1)
    buttons = dict.fromkeys(joy.BUTTONS, "up")
    buttons.update(a=a)
    return json.dumps(dict(axes=axes, buttons=buttons)).encode()


class TestRelay(unittest.TestCase):
    def test_reject_invalid_data(self):
        relay = joy.Relay()
        for packet in (b"{", b"{}", b"null", b"[]" * 600, frame(lx=True),
                       frame(lx=float("nan")), frame(lx=-1.01), frame(a="on")):
            self.assertIsNone(relay.accept(packet, joy.SOURCE, 0))
        self.assertIsNone(relay.accept(frame(), "192.168.137.3", 1))
        self.assertIsNone(relay.last)

    def test_startup_timeout_and_reconnect(self):
        relay = joy.Relay()
        for i in range(30):
            self.assertIsNone(relay.accept(frame(a="down"), joy.SOURCE, i / 50))
        for i in range(30, 55):
            self.assertIsNone(relay.accept(frame(), joy.SOURCE, i / 50))
        self.assertIsNotNone(relay.accept(frame(), joy.SOURCE, 1.1))
        motion = frame(lx=0.75, a="down", lt=-1)
        self.assertEqual(json.loads(relay.accept(motion, joy.SOURCE, 1.12)), json.loads(motion))
        self.assertIsNone(relay.expire(1.36))
        neutral = json.loads(relay.expire(1.38))
        self.assertEqual(set(neutral["axes"].values()), {0})
        self.assertEqual(set(neutral["buttons"].values()), {"up"})
        self.assertIsNone(relay.expire(1.4))
        self.assertIsNone(relay.accept(motion, joy.SOURCE, 1.5))
        self.assertIsNone(relay.accept(frame(lt=0), joy.SOURCE, 1.6))
        for i in range(81, 108):
            result = relay.accept(frame(), joy.SOURCE, i / 50)
        self.assertIsNotNone(result)


if __name__ == "__main__":
    unittest.main()
