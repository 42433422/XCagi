"""Bind host environment predicates to the embedded model catalog."""

import json
from typing import Any

from xcagi_core import employee_models

_catalog, _keys, _secret = employee_models()
_LLM_ENV_KEYS = tuple(_keys)
_LLM_SECRET_KEYS = frozenset(_secret)
_models = json.loads(_catalog)
_MODEL_PRICES: list[dict[str, Any]] = _models["prices"]
_PROVIDER_PROFILES: list[dict[str, Any]] = _models["profiles"]
for _profile in _PROVIDER_PROFILES:
    if _profile["name"] == "b.ai":
        _profile["detect"] = lambda env: "b.ai" in env.get("OPENAI_BASE_URL", "")
    elif _profile["name"] == "openai":
        _profile["detect"] = lambda env: (
            env.get("OPENAI_BASE_URL", "") in ("", "https://api.openai.com/v1")
        )
del _catalog, _keys, _secret, _models, _profile
