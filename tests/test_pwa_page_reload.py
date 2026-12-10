"""Installed PWA page-reload affordance in the shared topbar."""

from pathlib import Path


def test_base_template_has_pwa_page_reload_control() -> None:
    root = Path(__file__).resolve().parents[1]
    base = (root / "templates" / "base.html").read_text(encoding="utf-8")
    manifest = (root / "static" / "manifest.webmanifest").read_text(encoding="utf-8")

    assert 'id="page-reload-btn"' in base
    assert "page-reload-btn" in base
    assert "window.location.reload()" in base
    assert "display-mode: standalone" in base
    assert '"display": "standalone"' in manifest
    # Keep network-first SW; page reload must not depend on a cached shell.
    sw = (root / "static" / "sw.js").read_text(encoding="utf-8")
    assert "Network-first" in sw or "network-first" in sw.lower()
