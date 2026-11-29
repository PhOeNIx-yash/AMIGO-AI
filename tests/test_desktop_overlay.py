from amigo.ui.desktop_overlay import should_show_overlay
from amigo.ui.server import app


def test_should_show_overlay_respects_focus_and_title():
    assert should_show_overlay(True, "Visual Studio Code") is False
    assert should_show_overlay(False, "Visual Studio Code") is True
    assert should_show_overlay(False, "Amigo Assistant - Google Chrome") is False
    assert should_show_overlay(False, "127.0.0.1:5000 - Amigo") is False


def test_api_ui_focus_roundtrip():
    client = app.test_client()

    res_post = client.post("/api/ui/focus", json={"focused": True})
    assert res_post.status_code == 200
    assert res_post.get_json()["focused"] is True

    res_get = client.get("/api/ui/focus")
    assert res_get.status_code == 200
    data = res_get.get_json()
    assert data["focused"] is True
    assert "native_overlay" in data

    res_blur = client.post("/api/ui/focus", json={"focused": False})
    assert res_blur.status_code == 200
    assert res_blur.get_json()["focused"] is False
