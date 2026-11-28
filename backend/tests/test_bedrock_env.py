"""Bedrock configuration resolution + diagnostics.

The failure this guards against: keys are set in Render, yet the chat claims
"not configured". Every supported way of supplying them (aliases, env files,
runtime override, AWS chain) has to resolve to the same answer, and the
diagnostics must say *which* variable is missing without leaking a secret.
"""

import json

import pytest

import backend.wireup.agent.bedrock_env as bedrock_env
import backend.wireup.agent.bedrock_provider as bedrock_provider


def _clear(monkeypatch) -> None:
    for name in list(bedrock_env.os.environ):
        if name == 'BEDROCK_RUNTIME_CONFIG':
            continue
        lowered = name.lower()
        if 'aws' in lowered or 'bedrock' in lowered:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolated_sources(tmp_path, monkeypatch):
    """No local `.env`, no shared ~/.aws, no leftover runtime file."""

    _clear(monkeypatch)
    monkeypatch.setattr(bedrock_env, 'env_file_candidates', lambda: [])
    monkeypatch.setenv('BEDROCK_RUNTIME_CONFIG', str(tmp_path / 'bedrock_runtime.json'))
    # `apply_to_environ()` writes canonical names into the real environment
    # (that is its job); restore it so no other test inherits them.
    snapshot = dict(bedrock_env.os.environ)
    yield
    bedrock_env.os.environ.clear()
    bedrock_env.os.environ.update(snapshot)
    bedrock_provider._clients.clear()
    bedrock_provider._sessions.clear()


# --- value hygiene ----------------------------------------------------------
@pytest.mark.parametrize('raw,expected', [
    ('  us-east-1 \n', 'us-east-1'),
    ('"us-east-1"', 'us-east-1'),
    ('export us-east-1', 'us-east-1'),
    ('us-east-1a\n', 'us-east-1a'),
])
def test_region_values_are_normalised(raw, expected):
    value, cleaned, problem = bedrock_env.clean(raw, field='region')
    assert value == expected
    assert problem is None
    assert cleaned is (value != raw)


@pytest.mark.parametrize('raw', ['"abc123token"', 'Bearer abc123token', 'export abc123token', 'abc123token\n'])
def test_bearer_values_strip_quotes_prefixes_and_newlines(raw):
    value, _, problem = bedrock_env.clean(raw, field='bearer')
    assert value == 'abc123token'
    assert problem is None


@pytest.mark.parametrize('raw', ['', '   ', 'none', 'NULL', 'changeme', '<your-key-here>'])
def test_placeholders_are_not_credentials(raw):
    value, _, _ = bedrock_env.clean(raw, field='bearer')
    assert value == ''


# --- alias + source resolution ---------------------------------------------
def test_aliases_and_case_insensitive_names_resolve(monkeypatch):
    monkeypatch.setenv('BEDROCK_REGION', 'us-west-2')
    monkeypatch.setenv('BEDROCK_API_KEY', '  "bedrock-api-key-value-1234567890"  ')
    resolved = bedrock_env.resolve()
    assert resolved['configured'] is True
    assert resolved['region'] == 'us-west-2'
    assert resolved['region_source'] == 'env:BEDROCK_REGION'
    assert resolved['auth'] == 'bearer'
    assert resolved['bearer'] == 'bedrock-api-key-value-1234567890'

    # a hand-typed lowercase Render variable still counts
    monkeypatch.delenv('BEDROCK_REGION')
    monkeypatch.setenv('aws_region', 'eu-central-1')
    assert bedrock_env.resolve()['region'] == 'eu-central-1'


def test_secret_key_alias_pairs_with_access_key(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'AKIA' + 'A' * 16)
    monkeypatch.setenv('AWS_SECRET_KEY', 'b' * 40)
    resolved = bedrock_env.resolve()
    assert resolved['configured'] is True and resolved['auth'] == 'keys'
    assert resolved['secret_key_source'] == 'env:AWS_SECRET_KEY'


def test_half_a_key_pair_is_reported(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'AKIA' + 'A' * 16)
    resolved = bedrock_env.resolve()
    assert resolved['configured'] is False
    assert any(issue['code'] == 'incomplete-key-pair' for issue in resolved['issues'])


def test_empty_render_value_is_named_as_the_reason(monkeypatch):
    """Render happily stores an empty string; that used to read as "configured"."""

    monkeypatch.setenv('AWS_REGION', '   ')
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', '')
    resolved = bedrock_env.resolve()
    assert resolved['configured'] is False
    assert any(issue['code'] in {'region-empty', 'missing-region'} for issue in resolved['issues'])
    assert 'region' in (resolved['reason'] or '').lower()


def test_misspelled_variable_is_called_out(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_SECRET_KEY_ID', 'AKIA' + 'A' * 16)  # not a real name
    resolved = bedrock_env.resolve()
    assert resolved['configured'] is False
    assert any(item['name'] == 'AWS_SECRET_KEY_ID' for item in resolved['unknown_variables'])
    assert any('AWS_SECRET_KEY_ID' in note for note in resolved['notes'])


def test_availability_zone_region_is_flagged(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1a')
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'k' * 60)
    resolved = bedrock_env.resolve()
    assert resolved['configured'] is True  # reported, not silently ignored
    assert any(issue['code'] == 'region-shape' for issue in resolved['issues'])


def test_env_file_is_a_supported_place(monkeypatch, tmp_path):
    secret_file = tmp_path / 'bedrock.env'
    secret_file.write_text('AWS_REGION=ap-south-1\nAWS_BEARER_TOKEN_BEDROCK=file-token-1234567890\n')
    monkeypatch.setattr(bedrock_env, 'env_file_candidates', lambda: [secret_file])
    resolved = bedrock_env.resolve()
    assert resolved['configured'] is True
    assert resolved['region'] == 'ap-south-1'
    assert resolved['region_source'] == 'env-file:AWS_REGION'
    assert resolved['env_files'][0]['path'] == str(secret_file)


def test_runtime_file_wins_and_can_be_cleared(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'stale-token-0000000000')
    path = bedrock_env.write_runtime_config(
        {'region': 'us-west-2', 'bearer': 'fresh-token-1111111111'}, updated_by='admin@example.com',
    )
    assert path.stat().st_mode & 0o777 == 0o600
    resolved = bedrock_env.resolve()
    assert resolved['region'] == 'us-west-2'
    assert resolved['region_source'].startswith('runtime-file:')
    assert resolved['bearer'] == 'fresh-token-1111111111'

    bedrock_env.clear_runtime_config()
    assert bedrock_env.resolve()['region'] == 'us-east-1'


def test_apply_to_environ_writes_canonical_names(monkeypatch):
    monkeypatch.setenv('BEDROCK_REGION', 'us-west-2')
    monkeypatch.setenv('BEDROCK_API_KEY', 'token-from-alias-1234567890')
    monkeypatch.delenv('AWS_REGION', raising=False)
    bedrock_env.apply_to_environ()
    assert bedrock_env.os.environ['AWS_REGION'] == 'us-west-2'
    assert bedrock_env.os.environ['AWS_BEARER_TOKEN_BEDROCK'] == 'token-from-alias-1234567890'


def test_credentials_fingerprint_changes_when_a_key_changes(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'a' * 60)
    first = bedrock_env.credentials_fingerprint()
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'b' * 60)
    assert bedrock_env.credentials_fingerprint() != first


# --- diagnostics -----------------------------------------------------------
def test_diagnostics_never_contains_secret_values(monkeypatch):
    access = 'AKIA' + 'A' * 16
    secret = 'S' * 40
    bearer = 'bearer-secret-value-' + '9' * 30
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', access)
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', secret)
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', bearer)
    report = bedrock_env.diagnostics()
    blob = json.dumps(report)
    assert secret not in blob and bearer not in blob and access not in blob
    assert report['configured'] is True
    assert report['auth'] == 'keys'
    assert any(row['field'] == 'secret_key' and row['present'] for row in report['variables'])
    assert report['hints'] and report['runtime']['python']


def test_diagnostics_explains_an_unconfigured_backend(monkeypatch):
    report = bedrock_env.diagnostics()
    assert report['configured'] is False
    assert 'region' in (report['reason'] or '').lower()
    codes = {issue['code'] for issue in report['issues']}
    assert {'missing-region', 'missing-credentials'} <= codes
    assert all(issue.get('fix') for issue in report['issues'])


# --- provider surface ------------------------------------------------------
def test_provider_status_carries_reason_and_sources(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'token-value-1234567890')
    status = bedrock_provider.status()
    assert status['configured'] is True
    assert status['sources']['region'] == 'env:AWS_REGION'
    assert status['diagnostics_url'] == '/api/agent/bedrock/diagnostics'

    monkeypatch.delenv('AWS_BEARER_TOKEN_BEDROCK')
    degraded = bedrock_provider.status()
    assert degraded['configured'] is False
    assert 'credentials' in (degraded['reason'] or '').lower()
    assert degraded['issues'] and degraded['hints']


class FakeProbeClient:
    def __init__(self):
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        return {'output': {'message': {'content': [{'text': 'ok'}]}},
                'usage': {'inputTokens': 4, 'outputTokens': 1}}


def test_probe_reports_success_and_sends_a_tiny_request(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'token-value-1234567890')
    fake = FakeProbeClient()
    monkeypatch.setattr(bedrock_provider, '_new_client', lambda region, **_kwargs: fake)
    report = bedrock_provider.probe_sync('moonshotai.kimi-k2.5')
    assert report['ok'] is True and report['stage'] == 'invoke'
    assert report['reply'] == 'ok'
    assert fake.calls[0]['inferenceConfig']['maxTokens'] == 16


def test_probe_explains_missing_configuration(monkeypatch):
    report = bedrock_provider.probe_sync()
    assert report['ok'] is False and report['stage'] == 'configure'
    assert 'region' in (report['error'] or '').lower()


# --- HTTP surface -----------------------------------------------------------
def test_diagnostics_endpoints_explain_an_unconfigured_backend(monkeypatch):
    from fastapi.testclient import TestClient

    import dotenv

    # backend.app loads .env at import time and again from reload_settings().
    # Suppress both so this test sees the isolated fixture's empty credentials.
    monkeypatch.setattr(dotenv, 'load_dotenv', lambda *args, **kwargs: None)
    import backend.app as app_module
    from backend.app import create_app
    monkeypatch.setattr(app_module, 'load_dotenv', lambda *args, **kwargs: None)
    monkeypatch.delenv('OPENCODE_BASE_URL', raising=False)
    with TestClient(create_app(api_key='test')) as client:
        report = client.get('/api/agent/bedrock/diagnostics').json()
        status = client.get('/api/agent/status').json()

    assert report['configured'] is False
    assert report['issues'] and report['hints']
    assert report['opencode_box']['configured'] is False
    assert any(row['field'] == 'region' and row['aliases'] for row in report['variables'])
    # The selector's own status must carry the same explanation, not a bare flag.
    assert status['bedrock']['configured'] is False
    assert status['bedrock']['reason']
    assert status['bedrock']['issues']
    # No box configured and no backend keys: a turn cannot be attempted.
    assert status['bedrock']['sendable'] is False
    assert status['bedrock']['routed_via_box'] is False


def test_single_json_variable_is_a_supported_place(monkeypatch):
    monkeypatch.setenv('WIREUP_SECRETS_JSON', json.dumps({
        'AWS_REGION': 'us-east-1',
        'AWS_ACCESS_KEY_ID': 'AKIA' + 'A' * 16,
        'AWS_SECRET_ACCESS_KEY': 's' * 40,
    }))
    resolved = bedrock_env.resolve()
    assert resolved['configured'] is True and resolved['auth'] == 'keys'
    assert resolved['region_source'] == 'env-json:WIREUP_SECRETS_JSON'
    assert resolved['secrets_json']['present'] is True

    # A broken blob must never break status: it is ignored, with a warning.
    monkeypatch.setenv('WIREUP_SECRETS_JSON', '{not json')
    broken = bedrock_env.resolve()
    assert broken['configured'] is False


def test_client_gets_resolved_credentials_without_duplicating_region(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'AKIA' + 'A' * 16)
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 's' * 40)
    calls: list[tuple[str, dict]] = []

    def fake_new_client(region_name, **kwargs):
        calls.append((region_name, kwargs))
        return object()

    monkeypatch.setattr(bedrock_provider, '_new_client', fake_new_client)
    first = bedrock_provider._client()
    second = bedrock_provider._client()
    assert first is second and len(calls) == 1  # cached per credential fingerprint
    region_name, kwargs = calls[0]
    assert region_name == 'us-east-1'
    assert kwargs['aws_access_key_id'].startswith('AKIA')
    assert 'region_name' not in kwargs  # positional, never duplicated

    # A rotated key must not reuse the cached client.
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 't' * 40)
    bedrock_provider._client()
    assert len(calls) == 2


# --- shape is advisory; AWS is the authority -------------------------------
def test_unusual_credential_shape_is_only_advisory(monkeypatch):
    """Redacted/stub values exist; shape must never block or accuse."""

    monkeypatch.setenv('AWS_REGION', 'ap-southeast-2')
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'Agyjbcfhhbbbhh')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'rudhhgfhh')
    resolved = bedrock_env.resolve()
    assert resolved['configured'] is True            # present = usable, still
    assert resolved['credential_shape_suspicious'] is True
    assert any('usual AWS shape' in note for note in resolved['notes'])
    severities = {issue['code']: issue['severity'] for issue in resolved['issues']}
    assert severities.get('access_key-shape') == 'info'
    assert 'credentials-look-invalid' not in severities


def test_service_label_prefers_the_real_render_service_name(monkeypatch):
    monkeypatch.setenv('RENDER_SERVICE_NAME', 'wireup')
    assert bedrock_env.service_label() == 'the "wireup" service'
    monkeypatch.delenv('RENDER_SERVICE_NAME')
    assert 'Render service' in bedrock_env.service_label()


# --- region/model compatibility -------------------------------------------
def test_region_advice_flags_an_unverified_region(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'ap-southeast-2')
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'k' * 60)
    monkeypatch.delenv('BEDROCK_TRANSPORT', raising=False)
    # Mantle model outside its verified regions.
    advice = bedrock_provider.region_advice('openai.gpt-5.6-luna')
    assert advice and 'ap-southeast-2' in advice and 'us-east-1' in advice
    # A Converse model verified in that class of region is not flagged...
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    assert bedrock_provider.region_advice('openai.gpt-5.6-luna') is None
    # ...and a model with no region table is never flagged.
    assert bedrock_provider.region_advice('amazon.nova-lite-v1:0') is None
    assert bedrock_provider.status()['region_advice'] is None


def test_step_ceiling_is_clamped(monkeypatch):
    monkeypatch.setenv('BEDROCK_MAX_STEPS', '10000')
    assert bedrock_provider._max_steps() == 100
    monkeypatch.setenv('BEDROCK_MAX_STEPS', '0')
    assert bedrock_provider._max_steps() == 1


# --- AWS error detail ------------------------------------------------------
class _FakeAwsError(Exception):
    def __init__(self):
        super().__init__('An error occurred (UnrecognizedClientException) when calling the Converse operation')
        self.response = {
            'Error': {'Code': 'UnrecognizedClientException', 'Message': 'The security token included in the request is invalid.'},
            'ResponseMetadata': {'HTTPStatusCode': 403, 'RequestId': 'ab12-cd34'},
        }


def test_error_detail_extracts_code_status_and_request_id():
    detail = bedrock_provider.error_detail(_FakeAwsError())
    assert detail['error_code'] == 'UnrecognizedClientException'
    assert detail['http_status'] == 403
    assert detail['request_id'] == 'ab12-cd34'
    hint = bedrock_provider._error_hint(_FakeAwsError())
    assert 'UnrecognizedClientException' in hint


def test_mantle_http_errors_are_detailed():
    detail = bedrock_provider.error_detail(
        RuntimeError('bedrock-mantle HTTP 403: {"message":"no access","requestId":"req-9"}'))
    assert detail['http_status'] == 403 and detail['request_id'] == 'req-9'


# --- the self-contained debug page ----------------------------------------
def test_debug_page_is_served_and_needs_no_build():
    from fastapi.testclient import TestClient

    from backend.app import create_app

    with TestClient(create_app(api_key='test')) as client:
        page = client.get('/api/agent/bedrock/debug')
    assert page.status_code == 200
    assert 'AWS Bedrock debug' in page.text
    # The page must never embed a credential; it only calls the JSON endpoint.
    assert 'AWS_SECRET_ACCESS_KEY=' not in page.text
    assert '/api/agent/bedrock/diagnostics' in page.text


def test_debug_page_is_reachable_in_production_but_the_report_is_not():
    """Plain browser navigation must get the page; the data still needs a JWT."""

    from fastapi.testclient import TestClient

    from backend.app import create_app
    from backend.wireup.core.security import SecurityMiddleware

    app = SecurityMiddleware(create_app(api_key='test'), production=True,
                             access_token='deploy-token', public_health=True,
                             allowed_origins=['https://wireup.space'])
    with TestClient(app) as client:
        page = client.get('/api/agent/bedrock/debug')
        report = client.get('/api/agent/bedrock/diagnostics')

    assert page.status_code == 200 and 'AWS Bedrock debug' in page.text
    assert report.status_code == 401  # no JWT: the shell is public, the data is not
