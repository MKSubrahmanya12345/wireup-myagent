"""The relay's model catalog: free-tier entries only, with env-driven overrides.

Every model the relay rotates must be free to use through one shared account:
a paid or vendor-account entry would silently cost money or leak credentials,
so ``parse_catalog`` refuses it. The default set is the OpenCode free tier —
one endpoint (``https://opencode.ai/inference/openai/v1``), one key
(``OPENCODE_API_KEY``).

``RELAY_MODELS`` pins the rotation order by id (and may subset it);
``RELAY_DISABLE_MODELS`` removes entries entirely.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

OPENCODE_BASE_URL = 'https://opencode.ai/inference/openai/v1'
OPENCODE_API_KEY_ENV = 'OPENCODE_API_KEY'

# The OpenCode free set at the time this relay was written. One endpoint, one
# key, no vendor accounts of our own. `context` is the advertised context
# window; the relay only uses it for /v1/models metadata.
def _entry(model_id: str, context: int) -> dict[str, Any]:
    return {'id': model_id, 'provider': 'opencode', 'base_url': OPENCODE_BASE_URL,
            'model': model_id, 'api_key_env': OPENCODE_API_KEY_ENV, 'tier': 'free',
            'context': context}


DEFAULT_MODELS: tuple[dict[str, Any], ...] = (
    _entry('big-pickle', 262144),
    _entry('beam-free', 131072),
    _entry('grok-code', 131072),
    _entry('code-supernova', 131072),
    _entry('qwen3-coder', 262144),
    _entry('glm-4.6', 204800),
    _entry('minimax-m2', 204800),
    _entry('kimi-k2', 262144),
    _entry('deepseek-v3.2', 163840),
)


class CatalogError(ValueError):
    """A catalog entry is invalid, incomplete, or not free-tier."""


@dataclass(frozen=True)
class FreeModel:
    """One upstream chat-completions endpoint the relay may rotate through."""

    id: str
    provider: str
    base_url: str
    model: str
    api_key_env: str
    aliases: tuple[str, ...] = field(default=())
    tier: str = 'free'
    context: int | None = None

    def configured(self, environ: dict[str, str]) -> bool:
        """True when the credential this model needs is present and non-empty."""
        return bool((environ.get(self.api_key_env) or '').strip())


def parse_catalog(entries: list[dict[str, Any]]) -> list[FreeModel]:
    """Validate raw catalog entries into FreeModel records."""
    if not isinstance(entries, list):
        raise CatalogError('The catalog must be a list of entries.')
    models: list[FreeModel] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise CatalogError('Each catalog entry must be an object.')
        identifier = entry.get('id')
        if not isinstance(identifier, str) or not identifier.strip():
            raise CatalogError('Catalog entry is missing id.')
        for required in ('base_url', 'model', 'api_key_env'):
            if not isinstance(entry.get(required), str) or not entry.get(required):
                raise CatalogError(f'Catalog entry {identifier!r} is missing {required}.')
        tier = entry.get('tier', 'free')
        if tier != 'free':
            raise CatalogError(
                f'Catalog entry {identifier!r} has tier {tier!r}; '
                'the relay only rotates free-tier models.')
        if identifier in seen:
            raise CatalogError(f'duplicate model id {identifier!r}.')
        seen.add(identifier)
        aliases = entry.get('aliases') or ()
        models.append(FreeModel(
            id=identifier,
            provider=str(entry.get('provider', 'opencode')),
            base_url=entry['base_url'],
            model=entry['model'],
            api_key_env=entry['api_key_env'],
            aliases=tuple(str(alias) for alias in aliases),
            tier='free',
            context=int(entry['context']) if entry.get('context') else None,
        ))
    return models


def _split_ids(raw: str) -> list[str]:
    return [piece.strip() for piece in re.split(r'[,\s]+', raw or '') if piece.strip()]


def load_catalog(environ: dict[str, str] | None = None) -> list[FreeModel]:
    """Load the default catalog, applying RELAY_MODELS and RELAY_DISABLE_MODELS."""
    env = environ or {}
    models = parse_catalog([dict(entry) for entry in DEFAULT_MODELS])
    by_id = {model.id: model for model in models}

    override = env.get('RELAY_MODELS', '')
    if isinstance(override, str) and override.strip():
        requested = _split_ids(override)
        unknown = [identifier for identifier in requested if identifier not in by_id]
        if unknown:
            raise CatalogError(f'unknown model ids: {", ".join(unknown)}')
        seen: set[str] = set()
        ordered: list[FreeModel] = []
        for identifier in requested:
            if identifier not in seen:
                seen.add(identifier)
                ordered.append(by_id[identifier])
        models = ordered

    disabled = env.get('RELAY_DISABLE_MODELS', '')
    if isinstance(disabled, str) and disabled.strip():
        drop = set(_split_ids(disabled))
        models = [model for model in models if model.id not in drop]
    return models
