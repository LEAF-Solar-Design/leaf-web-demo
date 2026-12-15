"""Export a staging gateway body for turn_replay.py --request-file."""

import argparse
import json
import subprocess
import time
from pathlib import Path


PREFIX = "[gateway-capture] "


class LogReader:
    def __init__(self, group):
        self.group = group
        self.remaining = 5

    def events(self, pattern, start, end):
        command = [
            "aws", "logs", "filter-log-events", "--region", "us-east-1",
            "--log-group-name", self.group, "--filter-pattern", pattern,
            "--start-time", str(start), "--end-time", str(end),
            "--output", "json", "--no-paginate", "--no-cli-pager",
        ]
        token = None
        while True:
            if not self.remaining:
                raise SystemExit("CloudWatch exceeded five pages. Narrow --since and retry.")
            self.remaining -= 1
            try:
                result = subprocess.run(
                    command + (["--next-token", token] if token else []),
                    capture_output=True, check=True, timeout=60,
                )
                page = json.loads(result.stdout)
            except subprocess.TimeoutExpired:
                raise SystemExit("CloudWatch request timed out after 60 seconds.") from None
            except (OSError, subprocess.CalledProcessError, ValueError):
                raise SystemExit("CloudWatch read failed. Check AWS CLI access and --log-group.") from None
            yield from page.get("events", [])
            token = page.get("nextToken")
            if not token:
                return


def parse_capture(payload):
    if payload.startswith("skipped: too large"):
        raise SystemExit("Gateway capture was skipped because the request was too large.")
    try:
        capture = json.loads(payload)
    except ValueError:
        raise SystemExit("Invalid or truncated gateway capture.") from None
    if not isinstance(capture, dict):
        raise SystemExit("Invalid gateway capture.")
    return capture


def find_body(reader, turn, start, end, step=None, list_steps=False):
    pattern = '"[gateway-capture]"'
    if turn is not None:
        pattern += " " + json.dumps(turn)
    latest = None
    steps = {}
    for event in reader.events(pattern, start, end):
        message = event["message"]
        if not message.startswith(PREFIX):
            continue
        payload = message[len(PREFIX):]
        if turn is None:
            latest = payload
            continue
        if payload.startswith("skipped: too large"):
            continue  # Legacy skip notices have no turn context.
        capture = parse_capture(payload)
        if capture.get("turn_id") != turn:
            continue
        number = capture.get("step")
        if type(number) is not int or number < 1:
            raise SystemExit(f"Invalid capture step for turn {turn}.")
        steps[number] = (capture, len(message.encode("utf-8")))

    if turn is None:
        if latest is None:
            raise SystemExit("No gateway capture found in the requested window.")
        capture = parse_capture(latest)
    else:
        if not steps:
            raise SystemExit(f"No gateway captures for turn {turn}. Check --turn and --since.")
        if list_steps:
            for number, (capture, size) in sorted(steps.items()):
                skipped = " skipped: too large" if capture.get("skipped") else ""
                print(f"step={number} captured_at={capture['captured_at']} bytes={capture.get('bytes', size)}{skipped}")
            return
        if step is None:
            step = max(steps)
        if step not in steps:
            raise SystemExit(f"No gateway capture for turn {turn} step {step}.")
        capture, _ = steps[step]
    if capture.get("skipped") == "too large":
        raise SystemExit("Gateway capture was skipped because the request was too large.")
    if not isinstance(capture.get("body"), dict):
        raise SystemExit("Gateway capture has no request body object.")
    return capture["body"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", choices=["staging"], required=True)
    parser.add_argument("--log-group", default="/ecs/leaf-platform-harness")
    parser.add_argument("--out", type=Path, help="Output file (required unless listing steps)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--turn")
    mode.add_argument("--latest", action="store_true")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--step", type=int, help="Export this turn step (default: last)")
    selection.add_argument("--list", action="store_true", help="List turn steps without exporting")
    parser.add_argument("--since", type=int, help="Lookback in minutes (default 60 for --turn)")
    args = parser.parse_args()
    if args.latest and (args.list or args.step is not None):
        parser.error("--list and --step require --turn")
    if args.step is not None and args.step <= 0:
        parser.error("--step must be positive")
    if not args.list and args.out is None:
        parser.error("--out is required unless using --list")
    if args.latest and args.since is None:
        parser.error("--latest requires --since MINUTES")
    if args.since is not None and args.since <= 0:
        parser.error("--since must be positive")
    end = int(time.time() * 1000) + 1
    start = max(0, end - (args.since or 60) * 60000)
    body = find_body(LogReader(args.log_group), args.turn, start, end, args.step, args.list)
    if args.list:
        return
    args.out.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
