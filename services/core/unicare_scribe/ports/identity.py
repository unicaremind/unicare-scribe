"""Contexts supplied by trusted authentication adapters, never HTTP request DTOs."""
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class ActorContext:
    workspace_id: str
    doctor_id: str
    scopes: frozenset[str]

    def __post_init__(self):
        UUID(self.workspace_id)
        UUID(self.doctor_id)
        object.__setattr__(self, 'scopes', frozenset(self.scopes))


@dataclass(frozen=True)
class GatewayContext:
    service_id: str
    workspace_id: str

    def __post_init__(self):
        UUID(self.workspace_id)
