from types import SimpleNamespace

from app.services import config_hides, config_orders


def test_outbound_hide_applies_to_raw_links_and_workspace(monkeypatch):
    monkeypatch.setattr(config_hides, "_pull_shared_visibility", lambda: None)
    monkeypatch.setattr(config_hides, "_hidden", set())
    monkeypatch.setattr(config_hides, "_loaded", False)
    monkeypatch.setattr(config_hides, "_revision", "0")
    link = "vless://account@example.com:443?sni=example.net#Edge%20One"
    samples = {}
    config_orders._ingest_link(samples, link, distinct_remark=True)
    [(host, port, match)] = samples
    config_hides.apply_cache([SimpleNamespace(host=host, port=port, match_host=match)])
    assert config_hides.is_hidden(link)
    assert config_hides.is_endpoint_hidden(host, port, match)
    assert not config_hides.is_hidden(link.replace("Edge%20One", "Edge%20Two"))
