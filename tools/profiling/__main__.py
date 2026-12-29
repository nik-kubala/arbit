"""Capture CPU with py-spy, import completed recordings, or replay synthetic data."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import signal
import sys
from contextlib import contextmanager
from pathlib import Path

from . import capture, report


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes the rejected input.
        self.exit(2, "invalid options; use --help\n")


def parse():
    parser = Parser(prog="python3 -m tools.profiling", description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("capabilities")
    spy = subs.add_parser("capture-cpu", help="authorized operator only: nonblocking py-spy")
    spy.add_argument("--pid", type=int, required=True)
    spy.add_argument("--duration", type=int, default=10,
                     help=f"minimum 1–{capture.SPY_LIMIT_S - capture.SPY_RESERVE_S} seconds "
                          f"at {capture.SPY_HZ} Hz (default 10); py-spy gets "
                          f"{capture.SPY_RESERVE_S} extra second, {capture.SPY_LIMIT_S} seconds max")
    cpu = subs.add_parser("import-cpu")
    cpu.add_argument("--source", choices=("py-spy", "perf"), required=True)
    cpu.add_argument("--duration", type=float, required=True, help="actual capture seconds")
    cpu.add_argument("--captured-at", help="UTC ISO timestamp (default: start of stdin import)")
    ram = subs.add_parser("import-ram")
    ram.add_argument("--input", type=Path, required=True, help="private Memray recording")
    replay = subs.add_parser("replay")
    replay.add_argument("--kind", choices=("baseline", "cpu", "ram", "disk", "network"), required=True)
    replay.add_argument("--events", type=int, default=80, help="10–400 (RAM: 10–120)")
    replay.add_argument("--cycles", type=int, default=2, help="1–8")
    for sub in (cpu, spy, ram, replay):
        services = report.CPU_SERVICES if sub in (cpu, spy) else report.SERVICES
        sub.add_argument("--service", choices=services, required=True)
        sub.add_argument("--output", type=Path, help="existing private directory outside Git")
    args = parser.parse_args()
    if args.action != "capabilities" and getattr(args, "kind", None) != "baseline" and not args.output:
        parser.error("output required")
    return args


@contextmanager
def quiet():
    # Native readers and workload libraries may print raw paths even on success.
    stdout, stderr = os.dup(1), os.dup(2)
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(stdout, 1)
        os.dup2(stderr, 2)
        os.close(stdout)
        os.close(stderr)


def collect(args):
    if args.action == "capabilities":
        return {"py-spy": bool(shutil.which("py-spy")), "perf": bool(shutil.which("perf")),
                "memray": importlib.util.find_spec("memray") is not None,
                "sigprof": hasattr(signal, "ITIMER_PROF")}
    expected_dir = None
    if args.output:
        with report.private_directory(args.output, lock=False) as fd:
            expected_dir = os.fstat(fd)
    info = {}
    if args.action == "import-cpu":
        profile = capture.folded(sys.stdin.buffer, args.source, args.duration, args.captured_at)
    elif args.action == "capture-cpu":
        profile = capture.capture_cpu(args.pid, args.duration)
    elif args.action == "import-ram":
        profile = capture.memray_peak(args.input, args.output)
    else:
        from .replay import replay
        profile, info = replay(args.service, args.kind, args.events, args.cycles)
    if profile is not None:
        info["profile"] = report.publish(args.output, args.service, profile,
                                         offline=args.action == "replay", expected_dir=expected_dir)
        info["total"] = sum(profile.stacks.values())
    return info


def main():
    args = parse()
    try:
        with quiet():
            result = collect(args)
    except ImportError:
        sys.exit("dependency unavailable; check capabilities and requirements")
    except OSError:
        sys.exit("I/O failed; check private paths and permissions")
    except RuntimeError:
        sys.exit("collector unavailable or replay failed")
    except capture.IncompleteCapture:
        sys.exit("incomplete py-spy capture; no samples published")
    except report.EmptyProfile:
        sys.exit("no samples or measured activity; nothing published")
    except Exception:
        sys.exit("invalid input, empty profile or unsafe destination")
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
