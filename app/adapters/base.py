from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class DiscoveredDevice:
    provider: str
    external_id: str
    name: str
    device_type: str
    capabilities: list[str]
    state: dict[str, Any]
    room_name: str | None = None
    online: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


class DeviceAdapter(ABC):
    """Abstract base interface implemented by every device provider (Mock, Hue BLE, SmartThings, etc.)."""

    provider_name: str
    # When True the registry passes ``owner_id=`` to execute_command so the adapter can route
    # the command only to resources belonging to that user (e.g. the user's own phone relay).
    owner_scoped: bool = False

    @abstractmethod
    async def discover(self) -> list[DiscoveredDevice]:
        """Discover devices currently available from this provider."""

    @abstractmethod
    async def execute_command(
        self,
        external_id: str,
        current_state: dict[str, Any],
        capability: str,
        action: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute a normalized capability command and return the updated normalized state."""
