"""Resolve count/model/endpoint teams, archive exact worker mappings and name runs."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys

if __package__:
    from .worker_runtimes import selection, versions, engine, route_requirements
    from .llm.providers import resolve
else:
    from worker_runtimes import selection, versions, engine, route_requirements
    from llm.providers import resolve


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def load(path):
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict) or set(data) != {"agents"} or not isinstance(data["agents"], list) or not data["agents"]:
        raise ValueError("Team config must contain only a nonempty agents list")
    workers = []
    extended = any(isinstance(g, dict) and ("runtime" in g or "route" in g) for g in data["agents"])
    for group in data["agents"]:
        if not isinstance(group, dict) or set(group) - {"count", "model", "endpoint", "route", "runtime"}:
            raise ValueError("Agent entries accept count, model, endpoint, runtime and route only")
        count = group.get("count", 1)
        if type(count) is not int or count < 1:
            raise ValueError("Agent count must be a positive integer")
        if not isinstance(group.get("model"), str):
            raise ValueError("Each agent entry requires a model string")
        if "endpoint" in group and not isinstance(group["endpoint"], str):
            raise ValueError("endpoint must be a URL string when specified")
        provider = resolve(group["model"], group.get("endpoint"))
        kind, route = selection(group)
        if extended:
            provider.update(runtime=kind, route=route)
        for _ in range(count):
            workers.append({"agent": f"pbench-worker{len(workers) + 1}", **provider})
    counts = Counter(w["model"] for w in workers)
    slug = f"n{len(workers)}_" + "_".join(
        re.sub(r"[^a-z0-9.-]", "-", model.lower().replace("gpt-", "gpt")) + f"x{count}"
        for model, count in counts.items()
    )
    if len(slug) > 64:
        slug = slug[:61] + "..."
    return {
        "version": 2 if extended else 1, "input": data, "workers": workers,
        "config_hash": fingerprint(workers)[:8], "team_slug": slug,
        **({"runtime_versions": versions({w["runtime"] for w in workers})} if extended
           else {"copilot_cli_version": "1.0.70"}),
        "resolver_sha256": {
            "team_config.py": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "providers.py": hashlib.sha256((Path(__file__).parent / "llm/providers.py").read_bytes()).hexdigest(),
        },
    }


def read_snapshot(path):
    data = json.loads(Path(path).read_text())
    if data.get("version") not in (1, 2) or not data.get("workers"):
        raise ValueError(f"Invalid team snapshot: {path}")
    if fingerprint(data["workers"])[:8] != data["config_hash"]:
        raise ValueError(f"Team snapshot hash mismatch: {path}")
    expected = [f"pbench-worker{i + 1}" for i in range(len(data["workers"]))]
    if [w["agent"] for w in data["workers"]] != expected:
        raise ValueError(f"Invalid worker indices in team snapshot: {path}")
    if data["version"] == 2:
        for w in data["workers"]:
            if not {"runtime", "route"} <= w.keys():
                raise ValueError(f"Missing runtime/route in snapshot: {path}")
            selection(w)
    return data


def write_snapshot(data, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2) + "\n"
    if path.exists():
        if path.read_text() != text:
            raise ValueError(f"Refusing to overwrite a different team snapshot: {path}")
        return
    with path.open("x") as stream:
        stream.write(text)


def run_id(data):
    return f"{data['team_slug']}_{datetime.now(timezone.utc):%Y%m%dt%H%M%S%fZ}_{data['config_hash']}"


def archived(trajectory, agents):
    path = trajectory / "team_config.json"
    if not path.exists():
        return None
    data = read_snapshot(path)
    if {w["agent"] for w in data["workers"]} != set(agents):
        raise ValueError(f"Archived team mapping does not match actual worker directories: {path}")
    return data


def summary(data):
    return ", ".join(f"{count}x {model}" for model, count in
                     Counter(w["model"] for w in data["workers"]).items()) + f" [{data['config_hash']}]"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("count", "run-id", "snapshot", "image-checks", "activity", "needs-upstream", "image-files", "inspect"))
    parser.add_argument("config", type=Path)
    parser.add_argument("output", nargs="?", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "inspect":
            data = read_snapshot(args.config)
            print(f"v{data['version']} {data['config_hash']}")
            for w in data['workers']:
                print(w['agent'], *selection(w), w['model'])
            return
        if args.command in ("image-checks", "image-files", "activity"):
            workers = read_snapshot(args.config)["workers"]
            if args.command == "activity":
                for w in workers:
                    print(w["agent"], engine(w).activity_dir)
            else:
                for spec in dict.fromkeys(map(engine, workers)):
                    if args.command == "image-checks":
                        print(spec.image(str(args.output)), spec.entrypoint, *spec.executables)
                    else:
                        for target, source in spec.image_files:
                            print(spec.image(str(args.output)), target, source)
            return
        data = load(args.config)
        if args.command == "count":
            explicit = os.environ.get("WORKERS")
            if explicit and int(explicit) != len(data["workers"]):
                raise ValueError("WORKERS conflicts with team config count")
            print(len(data["workers"]))
        elif args.command == "needs-upstream":
            print(int(route_requirements(data).upstream))
        elif args.command == "run-id":
            print(run_id(data))
        else:
            if args.output is None:
                raise ValueError("snapshot requires an output path")
            write_snapshot(data, args.output)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Team config error: {error}\n")


if __name__ == "__main__":
    main()
