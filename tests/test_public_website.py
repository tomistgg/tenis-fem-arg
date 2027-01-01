import json

import pytest

from cloudflare import public_website


def test_public_resource_parts_are_checked_before_use(monkeypatch):
    parts = ['{"player":"', 'Solana Sierra"}']
    raw = "".join(parts).encode("utf-8")
    descriptor = {
        "bytes": len(raw),
        "sha256": public_website.digest(raw),
        "parts": [{"bytes": len(part), "sha256": public_website.digest(part.encode("utf-8"))} for part in parts],
    }

    def request(path, _limit):
        return {"text": parts[int(path.rsplit("/", 1)[-1])]}

    monkeypatch.setattr(public_website, "_read_json", request)
    assert public_website._read_resource("/release/resources", "bootstrap", descriptor) == {"player": "Solana Sierra"}
    parts[1] = 'Solana Sierro"}'
    with pytest.raises(ValueError, match="Checksum or size mismatch"):
        public_website._read_resource("/release/resources", "bootstrap", descriptor)


def test_public_preview_saves_current_draws_and_schedules(tmp_path, monkeypatch):
    key = "w-itf-per-2026-003"
    feeds = {
        "/wtarg/v1/itf-draws": {"tournaments": [{"key": key, "types": ["MDS", "QS"]}]},
        "/wtarg/v1/wta-draws": {"tournaments": []},
        f"/wtarg/v1/draw-results/itf/{key}/MDS": {"matches": [], "draw": {"players": [{"name": "One"}]}},
        f"/wtarg/v1/draw-results/itf/{key}/QS": {"matches": [], "draw": {"players": [{"name": "Two"}]}},
        "/wtarg/v1/order-of-play": {},
        f"/wtarg/v1/order-of-play/{key}": {"days": [{"date": "2026-12-15"}]},
    }
    monkeypatch.setattr(public_website, "_read_json", lambda path, limit: {"snapshot": feeds[path]})
    public_website.copy_public_draws(tmp_path, {})
    for path, snapshot in feeds.items():
        saved = json.loads((tmp_path / f"data/live{path}.json").read_bytes())
        assert saved["snapshot"] == snapshot


@pytest.mark.parametrize("html", ["<script/>", "<svg onload='alert(1)'>", "<a href='&#106;avascript:alert(1)'>"])
def test_public_template_rejects_active_fragments(html):
    with pytest.raises(ValueError, match="active HTML"):
        public_website._FragmentCheck().feed(html)
