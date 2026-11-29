"""Probe every distinct team route with a real tool-call round trip; no benchmark."""

import argparse
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request

from ..team_config import load
from ..worker_runtimes import route_requirements
from .providers import SCOPE, azure_url


def profile_values(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines()
                if "=" in line and not line.startswith("#"))


def probe(worker, profile, credential=None):
    responses = worker["wire_api"] == "responses"
    tool = {
        "name": "echo_check", "description": "Return the input value.",
        "parameters": {"type": "object", "properties": {"value": {"type": "string"}},
                       "required": ["value"], "additionalProperties": False},
    }
    payload = {"model": worker["wire_model"]}
    if responses:
        payload.update(
            input="Call echo_check with value ready.", tools=[{"type": "function", **tool}],
            tool_choice={"type": "function", "name": "echo_check"},
            max_output_tokens=2048, reasoning={"effort": worker["reasoning_effort"]},
        )
        path = "/v1/responses"
    else:
        payload.update(
            messages=[{"role": "user", "content": "Call echo_check with value ready."}],
            tools=[{"type": "function", "function": tool}],
            tool_choice={"type": "function", "function": {"name": "echo_check"}},
            max_completion_tokens=2048, reasoning_effort=worker["reasoning_effort"],
        )
        path = "/chat/completions"
    route = worker.get("route", "legacy")
    if route == "openai":
        url = "https://api.openai.com" + path
    elif worker["endpoint"]:
        if worker["provider_type"] == "azure":
            path = f"/openai/deployments/{worker['wire_model']}{path}?api-version={worker['api_version']}"
        else:
            path = "/openai/v1/" + ("responses" if responses else "chat/completions")
        url = azure_url(worker, path)
    else:
        url = profile["PBENCH_LLM_UPSTREAM"].rstrip("/") + path

    if route == "ghc":
        with urllib.request.urlopen(profile["PBENCH_LLM_UPSTREAM"].rstrip("/") + "/health", timeout=10) as res:
            if "copilot_headers" not in json.load(res):
                raise ValueError("ghc upstream is not a coproxy gateway")

    def request(body):
        if route == "openai":
            headers = {"Authorization": "Bearer " + Path(profile["OPENAI_API_KEY_FILE"]).read_text().strip()}
        elif worker["endpoint"]:
            headers = {"Authorization": f"Bearer {credential.get_token(SCOPE).token}"}
        else:
            key = "api-key" if profile.get("UPSTREAM_AUTH_STYLE") == "api-key" else "Authorization"
            token = profile["UPSTREAM_AUTH_TOKEN"]
            headers = {key: token if key == "api-key" else f"Bearer {token}"}
        headers["Content-Type"] = "application/json"
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    url, data=json.dumps(body).encode(), headers=headers), timeout=120) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:700]
            raise ValueError(f"HTTP {error.code}: {detail}") from error

    first = request(payload)
    if responses:
        calls = [e for e in first.get("output", []) if e["type"] == "function_call"]
        if len(calls) != 1 or calls[0]["name"] != "echo_check":
            raise ValueError("Provider did not produce the requested tool call")
        if json.loads(calls[0]["arguments"]) != {"value": "ready"}:
            raise ValueError("Provider returned incorrect tool arguments")
        payload["input"] = [
            {"role": "user", "content": "Call echo_check with value ready."},
            *first["output"],
            {"type": "function_call_output", "call_id": calls[0]["call_id"], "output": "ready"},
        ]
    else:
        message = first["choices"][0]["message"]
        calls = message.get("tool_calls", [])
        if len(calls) != 1 or calls[0]["function"]["name"] != "echo_check":
            raise ValueError("Provider did not produce the requested tool call")
        if json.loads(calls[0]["function"]["arguments"]) != {"value": "ready"}:
            raise ValueError("Provider returned incorrect tool arguments")
        payload["messages"].extend([
            {"role": "assistant", "content": message.get("content"), "tool_calls": calls},
            {"role": "tool", "tool_call_id": calls[0]["id"], "content": "ready"},
        ])
    payload["tool_choice"] = "none"
    final = request(payload)
    text = (" ".join(part.get("text", "") for item in final.get("output", [])
                     if item["type"] == "message" for part in item.get("content", []))
            if responses else final["choices"][0]["message"].get("content"))
    if not text:
        raise ValueError("Provider returned no text after tool result")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("profile", type=Path)
    args = parser.parse_args()
    team, profile = load(args.config), profile_values(args.profile)
    credential, credential_errors = None, ()
    if route_requirements(team).azure:
        from azure.core.exceptions import ClientAuthenticationError
        from azure.identity import DefaultAzureCredential
        credential = DefaultAzureCredential(exclude_managed_identity_credential=True)
        credential_errors = (ClientAuthenticationError,)
    failed, seen = False, set()
    try:
        for worker in team["workers"]:
            key = (worker["model"], worker["endpoint"], worker.get("route", "legacy"))
            if key in seen:
                continue
            seen.add(key)
            try:
                probe(worker, profile, credential)
                print(f"OK: {worker['model']} / {worker['endpoint'] or worker.get('route', 'legacy')} / tool round trip", flush=True)
            except (ValueError, OSError) as error:
                failed = True
                print(f"FAILED: {worker['model']} / {worker['endpoint'] or worker.get('route', 'legacy')}: {error}", file=sys.stderr, flush=True)
            except credential_errors:
                failed = True
                print(f"FAILED: {worker['model']}: Azure credential acquisition failed", file=sys.stderr, flush=True)
    finally:
        if credential:
            credential.close()
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
