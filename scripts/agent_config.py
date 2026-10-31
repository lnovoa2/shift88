"""UI-independent agent configuration model."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List


@dataclass
class AgentConfig:
    name: str
    runner: str
    # No default model: models come only from the provider (GitHub Copilot)
    # and are chosen per agent in the dashboard (project.config.json agents.models).
    model: str = ""
    label: str = ""
    tone: str = ""
    recipe: str = ""
    instructions: str = ""
    available_runners: List[str] = field(default_factory=list)
    available_models: List[str] = field(default_factory=list)
    # "copilot"; empty = the runner's natural provider.
    provider: str = ""

    def __post_init__(self):
        if not self.label:
            self.label = self.name
        if not self.tone:
            self.tone = "Default"
        if not self.available_runners:
            self.available_runners = [self.runner]
