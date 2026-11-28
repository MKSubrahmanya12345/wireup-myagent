import asyncio
from types import SimpleNamespace

import httpx

import backend.wireup.admin.admin_routes as admin_routes


def _configure_three_services(monkeypatch):
    monkeypatch.setenv("OPENCODE_BASE_URL", "https://agent.example.onrender.com")
    monkeypatch.setenv("RELAY_URL", "https://agent.example.onrender.com")
    monkeypatch.setenv("REMOTE_COMPILE_URL", "https://compiler.example.onrender.com")
    monkeypatch.setenv("SOFTWARE_BOX_URL", "https://software.example.onrender.com")
    monkeypatch.delenv("REMOTE_SIMULATION_URL", raising=False)
    monkeypatch.delenv("RENDER_WAKE_URLS", raising=False)


def test_wake_probes_are_serial_and_cloudflare_responses_are_explained(monkeypatch):
    _configure_three_services(monkeypatch)

    seen = []
    concurrency = {"active": 0, "max": 0}

    class MockClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, *, headers, timeout=None):
            concurrency["active"] += 1
            concurrency["max"] = max(concurrency["max"], concurrency["active"])
            seen.append((url, headers))
            await asyncio.sleep(0)
            concurrency["active"] -= 1
            return httpx.Response(
                429,
                text="<!doctype html><title>Just a moment...</title><div>cf-chl</div>",
                headers={"server": "cloudflare", "cf-ray": "wake-ray"},
            )

    monkeypatch.setattr(
        admin_routes.httpx, "AsyncClient", lambda **_kwargs: MockClient()
    )
    result = asyncio.run(admin_routes.wake_render_services(admin=SimpleNamespace()))

    assert result["total"] == 3  # duplicate agent/relay origin is probed once
    assert result["awake"] == 0
    assert concurrency["max"] == 1
    assert all(headers["accept"] == "application/json" for _, headers in seen)
    assert all(
        "Cloudflare browser challenge" in item["message"] for item in result["services"]
    )
    assert all("wake-ray" in item["message"] for item in result["services"])
    assert all("Just a moment" not in item["message"] for item in result["services"])
    # A challenge is an operator fix, not a cold start: never re-probe it.
    assert all(item["attempts"] == 1 for item in result["services"])


def test_wake_outlasts_a_render_cold_start_502(monkeypatch):
    """Free instances answer the edge with 502 HTML while booting; keep probing."""
    _configure_three_services(monkeypatch)
    monkeypatch.setenv("RENDER_WAKE_DELAYS", "0,0,0,0")

    cold = {"https://agent.example.onrender.com/health": 2,
            "https://compiler.example.onrender.com/health": 3}

    class MockClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, *, headers, timeout=None):
            remaining = cold.get(url, 0)
            if remaining:
                cold[url] = remaining - 1
                return httpx.Response(
                    502,
                    text='<!DOCTYPE html><html><head><title>502</title></head></html>',
                    headers={"content-type": "text/html", "server": "render"},
                )
            return httpx.Response(200, json={"status": "ok"}, headers={"content-type": "application/json"})

    monkeypatch.setattr(admin_routes.httpx, "AsyncClient", lambda **_kwargs: MockClient())
    result = asyncio.run(admin_routes.wake_render_services(admin=SimpleNamespace()))

    assert result["total"] == 3
    assert result["awake"] == 3
    by_service = {item["service"]: item for item in result["services"]}
    assert by_service["Agent box / relay"]["attempts"] == 3
    assert by_service["Firmware compiler"]["attempts"] == 4
    assert by_service["Software runner"]["attempts"] == 1
    assert all(item["message"] == "Healthy" for item in result["services"])


def test_wake_reports_an_actionable_diagnosis_when_a_service_never_recovers(monkeypatch):
    _configure_three_services(monkeypatch)
    monkeypatch.setenv("RENDER_WAKE_DELAYS", "0,0")

    class MockClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, *, headers, timeout=None):
            return httpx.Response(
                502,
                text='<!DOCTYPE html><html><head><title>502</title></head><body>'
                     '<style>@font-face{src:url("data:font/woff2;base64,AAA")}</style></body></html>',
                headers={"content-type": "text/html", "server": "render"},
            )

    monkeypatch.setattr(admin_routes.httpx, "AsyncClient", lambda **_kwargs: MockClient())
    result = asyncio.run(admin_routes.wake_render_services(admin=SimpleNamespace()))

    assert result["awake"] == 0
    for item in result["services"]:
        assert item["attempts"] == 3
        assert item["status"] == 502
        assert "returned HTTP 502" in item["message"]
        assert "cold-starting" in item["message"]
        assert "logs" in item["message"]
        # The host's branded HTML page must never leak into the banner.
        assert "<!DOCTYPE" not in item["message"]
        assert "@font-face" not in item["message"]
        assert "Still failing after 3 probes" in item["message"]


def test_wake_skips_remaining_services_once_the_budget_is_spent(monkeypatch):
    _configure_three_services(monkeypatch)
    monkeypatch.setattr(admin_routes, "_wake_budget", lambda: 0.0)

    calls = []

    class MockClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, *, headers, timeout=None):
            calls.append(url)
            return httpx.Response(200, json={"status": "ok"})

    monkeypatch.setattr(admin_routes.httpx, "AsyncClient", lambda **_kwargs: MockClient())
    result = asyncio.run(admin_routes.wake_render_services(admin=SimpleNamespace()))

    assert calls == []  # never hammer a spent budget
    assert result["total"] == 3
    assert result["awake"] == 0
    assert all(item["attempts"] == 0 for item in result["services"])
    assert all("wake budget" in item["message"] for item in result["services"])
