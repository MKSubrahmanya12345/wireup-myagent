"""Compile-time configuration for user-specific firmware values.

The project source stays canonical. Values collected in the UI are applied only
to the temporary sketch handed to Arduino CLI (or the remote compiler), so
secrets are never written back into the project or a compiler result.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("wireup.firmware_config")

ASSIGNMENT_NAME = re.compile(
    r'(?<![\w.>=!<>+-])(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*'
    r'(?:\[[^\]]*\])?\s*=\s*',
    re.MULTILINE,
)
DEFINE_NAME = re.compile(
    r'^[ \t]*#[ \t]*define[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]+',
    re.MULTILINE,
)
LITERAL_AT = re.compile(r'"(?P<raw>(?:\\.|[^"\\])*)"')
COMMON_ESCAPES = {
    'n': '\n', 'r': '\r', 't': '\t', 'b': '\b', 'f': '\f', 'v': '\v',
    'a': '\a', '\\': '\\', '"': '"', "'": "'", '?': '?', '0': '\0',
}


@dataclass(frozen=True)
class FirmwareConfigField:
    id: str
    name: str
    label: str
    kind: str
    sensitive: bool
    current_value: str
    line: int
    declaration: str
    hint: str
    start: int
    end: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the UI without revealing a secret already in the sketch.

        A sensitive field reports only that a value exists. The empty
        ``current_value`` deliberately prevents a masked placeholder from being
        submitted back as the new value.
        """
        return {
            'id': self.id,
            'name': self.name,
            'label': self.label,
            'kind': self.kind,
            'sensitive': self.sensitive,
            'configured': bool(self.current_value),
            'current_value': '' if self.sensitive else self.current_value,
            'line': self.line,
            'declaration': self.declaration,
            'hint': self.hint,
        }


def _mask_noncode(source: str) -> str:
    """Blank comments and quoted literals while preserving every offset."""
    masked = list(source)
    index = 0
    state = 'code'
    while index < len(source):
        char = source[index]
        following = source[index + 1] if index + 1 < len(source) else ''
        if state == 'code':
            if char == '"':
                state = 'string'  # Keep the opening quote as a non-whitespace anchor.
            elif char == "'":
                state = 'char'
            elif char == '/' and following == '/':
                state = 'line'
                masked[index] = masked[index + 1] = ' '
                index += 1
            elif char == '/' and following == '*':
                state = 'block'
                masked[index] = masked[index + 1] = ' '
                index += 1
        elif state in ('string', 'char'):
            if char != '\n':
                masked[index] = ' '
            if char == '\\' and index + 1 < len(source):
                index += 1
                if source[index] != '\n':
                    masked[index] = ' '
            elif (state == 'string' and char == '"') or (state == 'char' and char == "'"):
                state = 'code'
        elif state == 'line':
            if char == '\n':
                state = 'code'
            else:
                masked[index] = ' '
        elif state == 'block':
            if char == '*' and following == '/':
                masked[index] = masked[index + 1] = ' '
                index += 1
                state = 'code'
            elif char != '\n':
                masked[index] = ' '
        index += 1
    return ''.join(masked)


def unescape_c_string(raw: str) -> str:
    result: list[str] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char != '\\' or index + 1 >= len(raw):
            result.append(char)
            index += 1
            continue
        index += 1
        escaped = raw[index]
        if escaped == 'x':
            digits = ''
            while index + 1 < len(raw) and raw[index + 1] in '0123456789abcdefABCDEF':
                index += 1
                digits += raw[index]
            if digits:
                result.append(chr(int(digits, 16) & 0xFF))
            else:
                result.append('x')
        elif escaped in '01234567':
            digits = escaped
            while len(digits) < 3 and index + 1 < len(raw) and raw[index + 1] in '01234567':
                index += 1
                digits += raw[index]
            result.append(chr(int(digits, 8) & 0xFF))
        else:
            result.append(COMMON_ESCAPES.get(escaped, escaped))
        index += 1
    return ''.join(result)


def c_string_literal(value: str) -> str:
    """Escape a submitted value as one safe C string literal."""
    parts: list[str] = ['"']
    for byte in value.encode('utf-8'):
        if byte == 0x5C:  # backslash
            parts.append('\\\\')
        elif byte == 0x22:  # double quote
            parts.append('\\"')
        elif 0x20 <= byte < 0x7F:
            parts.append(chr(byte))
        else:
            # Exactly three octal digits stop the escape before a following digit.
            parts.append(f'\\{byte:03o}')
    parts.append('"')
    return ''.join(parts)


def _has(name: str, words: tuple[str, ...]) -> bool:
    return any(word in name for word in words)


def classify(name: str) -> tuple[str, bool, str]:
    normalized = name.lower()
    if _has(normalized, ('ssid', 'wlan_name', 'wifi_name', 'network_name')):
        return 'wifi-ssid', False, 'Your router/network name. On Linux Mint: Settings → Network → Wi-Fi, or run `nmcli device wifi list`. Ask whoever manages the router if it is not yours.'
    if _has(normalized, ('password', 'passwd', 'passphrase', 'pwd', 'secret', 'token', 'api_key', 'apikey', 'private_key', 'client_secret')):
        if _has(normalized, ('wifi', 'wlan', 'ssid')):
            return 'wifi-password', True, 'The Wi-Fi passphrase. On Linux Mint, open Settings → Network → Wi-Fi → gear icon next to the network (or the saved-network file under /etc/NetworkManager/system-connections).'
        return 'secret', True, 'Get this from the service dashboard that issued it. Never reuse a personal password, and rotate it if it was pasted into chat or source control.'
    if _has(normalized, ('url', 'endpoint', 'host', 'server', 'broker', 'base_url')):
        return 'url', False, 'Use the exact HTTPS base URL from the API provider documentation. Include the scheme and path prefix, and omit a trailing slash unless the provider requires it.'
    if _has(normalized, ('username', 'user_id', 'userid', 'email', 'phone', 'client_id', 'device_id', 'thing_id', 'serial')):
        return 'identity', False, 'Use the account, device or SIM identifier assigned to you by the service. Check the provider dashboard or device label.'
    if _has(normalized, ('latitude', 'longitude', 'city', 'zip', 'postal', 'country', 'timezone')):
        return 'location', False, 'Use your actual location or the location the project is intended for. A city name must match the spelling expected by the API.'
    return 'text', False, 'Use the value your hardware/project requires. Check the device label, service dashboard, or project notes.'


def pretty_label(name: str) -> str:
    words = re.sub(r'[_\-]+', ' ', name).strip().split()
    return ' '.join(word.upper() if word.upper() in ('ssid', 'url', 'api', 'id', 'key') else word.capitalize() for word in words)


def scan_firmware_config(source: str) -> list[FirmwareConfigField]:
    """Find named string literals that look user/device/environment specific."""
    if not isinstance(source, str) or not source:
        return []
    masked = _mask_noncode(source)
    matches: list[tuple[int, int, str, bool]] = []
    for regex, is_define in ((ASSIGNMENT_NAME, False), (DEFINE_NAME, True)):
        for match in regex.finditer(masked):
            position = match.end()
            while position < len(masked) and masked[position].isspace():
                position += 1
            if position >= len(source) or source[position] != '"':
                continue
            literal = LITERAL_AT.match(source, position)
            if literal is None:
                continue
            matches.append((literal.start(), literal.end(), match.group('name'), is_define))
    matches.sort(key=lambda item: (item[0], item[1]))
    fields: list[FirmwareConfigField] = []
    used: dict[str, int] = {}
    for start, end, name, is_define in matches:
        kind, sensitive, hint = classify(name)
        if kind == 'text' and not _has(name.lower(), ('wifi', 'wlan', 'network', 'api', 'key', 'token', 'user', 'device')):
            continue
        base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or 'value'
        count = used.get(base, 0) + 1
        used[base] = count
        field_id = base if count == 1 else f'{base}-{count}'
        raw = LITERAL_AT.match(source, start).group('raw')
        line = source.count('\n', 0, start) + 1
        declaration = f'#define {name} "..."' if is_define else f'{name} = "..."'
        fields.append(FirmwareConfigField(
            id=field_id,
            name=name,
            label=pretty_label(name),
            kind=kind,
            sensitive=sensitive,
            current_value=unescape_c_string(raw),
            line=line,
            declaration=declaration,
            hint=hint,
            start=start,
            end=end,
        ))
    return fields


def validate_config_values(source: str, values: Any) -> dict[str, str]:
    if values is None:
        return {}
    if not isinstance(values, dict) or len(values) > 64:
        raise ValueError('Firmware config values must be a small JSON object.')
    known = {field.id for field in scan_firmware_config(source)}
    clean: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not re.fullmatch(r'[a-z0-9_-]{1,80}', key):
            raise ValueError('Invalid firmware config field id.')
        if key not in known:
            continue
        if not isinstance(value, str) or len(value.encode('utf-8')) > 512:
            raise ValueError(f'Value for {key} must be a string under 512 bytes.')
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError(f'Value for {key} cannot contain control characters.')
        # An empty input means "keep the literal already in the sketch". Sensitive
        # fields are returned blank to the UI, so sending that blank back would
        # otherwise overwrite a real credential with an empty string.
        if not value:
            continue
        clean[key] = value
    return clean


def apply_firmware_config(source: str, values: Any) -> str:
    """Return a temporary build source with submitted values substituted."""
    clean = validate_config_values(source, values)
    if not clean:
        return source
    result = source
    for field in sorted(scan_firmware_config(source), key=lambda item: item.start, reverse=True):
        if field.id not in clean or clean[field.id] == field.current_value:
            continue
        result = result[:field.start] + c_string_literal(clean[field.id]) + result[field.end:]
    return result


def _unwrap_payload(body: Any) -> Any:
    if isinstance(body, dict) and 'data' in body:
        return body['data']
    return body


def _message_text(message: Any) -> str:
    if not isinstance(message, dict):
        return ''
    if (message.get('role') or message.get('type')) != 'assistant':
        return ''
    parts = message.get('parts') or message.get('content')
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str):
                return part['text'].strip()
    if isinstance(message.get('text'), str):
        return message['text'].strip()
    return ''


async def generate_instructions(field: dict[str, Any], board: str) -> dict[str, str]:
    """Ask the local OpenCode server for field-specific instructions.

    Only non-secret field metadata is sent. The fallback keeps the UI useful
    when OpenCode is not installed on a freshly provisioned machine.
    """
    hint = str(field.get('hint') or 'Check the service dashboard or device label.')
    name = str(field.get('name') or 'value')
    label = str(field.get('label') or pretty_label(name))
    kind = str(field.get('kind') or 'text')
    fallback = f'{hint}\n\nEnter the value exactly as the provider or device gives it. It is applied only to this compile and is not saved with the project.'
    prompt = (
        'You are helping a user fill one compile-time value in an ESP32 Arduino sketch inside WireUp.\n'
        f'Board: {board}\nField name: {name}\nField label: {label}\nField kind: {kind}\n'
        'Do not ask for or repeat any current value. Do not invent credentials.\n'
        'Give 2-4 short numbered steps explaining exactly how to find or create this value on a Linux Mint computer or the relevant service, '
        'plus one sentence on what to check if it does not work. Plain text, no markdown headings, under 900 characters.'
    )
    try:
        from backend.wireup.agent.local_opencode import local_opencode

        health = await local_opencode.ensure_running()
        if not health.get('ok'):
            return {'instructions': fallback, 'source': 'fallback'}
        session_response = await local_opencode.request(
            'POST', '/api/session',
            json={'title': f'WireUp config help: {label}'},
            timeout=20.0,
        )
        session = _unwrap_payload(session_response.json())
        session_id = session.get('id') if isinstance(session, dict) else None
        if not isinstance(session_id, str) or not session_id:
            raise ValueError('OpenCode did not return a session id.')
        await local_opencode.request(
            'POST', f'/api/session/{session_id}/prompt',
            json={'text': prompt},
            timeout=120.0,
        )
        # OpenCode acknowledges the prompt immediately and streams the assistant
        # turn afterwards, so poll the session messages until text is available.
        for _ in range(150):
            await asyncio.sleep(0.5)
            messages_response = await local_opencode.request(
                'GET', f'/api/session/{session_id}/message',
                params={'limit': 10, 'order': 'desc'},
                timeout=20.0,
            )
            messages = _unwrap_payload(messages_response.json())
            if isinstance(messages, list):
                for message in reversed(messages):
                    text = _message_text(message)
                    if text:
                        return {'instructions': text[:1600], 'source': 'opencode'}
        raise ValueError('OpenCode returned no assistant text.')
    except Exception as error:  # noqa: BLE001 - AI help must never block compilation.
        logger.info('firmware config instructions used fallback: %s', error)
        return {'instructions': fallback, 'source': 'fallback'}
