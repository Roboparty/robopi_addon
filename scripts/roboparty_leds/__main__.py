# SPDX-License-Identifier: GPL-3.0

import argparse
import json
import sys

try:
    from .leds import DEVICE_PATH, WS2812LEDs
except ImportError:
    from leds import DEVICE_PATH, WS2812LEDs


def json_argument(value: str) -> object:
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RoboPi2 WS2812 LED controller")
    parser.add_argument("--device", default=DEVICE_PATH)
    subparsers = parser.add_subparsers(dest="command", required=True)

    set_parser = subparsers.add_parser("set", help="set LED RGB colors")
    set_parser.add_argument("colors", type=json_argument)
    subparsers.add_parser("off", help="turn all LEDs off")

    sequence_parser = subparsers.add_parser("sequence", help="play a timed sequence")
    sequence_parser.add_argument("steps", type=json_argument)
    sequence_parser.add_argument(
        "--time-unit",
        choices=("milliseconds", "ms", "seconds", "s"),
        default="milliseconds",
    )

    pulse_parser = subparsers.add_parser("pulse", help="run on/off LED pulse steps")
    pulse_parser.add_argument("steps", type=json_argument)
    pulse_parser.add_argument(
        "--time-unit",
        choices=("milliseconds", "ms", "seconds", "s"),
        default="seconds",
    )

    args = parser.parse_args(argv)
    leds = WS2812LEDs(args.device)
    try:
        if args.command == "set":
            leds.set_color(args.colors)
        elif args.command == "off":
            leds.off()
        elif args.command == "sequence":
            leds.sequence(args.steps, time_unit=args.time_unit)
        else:
            leds.pulse_sequence(args.steps, time_unit=args.time_unit)
    except (OSError, ValueError) as exc:
        print(f"LED control failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
