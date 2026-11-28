"""Free-model relay: catalog rules, rotation, lockouts and persistence."""

import json
import time

import pytest

from relay.catalog import CatalogError, FreeModel, load_catalog, parse_catalog
from relay.failover import RelayEngine, cooldown_for


def spec(model_id, provider='opencode', env='OPENCODE_API_KEY', aliases=()):
    return FreeModel(id=model_id, provider=provider, base_url='https://example.test/v1',
                     model=model_id, api_key_env=env, aliases=tuple(aliases))


class Clock:
    def __init__(self, start=1_000_000.0):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def engine(models, clock=None, state_path=None, environ=None):
    return RelayEngine(models, state_path=state_path, clock=clock or Clock(),
                       environ={'OPENCODE_API_KEY': 'k'} if environ is None else environ)


# --- catalog ---------------------------------------------------------------
def test_default_catalog_is_the_opencode_free_set_on_one_key():
    catalog = load_catalog({'RELAY_MODELS': ''})
    assert len(catalog) == 9
    assert all(model.tier == 'free' for model in catalog)
    # Every entry is an OpenCode free model: one endpoint, one key, no vendor
    # accounts of our own and nothing the backend already pays for.
    assert {model.base_url for model in catalog} == {'https://opencode.ai/inference/openai/v1'}
    assert {model.api_key_env for model in catalog} == {'OPENCODE_API_KEY'}
    assert {model.provider for model in catalog} == {'opencode'}
    assert 'big-pickle' in {model.id for model in catalog}
    assert all(model.context and model.context > 4000 for model in catalog)


def test_the_rotation_has_no_paid_or_unrelated_provider_left():
    blob = ' '.join(model.id + ' ' + model.api_key_env for model in load_catalog({'RELAY_MODELS': ''}))
    for stale in ('groq', 'cerebras', 'gemini', 'mistral', 'nvidia', 'zai', 'zenllm', 'freeai', 'openrouter'):
        assert stale not in blob.lower()


def test_a_paid_tier_entry_is_rejected():
    with pytest.raises(CatalogError, match='only rotates free-tier'):
        parse_catalog([{'id': 'x', 'base_url': 'https://x/v1', 'model': 'x', 'api_key_env': 'X_API_KEY', 'tier': 'paid'}])


def test_catalog_entry_must_be_complete():
    with pytest.raises(CatalogError, match='missing model'):
        parse_catalog([{'id': 'x', 'base_url': 'https://x/v1', 'api_key_env': 'X_API_KEY'}])


def test_duplicate_ids_are_rejected():
    entry = {'id': 'dup', 'base_url': 'https://x/v1', 'model': 'm', 'api_key_env': 'X_API_KEY'}
    with pytest.raises(CatalogError, match='duplicate model id'):
        parse_catalog([entry, dict(entry)])


def test_ids_only_override_pins_the_rotation_order():
    catalog = load_catalog({'RELAY_MODELS': 'beam-free,big-pickle'})
    assert [model.id for model in catalog] == ['beam-free', 'big-pickle']


def test_unknown_id_in_override_is_reported():
    with pytest.raises(CatalogError, match='unknown model ids: nope'):
        load_catalog({'RELAY_MODELS': 'nope'})


def test_disable_models_removes_entries():
    catalog = load_catalog({'RELAY_MODELS': '', 'RELAY_DISABLE_MODELS': 'big-pickle'})
    assert 'big-pickle' not in {model.id for model in catalog}


# --- cooldown policy -------------------------------------------------------
@pytest.mark.parametrize('status,expected', [
    (401, 6 * 3600),
    (402, 6 * 3600),
    (403, 6 * 3600),
    (404, 3600),
    (413, 600),
    (400, 900),
    (None, 300),
])
def test_cooldown_by_status(status, expected):
    assert cooldown_for(status, failures=1) == expected


def test_throttling_backs_off_exponentially_and_honours_retry_after():
    assert cooldown_for(429, failures=1) == 60
    assert cooldown_for(429, failures=2) == 120
    assert cooldown_for(429, failures=9) == 1800
    assert cooldown_for(429, failures=1, retry_after='12') == 12
    assert cooldown_for(429, failures=1, retry_after='999999') == 1800
    assert cooldown_for(429, failures=1, retry_after='soon') == 60


def test_server_errors_back_off_with_a_lower_cap():
    assert cooldown_for(503, failures=1) == 30
    assert cooldown_for(503, failures=3) == 120
    assert cooldown_for(503, failures=20) == 600


# --- rotation --------------------------------------------------------------
def test_plan_prefers_the_requested_model_then_rotates():
    rotation = engine([spec('a'), spec('b'), spec('c')])
    assert rotation.plan('b').ids == ['b', 'a', 'c']
    assert rotation.plan('auto').ids == ['a', 'b', 'c']
    assert rotation.plan(None).ids == ['a', 'b', 'c']


def test_only_configured_models_join_the_rotation():
    rotation = engine([spec('a', env='MISSING_KEY'), spec('b')])
    assert rotation.plan().ids == ['b']
    assert rotation.usable()[0].id == 'b'


def test_an_empty_rotation_plans_nothing_so_the_caller_can_explain_why():
    rotation = engine([spec('a', env='MISSING_KEY')])
    assert not rotation.plan()


def test_a_throttled_model_leaves_the_rotation_until_its_cooldown_ends():
    clock = Clock()
    rotation = engine([spec('a'), spec('b')], clock=clock)
    slot = rotation.by_id('a')

    rotation.note_failure(slot, 429, 'rate limited', retry_after='30')

    assert rotation.plan().ids == ['b']
    assert rotation.snapshot()['available'] == ['b']
    assert rotation.snapshot()['locked'][0]['id'] == 'a'

    clock.advance(31)
    # The cooldown expired, so the throttled model is back in front of the
    # rotation: it was the one serving this conversation before it hit a limit.
    assert rotation.plan().ids == ['a', 'b']


def test_success_advances_the_cursor_and_resets_failures():
    rotation = engine([spec('a'), spec('b')])
    first = rotation.plan().slots[0]
    rotation.note_failure(first, 500, 'boom')
    rotation.note_success(first)
    assert first.failures == 0
    assert rotation.snapshot()['serving'] == 'a'
    assert rotation.plan().ids == ['b', 'a']


def test_switches_are_counted_for_the_operator():
    rotation = engine([spec('a'), spec('b')])
    rotation.note_success(rotation.by_id('a'))
    rotation.note_success(rotation.by_id('b'))
    snapshot = rotation.snapshot()
    assert snapshot['switches'] == 1
    assert snapshot['serving'] == 'b'


def test_when_every_model_is_locked_the_soonest_freeing_one_is_forced():
    clock = Clock()
    rotation = engine([spec('a'), spec('b')], clock=clock)
    rotation.note_failure(rotation.by_id('a'), 429, 'limited', retry_after='10')
    rotation.note_failure(rotation.by_id('b'), 429, 'limited', retry_after='600')

    plan = rotation.plan()
    assert plan.degraded is True
    assert plan.ids == ['a']  # 'a' frees up first
    rotation.note_degraded()
    assert rotation.snapshot()['degraded_serves'] == 1


def test_aliases_resolve_to_the_same_slot():
    rotation = engine([spec('a', aliases=('auto', )), spec('b')])
    assert rotation.by_id('auto').id == 'a'


def test_state_survives_a_restart(tmp_path):
    clock = Clock()
    path = tmp_path / 'relay-state.json'
    first = engine([spec('a'), spec('b')], clock=clock, state_path=path)
    first.note_failure(first.by_id('a'), 429, 'quota', retry_after='120')
    first.note_success(first.by_id('b'))

    restarted = engine([spec('a'), spec('b')], clock=clock, state_path=path)

    assert restarted.plan().ids == ['b']  # the switch is remembered
    snapshot = restarted.snapshot()
    assert snapshot['serving'] == 'b'
    assert snapshot['locked'][0]['id'] == 'a'
    assert snapshot['locked'][0]['retry_in'] > 100


def test_reset_clears_lockouts(tmp_path):
    clock = Clock()
    rotation = engine([spec('a'), spec('b')], clock=clock)
    rotation.note_failure(rotation.by_id('a'), 401, 'bad key')
    assert rotation.plan().ids == ['b']
    assert rotation.reset(['a']) == ['a']
    assert rotation.plan().ids == ['a', 'b']


def test_unwritable_state_file_does_not_break_serving(tmp_path):
    # Render's filesystem can be read-only; persistence must stay best-effort.
    path = tmp_path / 'missing-dir' / 'state.json'
    rotation = engine([spec('a')], state_path=path)
    rotation.note_success(rotation.by_id('a'))
    assert rotation.snapshot()['serving'] == 'a'
    assert json.dumps(rotation.snapshot())


def test_snapshot_never_leaks_api_keys():
    rotation = engine([spec('a')])
    blob = json.dumps(rotation.snapshot())
    assert 'api_key_env' not in blob
    assert 'OPENCODE_API_KEY' not in blob
    assert 'https://example.test' not in blob


# --- OpenCode's free-tier limit is a policy block, not a throttle ------------
FREE_LIMIT_BODY = ('{"type":"error","error":{"type":"FreeUsageLimitError","message":"Free usage '
                   'limit reached. Free models work in OpenCode (https://opencode.ai); subscribe to '
                   'OpenCode Go to keep going: https://opencode.ai/go"}}')


def test_the_free_usage_limit_is_recognised():
    from relay.failover import is_policy_error

    assert is_policy_error(FREE_LIMIT_BODY) is True
    assert is_policy_error('{"error":{"type":"GoUsageLimitError"}}') is True
    assert is_policy_error('{"error":{"message":"rate limit exceeded"}}') is False
    assert is_policy_error('') is False


def test_a_policy_block_gets_a_long_cooldown_and_is_flagged():
    clock = Clock()
    rotation = engine([spec('a'), spec('b')], clock=clock)
    cooldown = rotation.note_failure(rotation.by_id('a'), 429, FREE_LIMIT_BODY, policy=True)

    assert cooldown == 6 * 3600  # not the 60 s a throttle would get
    model = rotation.snapshot()['models'][0]
    assert model['policy'] is True
    assert model['retry_in'] > 5 * 3600


def test_policy_blocked_only_when_every_configured_model_is_blocked():
    rotation = engine([spec('a'), spec('b')])
    rotation.note_failure(rotation.by_id('a'), 429, FREE_LIMIT_BODY, policy=True)
    assert rotation.snapshot()['policy_blocked'] is False  # 'b' could still answer

    rotation.note_failure(rotation.by_id('b'), 429, FREE_LIMIT_BODY, policy=True)
    assert rotation.snapshot()['policy_blocked'] is True


def test_a_policy_block_survives_a_restart_but_reset_clears_it(tmp_path):
    path = tmp_path / 'state.json'
    first = engine([spec('a')], state_path=path)
    first.note_failure(first.by_id('a'), 429, FREE_LIMIT_BODY, policy=True)

    restarted = engine([spec('a')], state_path=path)
    assert restarted.snapshot()['policy_blocked'] is True
    restarted.reset()
    assert restarted.snapshot()['policy_blocked'] is False
