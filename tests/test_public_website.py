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


@pytest.mark.parametrize("html", ["<script/>", "<svg onload='alert(1)'>", "<a href='&#106;avascript:alert(1)'>"])
def test_public_template_rejects_active_fragments(html):
    with pytest.raises(ValueError, match="active HTML"):
        public_website._FragmentCheck().feed(html)
