"""Print pilot usage statistics from the local JSONL log."""

import argparse
import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shadow_orbit.v0_telemetry import render_usage_report_text, summarize_usage_log


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-path", type=Path, default=os.environ.get("ORBIT_USAGE_LOG_PATH"))
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    if not args.log_path:
        parser.error("--log-path or ORBIT_USAGE_LOG_PATH is required")
    try:
        summary = summarize_usage_log(args.log_path)
    except (OSError, ValueError, KeyError, TypeError):
        print("Could not read the ORBIT usage log.", file=sys.stderr)
        return 1
    print(
        json.dumps(summary, sort_keys=True)
        if args.format == "json"
        else render_usage_report_text(summary)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
