"""WireUp free-model relay.

A small deployment service that gives OpenCode (and any OpenAI-compatible
client) one stable endpoint backed by a rotation of free upstream models. When
the serving model is throttled or broken, the relay fails over to the next one,
locks the broken one out with a status-aware cooldown, and tells the operator
exactly what happened through ``/state``.

Modules:

* ``relay.catalog`` — the free-tier model catalog (OpenCode free set) and the
  ``RELAY_MODELS`` / ``RELAY_DISABLE_MODELS`` overrides.
* ``relay.failover`` — ``RelayEngine`` rotation, lockouts, policy detection and
  best-effort state persistence.
* ``relay.app`` — the FastAPI app: ``/v1/chat/completions``, ``/v1/models``,
  ``/health``, ``/state``, plus the OpenCode gateway proxy and the
  password-protected operator terminal.
"""

from relay.catalog import CatalogError, FreeModel, load_catalog, parse_catalog
from relay.failover import RelayEngine, cooldown_for, is_policy_error

__all__ = [
    'CatalogError',
    'FreeModel',
    'RelayEngine',
    'cooldown_for',
    'is_policy_error',
    'load_catalog',
    'parse_catalog',
]
