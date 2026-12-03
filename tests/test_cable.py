"""网线测试（TDR 仿真）与重置语义测试（FastAPI TestClient）。

运行：/tmp/poe-venv/bin/python -m pytest tests/test_cable.py -v
"""
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.engine import CABLE_PAIRS

VELOCITY = 1.95e8


def wait_phase(client: TestClient, expected: set[str], timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        state = client.get("/api/state").json()
        last = state["phase"]
        if last in expected:
            return state
        time.sleep(0.03)
    raise AssertionError(f"未在 {timeout}s 内到达阶段 {expected}，最后阶段={last}")


def wait_cable(client: TestClient, statuses: set[str], timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        state = client.get("/api/state").json()
        cable = state["cable"]
        last = cable["status"] if cable else None
        if last in statuses:
            return state
        time.sleep(0.03)
    raise AssertionError(f"测线未在 {timeout}s 内到达 {statuses}，最后状态={last}")


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.post("/api/reset")
        yield c
        c.post("/api/reset")


def shutdown_one(client: TestClient, port: str = "Gi1/0/3") -> dict:
    payload = {
        "budget_w": 75,
        "port_ids": [port],
        "delay_min": 0.01,
        "delay_max": 0.03,
        "restore_delay": 0.01,
    }
    r = client.post("/api/execute", json=payload)
    assert r.status_code == 200, r.text
    return wait_phase(client, {"ready_remove"})


# --------------------------------------------------------------- 闸门与参数
def test_cable_requires_off_port(client: TestClient):
    # 未断电时发起测线 -> 409 CABLE_PORT_NOT_OFF
    r = client.post("/api/cable/test", json={"port_id": "Gi1/0/3", "readback_delay": 0.01})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "CABLE_PORT_NOT_OFF"


def test_cable_unknown_port_400(client: TestClient):
    shutdown_one(client)
    r = client.post("/api/cable/test", json={"port_id": "Gi9/0/99", "readback_delay": 0.01})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "CABLE_PORT_UNKNOWN"


def test_cable_bad_params_422(client: TestClient):
    shutdown_one(client)
    r = client.post(
        "/api/cable/test",
        json={"port_id": "Gi1/0/3", "readback_delay": 99},
    )
    assert r.status_code == 422
    r = client.post(
        "/api/cable/test",
        json={"port_id": "Gi1/0/3", "scenario": "weird"},
    )
    assert r.status_code == 422


# --------------------------------------------------------------- 正常测线
def test_normal_cable_test_completes_with_report(client: TestClient):
    state = shutdown_one(client)
    length = next(p["cable_length_m"] for p in state["ports"] if p["id"] == "Gi1/0/3")

    r = client.post(
        "/api/cable/test",
        json={"port_id": "Gi1/0/3", "readback_delay": 0.01, "scenario": "normal"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "running"

    state = wait_cable(client, {"completed"})
    cable = state["cable"]
    assert cable["status"] == "completed"
    assert len(cable["pairs"]) == 4
    assert all(p["state"] == "normal" for p in cable["pairs"])
    # 正常线对：RTT = 2L/v，距离列留空
    for p in cable["pairs"]:
        assert p["distance_m"] is None
        expected_rtt = 2.0 * length / VELOCITY * 1e6
        assert p["rtt_us"] == pytest.approx(expected_rtt, rel=0.01)
    report = cable["report"]
    assert report["normal_count"] == 4
    assert report["open_count"] == 0 and report["short_count"] == 0
    assert report["faults"] == []
    # 测完后受测端口仍保持断电
    port = next(p for p in state["ports"] if p["id"] == "Gi1/0/3")
    assert port["status"] == "off"


def test_fault_distance_formula_open_and_short(client: TestClient):
    for scenario, state_text in (("open", "开路"), ("short", "短路")):
        client.post("/api/reset")
        shutdown_one(client)
        r = client.post(
            "/api/cable/test",
            json={
                "port_id": "Gi1/0/3",
                "readback_delay": 0.01,
                "scenario": scenario,
                "fault_pair": "2",
                "fault_distance_m": 24.0,
            },
        )
        assert r.status_code == 200, r.text
        state = wait_cable(client, {"completed"})
        cable = state["cable"]
        fault = next(p for p in cable["pairs"] if p["pair"] == "2")
        assert fault["state"] == scenario
        # d = v × RTT / 2
        expected_rtt = 2.0 * 24.0 / VELOCITY * 1e6
        assert fault["rtt_us"] == pytest.approx(expected_rtt, rel=0.01)
        assert fault["distance_m"] == pytest.approx(24.0, abs=0.05)
        # 其余三对正常
        others = [p for p in cable["pairs"] if p["pair"] != "2"]
        assert all(p["state"] == "normal" for p in others)
        assert state_text in cable["report"]["summary"]


def test_fault_distance_cannot_exceed_cable_length(client: TestClient):
    shutdown_one(client)
    # 线缆长度 38.5m，指定 999m 故障距离应被截断到线长
    client.post(
        "/api/cable/test",
        json={
            "port_id": "Gi1/0/3",
            "readback_delay": 0.01,
            "scenario": "open",
            "fault_pair": "1",
            "fault_distance_m": 999.0,
        },
    )
    state = wait_cable(client, {"completed"})
    fault = state["cable"]["report"]["faults"][0]
    assert fault["distance_m"] == pytest.approx(38.5, abs=0.05)


# --------------------------------------------------------------- 互斥与中止
def test_only_one_cable_test_at_a_time(client: TestClient):
    shutdown_one(client, "Gi1/0/3")
    # 再断一个端口，制造两个 off 端口（先重置再断两口）
    client.post("/api/reset")
    payload = {
        "budget_w": 75,
        "port_ids": ["Gi1/0/3", "Gi1/0/4"],
        "delay_min": 0.01,
        "delay_max": 0.03,
        "restore_delay": 0.01,
    }
    client.post("/api/execute", json=payload)
    wait_phase(client, {"ready_remove"})

    r1 = client.post(
        "/api/cable/test",
        json={"port_id": "Gi1/0/3", "readback_delay": 0.6, "scenario": "normal"},
    )
    assert r1.status_code == 200
    # 全机忙：对另一个 off 端口发起测线必须 409
    r2 = client.post(
        "/api/cable/test",
        json={"port_id": "Gi1/0/4", "readback_delay": 0.01},
    )
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "CABLE_BUSY"

    state = wait_cable(client, {"completed"})
    assert state["ports"] and all(
        p["status"] == "off"
        for p in state["ports"]
        if p["id"] in ("Gi1/0/3", "Gi1/0/4")
    )


def test_stop_cable_marks_aborted_partial_pairs(client: TestClient):
    shutdown_one(client)
    client.post(
        "/api/cable/test",
        json={"port_id": "Gi1/0/3", "readback_delay": 0.5, "scenario": "normal"},
    )
    # 立刻停测：大概率四对都没测完
    time.sleep(0.25)
    r = client.post("/api/cable/stop")
    assert r.status_code == 200
    assert r.json()["abort_requested"] is True

    state = wait_cable(client, {"aborted"}, timeout=10)
    cable = state["cable"]
    assert cable["status"] == "aborted"
    assert cable["report"] is None
    finished = [p for p in cable["pairs"] if p["state"] in ("normal", "open", "short")]
    assert len(finished) < 4
    assert cable["abort_reason"]
    # 中止后受测端口保持断电
    port = next(p for p in state["ports"] if p["id"] == "Gi1/0/3")
    assert port["status"] == "off"

    # 中止后可重新发起测线并正常完成
    r = client.post(
        "/api/cable/test",
        json={"port_id": "Gi1/0/3", "readback_delay": 0.01, "scenario": "normal"},
    )
    assert r.status_code == 200, r.text
    state = wait_cable(client, {"completed"})
    assert all(p["state"] == "normal" for p in state["cable"]["pairs"])


def test_stop_without_running_test_409(client: TestClient):
    r = client.post("/api/cable/stop")
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "NO_CABLE_RUNNING"


# --------------------------------------------------------------- 重置语义
def test_reset_during_cable_keeps_tested_port_off_until_finished(client: TestClient):
    shutdown_one(client, "Gi1/0/3")
    # 断两个端口，便于验证“其他端口照常复电、受测口等测完”
    client.post("/api/reset")
    payload = {
        "budget_w": 75,
        "port_ids": ["Gi1/0/3", "Gi1/0/4"],
        "delay_min": 0.01,
        "delay_max": 0.03,
        "restore_delay": 0.01,
    }
    client.post("/api/execute", json=payload)
    wait_phase(client, {"ready_remove"})

    client.post(
        "/api/cable/test",
        json={"port_id": "Gi1/0/3", "readback_delay": 0.4, "scenario": "normal"},
    )
    # 等第一对进入测量后再重置
    time.sleep(0.15)
    r = client.post("/api/reset")
    assert r.status_code == 200
    state = r.json()
    assert state["phase"] == "resetting"

    # 重置期间新的测线请求退回（专用错误码）
    r2 = client.post(
        "/api/cable/test",
        json={"port_id": "Gi1/0/4", "readback_delay": 0.01},
    )
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "CABLE_RESET_PENDING"

    # 重置期间新的断电演练请求同样退回
    r3 = client.post(
        "/api/execute",
        json={
            "budget_w": 75,
            "port_ids": ["Gi1/0/5"],
            "delay_min": 0.01,
            "delay_max": 0.02,
            "restore_delay": 0.01,
        },
    )
    assert r3.status_code == 409
    assert r3.json()["detail"]["code"] == "RUN_BUSY"

    # 此刻：其他端口已复电，受测端口仍断电（testing）
    state = client.get("/api/state").json()
    p3 = next(p for p in state["ports"] if p["id"] == "Gi1/0/3")
    p4 = next(p for p in state["ports"] if p["id"] == "Gi1/0/4")
    assert p3["status"] == "testing"
    assert p4["status"] == "powered"

    # 测线作业结束后：受测端口自动复电，阶段回 idle
    state = wait_phase(client, {"idle"}, timeout=10)
    assert all(p["status"] == "powered" for p in state["ports"])
    assert state["totals"]["active_load_w"] == pytest.approx(82.25, abs=0.01)
    # 最近一笔测线仍可查询（即使受测口已复电、演练已回 idle）
    latest = client.get("/api/cable/latest").json()["cable"]
    assert latest is not None and latest["port_id"] == "Gi1/0/3"
    assert latest["status"] in ("completed", "aborted")


def test_latest_cable_queryable_after_repower_and_filter(client: TestClient):
    shutdown_one(client)
    client.post(
        "/api/cable/test",
        json={
            "port_id": "Gi1/0/3",
            "readback_delay": 0.01,
            "scenario": "short",
            "fault_pair": "4",
            "fault_distance_m": 10.0,
        },
    )
    wait_cable(client, {"completed"})
    # 重置复电
    client.post("/api/reset")
    state = client.get("/api/state").json()
    assert state["phase"] == "idle"

    latest = client.get("/api/cable/latest?port_id=Gi1/0/3").json()["cable"]
    assert latest["status"] == "completed"
    assert latest["report"]["faults"][0]["pair"] == "4"
    # 别的端口查不到这笔
    empty = client.get("/api/cable/latest?port_id=Gi1/0/9").json()["cable"]
    assert empty is None


def test_cable_pairs_definition_has_four_pairs():
    assert len(CABLE_PAIRS) == 4
    assert [p["pair"] for p in CABLE_PAIRS] == ["1", "2", "3", "4"]
