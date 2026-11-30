"""Production ingress guards; mount outside routing and exception middleware."""

import asyncio
import hmac
import ipaddress
import json
import os
import re
import threading
from urllib.parse import urlsplit

try:
    from jose import jwt as _jwt
    from jose import JWTError as _JWTError
    _JWT_AVAILABLE = True
except Exception:  # pragma: no cover - jose is a declared dependency
    _JWT_AVAILABLE = False

MAX_BODY_BYTES = 600000
# Admit enough long-running user work for a small multi-tenant deployment.
# This is per backend process; a durable distributed queue is a later scaling step.
DEFAULT_MAX_CONCURRENT_REQUESTS = 16
DEFAULT_MAX_CONCURRENT_REQUESTS_PER_USER = 4
DOC_PATHS = frozenset(('/docs', '/redoc', '/openapi.json', '/docs/oauth2-redirect'))
# The browser hardware runtime socket. A WebSocket handshake cannot carry an
# Authorization header, so this one path authenticates with the per-project
# runtime token in its query string, which the route verifies in constant time
# before accepting. Origin allowlisting still applies.
RUNTIME_SOCKET_PATH = re.compile(r'/api/hardware/project/[^/]+/runtime/?')
PUBLIC_HOSTED_APP_PATH = re.compile(r'/api/hosted-apps/[a-z0-9][a-z0-9-]{2,62}/?')
PUBLIC_HOSTED_APP_RUNTIME_PATH = re.compile(r'/api/hosted-apps/[a-z0-9][a-z0-9-]{2,62}/(?:telemetry|proxy)/?')


def _positive_int(value, name):
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ValueError(f'{name} must be a positive integer.') from None
    if result < 1:
        raise ValueError(f'{name} must be a positive integer.')
    return result


def _origin(value):
    if not value or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment):
            return None
        port = parsed.port
        host = parsed.hostname.lower()
        if ':' in host:
            host = f'[{host}]'
        default_port = 443 if parsed.scheme == 'https' else 80
        return f'{parsed.scheme}://{host}' + (f':{port}' if port and port != default_port else '')
    except ValueError:
        return None


def _loopback_origin(value):
    parsed = urlsplit(value)
    if parsed.hostname == 'localhost':
        return True
    try:
        return ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        return False


SESSION_COOKIE = 'wireup_session'


def _cookie_value(headers, name):
    """Read one cookie from raw ASGI headers without a Request object."""
    for raw in headers.get(b'cookie', []):
        for part in raw.decode('latin-1').split(';'):
            key, separator, value = part.strip().partition('=')
            if separator and key == name:
                return value
    return ''


def _jwt_subject(token, allow_ephemeral_dev=True):
    if not token or not _JWT_AVAILABLE:
        return None
    try:
        from backend.wireup.core.auth import get_jwt_algorithm, get_jwt_secret
        secret = get_jwt_secret(allow_ephemeral_dev=allow_ephemeral_dev, required=False)
        if not secret:
            return None
        payload = _jwt.decode(token, secret, algorithms=[get_jwt_algorithm()])
        subject = payload.get('sub')
        return str(subject) if isinstance(subject, str) and subject else None
    except Exception:
        return None


class SecurityMiddleware:
    """Pure ASGI guards with a per-process, fail-fast expensive-request budget."""

    def __init__(self, app, *, production=None, access_token=None, allowed_origins=None,
                 max_body_bytes=None, max_concurrent_requests=None,
                 max_concurrent_requests_per_user=None, public_health=None,
                 body_timeout_seconds=None):
        self.app = app
        self.production = (os.getenv('WIREUP_DEPLOYMENT', '').lower() == 'production'
                           if production is None else bool(production))
        token = os.getenv('WIREUP_ACCESS_TOKEN', '') if access_token is None else access_token
        if token and (not isinstance(token, str) or re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', token) is None):
            raise ValueError('WIREUP_ACCESS_TOKEN must be a valid bearer token.')
        if self.production and not token:
            raise ValueError('WIREUP_ACCESS_TOKEN is required in production.')
        self._token = token.encode('ascii') if token else None
        origins = os.getenv('WIREUP_ALLOWED_ORIGINS', '').split(',') if allowed_origins is None else allowed_origins
        self.allowed_origins = frozenset()
        normalized = []
        for value in origins:
            value = value.strip()
            if not value:
                continue
            origin = _origin(value)
            if origin is None:
                raise ValueError('WIREUP_ALLOWED_ORIGINS must contain exact HTTP(S) origins, not wildcards or paths.')
            normalized.append(origin)
        self.allowed_origins = frozenset(normalized)
        self.max_body_bytes = _positive_int(
            os.getenv('WIREUP_MAX_BODY_BYTES', str(MAX_BODY_BYTES)) if max_body_bytes is None else max_body_bytes,
            'WIREUP_MAX_BODY_BYTES')
        if self.max_body_bytes > MAX_BODY_BYTES:
            raise ValueError('WIREUP_MAX_BODY_BYTES cannot exceed 600000 bytes.')
        self.max_concurrent_requests = _positive_int(
            os.getenv('WIREUP_MAX_CONCURRENT_REQUESTS', str(DEFAULT_MAX_CONCURRENT_REQUESTS))
            if max_concurrent_requests is None else max_concurrent_requests,
            'WIREUP_MAX_CONCURRENT_REQUESTS')
        self.max_concurrent_requests_per_user = _positive_int(
            os.getenv('WIREUP_MAX_CONCURRENT_REQUESTS_PER_USER', str(DEFAULT_MAX_CONCURRENT_REQUESTS_PER_USER))
            if max_concurrent_requests_per_user is None else max_concurrent_requests_per_user,
            'WIREUP_MAX_CONCURRENT_REQUESTS_PER_USER')
        health = os.getenv('WIREUP_PUBLIC_HEALTH', 'true') if public_health is None else public_health
        if isinstance(health, str):
            if health.lower() not in ('true', 'false'):
                raise ValueError('WIREUP_PUBLIC_HEALTH must be true or false.')
            health = health.lower() == 'true'
        self.public_health = bool(health)
        self.body_timeout_seconds = _positive_int(
            os.getenv('WIREUP_BODY_TIMEOUT_SECONDS', '30') if body_timeout_seconds is None else body_timeout_seconds,
            'WIREUP_BODY_TIMEOUT_SECONDS')
        self._active = 0
        self._active_by_tenant = {}
        self._lock = threading.Lock()

    def public_status(self):
        return {'production': self.production, 'authentication_required': self._token is not None}

    def _expensive(self, path):
        return (path == '/api/chat' or path.startswith('/api/chat/')
                or (path.startswith('/api/agent/') and path.endswith('/messages'))
                or path in ('/api/compile', '/api/compiler')
                or path.startswith('/api/compiler/')
                or re.fullmatch(r'/api/hardware/project/[^/]+/command/?', path) is not None
                or re.fullmatch(r'/api/software/projects/[^/]+/(?:exec|server|verify|proxy|telemetry)/?', path) is not None
                or (path.startswith('/api/') and path.rstrip('/').endswith('/compile')))

    def _tenant_key(self, headers):
        """Return the validated JWT subject for fair per-user admission."""
        if not _JWT_AVAILABLE:
            return None
        values = headers.get(b'authorization', [])
        candidate = ''
        if len(values) == 1:
            parts = values[0].split(b' ')
            if len(parts) == 2 and parts[0].lower() == b'bearer':
                try:
                    bearer = parts[1].decode('ascii')
                except UnicodeDecodeError:
                    bearer = ''
                shared = {value for value in (
                    (os.getenv('WIREUP_ACCESS_TOKEN') or '').strip(),
                    (os.getenv('WIREUP_MCP_TOKEN') or '').strip(),
                ) if value}
                if bearer and bearer not in shared:
                    candidate = bearer
        if not candidate:
            user_tokens = headers.get(b'x-user-token', [])
            if len(user_tokens) == 1:
                try:
                    candidate = user_tokens[0].decode('ascii')
                except UnicodeDecodeError:
                    return None
        if not candidate:
            candidate = _cookie_value(headers, SESSION_COOKIE)
        return _jwt_subject(candidate, allow_ephemeral_dev=not self.production)

    def _headers(self, headers, no_store):
        replacements = {
            b'x-content-type-options': b'nosniff',
            b'x-frame-options': b'DENY',
            b'referrer-policy': b'no-referrer',
        }
        if no_store:
            replacements[b'cache-control'] = b'no-store'
            replacements[b'pragma'] = b'no-cache'
            replacements[b'expires'] = b'0'
        return [(key, value) for key, value in headers if key.lower() not in replacements] + list(replacements.items())

    async def _response(self, scope, send, status, detail, extra=()):
        if scope['type'] == 'websocket':
            await send({'type': 'websocket.close', 'code': 4401 if status == 401 else 4403})
            return
        body = json.dumps(detail if isinstance(detail, dict) else {'detail': detail}).encode('utf-8')
        headers = self._headers([(b'content-type', b'application/json'),
                                 (b'content-length', str(len(body)).encode()), *extra], True)
        await send({'type': 'http.response.start', 'status': status, 'headers': headers})
        await send({'type': 'http.response.body', 'body': b'' if scope.get('method') == 'HEAD' else body})

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            await self.app(scope, receive, send)
            return
        # CORS preflight requests carry no credentials and must reach the CORS
        # middleware unmodified; guarding them here breaks cross-origin calls.
        if scope['type'] == 'http' and scope.get('method') == 'OPTIONS':
            await self.app(scope, receive, send)
            return
        path = scope.get('path', '')
        api = path == '/api' or path.startswith('/api/')
        protected = api or path in DOC_PATHS or path.startswith('/docs/') or path.startswith('/redoc/')
        headers = {}
        for key, value in scope.get('headers', []):
            headers.setdefault(key.lower(), []).append(value)
        origin_values = headers.get(b'origin', [])
        trusted_origin = False
        if protected and origin_values:
            origin = _origin(origin_values[0].decode('latin-1')) if len(origin_values) == 1 else None
            trusted_origin = origin is not None and (origin in self.allowed_origins or _loopback_origin(origin))
            if not trusted_origin:
                await self._response(scope, send, 403, 'Origin is not allowed.')
                return
        # Only a real upgrade attempt on the runtime path is exempt; HTTP requests to
        # the same URL (and every other WebSocket) still need the bearer token.
        runtime_socket = (scope['type'] == 'websocket' and self._token is not None
                          and RUNTIME_SOCKET_PATH.fullmatch(path) is not None)
        safe_health = (scope['type'] == 'http' and path == '/api/health'
                       and scope.get('method') in ('GET', 'HEAD') and self.production and self.public_health)
        safe_auth = (
            path in ('/api/auth/login', '/api/auth/request-access', '/api/auth/logout')
            and scope.get('method') == 'POST'
        )
        # The Bedrock debug page is a static, data-free HTML shell (its JS calls
        # the authenticated JSON endpoint with the operator's JWT). It must be
        # reachable by plain browser navigation, which carries no Authorization
        # header — otherwise "go look at /api/agent/bedrock/debug" 401s in
        # production exactly when it is needed. GET only, no data returned.
        safe_debug_page = (scope['type'] == 'http' and path == '/api/agent/bedrock/debug'
                           and scope.get('method') in ('GET', 'HEAD'))
        safe_hosted_app = (
            scope['type'] == 'http'
            and (
                (scope.get('method') in ('GET', 'HEAD') and PUBLIC_HOSTED_APP_PATH.fullmatch(path) is not None)
                or (scope.get('method') in ('GET', 'HEAD', 'POST') and PUBLIC_HOSTED_APP_RUNTIME_PATH.fullmatch(path) is not None)
            )
        )
        mcp_path = path == '/api/mcp' or path.startswith('/api/mcp/')
        authenticated = False
        if (protected and self._token is not None and not safe_health and not safe_auth
                and not safe_hosted_app and not runtime_socket and not safe_debug_page):
            authorization = headers.get(b'authorization', [])
            if len(authorization) == 1:
                parts = authorization[0].split(b' ')
                if len(parts) == 2 and parts[0].lower() == b'bearer':
                    mcp_token = os.getenv('WIREUP_MCP_TOKEN', '').strip().encode('ascii') if mcp_path else b''
                    if hmac.compare_digest(parts[1], self._token):
                        authenticated = True
                    elif mcp_token and hmac.compare_digest(parts[1], mcp_token):
                        authenticated = True
                    elif _JWT_AVAILABLE:
                        try:
                            from backend.wireup.core.auth import get_jwt_algorithm, get_jwt_secret
                            secret = get_jwt_secret(allow_ephemeral_dev=not self.production, required=False)
                            if secret:
                                _jwt.decode(parts[1].decode('ascii'), secret, algorithms=[get_jwt_algorithm()])
                                authenticated = True
                        except Exception:
                            authenticated = False
            if not authenticated:
                # Browser sessions arrive as an HttpOnly cookie; the user never
                # sees or handles a bearer token.
                authenticated = _jwt_subject(
                    _cookie_value(headers, SESSION_COOKIE), allow_ephemeral_dev=not self.production
                ) is not None
            if not authenticated:
                await self._response(scope, send, 401, 'Bearer authentication required.',
                                     ((b'www-authenticate', b'Bearer'),))
                return
        if safe_health:
            await self._response(scope, send, 200, {'status': 'ok', 'security': self.public_status()})
            return
        child_scope = dict(scope)
        # Only this trusted ingress writes the marker; headers cannot supply it.
        child_scope['wireup.security'] = {
            **self.public_status(), 'authenticated': authenticated,
            'trusted_origin': trusted_origin, 'origin_present': bool(origin_values),
            'runtime_socket': runtime_socket,
        }

        async def secure_send(message):
            if message['type'] in ('http.response.start', 'websocket.accept'):
                message = {**message, 'headers': self._headers(message.get('headers', []), protected)}
            await send(message)

        if scope['type'] == 'websocket':
            await self.app(child_scope, receive, secure_send)
            return
        expensive = self._expensive(path)
        tenant_key = self._tenant_key(headers) if expensive else None
        admitted = True
        if expensive:
            with self._lock:
                tenant_active = self._active_by_tenant.get(tenant_key, 0) if tenant_key else 0
                admitted = (
                    self._active < self.max_concurrent_requests
                    and (tenant_key is None or tenant_active < self.max_concurrent_requests_per_user)
                )
                if admitted:
                    self._active += 1
                    if tenant_key:
                        self._active_by_tenant[tenant_key] = tenant_active + 1
            if not admitted:
                await self._response(scope, send, 429, 'Request concurrency limit reached.', ((b'retry-after', b'1'),))
                return
        try:
            lengths = headers.get(b'content-length', [])
            if lengths:
                if (len(lengths) != 1 or not re.fullmatch(rb'[0-9]+', lengths[0])
                        or b'transfer-encoding' in headers or len(lengths[0]) > 20):
                    await self._response(scope, send, 400, 'Invalid request framing.')
                    return
                if int(lengths[0]) > self.max_body_bytes:
                    await self._response(scope, send, 413, 'Request body exceeds the size limit.')
                    return
            body = bytearray()
            try:
                async with asyncio.timeout(self.body_timeout_seconds):
                    while True:
                        message = await receive()
                        if message['type'] == 'http.disconnect':
                            return
                        if message['type'] != 'http.request':
                            continue
                        chunk = message.get('body', b'')
                        if len(body) + len(chunk) > self.max_body_bytes:
                            await self._response(scope, send, 413, 'Request body exceeds the size limit.')
                            return
                        body.extend(chunk)
                        if not message.get('more_body', False):
                            break
            except TimeoutError:
                await self._response(scope, send, 408, 'Request body timed out.')
                return
            if lengths and int(lengths[0]) != len(body):
                await self._response(scope, send, 400, 'Invalid request framing.')
                return
            replayed = False

            async def replay_receive():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {'type': 'http.request', 'body': bytes(body), 'more_body': False}
                return await receive()

            await self.app(child_scope, replay_receive, secure_send)
        finally:
            if expensive:
                with self._lock:
                    self._active -= 1
                    if tenant_key:
                        remaining = self._active_by_tenant.get(tenant_key, 1) - 1
                        if remaining > 0:
                            self._active_by_tenant[tenant_key] = remaining
                        else:
                            self._active_by_tenant.pop(tenant_key, None)
