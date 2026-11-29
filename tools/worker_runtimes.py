"""Worker-side contracts. A model route selects a gateway, not an engine image."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Runtime:
    tag_suffix: str
    entrypoint: str
    executables: tuple
    activity_dir: str
    routes: tuple
    profiler_provider: str
    fixed_title: bool = False
    image_files: tuple = ()

    def image(self, base):
        return base + self.tag_suffix


RUNTIMES = {
    "copilot": Runtime(
        "",
        "agent/entrypoint.sh",
        ("/usr/local/bin/copilot-wrapped",),
        ".copilot/session-state",
        ("legacy",),
        profiler_provider="copilot-cli",
    ),
    "codex": Runtime(
        "-codex",
        "agent/runtimes/codex/entrypoint.sh",
        ("/opt/codex/node_modules/.bin/codex", "/opt/codex/node_modules/.bin/codex-acp"),
        ".codex/sessions",
        ("ghc", "openai"),
        profiler_provider="codex",
        fixed_title=True,
        image_files=(
            ("/opt/codex/configure.py", "agent/runtimes/codex/configure.py"),
            ("/opt/codex/run-codex", "agent/runtimes/codex/run-codex"),
        ),
    ),
}
# Only service names on internal Compose networks; team files cannot supply a URL or secret.
ROUTE_SERVICES = {"ghc": "egress-proxy", "openai": "openai-egress"}


def selection(group):
    kind = group.get("runtime", "copilot")
    if not isinstance(kind, str) or kind not in RUNTIMES:
        raise ValueError(f"Unsupported worker runtime: {kind!r}")
    route = group.get("route", "legacy" if kind == "copilot" else None)
    if route not in RUNTIMES[kind].routes:
        raise ValueError(f"{kind} requires a route from {RUNTIMES[kind].routes}; got {route!r}")
    if route != "legacy" and group.get("endpoint") is not None:
        raise ValueError("Named routes and endpoint overrides cannot be combined")
    return kind, route


@dataclass(frozen=True)
class RouteRequirements:
    gateways: frozenset  # members of ROUTE_SERVICES; Azure endpoints are resolved separately
    azure: bool
    copilot: bool
    worker_base: bool    # requires the machine's PBENCH_AGENT_BASE_URL

    @property
    def upstream(self):
        return ROUTE_SERVICES["ghc"] in self.gateways

    @property
    def direct(self):
        return ROUTE_SERVICES["openai"] in self.gateways


def route_requirements(team):
    """Derive deployment requirements, not credentials, from the frozen worker list."""
    workers = team["workers"] if team is not None else ()
    resolved = [(w, *selection(w)) for w in workers]
    # No snapshot and v1 intentionally retain their original proxy contract.
    legacy = team is None or team["version"] == 1
    worker_base = legacy or any(route == "legacy" and not w["endpoint"] for w, _, route in resolved)
    gateways = {ROUTE_SERVICES[route] for _, _, route in resolved if route != "legacy"}
    if worker_base:
        gateways.add(ROUTE_SERVICES["ghc"])
    return RouteRequirements(
        gateways=frozenset(gateways),
        azure=any(w["endpoint"] for w in workers),
        copilot=legacy or any(kind == "copilot" for _, kind, _ in resolved),
        worker_base=worker_base,
    )


def engine(worker):
    return RUNTIMES[selection(worker)[0]]


def route_url(route):
    return f"http://{ROUTE_SERVICES[route]}:4180/v1"


def image_key(kind):
    # AGENT_IMAGE is also the Actions runner image. Other runtime IDs never derive from that ID.
    return 'AGENT_IMAGE' if kind == 'copilot' else 'AGENT_IMAGE_' + kind.upper()


def compose_image_ref(kind):
    key = image_key(kind)
    return '${' + key + ':?' + key + ' required}'


def image_tags(workers, base_tag):
    kinds = dict.fromkeys(['copilot', *(selection(w)[0] for w in workers)])
    return {kind: RUNTIMES[kind].image(base_tag) for kind in kinds}
