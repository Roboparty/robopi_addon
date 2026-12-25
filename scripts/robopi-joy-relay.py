#!/usr/bin/python3
"""Relay fresh, complete NX input snapshots to the local rp-server bridge."""

import json
import socket
import time

LISTEN = ("192.168.137.250", 19123)
SOURCE = "192.168.137.4"
BRIDGE = ("127.0.0.1", 9123)
AXES = set("lx ly lt rx ry rt".split())
BUTTONS = set("a b x y lb rb ltb rtb select start mode ls rs du dd dl dr".split())


def decode(packet):
    try:
        if len(packet) > 1024:
            return None
        frame = json.loads(packet)
        axes, buttons = frame["axes"], frame["buttons"]
        if not isinstance(axes, dict) or axes.keys() != AXES:
            return None
        if not isinstance(buttons, dict) or buttons.keys() != BUTTONS:
            return None
        if not all(type(v) in (int, float) and -1 <= v <= 1 for v in axes.values()):
            return None
        if not all(v in ("up", "down") for v in buttons.values()):
            return None
        return axes, buttons
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


class Relay:
    def __init__(self):
        self.last = None
        self.centered = None
        self.active = False

    def expire(self, now):
        if self.last is not None and now - self.last >= 0.25:
            self.last = self.centered = None
            was_active = self.active
            self.active = False
            if was_active:
                print("NX input lost, waiting for neutral", flush=True)
                return json.dumps(dict(axes=dict.fromkeys(AXES, 0),
                                       buttons=dict.fromkeys(BUTTONS, "up"))).encode()

    def accept(self, packet, source, now):
        if source != SOURCE:
            return None
        state = decode(packet)
        if not state:
            return None
        axes, buttons = state
        self.last = now
        if not self.active:
            if ("down" in buttons.values() or min(axes["lt"], axes["rt"]) < 0.9
                    or any(abs(axes[k]) > 0.12 for k in ("lx", "ly", "rx", "ry"))):
                self.centered = None
                return None
            if self.centered is None:
                self.centered = now
            if now - self.centered < 0.5:
                return None
            self.active = True
            print("NX input active", flush=True)
        return json.dumps(dict(axes=axes, buttons=buttons)).encode()


def main():
    relay = Relay()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
        rx.bind(LISTEN)
        rx.settimeout(0.05)
        while True:
            try:
                packet, peer = rx.recvfrom(1025)
            except socket.timeout:
                packet, peer = b"", ("", 0)
            now = time.monotonic()
            neutral = relay.expire(now)
            if neutral:
                tx.sendto(neutral, BRIDGE)
            data = relay.accept(packet, peer[0], now)
            if data:
                tx.sendto(data, BRIDGE)


if __name__ == "__main__":
    main()
