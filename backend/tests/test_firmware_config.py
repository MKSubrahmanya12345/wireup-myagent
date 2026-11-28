"""Compile-time firmware configuration scans and transient substitutions."""

from __future__ import annotations

import pytest

from backend.wireup.firmware.firmware_config import (
    apply_firmware_config,
    scan_firmware_config,
    validate_config_values,
)


SOURCE = '''// const char *OLD_WIFI_SSID = "ignored";
static const char *WIFI_SSID = "Home Network";
static const char *WIFI_PASSWORD = "old pass";
#define API_KEY "abc123"
#define SCREEN_WIDTH 128
static const char *NEWS_URL =
    "https://example.com/news";

void setup() {
  Serial.print(F("WEATHER city="));
}
'''


def test_scan_finds_named_literals_without_comment_or_text_noise():
    fields = scan_firmware_config(SOURCE)
    assert [field.id for field in fields] == ['wifi-ssid', 'wifi-password', 'api-key', 'news-url']
    assert fields[0].kind == 'wifi-ssid'
    assert fields[1].sensitive is True
    assert fields[2].kind == 'secret'
    assert fields[3].current_value == 'https://example.com/news'

    # Sensitive values are never serialized back to the browser: the UI only
    # learns whether a literal is already present in the sketch.
    password = fields[1].to_dict()
    assert password['sensitive'] is True
    assert password['configured'] is True
    assert password['current_value'] == ''
    assert fields[3].to_dict()['configured'] is True


def test_apply_substitutes_only_temporary_build_source():
    fields = scan_firmware_config(SOURCE)
    values = {field.id: 'new value' for field in fields}
    values['wifi-password'] = 'p@ss"word\\test'

    build = apply_firmware_config(SOURCE, values)

    assert 'static const char *WIFI_SSID = "new value";' in build
    assert 'static const char *WIFI_PASSWORD = "p@ss\\"word\\\\test";' in build
    assert '#define API_KEY "new value"' in build
    assert 'Home Network' not in build
    assert SOURCE.startswith('// const char *OLD_WIFI_SSID = "ignored";')
    assert 'Home Network' in SOURCE


def test_validate_rejects_control_characters_and_unknown_values():
    with pytest.raises(ValueError):
        validate_config_values(SOURCE, {'wifi-ssid': 'line\nbreak'})
    assert validate_config_values(SOURCE, {'not-a-field': 'ignored'}) == {}
    # A blank input means "keep the literal in the sketch", which is what the
    # UI sends for a masked secret the user did not change.
    assert validate_config_values(SOURCE, {'wifi-password': '', 'wifi-ssid': ''}) == {}
