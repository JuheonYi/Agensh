"""A team topology selects role text, not services, tools or runtime permissions."""

import hashlib
import json
from pathlib import Path


PROMPTS = Path(__file__).resolve().parents[1] / "prompts"
AGENT_PROMPT = "/opt/omcgitea/prompts/agents.md"
# Exact role span in the historical template; leave the sync instructions on
# the same line intact and fail if the baseline no longer matches.
PEER = (b"${PBENCH_WORKERS} coders, all equal. You claim what to build, you build it, you merge it, and\n"
        b"you choose the next thing.")


def centralized(roster):
    if len(roster) < 2:
        raise ValueError("centralized requires a coordinator and at least one worker")
    return {agent: "coordinator" if i == 0 else "worker" for i, agent in enumerate(roster)}


TOPOLOGIES = {
    "self-organized": lambda roster: dict.fromkeys(roster, "peer"),
    "centralized": centralized,
}


def prepare(name, roster, launch):
    roles = TOPOLOGIES[name](roster)
    original = PROMPTS / "agents.txt"
    base = original.read_bytes()
    files = {}
    for role in dict.fromkeys(roles.values()):
        if role == "peer":
            path, data = original, base
        else:
            if base.count(PEER) != 1:
                raise ValueError("expected exactly one original peer role in agents.txt")
            fragment = (PROMPTS / "topologies" / name / f"{role}.txt").read_bytes().removesuffix(b"\n")
            data = base.replace(PEER, fragment)
            path = launch / "role-prompts" / f"{role}.txt"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o444)  # bind-mounted file must be readable by the non-root worker
        files[role] = {"path": str(path), "sha256": hashlib.sha256(data).hexdigest()}
    snapshot = launch / "topology.json"
    snapshot.write_text(json.dumps({"name": name, "roles": roles, "prompts": files}, indent=2) + "\n")
    return snapshot
