"""Registry and resolution logic for code graph providers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from app.codemap.provider import CodeGraphProvider
from app.core.errors import ConfigError, ExecError

MAX_EVENTS: Final[int] = 50


class ProviderRegistry:
    """Registry maintaining available code graph providers with probe-based fallback resolution."""

    def __init__(
        self,
        providers: Mapping[str, CodeGraphProvider],
        *,
        preferred: str,
        fallback: str = "builtin",
    ) -> None:
        if preferred not in providers:
            raise ConfigError(f"preferred provider '{preferred}' is not registered")
        if fallback not in providers:
            raise ConfigError(f"fallback provider '{fallback}' is not registered")

        self._providers: dict[str, CodeGraphProvider] = dict(providers)
        self._preferred: str = preferred
        self._fallback: str = fallback
        self.events: list[str] = []

    def get(self, name: str) -> CodeGraphProvider:
        """Fetch registered provider by name or raise ConfigError."""
        if name not in self._providers:
            raise ConfigError(f"provider '{name}' is not registered")
        return self._providers[name]

    def providers(self) -> Mapping[str, CodeGraphProvider]:
        """Return read-only mapping of all registered providers."""
        return dict(self._providers)

    def is_primary_engine(self, provider: CodeGraphProvider) -> bool:
        """Return True when provider delivers primary full-capability indexing."""
        return provider.name == self._preferred or provider.name == "builtin"

    def resolve(self) -> tuple[CodeGraphProvider, bool]:
        """Resolve active provider based on probe health; fallback if preferred fails."""
        pref = self._providers[self._preferred]
        pref_probe = pref.probe()
        if pref_probe.ok:
            return (pref, False)

        event_msg = (
            f"fallback: preferred provider '{self._preferred}' probe failed "
            f"({pref_probe.detail}); falling back to '{self._fallback}'"
        )
        self.events.append(event_msg)
        if len(self.events) > MAX_EVENTS:
            self.events.pop(0)

        fb = self._providers[self._fallback]
        fb_probe = fb.probe()
        if fb_probe.ok:
            return (fb, True)

        raise ExecError("no code graph provider available")
