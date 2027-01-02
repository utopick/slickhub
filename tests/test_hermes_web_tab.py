"""Static checks for Hermes Web iframe safety and navigation wiring."""
from pathlib import Path


def test_hermes_tab_has_configurable_frame_and_fallback() -> None:
    html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="page-hermes-web"' in html
    assert 'id="hermesWebFrame"' in html
    assert 'id="hermesWebOpen"' in html
    assert 'src="/static/hermes-web.js"' in html
    helper = (Path(__file__).resolve().parents[1] / 'static/hermes-web.js').read_text(encoding='utf-8')
    assert 'CSP or X-Frame-Options' in helper
    assert "location.protocol === 'https:'" in html


if __name__ == "__main__":
    test_hermes_tab_has_configurable_frame_and_fallback()
    print("ok  test_hermes_tab_has_configurable_frame_and_fallback")
