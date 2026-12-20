"""AO-98: the office's own Claude token from the setup API: saved in <data>/secrets, removed, never returned."""

from __future__ import annotations

from mimions.security.redact import Redactor
from mimions.services.claude_login import ClaudeLogin

from .test_web import HEADERS, client, login  # noqa: F401  (fixture re-export)

TOKEN = "sk-ant-oat01-Gm7xQ2tLr9VbN4kWp8sEz3HdYc6FjA1uT5oKi0"


def test_ac10_setup_tra_trang_thai_da_nhap_khong_tra_token(client, tmp_path):  # noqa: F811
    login(client)
    client.post("/api/setup/claude-token", json={"token": TOKEN}, headers=HEADERS)

    response = client.get("/api/setup")

    assert response.json()["connections"]["claude_token"] == {"configured": True}
    assert TOKEN not in response.text


def test_ac10_luu_token_response_khong_chua_token(client, tmp_path):  # noqa: F811
    login(client)

    response = client.post("/api/setup/claude-token", json={"token": TOKEN}, headers=HEADERS)

    assert response.json() == {"ok": True, "configured": True}
    assert TOKEN not in response.text


def test_ac10_luu_token_ghi_file_trong_secrets(client, tmp_path):  # noqa: F811
    login(client)

    client.post("/api/setup/claude-token", json={"token": f"  {TOKEN}\n"}, headers=HEADERS)

    assert (tmp_path / "home" / "secrets" / "claude_oauth_token").read_text(encoding="utf-8") == TOKEN


def test_ac9_chua_nhap_token_setup_tra_chua_nhap(client):  # noqa: F811
    login(client)

    setup = client.get("/api/setup").json()

    assert setup["connections"]["claude_token"] == {"configured": False}


def test_ac9_luu_token_rong_tra_422_va_khong_tao_file(client, tmp_path):  # noqa: F811
    login(client)

    response = client.post("/api/setup/claude-token", json={"token": "   "}, headers=HEADERS)

    assert response.status_code == 422
    assert not (tmp_path / "home" / "secrets" / "claude_oauth_token").exists()


def test_ac11_xoa_token_xoa_file_va_run_sau_khong_co_env_dang_nhap(client, tmp_path):  # noqa: F811
    login(client)
    client.post("/api/setup/claude-token", json={"token": TOKEN}, headers=HEADERS)

    response = client.post("/api/setup/claude-token/off", headers=HEADERS)

    assert response.json() == {"ok": True, "configured": False}
    assert not (tmp_path / "home" / "secrets" / "claude_oauth_token").exists()
    assert ClaudeLogin(tmp_path / "home", Redactor()).env() == {}


def test_ac11_xoa_khi_chua_co_token_tra_200(client):  # noqa: F811
    login(client)

    response = client.post("/api/setup/claude-token/off", headers=HEADERS)

    assert response.status_code == 200
    assert client.get("/api/setup").json()["connections"]["claude_token"] == {"configured": False}
