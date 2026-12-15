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

    def events(self, pattern, start, end, stream=None):
        command = [
            "aws", "logs", "filter-log-events", "--region", "us-east-1",
            "--log-group-name", self.group, "--filter-pattern", pattern,
            "--start-time", str(start), "--end-time", str(end),
            "--output", "json", "--no-paginate", "--no-cli-pager",
        ]
        if stream:
            command.extend(["--log-stream-names", stream])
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


def turn_window(reader, turn, start, end):
    marker = f"[harness] converse timing turn_id={turn} event="
    starts = {}
    for event in reader.events('"[harness] converse timing"', start, end):
        message = event["message"]
        if not message.startswith(marker):
            continue
        kind = message[len(marker):].partition(" ")[0].strip()
        stream = event["logStreamName"]
        if kind == "turn_start":
            starts[stream] = event["timestamp"]
        elif kind == "turn_end" and stream in starts:
            return starts[stream], event["timestamp"] + 1, stream
    raise SystemExit("No matching turn_start and turn_end in one stream. Check --turn and --since.")


def find_body(reader, turn, start, end):
    stream = None
    if turn is not None:
        start, end, stream = turn_window(reader, turn, start, end)
    selected = None
    for event in reader.events('"[gateway-capture]"', start, end, stream):
        if stream is not None and event["logStreamName"] != stream:
            continue
        if start <= event["timestamp"] < end and event["message"].startswith(PREFIX):
            selected = event["message"][len(PREFIX):]
            # filter-log-events returns chronological results. A turn uses its first step.
            if turn is not None:
                break
    if selected is None:
        raise SystemExit("No gateway capture found in the requested window.")
    if selected.startswith("skipped: too large"):
        raise SystemExit("Gateway capture was skipped because the request was too large.")
    try:
        capture = json.loads(selected)
    except ValueError:
        raise SystemExit("Invalid or truncated gateway capture.") from None
    if not isinstance(capture, dict) or not isinstance(capture.get("body"), dict):
        raise SystemExit("Gateway capture has no request body object.")
    return capture["body"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", choices=["staging"], required=True)
    parser.add_argument("--log-group", default="/ecs/leaf-platform-harness")
    parser.add_argument("--out", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--turn")
    mode.add_argument("--latest", action="store_true")
    parser.add_argument("--since", type=int, help="Lookback in minutes (default 60 for --turn)")
    args = parser.parse_args()
    if args.latest and args.since is None:
        parser.error("--latest requires --since MINUTES")
    if args.since is not None and args.since <= 0:
        parser.error("--since must be positive")
    end = int(time.time() * 1000) + 1
    start = max(0, end - (args.since or 60) * 60000)
    body = find_body(LogReader(args.log_group), args.turn, start, end)
    args.out.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
