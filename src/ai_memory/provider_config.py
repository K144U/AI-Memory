"""Explicit, secret-file based consolidation configuration for service entry points."""
import os
from pathlib import Path

from .consolidation import GeminiConsolidationProvider, StubConsolidationProvider


class ScopedProvider:
    def __init__(self, external, scopes):
        self.external = external
        self.scopes = scopes
        self.offline = StubConsolidationProvider()

    def consolidate(self, **kwargs):
        scope = kwargs["policy_constraints"].get("scope_id")
        provider = self.external if scope in self.scopes else self.offline
        return provider.consolidate(**kwargs)


def configured_provider(config):
    mode = os.environ.get("AI_MEMORY_CONSOLIDATION_PROVIDER", "stub")
    if mode == "stub":
        return StubConsolidationProvider()
    if mode != "gemini":
        raise ValueError("Unknown consolidation provider")
    scopes = tuple(s.strip() for s in os.environ.get("AI_MEMORY_EXTERNAL_SCOPES", "").split(",") if s.strip())
    if not scopes or "*" in scopes:
        raise ValueError("Gemini requires explicit external-processing scopes")
    model = os.environ.get("AI_MEMORY_GEMINI_MODEL", "").strip()
    if not model:
        raise ValueError("Gemini requires an explicit model")
    key_path = os.environ.get("AI_MEMORY_GEMINI_KEY_FILE", "")
    if not key_path:
        raise ValueError("Gemini requires an external secret file")
    path = Path(key_path).expanduser().resolve()
    if path.is_relative_to(config.data_root.resolve()) or path.is_relative_to(config.repo_root.resolve()):
        raise ValueError("Gemini secret must be outside memory data and repository")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise ValueError("Gemini secret file must have owner-only permissions")
    key = path.read_text(encoding="utf-8").strip()
    if not key or any(c.isspace() for c in key):
        raise ValueError("Invalid Gemini secret file")
    return ScopedProvider(GeminiConsolidationProvider(api_key=key, model=model, allowed_external_scopes=scopes), scopes)
