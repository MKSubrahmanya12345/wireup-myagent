from backend.wireup.core.upstream_errors import is_cloudflare_challenge, upstream_http_error


def test_detects_cloudflare_browser_challenge_without_echoing_html():
    headers = {"server": "cloudflare", "cf-ray": "abc123"}
    body = "<!doctype html><title>Just a moment...</title><div>cf-chl-xyz</div>"

    assert is_cloudflare_challenge(429, headers, body)
    message = upstream_http_error("Agent box event stream", 429, headers, body)
    assert "Cloudflare browser challenge" in message
    assert "abc123" in message
    assert "Just a moment" not in message


def test_ordinary_rate_limit_is_not_misreported_as_cloudflare():
    assert not is_cloudflare_challenge(429, {"server": "wireup"}, '{"detail":"busy"}')
    assert upstream_http_error("Firmware compiler", 429, {}, b"") == (
        "Firmware compiler rate-limited this server request (HTTP 429); wait briefly before retrying."
    )


def test_detects_cloudflare_mitigated_challenge_without_body_markers():
    assert is_cloudflare_challenge(403, {"cf-mitigated": "challenge"}, b"")
    assert is_cloudflare_challenge(200, {"cf-mitigated": "challenge"}, b"")


def test_render_edge_html_502_is_summarized_as_a_cold_start_or_crash():
    headers = {"server": "render", "content-type": "text/html; charset=utf-8"}
    body = (
        b'<!DOCTYPE html><html><head><title>502</title>'
        b'<style>@font-face { font-family: "Roobert"; src: url("data:font/woff2;base64,AAAA"); }</style>'
        b"</head><body>Application failed to respond</body></html>"
    )

    message = upstream_http_error("Firmware compiler", 502, headers, body)

    assert "Firmware compiler returned HTTP 502" in message
    assert "cold-starting" in message
    assert "logs" in message
    assert "<!DOCTYPE" not in message
    assert "@font-face" not in message
    assert "Application failed to respond" not in message


def test_json_application_errors_are_still_echoed_verbatim():
    message = upstream_http_error(
        "Software runner", 422, {"content-type": "application/json"}, b'{"detail":"missing index.html"}'
    )
    assert message == 'Software runner returned HTTP 422: {"detail":"missing index.html"}'


def test_html_bodies_without_a_content_type_are_still_recognized():
    message = upstream_http_error("Agent box", 503, {}, b"<html><body>bad gateway</body></html>")
    assert "returned HTTP 503" in message
    assert "<html>" not in message
