"""One place that answers "is AWS Bedrock configured, and if not, why not?".

Bedrock credentials are commonly set in *several* places and the failure mode
is almost always invisible: the variable lives on a different Render service,
the dashboard stored an empty string, the value was pasted with quotes or a
trailing newline, or the name was misspelled (`AWS_SECRET_KEY`,
`AWS_REGION_NAME`, `aws_region`).  The provider used to read one canonical
name per field and report a bare ``configured: false`` — so the chat said
"not configured" while the operator was staring at the variables in Render.

This module resolves every supported alias, accepts the value from any of the
supported sources, normalises it (whitespace, quotes, ``export`` prefix,
``Bearer `` prefix, empty/placeholder strings) and produces a redacted
diagnostics report that names the exact variable, its source, and the fix.

Sources, highest priority first
-------------------------------
1. Runtime override file — ``BEDROCK_RUNTIME_CONFIG`` (default
   ``backend/data/bedrock_runtime.json``), written by the admin endpoint
   ``POST /api/admin/bedrock/credentials`` so keys can be plugged in without a
   redeploy.
2. The process environment — any alias below, matched case-insensitively.
3. A single JSON variable — ``WIREUP_SECRETS_JSON`` / ``BEDROCK_SECRETS_JSON``
   (or ``BEDROCK_SECRETS_FILE`` pointing at that JSON), handy when pasting six
   separate variables into a dashboard keeps going wrong.
4. Env files — ``BEDROCK_ENV_FILE`` / ``WIREUP_ENV_FILE`` / ``AWS_ENV_FILE``,
   the repository ``.env`` and ``backend/.env``, ``backend/data/bedrock.env``,
   and Render secret files (``/etc/secrets/bedrock.env``,
   ``/etc/secrets/.env``).
5. The standard AWS chain — ``AWS_PROFILE`` + ``~/.aws/credentials``,
   web-identity, or the container/task role.

Values are never returned in diagnostics: only presence, length, a short
SHA-256 fingerprint, and (for access key ids) the 4-character prefix.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
import time
from pathlib import Path
from typing import Any

from backend.wireup.core.logging_config import get_logger

logger = get_logger('wireup.bedrock.env')

REPO_ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = REPO_ROOT / 'backend' / 'data'


def runtime_config_path() -> Path:
    override = (os.getenv('BEDROCK_RUNTIME_CONFIG') or '').strip()
    return Path(override) if override else DATA_DIR / 'bedrock_runtime.json'


# --- aliases ---------------------------------------------------------------
# Every name is matched case-insensitively against the process environment, so
# `aws_region` or `Aws_Region` (a hand-typed Render variable) still works.
FIELDS: dict[str, tuple[str, ...]] = {
    'region': (
        'AWS_REGION', 'BEDROCK_REGION', 'AWS_DEFAULT_REGION', 'AWS_REGION_NAME',
        'AWS_BEDROCK_REGION', 'BEDROCK_AWS_REGION', 'BEDROCK_REGION_NAME',
    ),
    'bearer': (
        'AWS_BEARER_TOKEN_BEDROCK', 'BEDROCK_API_KEY', 'AWS_BEDROCK_API_KEY',
        'BEDROCK_BEARER_TOKEN', 'AWS_BEDROCK_BEARER_TOKEN', 'BEDROCK_TOKEN',
        'AWS_BEDROCK_TOKEN', 'BEDROCK_KEY', 'AWS_BEDROCK_KEY',
    ),
    'access_key': (
        'AWS_ACCESS_KEY_ID', 'BEDROCK_ACCESS_KEY_ID', 'AWS_ACCESS_KEY',
        'BEDROCK_AWS_ACCESS_KEY_ID', 'AWS_ACCESS_KEY_ID_BEDROCK',
    ),
    'secret_key': (
        'AWS_SECRET_ACCESS_KEY', 'AWS_SECRET_KEY', 'BEDROCK_SECRET_ACCESS_KEY',
        'BEDROCK_SECRET_KEY', 'AWS_SECRET_ACCESS_KEY_BEDROCK',
    ),
    'session_token': (
        'AWS_SESSION_TOKEN', 'AWS_SECURITY_TOKEN', 'BEDROCK_SESSION_TOKEN',
    ),
    'profile': ('AWS_PROFILE', 'AWS_DEFAULT_PROFILE', 'BEDROCK_PROFILE'),
}

CANONICAL: dict[str, str] = {
    'region': 'AWS_REGION',
    'bearer': 'AWS_BEARER_TOKEN_BEDROCK',
    'access_key': 'AWS_ACCESS_KEY_ID',
    'secret_key': 'AWS_SECRET_ACCESS_KEY',
    'session_token': 'AWS_SESSION_TOKEN',
    'profile': 'AWS_PROFILE',
}

# Variables that are meaningful to the standard boto3 chain but that we do not
# resolve ourselves (they make `configured()` true without an explicit key).
IDENTITY_VARS = (
    'AWS_WEB_IDENTITY_TOKEN_FILE', 'AWS_ROLE_ARN', 'AWS_ROLE_SESSION_NAME',
    'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI', 'AWS_CONTAINER_CREDENTIALS_FULL_URI',
    'AWS_CONTAINER_AUTHORIZATION_TOKEN',
)

MAX_STEPS_HINT = 'BEDROCK_MAX_STEPS'

_REGION_RE = re.compile(r'^[a-z]{2,}(?:-[a-z]+)+-\d+$')
_SECRET_PLACEHOLDERS = {
    '', 'none', 'null', 'undefined', 'nil', 'false', 'true', 'changeme',
    'change_me', 'change-me', 'your_key_here', 'your-key-here', 'todo',
    'placeholder', 'secret', 'password', 'xxxxxxxx',
}


# --- value hygiene ---------------------------------------------------------
class Value:
    """One resolved field: the cleaned value plus how it was found."""

    __slots__ = ('field', 'value', 'source', 'raw', 'cleaned', 'problem')

    def __init__(self, field: str, value: str = '', source: str | None = None,
                 raw: str | None = None, cleaned: bool = False, problem: str | None = None):
        self.field = field
        self.value = value
        self.source = source
        self.raw = raw
        self.cleaned = cleaned
        self.problem = problem

    def as_dict(self) -> dict[str, Any]:
        return {
            'value': self.value or None,
            'source': self.source,
            'present': bool(self.value),
            'normalised': self.cleaned,
            'problem': self.problem,
        }


def clean(raw: Any, *, field: str = '') -> tuple[str, bool, str | None]:
    """Normalise a pasted secret. Returns ``(value, was_cleaned, problem)``.

    Render/Vercel dashboards make it easy to store ``"abc"`` (with the quotes),
    ``export KEY=abc``, ``Bearer abc``, or a value with a trailing newline.
    None of those are valid credentials, and all of them used to be read
    verbatim — which is exactly why a "set" key still reported unconfigured.
    """

    if raw is None:
        return '', False, None
    text = str(raw)
    if not text.strip():
        return '', False, None
    original = text
    text = text.strip()
    if text.lower().startswith('export '):
        text = text[7:].strip()
    for quote in ('"', "'", '`'):
        if len(text) >= 2 and text.startswith(quote) and text.endswith(quote):
            text = text[1:-1].strip()
            break
    # A literal backslash-n (pasted from a shell `echo`) is never valid.
    text = text.replace('\\n', '').replace('\\r', '')
    if field == 'bearer':
        lowered = text.lower()
        for prefix in ('authorization:', 'bearer ', 'token '):
            if lowered.startswith(prefix):
                text = text[len(prefix):].strip()
                lowered = text.lower()
    if field in {'region', 'bearer', 'access_key', 'secret_key', 'session_token'}:
        # No AWS credential or region ever contains whitespace; strip all of it
        # so a line-broken paste still works.
        text = re.sub(r'\s+', '', text)
    if text.lower() in _SECRET_PLACEHOLDERS or text.startswith('<') and text.endswith('>'):
        return '', True, 'value is a placeholder, not a credential'
    # "cleaned" means the stored value differed from what we will actually use
    return text, text != original, None


def fingerprint(value: str) -> str | None:
    if not value:
        return None
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:10]


def service_label() -> str:
    """Name the actual Render service instead of assuming one.

    The blueprint calls it `wireup-backend`, but deployments are often named
    `wireup` (or anything else) — telling the operator to edit a service that
    does not exist is worse than saying nothing.
    """

    name = (os.getenv('RENDER_SERVICE_NAME') or '').strip()
    if name:
        return f'the "{name}" service'
    return 'the Render service that runs the backend (the URL the frontend calls)'


def credential_shape_ok(data: dict[str, Any]) -> bool:
    """True when the visible credential looks structurally like an AWS one."""

    if data.get('auth') == 'keys':
        shaped = [_shape_problem('access_key', data.get('access_key') or ''),
                  _shape_problem('secret_key', data.get('secret_key') or '')]
        return all(problem is None for problem in shaped)
    if data.get('auth') == 'bearer':
        return _shape_problem('bearer', data.get('bearer') or '') is None
    return True


def _shape_problem(field: str, value: str) -> str | None:
    """Structural sanity check — no network, no secret comparison."""

    if not value:
        return None
    if field == 'region':
        if not _REGION_RE.match(value):
            return (
                'does not look like an AWS region id (expected e.g. us-east-1, '
                'eu-west-2, ap-south-1; not an availability zone like us-east-1a)'
            )
        return None
    if field == 'access_key':
        if not value.startswith(('AKIA', 'ASIA', 'AIDA', 'AROA')) or len(value) < 16:
            return 'does not look like an IAM access key id (usually starts with AKIA or ASIA, 16-20 characters)'
        return None
    if field == 'secret_key':
        if len(value) < 30:
            return 'is shorter than an IAM secret access key (expected ~40 characters)'
        return None
    if field == 'bearer':
        if len(value) < 20:
            return 'is shorter than a Bedrock API key (expected 40+ characters)'
        return None
    return None


# --- sources ---------------------------------------------------------------
def _env_map() -> dict[str, tuple[str, str]]:
    """Case-insensitive environment view: lower name -> (real name, value)."""

    return {name.lower(): (name, value) for name, value in os.environ.items()}


def env_file_candidates() -> list[Path]:
    paths: list[Path] = []
    for name in ('BEDROCK_ENV_FILE', 'WIREUP_ENV_FILE', 'AWS_ENV_FILE', 'BEDROCK_ENV_PATH'):
        raw = (os.getenv(name) or '').strip()
        if raw:
            paths.append(Path(raw))
    paths.extend([
        REPO_ROOT / '.env',
        REPO_ROOT / 'backend' / '.env',
        DATA_DIR / 'bedrock.env',
        Path('/etc/secrets/bedrock.env'),
        Path('/etc/secrets/.env'),
        Path('/etc/secrets/wireup.env'),
    ])
    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse one env file, cached by (path, mtime, size) — status polls often."""

    try:
        if not path.is_file():
            return {}
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        cached = _FILE_CACHE.get(key)
        if cached is not None:
            return cached
        from dotenv import dotenv_values

        values = {str(name): str(value) for name, value in dotenv_values(path).items()
                  if value is not None}
        _FILE_CACHE.clear()
        _FILE_CACHE[key] = values
        return values
    except Exception as error:  # unreadable/locked file must never break status
        logger.warning('could not read Bedrock env file %s: %s', path, error)
        return {}


def read_runtime_config() -> dict[str, Any]:
    """Read the admin-written runtime override (cached by mtime)."""

    path = runtime_config_path()
    try:
        if not path.is_file():
            return {}
        stat = path.stat()
        key = ('runtime', str(path), stat.st_mtime_ns, stat.st_size)
        cached = _FILE_CACHE.get(key)
        if cached is not None:
            return cached
        payload = json.loads(path.read_text('utf-8'))
        data = payload if isinstance(payload, dict) else {}
        _FILE_CACHE.clear()
        _FILE_CACHE[key] = data
        return data
    except Exception as error:
        logger.warning('could not read Bedrock runtime config %s: %s', path, error)
        return {}


def read_secrets_json() -> tuple[dict[str, Any], str | None]:
    """Read a single-JSON-variable fallback: every key in one Render variable.

    Render's "add 6 env vars one by one" flow is error prone; pasting one
    ``WIREUP_SECRETS_JSON`` / ``BEDROCK_SECRETS_JSON`` blob (or pointing
    ``BEDROCK_SECRETS_FILE`` at such a file) is another supported plug-in point.
    """

    for name in ('BEDROCK_SECRETS_JSON', 'WIREUP_SECRETS_JSON', 'AWS_SECRETS_JSON'):
        raw = (os.getenv(name) or '').strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except ValueError as error:
            logger.warning('%s is not valid JSON (%s); ignoring it', name, error)
            return {}, name
        return (payload if isinstance(payload, dict) else {}), name
    for name in ('BEDROCK_SECRETS_FILE', 'WIREUP_SECRETS_FILE'):
        raw = (os.getenv(name) or '').strip()
        if not raw:
            continue
        path = Path(raw)
        try:
            payload = json.loads(path.read_text('utf-8'))
        except Exception as error:
            logger.warning('could not read %s=%s: %s', name, path, error)
            return {}, name
        return (payload if isinstance(payload, dict) else {}), name
    return {}, None


def write_runtime_config(values: dict[str, Any], *, updated_by: str | None = None) -> Path:
    """Persist runtime credentials (0600) so a redeploy is not required."""

    path = runtime_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {key: value for key, value in values.items() if value}
    payload['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    if updated_by:
        payload['updated_by'] = updated_by
    path.write_text(json.dumps(payload, indent=2) + '\n', 'utf-8')
    try:
        path.chmod(0o600)
    except OSError:
        pass
    logger.warning('Bedrock runtime credentials written to %s (fields: %s)',
                   path, ', '.join(sorted(payload)))
    return path


def clear_runtime_config() -> bool:
    path = runtime_config_path()
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


# --- resolution ------------------------------------------------------------
def resolve() -> dict[str, Any]:
    """Resolve every field from every source, with provenance and issues."""

    env = _env_map()
    runtime = read_runtime_config()
    env_files: list[dict[str, Any]] = []
    file_values: dict[str, str] = {}
    for path in env_file_candidates():
        values = _read_env_file(path)
        if values:
            env_files.append({'path': str(path), 'keys': sorted(values)})
            for name, value in values.items():
                file_values.setdefault(name.lower(), value)
        elif path.is_file():
            env_files.append({'path': str(path), 'keys': []})

    runtime_map = {str(key).lower(): value for key, value in runtime.items()
                   if key not in {'updated_at', 'updated_by'}}
    secrets_blob, secrets_source = read_secrets_json()
    blob_map = {str(key).lower(): value for key, value in secrets_blob.items()}

    values: dict[str, Value] = {}
    for field, aliases in FIELDS.items():
        chosen: Value | None = None
        # 1. runtime override file — keyed by field name (`region`, `bearer`,
        #    `access_key`, ...) and, defensively, by any env-var alias.
        for key in (field, *aliases):
            raw = runtime_map.get(key.lower())
            if raw not in (None, ''):
                cleaned, normalised, problem = clean(raw, field=field)
                chosen = Value(field, cleaned, f'runtime-file:{runtime_config_path().name}',
                               raw=str(raw), cleaned=normalised, problem=problem)
                break
        # 2. process environment (any alias, any case)
        if chosen is None or not chosen.value:
            for alias in aliases:
                hit = env.get(alias.lower())
                if hit is None:
                    continue
                raw = hit[1]
                cleaned, normalised, problem = clean(raw, field=field)
                if not cleaned and not str(raw).strip():
                    chosen = chosen or Value(field, '', f'env:{hit[0]}', raw=str(raw),
                                             problem='set to an empty string')
                    continue
                chosen = Value(field, cleaned, f'env:{hit[0]}', raw=str(raw),
                               cleaned=normalised, problem=problem)
                break
        # 3. the one-variable JSON blob
        if chosen is None or not chosen.value:
            for key in (field, *aliases):
                raw = blob_map.get(key.lower())
                if raw in (None, ''):
                    continue
                cleaned, normalised, problem = clean(raw, field=field)
                if cleaned:
                    chosen = Value(field, cleaned, f'env-json:{secrets_source}', raw=str(raw),
                                   cleaned=normalised, problem=problem)
                break
        # 4. env files
        if chosen is None or not chosen.value:
            for alias in aliases:
                if alias.lower() not in file_values:
                    continue
                raw = file_values[alias.lower()]
                cleaned, normalised, problem = clean(raw, field=field)
                if cleaned:
                    chosen = Value(field, cleaned, f'env-file:{alias}', raw=str(raw),
                                   cleaned=normalised, problem=problem)
                else:
                    chosen = chosen or Value(
                        field, '', f'env-file:{alias}', raw=str(raw),
                        problem='is set to an empty value in the env file',
                    )
                break
        values[field] = chosen or Value(field)

    identity = {name: bool((env.get(name.lower()) or ('', ''))[1]) for name in IDENTITY_VARS}

    issues: list[dict[str, str]] = []
    notes: list[str] = []

    # Shape + normalisation reports for every populated field.
    for field, value in values.items():
        if value.problem:
            issues.append({
                'code': f'{field}-problem', 'field': field,
                'severity': 'error' if 'placeholder' in value.problem or 'empty' in value.problem else 'warning',
                'message': f'{value.source} {value.problem}.',
                'fix': _fix_for(field),
            })
            continue
        if not value.value:
            if value.source:
                issues.append({
                    'code': f'{field}-empty', 'field': field, 'severity': 'error',
                    'message': f'{value.source} is set but resolves to an empty value.',
                    'fix': _fix_for(field),
                })
            continue
        if value.cleaned:
            notes.append(
                f'{value.source} needed normalising (quotes / whitespace / "export" / "Bearer " '
                f'prefix). WireUp now uses the cleaned value; re-save it in Render to be safe.'
            )
        shape = _shape_problem(field, value.value)
        if shape:
            # A key that cannot be an AWS key is not a warning: AWS will reject
            # the call with UnrecognizedClientException / InvalidSignature, and
            # the operator reads that as "config still broken".
            issues.append({
                'code': f'{field}-shape', 'field': field, 'severity': 'info',
                'message': f'{value.source} {shape}.',
                'fix': (
                    'If this value is real, re-copy it from IAM → Users → Security '
                    'credentials (access key id starts AKIA/ASIA, 20 chars; secret is '
                    '40). If it is redacted here, ignore this line — the live probe is '
                    'authoritative.'
                    if field in {'access_key', 'secret_key', 'bearer'} else _fix_for(field)
                ),
            })

    region = values['region'].value
    if not region:
        issues.insert(0, {
            'code': 'missing-region', 'field': 'region', 'severity': 'error',
            'message': 'No AWS region is visible to this backend process.',
            'fix': f'Set AWS_REGION (e.g. us-east-1) on {service_label()} — not on '
                   'the agent box — then redeploy.',
        })

    # Auth resolution: keys win for SigV4 (Mantle signing needs them), bearer is
    # the simplest fallback, then the standard boto3 chain.
    auth: str | None = None
    auth_source: str | None = None
    if values['access_key'].value and values['secret_key'].value:
        auth, auth_source = 'keys', f"{values['access_key'].source} + {values['secret_key'].source}"
    elif values['access_key'].value or values['secret_key'].value:
        missing = 'secret_key' if values['access_key'].value else 'access_key'
        issues.append({
            'code': 'incomplete-key-pair', 'field': missing, 'severity': 'error',
            'message': (f'{FIELDS[missing][0]} is missing while '
                        f'{FIELDS["access_key" if missing == "secret_key" else "secret_key"][0]} '
                        'is set — the key pair is incomplete.'),
            'fix': _fix_for(missing),
        })
    if values['bearer'].value:
        if auth is None:
            auth, auth_source = 'bearer', values['bearer'].source
        else:
            notes.append(
                'Both an IAM key pair and a Bedrock bearer token are visible: SigV4 '
                '(key pair) is used, which also signs Mantle requests.'
            )
    if auth is None and values['profile'].value:
        if (Path(os.getenv('AWS_SHARED_CREDENTIALS_FILE', '') or (Path.home() / '.aws' / 'credentials')).is_file()):
            auth, auth_source = 'profile', values['profile'].source
        else:
            issues.append({
                'code': 'profile-without-file', 'field': 'profile', 'severity': 'error',
                'message': f"AWS_PROFILE={values['profile'].value} is set but no shared credentials file exists.",
                'fix': 'Remove AWS_PROFILE and set AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY instead.',
            })
    if auth is None:
        for kind, name in (('web-identity', 'AWS_WEB_IDENTITY_TOKEN_FILE'),
                           ('task-role', 'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI')):
            if identity.get(name):
                auth, auth_source = kind, f'env:{name}'
                break
    if auth is None:
        issues.append({
            'code': 'missing-credentials', 'field': 'auth', 'severity': 'error',
            'message': 'No AWS credentials are visible to this backend process.',
            'fix': _fix_for('auth'),
        })

    # Names that look like AWS config but are not recognised — the typo case.
    known = {alias.lower() for aliases in FIELDS.values() for alias in aliases}
    known |= {name.lower() for name in IDENTITY_VARS}
    unknown: list[dict[str, Any]] = []
    for lowered, (name, value) in env.items():
        if name.lower() in known:
            continue
        if 'aws' not in lowered and 'bedrock' not in lowered:
            continue
        if lowered in {'aws_shared_credentials_file', 'aws_config_file', 'aws_ca_bundle',
                       'aws_max_attempts', 'aws_retry_mode', 'aws_sts_regional_endpoints',
                       'aws_ec2_metadata_disabled', 'aws_sdk_load_config', 'aws_sdk_ua_app_id',
                       'bedrock_max_steps', 'bedrock_max_tokens', 'bedrock_default_model',
                       'bedrock_transport', 'bedrock_debug', 'bedrock_runtime_config',
                       'bedrock_env_file', 'bedrock_mantle_reasoning_effort',
                       'bedrock_mantle_base_path', 'bedrock_access_key_id',
                       'bedrock_secret_access_key'}:
            continue
        cleaned, _, _ = clean(value, field='')
        unknown.append({
            'name': name,
            'length': len(value or ''),
            'fingerprint': fingerprint(cleaned),
            'empty': not bool((value or '').strip()),
        })
    if unknown:
        notes.append(
            'Environment variables that mention AWS/BEDROCK but are not recognised: '
            + ', '.join(item['name'] for item in unknown)
            + '. Rename them to one of the supported names if they were meant as credentials.'
        )

    configured = bool(region) and auth is not None
    reason: str | None = None
    if not configured:
        if not region and auth is None:
            reason = 'No AWS region and no AWS credentials are visible to this backend process.'
        elif not region:
            reason = 'AWS credentials are visible but AWS_REGION is missing.'
        else:
            reason = f'AWS_REGION={region} is visible but no AWS credentials are.'

    # Shape is only a hint: redacted/stubbed values and unusual key formats
    # exist, and AWS itself is the authority (the live probe/error says so).
    # It must never block a turn or read as "your key is fake".
    shape_suspicious = bool(auth) and not credential_shape_ok({'auth': auth, **{
        'access_key': values['access_key'].value,
        'secret_key': values['secret_key'].value,
        'bearer': values['bearer'].value,
    }})
    if shape_suspicious:
        notes.append(
            'The credential does not match the usual AWS shape (access key ids start '
            'AKIA/ASIA and are 20 characters; secrets are 40). Harmless if the value is '
            'redacted here or issued by a non-standard tool — only the live probe/AWS '
            'error is authoritative.'
        )

    return {
        'configured': configured,
        'credential_shape_suspicious': shape_suspicious,
        'reason': reason,
        'region': region,
        'region_source': values['region'].source,
        'auth': auth,
        'auth_source': auth_source,
        'bearer': values['bearer'].value,
        'bearer_source': values['bearer'].source,
        'access_key': values['access_key'].value,
        'access_key_source': values['access_key'].source,
        'secret_key': values['secret_key'].value,
        'secret_key_source': values['secret_key'].source,
        'session_token': values['session_token'].value,
        'session_token_source': values['session_token'].source,
        'profile': values['profile'].value,
        'values': {field: value.as_dict() for field, value in values.items()},
        'issues': issues,
        'notes': notes,
        'unknown_variables': unknown,
        'identity': identity,
        'env_files': env_files,
        'runtime_file': {
            'path': str(runtime_config_path()),
            'exists': runtime_config_path().is_file(),
            'fields': sorted(key for key in runtime if key not in {'updated_at', 'updated_by'}),
            'updated_at': runtime.get('updated_at'),
            'updated_by': runtime.get('updated_by'),
        },
        'secrets_json': {
            'variable': secrets_source,
            'present': bool(secrets_blob),
            'fields': sorted(secrets_blob),
        },
    }


def _fix_for(field: str) -> str:
    if field == 'region':
        return (f'Set AWS_REGION (us-east-1 for Kimi/Claude) on {service_label()} '
                '→ Environment, then Manual Deploy → Deploy latest commit.')
    if field == 'bearer':
        return ('Set AWS_BEARER_TOKEN_BEDROCK to a Bedrock API key (or use '
                'AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY). Paste the key alone — '
                'no "Bearer " prefix, no quotes, no newline.')
    if field in {'access_key', 'secret_key'}:
        return (f'Set BOTH AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY on {service_label()} '
                '(AWS_SECRET_KEY / BEDROCK_* aliases also work).')
    if field == 'session_token':
        return 'AWS_SESSION_TOKEN is only needed for temporary (STS) credentials.'
    if field == 'profile':
        return 'AWS_PROFILE needs a shared credentials file on the instance; prefer explicit keys.'
    return ('Set AWS_REGION plus AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY (or '
            f'AWS_BEARER_TOKEN_BEDROCK) on {service_label()}, then redeploy. '
            'Alternatively POST them to /api/admin/bedrock/credentials.')


# --- boto3 plumbing --------------------------------------------------------
def apply_to_environ(resolved: dict[str, Any] | None = None) -> dict[str, str]:
    """Make the cleaned values visible under their canonical names.

    boto3 reads ``os.environ`` directly, so aliases and normalised values have
    to be written back before a client (or a Mantle SigV4 signature) is built.
    """

    data = resolved or resolve()
    applied: dict[str, str] = {}
    for field, canonical in CANONICAL.items():
        value = data.get(field)
        if not value:
            continue
        if field == 'bearer' and data.get('auth') == 'keys':
            # Keep the bearer token usable, but let the key pair drive auth.
            pass
        if os.environ.get(canonical) != value:
            os.environ[canonical] = value
            applied[canonical] = 'set'
    return applied


def boto3_kwargs(resolved: dict[str, Any] | None = None) -> dict[str, str]:
    """Explicit client kwargs so a stale boto3 credential chain cannot win."""

    data = resolved or resolve()
    kwargs: dict[str, str] = {}
    if data.get('region'):
        kwargs['region_name'] = data['region']
    if data.get('access_key') and data.get('secret_key'):
        kwargs['aws_access_key_id'] = data['access_key']
        kwargs['aws_secret_access_key'] = data['secret_key']
        if data.get('session_token'):
            kwargs['aws_session_token'] = data['session_token']
    elif data.get('profile'):
        kwargs['profile_name'] = data['profile']
    return kwargs


def credentials_fingerprint(resolved: dict[str, Any] | None = None) -> str:
    """Short, stable cache key so a newly added key gets a fresh client."""

    data = resolved or resolve()
    material = '|'.join([
        data.get('region') or '',
        data.get('auth') or '',
        fingerprint(data.get('access_key') or '') or '',
        fingerprint(data.get('secret_key') or '') or '',
        fingerprint(data.get('bearer') or '') or '',
        fingerprint(data.get('session_token') or '') or '',
        data.get('profile') or '',
    ])
    return hashlib.sha256(material.encode()).hexdigest()[:12]


# --- diagnostics -----------------------------------------------------------
_BOOT_TIME = time.time()
# Parsed-file cache (path, mtime, size) -> contents. Status polling is frequent
# and these reads are the only real cost of resolve().
_FILE_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def _module_version(name: str) -> str | None:
    try:
        from importlib.metadata import version

        return version(name)
    except Exception:
        return None


def _credential_chain_probe(resolved: dict[str, Any]) -> dict[str, Any]:
    """Ask boto3 which credential source *it* would use (no network, no values)."""

    try:
        import boto3
        from botocore.session import Session as BotoSession
    except Exception as error:
        return {'available': False, 'error': f'boto3 is not importable: {error}'}
    try:
        if resolved.get('access_key') and resolved.get('secret_key'):
            session = boto3.Session(**boto3_kwargs(resolved))
        else:
            session = BotoSession()
        credentials = session.get_credentials()
        if credentials is None:
            if resolved.get('auth') == 'bearer':
                # A Bedrock API key does not appear in get_credentials(): boto3
                # signs with AWS_BEARER_TOKEN_BEDROCK directly.
                return {'available': True, 'method': 'bearer-token (AWS_BEARER_TOKEN_BEDROCK)',
                        'access_key_prefix': None, 'has_session_token': False}
            return {'available': False, 'method': None,
                    'error': 'boto3 found no credentials in its chain (env, shared file, role).'}
        frozen = credentials.get_frozen_credentials()
        return {
            'available': bool(frozen.access_key),
            'method': getattr(credentials, 'method', None),
            'access_key_prefix': (frozen.access_key or '')[:4],
            'has_session_token': bool(frozen.token),
        }
    except Exception as error:
        return {'available': False, 'method': None, 'error': str(error)[:400]}


def diagnostics(*, include_values: bool = False) -> dict[str, Any]:
    """A complete, secret-safe picture of the Bedrock configuration."""

    resolved = resolve()
    rows: list[dict[str, Any]] = []
    for field, aliases in FIELDS.items():
        value = resolved['values'].get(field) or {}
        rows.append({
            'field': field,
            'aliases': list(aliases),
            'source': value.get('source'),
            'present': bool(value.get('present')),
            'length': len(resolved.get(field) or ''),
            'fingerprint': fingerprint(resolved.get(field) or ''),
            'normalised': bool(value.get('normalised')),
            'problem': value.get('problem'),
            'value_safe': _safe_display(field, resolved.get(field) or '') if include_values else None,
        })

    report: dict[str, Any] = {
        'ok': resolved['configured'],
        'configured': resolved['configured'],
        'credential_shape_suspicious': resolved.get('credential_shape_suspicious', False),
        'service': service_label(),
        'reason': resolved['reason'],
        'region': resolved['region'] or None,
        'region_source': resolved['region_source'],
        'auth': resolved['auth'],
        'auth_source': resolved['auth_source'],
        'issues': resolved['issues'],
        'notes': resolved['notes'],
        'hints': hints(resolved),
        'sources': {
            'process_env': {field: resolved['values'][field].get('source') for field in FIELDS},
            'env_files': resolved['env_files'],
            'runtime_file': resolved['runtime_file'],
            'identity': resolved['identity'],
        },
        'variables': rows,
        'unknown_variables': resolved['unknown_variables'],
        'credential_chain': _credential_chain_probe(resolved),
        'runtime': runtime_info(),
        'debug_env': {
            'BEDROCK_DEBUG': (os.getenv('BEDROCK_DEBUG') or '').strip() or None,
            'BEDROCK_TRANSPORT': (os.getenv('BEDROCK_TRANSPORT') or '').strip() or None,
            'BEDROCK_DEFAULT_MODEL': (os.getenv('BEDROCK_DEFAULT_MODEL') or '').strip() or None,
        },
    }
    if os.getenv('BEDROCK_DEBUG', '').strip().lower() in {'1', 'true', 'yes', 'on', 'verbose'}:
        # Opt-in: a 4-character prefix for the access key id and the region are
        # the only extras. Secrets are never included, even with debug on.
        report['debug'] = {
            'access_key_prefix': (resolved.get('access_key') or '')[:4] or None,
            'bearer_prefix': (resolved.get('bearer') or '')[:4] or None,
            'region_raw_present': bool((os.getenv('AWS_REGION') or '').strip()),
            'environ_keys_matching_aws': sorted(
                name for name in os.environ if 'aws' in name.lower() or 'bedrock' in name.lower()
            ),
        }
    return report


def _safe_display(field: str, value: str) -> str | None:
    """The most we ever show of a value: shape, never the secret itself."""

    if not value:
        return None
    if field == 'region':
        return value
    if field == 'access_key':
        return f'{value[:4]}…({len(value)} chars)'
    return f'••••({len(value)} chars)'


def hints(resolved: dict[str, Any]) -> list[str]:
    """Where the keys can be plugged in — ordered by speed to fix."""

    lines = [
        f'Fastest: Render → {service_label()} → Environment → add AWS_REGION and '
        'AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY → Manual Deploy → Deploy latest commit.',
        'No redeploy: POST /api/admin/bedrock/credentials with the region + keys as an '
        'admin, then re-check — the values are read from the runtime file instantly.',
        'Secret file: upload bedrock.env (KEY=VALUE lines) as a Render Secret File at '
        '/etc/secrets/bedrock.env, or point BEDROCK_ENV_FILE at it.',
        'One variable: put every key in a WIREUP_SECRETS_JSON blob '
        '(or point BEDROCK_SECRETS_FILE at that JSON) instead of six separate vars.',
        'Aliases also work: BEDROCK_REGION / AWS_DEFAULT_REGION, BEDROCK_API_KEY / '
        'AWS_BEARER_TOKEN_BEDROCK, BEDROCK_ACCESS_KEY_ID / BEDROCK_SECRET_ACCESS_KEY.',
        'Standard AWS chain also works: AWS_PROFILE + ~/.aws/credentials, web identity, '
        'or an instance/task role.',
        'Browser, no rebuild needed: open /api/agent/bedrock/debug on the backend '
        'origin — it renders this report and can run the live call.',
        'Verify with GET /api/agent/bedrock/diagnostics (this report) and '
        'GET /api/agent/bedrock/diagnostics?probe=1 for a live one-token call.',
    ]
    if resolved.get('configured'):
        lines.insert(0, 'Bedrock is configured — use ?probe=1 to confirm the call reaches AWS.')
    return lines


def runtime_info() -> dict[str, Any]:
    """Process/deployment identity — makes "which deploy is this?" answerable."""

    return {
        'service': os.getenv('RENDER_SERVICE_NAME') or os.getenv('RENDER_SERVICE_ID'),
        'render_service_type': os.getenv('RENDER_SERVICE_TYPE'),
        'commit': os.getenv('RENDER_GIT_COMMIT') or os.getenv('GIT_COMMIT'),
        'branch': os.getenv('RENDER_GIT_BRANCH'),
        'instance': os.getenv('RENDER_INSTANCE_ID'),
        'external_url': os.getenv('RENDER_EXTERNAL_URL'),
        'deployment': os.getenv('WIREUP_DEPLOYMENT') or None,
        'python': sys.version.split()[0],
        'platform': platform.platform(),
        'pid': os.getpid(),
        'cwd': os.getcwd(),
        'boot_time': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(_BOOT_TIME)),
        'now': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'uptime_seconds': int(time.time() - _BOOT_TIME),
        'boto3': _module_version('boto3'),
        'botocore': _module_version('botocore'),
        'dotenv': _module_version('python-dotenv'),
        'env_var_count': len(os.environ),
    }


def startup_banner() -> str:
    """One multi-line log line for Render's log viewer at boot."""

    resolved = resolve()
    rows = []
    for field in ('region', 'bearer', 'access_key', 'secret_key', 'session_token', 'profile'):
        value = resolved.get(field) or ''
        state = 'set' if value else 'MISSING'
        source = resolved.get(f'{field}_source') or resolved['values'][field].get('source')
        rows.append(f'{field}={state}({len(value)}{", " + source if source else ""})')
    verdict = 'configured' if resolved['configured'] else f"NOT configured: {resolved['reason']}"
    return (f'AWS Bedrock {verdict} | auth={resolved["auth"]} | '
            + ' '.join(rows)
            + f' | env_files={[item["path"] for item in resolved["env_files"]]}')


def log_startup_state() -> dict[str, Any]:
    """Log the boot-time picture once; also warn loudly when unconfigured."""

    resolved = resolve()
    logger.info(startup_banner())
    if not resolved['configured']:
        logger.warning(
            'AWS Bedrock is not configured for this process. Issues: %s. Hints: %s',
            '; '.join(issue['message'] for issue in resolved['issues']) or resolved['reason'],
            ' | '.join(hints(resolved)[:2]),
        )
    for note in resolved['notes']:
        logger.info('AWS Bedrock config note: %s', note)
    return resolved
