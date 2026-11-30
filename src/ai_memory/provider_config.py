"""Explicit, secret-file based consolidation configuration for service entry points."""
import os
from pathlib import Path

from .answering import GeminiAnswerProvider
from .consolidation import GeminiConsolidationProvider, StubConsolidationProvider


def _load_external_secret_file(config, key_path: str, label: str) -> str:
    if not key_path:
        raise ValueError(f"{label} requires an external secret file")
    path = Path(key_path).expanduser().resolve()
    if path.is_relative_to(config.data_root.resolve()) or path.is_relative_to(config.repo_root.resolve()):
        raise ValueError(f"{label} secret must be outside memory data and repository")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise ValueError(f"{label} secret file must have owner-only permissions")
    key = path.read_text(encoding="utf-8").strip()
    if not key or any(c.isspace() for c in key):
        raise ValueError(f"Invalid {label} secret file")
    return key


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
    key = _load_external_secret_file(config, os.environ.get("AI_MEMORY_GEMINI_KEY_FILE", ""), "Gemini")
    return ScopedProvider(GeminiConsolidationProvider(api_key=key, model=model, allowed_external_scopes=scopes), scopes)


def configured_answer_provider(config) -> GeminiAnswerProvider | None:
    """
    Construct the optional Gemini answer provider strictly from AI_MEMORY_GEMINI_ANSWER_SCOPES.
    Defaults disabled (returns None) when answer scopes are empty; never reuses consolidation scopes.
    """
    scopes = tuple(s.strip().lower() for s in config.gemini_answer_scopes if s.strip())
    if not scopes:
        return None
    if "*" in scopes:
        raise ValueError("AI_MEMORY_GEMINI_ANSWER_SCOPES must not contain wildcard '*'")
    model = (
        os.environ.get("AI_MEMORY_GEMINI_ANSWER_MODEL", "").strip()
        or os.environ.get("AI_MEMORY_GEMINI_MODEL", "").strip()
    )
    if not model:
        raise ValueError("Gemini answering requires AI_MEMORY_GEMINI_ANSWER_MODEL (or AI_MEMORY_GEMINI_MODEL)")
    key_path = os.environ.get("AI_MEMORY_GEMINI_ANSWER_KEY_FILE", "") or os.environ.get("AI_MEMORY_GEMINI_KEY_FILE", "")
    key = _load_external_secret_file(config, key_path, "Gemini answer")
    return GeminiAnswerProvider(api_key=key, model=model, allowed_answer_scopes=scopes)
