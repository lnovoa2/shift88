"""
providers.base — Provider adapter contract.

Each AI runner is described by a
``ProviderAdapter``. Adapters are plain data + provider-specific behaviour and
know nothing about the engine core; the core (``runtime_launcher_config``)
consumes them through ``providers.get_adapters()``.

Adding a new provider means dropping a new module in this package and exporting
its adapter from ``__init__.py`` — no core changes required.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Tuple


@dataclass(frozen=True)
class ModelSpec:
    """One selectable model of a provider (the provider catalogue entry)."""

    id: str                       # selection key (also the gateway model id)
    label: str                    # human-readable display name
    model: str                    # resolved model string passed to the CLI (may hold ${...})
    context_limit: int = 0        # token context limit, 0 = unknown/unlimited
    output_limit: int = 0         # max output tokens, 0 = unknown


@dataclass
class ProviderAdapter:
    """Self-contained definition of one runner/provider alternative."""

    name: str                     # runner id (matches runtime.config.yaml runners key)
    label: str = ""
    provider: str = ""            # "copilot"
    command: Tuple[str, ...] = ()
    default_model: str = ""
    models: List[ModelSpec] = field(default_factory=list)
    model_env_var: str = ""       # env var that, if set, overrides the model
    environment: Dict[str, str] = field(default_factory=dict)

    def available_models(self) -> List[str]:
        return [m.id for m in self.models]

    def model_aliases(self) -> Dict[str, str]:
        return {m.id: m.model for m in self.models}

    def model_labels(self) -> Dict[str, str]:
        return {m.id: m.label for m in self.models}

    def uses_explicit_model(self) -> bool:
        return "--model" in self.command or any("{{ resolved_model }}" in token for token in self.command)

    def validate(self, runtime) -> List[str]:
        """Provider-specific configuration errors. ``runtime`` is a LauncherRuntimeConfig."""
        return []
