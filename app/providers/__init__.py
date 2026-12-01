from __future__ import annotations

from ..config import get_settings
from .base import (BookingResult, Capabilities, Provider, ProviderError, ProviderNotConfigured,  # noqa: F401
                   ProviderTransientError, ProviderUnsupported, RateLimited, Slot)
from .mock import MockProvider
from .others import DirectProvider, OpenTableProvider, SevenRoomsProvider, TockProvider
from .resy import ResyProvider

_registry: dict[str, Provider] = {}


def registry() -> dict[str, Provider]:
    if not _registry:
        for p in (ResyProvider(), OpenTableProvider(), TockProvider(), SevenRoomsProvider(), DirectProvider(),
                  MockProvider()):
            _registry[p.name] = p
    return _registry


def reset_registry(**overrides: Provider) -> None:
    _registry.clear()
    registry()
    _registry.update(overrides)


def provider_for(restaurant) -> Provider:
    reg = registry()
    return reg.get(restaurant.platform) or reg["direct"]


def availability_provider_for(restaurant) -> Provider | None:
    """The provider allowed to check availability automatically, or None.

    Real providers are used only when they are authorized and configured. In
    simulation mode the mock provider stands in for platforms that have no
    authorized access, and its output is always flagged as simulated.
    """
    p = provider_for(restaurant)
    if p.capabilities.automated_availability and p.is_configured():
        return p
    if get_settings().simulation_mode:
        return registry()["mock"]
    return None
