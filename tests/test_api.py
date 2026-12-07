from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.database import Base, create_db_engine
from app.exchange.paper import PaperExchangeClient
from app.main import create_app


@pytest.fixture
def client(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'api_test.db'}"
    eng = create_db_engine(db_url)
    Base.metadata.create_all(bind=eng)
    sf = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    paper = PaperExchangeClient(initial_balance=5000.0, fetch_live_prices=False)
    paper.set_price_override("HYPE", 25.0)
    app = create_app(session_factory=sf, exchange_client=paper, start_engine=True, fetch_live_prices=False)
    with TestClient(app) as tc:
        yield tc


def test_auth_gate_and_login_flow(client: TestClient):
    # Homepage HTML loads directly into public read-only view
    r = client.get("/")
    assert r.status_code == 200
    assert "HYPE·TRADE" in r.text

    # Public read-only endpoints are accessible WITHOUT login
    assert client.get("/api/auth/me").json()["authenticated"] is False
    assert client.get("/api/dashboard/summary").status_code == 200
    assert client.get("/api/dashboard/equity-curve").status_code == 200
    assert client.get("/api/coins").status_code == 200
    assert client.get("/api/strategies").status_code == 200
    assert client.get("/api/orders").status_code == 200
    assert client.get("/api/cycles").status_code == 200
    assert client.get("/api/logs").status_code == 200

    # All write / control / sensitive settings endpoints MUST reject unauthenticated guests with 401
    assert client.get("/api/settings").status_code == 401
    assert client.patch("/api/settings", json={"trading_mode": "TESTNET"}).status_code == 401
    assert client.post("/api/strategies", json={"name": "", "symbol": "HYPE", "initial_margin": 100, "leverage": 5}).status_code == 401
    assert client.post("/api/strategies/1/start").status_code == 401
    assert client.post("/api/strategies/1/pause").status_code == 401
    assert client.post("/api/strategies/1/close").status_code == 401
    assert client.post("/api/strategies/1/roll").status_code == 401
    assert client.delete("/api/strategies/1").status_code == 401
    assert client.post("/api/orders/0xabc/cancel").status_code == 401
    assert client.post("/api/settings/paper/price-override", json={"symbol": "HYPE", "price": 30.0}).status_code == 401
    assert client.post("/api/emergency-stop").status_code == 401

    # Wrong password rejected
    bad = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert bad.status_code == 401

    # Correct default login succeeds and unlocks settings & controls
    ok = client.post("/api/auth/login", json={"username": "admin", "password": "hype123456"})
    assert ok.status_code == 200
    assert client.get("/api/auth/me").json()["authenticated"] is True
    assert client.get("/api/settings").status_code == 200

    # Change password works
    ch = client.post(
        "/api/auth/change-password",
        json={"current_password": "hype123456", "new_username": "trader", "new_password": "newsecret999"},
    )
    assert ch.status_code == 200
    assert ch.json()["username"] == "trader"

    # Logout returns to guest read-only mode (summary=200, settings=401)
    client.post("/api/auth/logout")
    assert client.get("/api/dashboard/summary").status_code == 200
    assert client.get("/api/settings").status_code == 401

    # Re-login with new credentials succeeds
    relog = client.post("/api/auth/login", json={"username": "trader", "password": "newsecret999"})
    assert relog.status_code == 200
    assert client.get("/api/settings").status_code == 200


def test_full_api_lifecycle_and_wallet_settings(client: TestClient):
    # Login first
    assert client.post("/api/auth/login", json={"username": "admin", "password": "hype123456"}).status_code == 200

    # Dashboard summary & coins
    summary = client.get("/api/dashboard/summary").json()
    assert summary["trading_mode"] == "PAPER"
    assert summary["account_equity"] == pytest.approx(5000.0)

    coins = client.get("/api/coins").json()
    assert any(c["symbol"] == "HYPE" for c in coins)

    # Save encrypted API wallet via Settings UI (never echoes plaintext back)
    fake_priv = "0x1111111111111111111111111111111111111111111111111111111111111111"
    upd = client.patch(
        "/api/settings",
        json={
            "testnet_account_address": "0x2222222222222222222222222222222222222222",
            "testnet_api_secret_key": fake_priv,
            "poll_interval_ms": 200,
        },
    )
    assert upd.status_code == 200
    s_data = upd.json()
    assert s_data["testnet_api_configured"] is True
    assert fake_priv not in str(s_data)
    assert s_data["testnet_api_masked"].startswith("0x1111")
    assert s_data["poll_interval_ms"] == 200

    # Clear secret works
    clr = client.patch("/api/settings", json={"clear_testnet_secret": True})
    assert clr.status_code == 200
    assert clr.json()["testnet_api_configured"] is False

    # Preview calculator
    prev = client.post(
        "/api/strategies/preview",
        json={
            "symbol": "HYPE",
            "side": "LONG",
            "initial_margin": 100,
            "leverage": 5,
            "roll_mode": "CLOSE_REOPEN",
            "trigger_type": "NET_ROE_PCT",
            "trigger_pct": 10,
            "order_type": "MARKET",
            "stop_loss_type": "ROE_PCT",
            "stop_loss_pct": 10,
            "reference_price": 25.0,
        },
    )
    assert prev.status_code == 200
    assert len(prev.json()["rounds"]) == 10

    # Create strategy with empty name -> auto-named as "<SYMBOL> <LEVERAGE>x <INITIAL_MARGIN>U"
    created = client.post(
        "/api/strategies",
        json={
            "name": "",
            "symbol": "HYPE",
            "side": "LONG",
            "margin_mode": "ISOLATED",
            "leverage": 5,
            "initial_margin": 100.0,
            "roll_mode": "CLOSE_REOPEN",
            "trigger_type": "PRICE_PCT",
            "trigger_pct": 2.0,
            "order_type": "MARKET",
            "stop_loss_type": "ROE_PCT",
            "stop_loss_pct": 10.0,
            "auto_start": True,
        },
    )
    assert created.status_code == 200
    st = created.json()
    assert st["name"] == "HYPE 5x 100U"
    sid = st["id"]
    assert st["status"] == "HOLDING"

    # Push simulated price +2.5% via API -> triggers roll!
    ov = client.post("/api/settings/paper/price-override", json={"symbol": "HYPE", "price": 25.65})
    assert ov.status_code == 200

    st_after = client.get(f"/api/strategies/{sid}").json()
    assert st_after["current_roll_count"] == 1
    assert st_after["current_margin"] > 109.0

    # Check cycles & orders & environment-scoped logs
    cycles = client.get(f"/api/strategies/{sid}/cycles").json()
    assert len(cycles) >= 2
    orders = client.get("/api/orders").json()
    assert len(orders) >= 3
    logs = client.get("/api/logs").json()
    assert len(logs) >= 3
    assert all(l["trading_mode"] == "PAPER" for l in logs)

    # Manual close & delete
    closed = client.post(f"/api/strategies/{sid}/close")
    assert closed.status_code == 200
    assert closed.json()["status"] == "STOPPED"

    deleted = client.delete(f"/api/strategies/{sid}")
    assert deleted.status_code == 200


def test_security_hardening_and_guest_multimode_viewing(client: TestClient):
    # 1. /docs and /openapi.json are disabled by default
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404

    # 2. Unauthenticated guest does NOT see default_password_warning
    me_guest = client.get("/api/auth/me").json()
    assert me_guest["authenticated"] is False
    assert me_guest["default_password_warning"] is False

    # 3. Guest can freely switch read-only viewing across PAPER / TESTNET / MAINNET
    #    WITHOUT mutating the server's active trading mode!
    for m in ("PAPER", "TESTNET", "MAINNET"):
        s = client.get(f"/api/dashboard/summary?mode={m}")
        assert s.status_code == 200
        s_json = s.json()
        assert s_json["trading_mode"] == m
        assert s_json["active_engine_mode"] == "PAPER"
        assert s_json["is_viewing_active_mode"] is (m == "PAPER")
        assert client.get(f"/api/dashboard/equity-curve?mode={m}").status_code == 200
        assert client.get(f"/api/strategies?mode={m}").status_code == 200
        assert client.get(f"/api/orders?mode={m}").status_code == 200
        assert client.get(f"/api/cycles?mode={m}").status_code == 200
        assert client.get(f"/api/logs?mode={m}").status_code == 200

    # Invalid mode rejected cleanly
    assert client.get("/api/dashboard/summary?mode=INVALID").status_code == 400
    # Guest still cannot mutate server mode
    assert client.patch("/api/settings", json={"trading_mode": "MAINNET"}).status_code == 401

    # 4. Logged-in admin sees default_password_warning when still using hype123456
    login_res = client.post("/api/auth/login", json={"username": "admin", "password": "hype123456"})
    assert login_res.status_code == 200
    assert login_res.json()["default_password_warning"] is True
    old_cookie = client.cookies.get("hype_session")
    assert old_cookie

    # 5. Webhook SSRF protection rejects loopback & cloud metadata URLs
    assert client.patch("/api/settings", json={"webhook_url": "http://127.0.0.1:8000/internal"}).status_code == 400
    assert client.patch("/api/settings", json={"webhook_url": "http://169.254.169.254/latest/meta-data/"}).status_code == 400
    assert client.patch("/api/settings", json={"webhook_url": "http://localhost:9000/hook"}).status_code == 400
    assert client.patch("/api/settings", json={"webhook_url": "ftp://example.com/hook"}).status_code == 400

    # 6. Changing password immediately revokes old stolen session cookie (token_version bump)
    ch = client.post(
        "/api/auth/change-password",
        json={"current_password": "hype123456", "new_username": "admin", "new_password": "StrongPassword!2026"},
    )
    assert ch.status_code == 200
    assert ch.json()["default_password_warning"] is False
    new_cookie = client.cookies.get("hype_session")
    assert new_cookie and new_cookie != old_cookie

    # Replay old cookie -> MUST be rejected with 401!
    client.cookies.set("hype_session", old_cookie)
    assert client.get("/api/settings").status_code == 401

    # New cookie works
    client.cookies.set("hype_session", new_cookie)
    assert client.get("/api/settings").status_code == 200

    # 7. Logout revokes token server-side so replaying cookie fails with 401
    assert client.post("/api/auth/logout").status_code == 200
    client.cookies.set("hype_session", new_cookie)
    assert client.get("/api/settings").status_code == 401


def test_engine_manager_initializes_three_independent_modes(tmp_path):
    """EngineManager instantiates PAPER, TESTNET, and MAINNET as 3 independent concurrent engines."""
    from app.engine.manager import EngineManager

    db_url = f"sqlite:///{tmp_path / 'multi_engine.db'}"
    eng = create_db_engine(db_url)
    Base.metadata.create_all(bind=eng)
    sf = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)

    mgr = EngineManager(session_factory=sf, exchange_client=None, fetch_live_prices=False)
    assert set(mgr.engines.keys()) == {"PAPER", "TESTNET", "MAINNET"}
    assert mgr.get_engine("PAPER").trading_mode == "PAPER"
    assert mgr.get_engine("TESTNET").trading_mode == "TESTNET"
    assert mgr.get_engine("MAINNET").trading_mode == "MAINNET"
    assert mgr.get_engine("PAPER") is not mgr.get_engine("MAINNET")
    assert mgr.get_engine("TESTNET") is not mgr.get_engine("MAINNET")
