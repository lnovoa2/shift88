"""
providers — provider/runner adapters, decoupled from the engine core.

Each module in this package is one runner alternative. The core consumes them through ``get_adapters()``. To add a new
provider, add a module + register it here.
"""
from __future__ import annotations

from typing import Dict, List

from .base import ModelSpec, ProviderAdapter  # noqa: F401  (re-export)
from .copilot import CopilotAdapter

# (runner name, builder): the name must match the adapter's ``name``.
_BUILDERS = (
    ("copilot", CopilotAdapter),
)

_ADAPTERS: Dict[str, ProviderAdapter] = {}


def get_adapters() -> Dict[str, ProviderAdapter]:
    """All registered provider adapters, keyed by runner name."""
    for name, builder in _BUILDERS:
        if name not in _ADAPTERS:
            adapter = builder()
            _ADAPTERS[adapter.name] = adapter
    return dict(_ADAPTERS)


def reset_adapters(*names: str) -> None:
    """Rebuild the given adapters (all when none given) on next use.

    Used after the dashboard changes Copilot credentials or refreshes
    their model lists, so the runner catalogues follow without a restart.
    """
    if not names:
        _ADAPTERS.clear()
    for name in names:
        _ADAPTERS.pop(name, None)


def get_adapter(name: str) -> "ProviderAdapter | None":
    return get_adapters().get(name)


def adapter_names() -> List[str]:
    return sorted(get_adapters().keys())
