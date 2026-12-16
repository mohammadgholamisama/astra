from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from app.api import subscription
from app.core.database import get_db


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(subscription.router)
    app.dependency_overrides[get_db] = lambda: None
    monkeypatch.setattr(
        subscription,
        "_subscription_feed",
        AsyncMock(return_value=PlainTextResponse("dmxlc3M6Ly90ZXN0")),
    )
    monkeypatch.setattr(subscription, "load_user_by_token", AsyncMock(return_value=None))
    return TestClient(app, follow_redirects=False)


BROWSER = {
    "User-Agent": "Mozilla/5.0 AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
    "Accept": "text/html",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
}


@pytest.mark.parametrize("suffix", ["", "/info"])
@pytest.mark.parametrize("headers", [
    {"User-Agent": "v2rayNG/1.9.5", "Accept": "*/*"},
    {**BROWSER, "User-Agent": BROWSER["User-Agent"] + " v2Plus/1.0"},
    {**BROWSER, "User-Agent": "Mozilla/5.0 (Linux; Android 14; wv) Chrome/131.0"},
    {"User-Agent": "okhttp/4.12", "Accept": "text/html"},
])
def test_both_urls_serve_the_same_feed_without_redirect(client, suffix, headers):
    response = client.get("/sub/test-token" + suffix, headers=headers)
    assert response.status_code == 200
    assert response.text == "dmxlc3M6Ly90ZXN0"


def test_browser_can_open_the_info_page_and_force_raw_feed(client):
    response = client.get("/sub/test-token", headers=BROWSER)
    assert response.status_code == 302
    assert response.headers["location"] == "/sub/test-token/info"

    response = client.get("/sub/test-token/info", headers=BROWSER)
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")

    for path in ("/sub/test-token", "/sub/test-token/info"):
        response = client.get(path + "?raw=1", headers=BROWSER)
        assert response.status_code == 200
        assert response.text == "dmxlc3M6Ly90ZXN0"
