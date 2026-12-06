"""Names for Agensh resources, not for ProgramBench datasets or evaluation."""
import argparse
import hashlib
import re
from typing import NamedTuple


# Each managed launch leases this many consecutive host ports and one /16.
PORT_BLOCK_SIZE = 256


def task_key(task_id: str) -> str:
    match = re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*?__([A-Za-z0-9][A-Za-z0-9_.-]*)\.[A-Za-z0-9]+", task_id)
    if not match:
        raise ValueError(f"invalid ProgramBench instance ID: {task_id!r}")
    prefix = re.sub(r"[^a-z0-9]+", "-", match[1].lower()).strip("-")[:12].rstrip("-") or "task"
    return f"{prefix}-{hashlib.sha256(task_id.encode()).hexdigest()[:16]}"


class ProfileNames(NamedTuple):
    name: str
    project: str


def profile_names(task_id: str, suffix: str) -> ProfileNames:
    name = "pbench-single-node-" + task_key(task_id) + (f"-{suffix}" if suffix else "")
    return ProfileNames(name, "omcgitea-" + name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task")
    parser.add_argument("--profile-suffix", help="print the profile name instead of the worker image key")
    args = parser.parse_args()
    try:
        print(task_key(args.task) if args.profile_suffix is None else profile_names(args.task, args.profile_suffix).name)
    except ValueError as exc:
        parser.error(str(exc))
