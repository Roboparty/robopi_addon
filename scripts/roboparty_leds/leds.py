# SPDX-License-Identifier: GPL-3.0

"""WS2812 LED controller for the RoboPi2."""

from __future__ import annotations

import os
import time
from collections.abc import Iterable
from typing import BinaryIO


LED_COUNT = 12
DEVICE_PATH = "/dev/robopi-ws2812"


class LEDValidationError(ValueError):
    """Raised when an LED frame or sequence is invalid."""


class LEDDeviceNotFoundError(OSError):
    """Raised when the WS2812 driver device node is missing."""


class WS2812LEDs:
    def __init__(self, device_path: str = DEVICE_PATH, led_count: int = LED_COUNT) -> None:
        if led_count <= 0:
            raise ValueError("led_count must be positive")
        self.device_path = device_path
        self.led_count = led_count
        self._device: BinaryIO | None = None

    def __enter__(self) -> "WS2812LEDs":
        self.open()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def _ensure_device(self) -> None:
        # The driver node disappears when the module is unloaded or the board
        # is not the expected model, so verify it before every access.
        if not os.path.exists(self.device_path):
            raise LEDDeviceNotFoundError(
                f"LED device {self.device_path} not found; "
                "check that the robopi-ws2812 driver is loaded"
            )

    def open(self) -> None:
        self._ensure_device()
        if self._device is None:
            self._device = open(self.device_path, "wb", buffering=0)

    def close(self) -> None:
        if self._device is not None:
            self._device.close()
            self._device = None

    @staticmethod
    def _channel(value: object, description: str) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise LEDValidationError(f"{description} must be an integer")
        if isinstance(value, float) and not value.is_integer():
            raise LEDValidationError(f"{description} must be an integer")
        channel = int(value)
        if not 0 <= channel <= 255:
            raise LEDValidationError(f"{description} must be 0..255")
        return channel

    def frame_bytes(self, colors: Iterable[Iterable[object]]) -> bytes:
        try:
            color_list = list(colors)
        except TypeError as exc:
            raise LEDValidationError("colors must be a sequence of RGB colors") from exc
        if len(color_list) > self.led_count:
            raise LEDValidationError(f"at most {self.led_count} colors can be specified")

        frame = bytearray(self.led_count * 3)
        for index, color in enumerate(color_list):
            if isinstance(color, (str, bytes)) or not isinstance(color, Iterable):
                raise LEDValidationError("each color must contain [r, g, b]")
            rgb = list(color)
            if len(rgb) != 3:
                raise LEDValidationError("each color must contain [r, g, b]")
            r = self._channel(rgb[0], "red")
            g = self._channel(rgb[1], "green")
            b = self._channel(rgb[2], "blue")
            # The BSP frame format is GRB, although the public API uses RGB.
            frame[index * 3:index * 3 + 3] = bytes((g, r, b))
        return bytes(frame)

    def write_frame(self, frame: bytes) -> None:
        expected = self.led_count * 3
        if len(frame) != expected:
            raise LEDValidationError(f"frame must contain exactly {expected} bytes")
        self._ensure_device()
        owns_device = self._device is None
        if owns_device:
            self.open()
        try:
            written = self._device.write(frame)
            if written != expected:
                raise OSError(f"short WS2812 frame write: {written}/{expected}")
        finally:
            if owns_device:
                self.close()

    def set_color(self, colors: Iterable[Iterable[object]]) -> None:
        self.write_frame(self.frame_bytes(colors))

    set_colors = set_color
    set_leds = set_color

    def all_off(self) -> None:
        self.write_frame(bytes(self.led_count * 3))

    off = all_off

    @staticmethod
    def _step_colors(step: object) -> Iterable[Iterable[object]]:
        if not isinstance(step, dict):
            raise LEDValidationError("sequence items must be objects")
        for key in ("colors", "leds", "frame", "rgb"):
            if key in step:
                return step[key]
        extra = [value for key, value in step.items() if key != "time"]
        if len(extra) == 1:
            return extra[0]
        raise LEDValidationError('sequence items require "time" and a colors/leds/frame field')

    def sequence(self, steps: Iterable[object], *, time_unit: str = "milliseconds") -> None:
        unit = time_unit.lower()
        if unit not in ("milliseconds", "ms", "seconds", "s"):
            raise ValueError("time_unit must be milliseconds/ms or seconds/s")
        if isinstance(steps, (str, bytes)):
            raise LEDValidationError("sequence must be a sequence of steps")
        for step in steps:
            if not isinstance(step, dict) or "time" not in step:
                raise LEDValidationError('sequence items require "time"')
            duration = step["time"]
            if isinstance(duration, bool) or not isinstance(duration, (int, float)):
                raise LEDValidationError("time must be a number")
            if duration < 0:
                raise LEDValidationError("time must not be negative")
            seconds = float(duration) if unit in ("seconds", "s") else float(duration) / 1000
            self.set_color(self._step_colors(step))
            time.sleep(seconds)

    run_sequence = sequence
    play_sequence = sequence

    def pulse_sequence(self, steps: Iterable[object], *, time_unit: str = "seconds") -> None:
        unit = time_unit.lower()
        if unit not in ("milliseconds", "ms", "seconds", "s"):
            raise ValueError("time_unit must be milliseconds/ms or seconds/s")
        if isinstance(steps, (str, bytes)):
            raise LEDValidationError("steps must be a sequence")

        for step in steps:
            if not isinstance(step, dict):
                raise LEDValidationError("sequence items must be objects")
            for key in ("color", "up", "down"):
                if key not in step:
                    raise LEDValidationError(f'sequence item requires "{key}"')

            durations = {}
            for key in ("up", "down"):
                duration = step[key]
                if isinstance(duration, bool) or not isinstance(duration, (int, float)):
                    raise LEDValidationError(f"{key} must be a number")
                if duration < 0:
                    raise LEDValidationError(f"{key} must not be negative")
                durations[key] = (
                    float(duration)
                    if unit in ("seconds", "s")
                    else float(duration) / 1000
                )

            self.set_color(step["color"])
            time.sleep(durations["up"])
            self.all_off()
            time.sleep(durations["down"])

    timed_sequence = pulse_sequence
    blink_sequence = pulse_sequence


LEDController = WS2812LEDs
Leds = WS2812LEDs