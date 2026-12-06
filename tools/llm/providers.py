"""Explicit endpoint/model compatibility, kept out of user team configuration."""

from urllib.parse import urlsplit


ENDPOINTS = {
    "https://mcg-openai-eastus2.openai.azure.com": {
        "provider_type": "azure", "api_version": "2025-01-01-preview",
        "wire_api": "completions", "models": ("gpt-5.1",),
    },
    "https://mcg-aiservice-westus3.openai.azure.com/openai/v1": {
        "provider_type": "openai", "api_version": "",
        "wire_api": "responses", "models": ("gpt-5.4",),
    },
}
MODELS = {
    "gpt-6-luna": {"reasoning_effort": "low", "max_prompt_tokens": 272000},
    "gpt-6.1-sol": {"reasoning_effort": "high", "max_prompt_tokens": 272000},
    "gpt-5.6-sol": {"reasoning_effort": "high", "max_prompt_tokens": 272000},
    "gpt-5.6-luna": {"reasoning_effort": "high", "max_prompt_tokens": 272000},
    "gpt-6-astra": {"reasoning_effort": "high", "max_prompt_tokens": 272000},
    "gpt-5-mini": {"reasoning_effort": "high", "max_prompt_tokens": 272000},
    "gpt-5.1": {"reasoning_effort": "high", "max_prompt_tokens": 272000},
    "gpt-5.4": {"reasoning_effort": "high", "max_prompt_tokens": 272000},
}
SCOPE = "https://cognitiveservices.azure.com/.default"


def resolve(model, endpoint=None):
    if model not in MODELS:
        raise ValueError(f"Unsupported model preset: {model}")
    result = {
        "model": model, "wire_model": model, **MODELS[model],
        "endpoint": None, "provider_type": "openai",
        "wire_api": "responses", "api_version": "", "auth": "existing-proxy",
    }
    if endpoint is not None:
        if not isinstance(endpoint, str):
            raise ValueError("endpoint must be a URL string")
        canonical = endpoint.rstrip("/").lower()
        preset = ENDPOINTS.get(canonical)
        if preset is None or model not in preset["models"]:
            raise ValueError(f"Unsupported endpoint/model preset: {endpoint} / {model}")
        result.update(
            endpoint=canonical, auth="entra", scope=SCOPE,
            **{k: v for k, v in preset.items() if k != "models"},
        )
    return result


def azure_url(worker, path):
    endpoint = urlsplit(worker["endpoint"])
    if worker["provider_type"] == "azure":
        prefix = f"/openai/deployments/{worker['wire_model']}/"
        allowed = path.startswith(prefix) and path.partition("?")[0] in (
            prefix + "chat/completions", prefix + "responses",
        )
    else:
        allowed = path.partition("?")[0] in ("/openai/v1/responses", "/openai/v1/chat/completions")
    if not allowed:
        raise ValueError(f"Unsupported Azure route: {path}")
    return f"{endpoint.scheme}://{endpoint.netloc}{path}"
