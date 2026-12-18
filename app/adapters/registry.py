from __future__ import annotations

from typing import Any

from app.adapters.base import DeviceAdapter, DiscoveredDevice


class AdapterNotFoundError(ValueError):
    pass


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, DeviceAdapter] = {}

    def register(self, adapter: DeviceAdapter) -> None:
        self._adapters[adapter.provider_name] = adapter

    def list_providers(self) -> list[str]:
        return sorted(self._adapters.keys())

    def get(self, provider_name: str) -> DeviceAdapter:
        adapter = self._adapters.get(provider_name)
        if not adapter:
            raise AdapterNotFoundError(f"No adapter registered for provider '{provider_name}'")
        return adapter

    async def discover_all(self) -> list[DiscoveredDevice]:
        discovered: list[DiscoveredDevice] = []
        for adapter in self._adapters.values():
            discovered.extend(await adapter.discover())
        return discovered

    async def execute_command(
        self,
        provider_name: str,
        external_id: str,
        current_state: dict[str, Any],
        capability: str,
        action: str,
        params: dict[str, Any],
        owner_id: str | None = None,
    ) -> dict[str, Any]:
        adapter = self.get(provider_name)
        if getattr(adapter, "owner_scoped", False):
            if not owner_id:
                raise RuntimeError(f"Provider '{provider_name}' requires an owner for commands.")
            return await adapter.execute_command(  # type: ignore[call-arg]
                external_id=external_id,
                current_state=current_state,
                capability=capability,
                action=action,
                params=params,
                owner_id=owner_id,
            )
        return await adapter.execute_command(
            external_id=external_id,
            current_state=current_state,
            capability=capability,
            action=action,
            params=params,
        )
