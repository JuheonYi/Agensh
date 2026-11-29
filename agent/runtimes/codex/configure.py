"""Render worker-owned Codex configuration, without importing a host login/profile."""

import json
import os
from pathlib import Path
import re
from string import Template
import urllib.request


def quote(value):
    return json.dumps(value, ensure_ascii=False)


def configure(home, env, config_dir, catalog_loader=None):
    route, model = env["WORKER_ROUTE"], env["WORKER_MODEL"]
    if route not in ("ghc", "openai"):
        raise ValueError(f"Unsupported Codex route: {route}")
    base = env["WORKER_BASE_URL"]
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    lines = [
        f"model = {quote(model)}",
        'model_provider = "agensh"',
        f"model_reasoning_effort = {quote(env['WORKER_EFFORT'])}",
        'approval_policy = "never"',
        'sandbox_mode = "workspace-write"',
        'web_search = "disabled"',
    ]
    if route == "ghc":
        if catalog_loader is None:
            request = urllib.request.Request(base + "/models", headers={"version": "catalog"})
            with urllib.request.urlopen(request, timeout=30) as res:
                catalog = json.load(res)
        else:
            catalog = catalog_loader()
        if not any(item.get("slug") == model for item in catalog["models"]):
            raise ValueError(f"Configured model {model} absent from ghc catalog")
        target = home / "ghc-models.json"
        target.write_text(json.dumps(catalog))
        lines += [f"model_catalog_json = {quote(str(target))}"]
    lines += [
        "[model_providers.agensh]",
        'name = "Agensh gateway"',
        f"base_url = {quote(base)}",
        'wire_api = "responses"',
        'env_key = "AGENSH_GATEWAY_KEY"',
        "supports_websockets = false",
        "[sandbox_workspace_write]",
        "network_access = true",
        "[agents]",
        "enabled = false",
        "[features]",
        "multi_agent_v2 = false",
        "[analytics]",
        "enabled = false",
        "[feedback]",
        "enabled = false",
        '[projects."/work"]',
        'trust_level = "trusted"',
    ]
    # Share the actual commands, credentials and notice shim with Copilot, not the CLI flags.
    servers = json.loads((config_dir / "mcp.json.tmpl").read_text())["mcpServers"]
    if not env.get("BOARD_SERVICE_URL"):
        servers.pop("board", None)
    denied = {}
    for selector in json.loads((config_dir / "copilot-deny-tools.json").read_text()):
        match = re.fullmatch(r"([\w-]+)\(([\w-]+)\)", selector)
        if not match:
            raise ValueError(f"Invalid MCP selector: {selector}")
        denied.setdefault(match[1], []).append(match[2])
    if not denied:
        raise ValueError("Missing MCP policy")

    def expand(s):
        return Template(s).substitute(env)

    for name, spec in servers.items():
        section = "mcp_servers." + quote(name)
        lines += [
            f"[{section}]",
            f"command = {quote(expand(spec['command']))}",
            f"args = {quote([expand(a) for a in spec['args']])}",
            f"tool_timeout_sec = {int(expand(spec['timeout'])) // 1000}",
            "enabled = true",
            f"disabled_tools = {quote(denied.get(name, []))}",
            f"[{section}.env]",
        ]
        lines.extend(f"{quote(k)} = {quote(expand(v))}" for k, v in spec["env"].items())
    target = home / "config.toml"
    target.write_text("\n".join(lines) + "\n")
    target.chmod(0o600)


if __name__ == "__main__":
    configure(Path(os.environ["CODEX_HOME"]), os.environ, Path("/opt/omcgitea/config"))
