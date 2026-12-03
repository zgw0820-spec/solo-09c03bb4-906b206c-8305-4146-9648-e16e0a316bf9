#!/usr/bin/env python3
"""交付前端到端自测（仅用 Python 标准库，针对已运行的服务）。

用法：
    python scripts/selftest.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

覆盖：健康检查/页面资源、样例台账与核算数字、关键端口退回、超预算退回、
成功断电→可拆提示→重复执行 409、故障注入→全量回滚→恢复后重试成功、
回滚期间并发执行 409、重置恢复；以及断电后网线测试（TDR 仿真）：
带电端口拒绝、四口互斥、四对正常报告、开路/短路 RTT 与 d=v×RTT/2 距离、
提前停测中止、测线中重置（其他口立即复电、受测口等作业结束）、复电后最近一笔可查。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


def req(method: str, path: str, body=None, timeout: float = 10.0):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            try:
                payload = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                payload = None
            return resp.status, payload, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
        return exc.code, payload, raw


def wait_phase(wanted: set[str], timeout: float = 20.0, interval: float = 0.1):
    deadline = time.time() + timeout
    last = None
    state = None
    while time.time() < deadline:
        _, state, _ = req("GET", "/api/state")
        last = state.get("phase") if isinstance(state, dict) else None
        if last in wanted:
            return state
        time.sleep(interval)
    raise AssertionError(f"等待阶段 {wanted} 超时，最后阶段={last}")


def wait_cable(wanted: set[str], timeout: float = 20.0, interval: float = 0.05):
    deadline = time.time() + timeout
    last = None
    state = None
    while time.time() < deadline:
        _, state, _ = req("GET", "/api/state")
        cable = state.get("cable") if isinstance(state, dict) else None
        last = cable.get("status") if cable else None
        if last in wanted:
            return state
        time.sleep(interval)
    raise AssertionError(f"等待测线状态 {wanted} 超时，最后状态={last}")


def reset() -> None:
    req("POST", "/api/reset", {})


def main() -> int:
    print(f"== PoE 换电源演练台自测  target={BASE}  time={time.strftime('%Y-%m-%d %H:%M:%S')} ==")

    # 0. 等待服务就绪
    ready = False
    for _ in range(60):
        try:
            status, payload, _ = req("GET", "/api/health", timeout=2)
            if status == 200 and payload.get("status") == "ok":
                ready = True
                break
        except Exception:
            time.sleep(0.5)
    check("健康检查 /api/health", ready)
    if not ready:
        print("服务未就绪，终止自测。")
        return 2

    # 1. 页面与静态资源
    status, _, html = req("GET", "/")
    check("GET / 返回 200", status == 200, f"status={status}")
    check("首页含关键中文文案", all(k in html for k in ["功率预算", "门禁", "执行断电", "Docker Compose"]),
          "标题/预算/门禁/按钮/部署说明")
    status, _, js = req("GET", "/static/app.js")
    check("静态资源 app.js 可访问", status == 200 and "addEventListener" in js)
    status, _, css = req("GET", "/static/styles.css")
    check("静态资源 styles.css 可访问", status == 200 and "--primary" in css)

    # 2. 台账
    _, state, _ = req("GET", "/api/state")
    ports = state["ports"]
    check("样例交换机 10 个端口", len(ports) == 10, f"actual={len(ports)}")
    crit = sorted(p["id"] for p in ports if p["critical"])
    check("关键端口为两台门禁控制器", crit == ["Gi1/0/1", "Gi1/0/2"], str(crit))
    total = state["totals"]["total_negotiated_w"]
    check("协商总负载 82.25W", abs(total - 82.25) < 0.01, f"actual={total}")

    reset()

    # 3. 关键端口退回
    status, report, _ = req("POST", "/api/plan/validate",
                           {"budget_w": 90, "port_ids": ["Gi1/0/1"]})
    check("校验关键端口返回 200 且 ok=false", status == 200 and report["ok"] is False)
    check("退回原因指明关键端口/门禁",
          any("关键端口" in r and "Gi1/0/1" in r for r in report["reasons"]),
          " | ".join(report["reasons"]))
    _, state, _ = req("GET", "/api/state")
    check("关键端口被拒后状态不变（idle + 全供电）",
          state["phase"] == "idle" and all(p["status"] == "powered" for p in state["ports"]))

    # 4. 超预算退回
    small_ids = ["Gi1/0/6", "Gi1/0/7", "Gi1/0/8", "Gi1/0/9", "Gi1/0/10"]
    _, report, _ = req("POST", "/api/plan/validate", {"budget_w": 40, "port_ids": small_ids})
    check("超预算方案 ok=false", report["ok"] is False)
    check("核算数字 剩余 51.15W > 预算 40W",
          abs(report["after_load_w"] - 51.15) < 0.01 and any("超过剩余电源预算" in r for r in report["reasons"]),
          f"after={report['after_load_w']}")

    # 5. 正常方案核算
    _, report, _ = req("POST", "/api/plan/validate", {"budget_w": 75, "port_ids": ["Gi1/0/3"]})
    check("可行方案 ok=true（断球机后 64.25W ≤ 75W）",
          report["ok"] and abs(report["after_load_w"] - 64.25) < 0.01
          and abs(report["headroom_w"] - 10.75) < 0.01,
          f"after={report['after_load_w']} headroom={report['headroom_w']}")

    # 6. 成功执行 -> 全部断电 -> 可拆
    reset()
    payload_ok = {"budget_w": 75, "port_ids": ["Gi1/0/3"],
                  "delay_min": 0.02, "delay_max": 0.05, "restore_delay": 0.02}
    status, resp, _ = req("POST", "/api/execute", payload_ok)
    check("执行成功路径 POST /api/execute 200", status == 200 and resp.get("ok") is True, f"status={status}")
    state = wait_phase({"ready_remove"})
    check("到达 ready_remove（提示可拆）", state["phase"] == "ready_remove")
    p3 = next(p for p in state["ports"] if p["id"] == "Gi1/0/3")
    check("Gi1/0/3 实际状态 off", p3["status"] == "off", p3["message"])
    check("实际在供负载=64.25W", abs(state["totals"]["active_load_w"] - 64.25) < 0.01,
          f"active={state['totals']['active_load_w']}")
    status, busy_resp, _ = req("POST", "/api/execute", payload_ok)
    check("ready_remove 后重复执行被 409 拒绝", status == 409 and busy_resp["detail"]["code"] == "RUN_BUSY",
          f"status={status}")
    reset_state = req("POST", "/api/reset", {})[1]
    check("重置后全部端口恢复供电、负载回到 82.25W",
          all(p["status"] == "powered" for p in reset_state["ports"])
          and abs(reset_state["totals"]["active_load_w"] - 82.25) < 0.01)

    # 7. 失败 + 回滚 + 恢复后重试
    payload_fault = {"budget_w": 75,
                     "port_ids": ["Gi1/0/3", "Gi1/0/4", "Gi1/0/5"],
                     "delay_min": 0.02, "delay_max": 0.08, "restore_delay": 0.02,
                     "fault_port_id": "Gi1/0/5", "fault_mode": "timeout"}
    status, _, _ = req("POST", "/api/execute", payload_fault)
    check("故障演练已启动", status == 200, f"status={status}")
    # 执行中并发重试必须被锁
    status, busy, _ = req("POST", "/api/execute", payload_fault)
    check("断电进行中再次执行被 409 锁定", status == 409 and busy["detail"]["code"] == "RUN_BUSY",
          f"status={status}")
    state = wait_phase({"restored"}, timeout=20)
    run = state["run"]
    check("失败后到达 restored（回滚完成）", state["phase"] == "restored")
    check("记录了 Gi1/0/5 超时失败",
          bool(run["failures"]) and run["failures"][0]["port_id"] == "Gi1/0/5",
          str(run["failures"]))
    for pid in payload_fault["port_ids"]:
        p = next(x for x in state["ports"] if x["id"] == pid)
        check(f"回滚后 {pid} 实际供电", p["status"] == "powered", f"status={p['status']} msg={p['message']}")
    check("回滚后实际负载回到 82.25W",
          abs(state["totals"]["active_load_w"] - 82.25) < 0.01,
          f"active={state['totals']['active_load_w']}")
    log_text = " ".join(l["msg"] for l in state["logs"])
    check("日志包含整体回滚与恢复完成", "整体回滚" in log_text and "回滚完成" in log_text)

    # 8. 恢复后重试（去掉故障）成功
    retry = dict(payload_fault)
    retry["fault_port_id"] = None
    status, _, _ = req("POST", "/api/execute", retry)
    check("恢复后重试请求被接受", status == 200, f"status={status}")
    state = wait_phase({"ready_remove"})
    check("重试走通：三端口全部 off 并到达 ready_remove",
          set(state["run"]["off_confirmed"]) == {"Gi1/0/3", "Gi1/0/4", "Gi1/0/5"},
          str(state["run"]["off_confirmed"]))

    # 9. rejected 故障类型
    reset()
    payload_rej = {"budget_w": 100, "port_ids": ["Gi1/0/6", "Gi1/0/7"],
                   "delay_min": 0.02, "delay_max": 0.05, "restore_delay": 0.02,
                   "fault_port_id": "Gi1/0/6", "fault_mode": "rejected"}
    req("POST", "/api/execute", payload_rej)
    state = wait_phase({"restored"})
    check("指令被拒型失败同样触发回滚恢复",
          "拒绝" in state["run"]["failures"][0]["detail"]
          and all(p["status"] == "powered" for p in state["ports"]))

    # ============================================================ 网线测试（TDR 仿真）
    VELOCITY = 1.95e8

    # 10. 带电端口禁止测线
    reset()
    status, busy, _ = req("POST", "/api/cable/test",
                          {"port_id": "Gi1/0/3", "readback_delay": 0.02, "scenario": "normal"})
    check("带电端口测线被 409 退回", status == 409 and busy["detail"]["code"] == "CABLE_PORT_NOT_OFF",
          f"status={status}")
    status, unk, _ = req("POST", "/api/cable/test", {"port_id": "Gi9/0/99"})
    check("未知端口测线返回 400", status == 400 and unk["detail"]["code"] == "CABLE_PORT_UNKNOWN")

    # 断两个端口，准备互斥/重置语义验证
    payload_two = {"budget_w": 75, "port_ids": ["Gi1/0/3", "Gi1/0/4"],
                   "delay_min": 0.02, "delay_max": 0.05, "restore_delay": 0.02}
    req("POST", "/api/execute", payload_two)
    state = wait_phase({"ready_remove"})
    check("两断电口就绪可测线",
          {p["id"]: p["status"] for p in state["ports"] if p["id"] in ("Gi1/0/3", "Gi1/0/4")}
          == {"Gi1/0/3": "off", "Gi1/0/4": "off"})

    # 11. 全机同一时间只测一个端口
    status, _, _ = req("POST", "/api/cable/test",
                       {"port_id": "Gi1/0/3", "readback_delay": 0.4, "scenario": "normal"})
    check("第一笔测线已启动", status == 200, f"status={status}")
    status, busy, _ = req("POST", "/api/cable/test",
                          {"port_id": "Gi1/0/4", "readback_delay": 0.02})
    check("测线进行中第二个端口请求被 409 锁定",
          status == 409 and busy["detail"]["code"] == "CABLE_BUSY", f"status={status}")

    # 12. 测线中重置：其他端口立即复电、受测口等作业结束才复电
    time.sleep(0.12)
    status, reset_state, _ = req("POST", "/api/reset", {})
    check("测线中重置进入 resetting", status == 200 and reset_state["phase"] == "resetting")
    p3 = next(p for p in reset_state["ports"] if p["id"] == "Gi1/0/3")
    p4 = next(p for p in reset_state["ports"] if p["id"] == "Gi1/0/4")
    check("重置后其他端口立即复电、受测口保持断电（testing）",
          p3["status"] == "testing" and p4["status"] == "powered",
          f"p3={p3['status']} p4={p4['status']}")
    status, busy, _ = req("POST", "/api/cable/test",
                          {"port_id": "Gi1/0/4", "readback_delay": 0.02})
    check("重置期间新测线请求退回", status == 409
          and busy["detail"]["code"] == "CABLE_RESET_PENDING")
    state = wait_phase({"idle"}, timeout=15)
    check("测线作业结束后受测口自动复电、全部 powered",
          all(p["status"] == "powered" for p in state["ports"])
          and abs(state["totals"]["active_load_w"] - 82.25) < 0.01)
    latest = req("GET", "/api/cable/latest")[1]["cable"]
    check("复电后最近一笔测线仍可查询", latest is not None and latest["port_id"] == "Gi1/0/3")

    # 13. 提前停测 -> 中止（不出报告，受测口保持断电，可重新测）
    reset()
    req("POST", "/api/execute", payload_two)
    wait_phase({"ready_remove"})
    req("POST", "/api/cable/test",
        {"port_id": "Gi1/0/3", "readback_delay": 0.5, "scenario": "normal"})
    time.sleep(0.2)
    status, stop_resp, _ = req("POST", "/api/cable/stop", {})
    check("停测请求被接受", status == 200 and stop_resp["abort_requested"] is True)
    state = wait_cable({"aborted"}, timeout=10)
    cable = state["cable"]
    finished_pairs = [p for p in cable["pairs"] if p["state"] in ("normal", "open", "short")]
    check("提前停测标记中止且不出报告",
          cable["status"] == "aborted" and cable["report"] is None
          and len(finished_pairs) < 4 and cable["abort_reason"])
    p3 = next(p for p in state["ports"] if p["id"] == "Gi1/0/3")
    check("中止后受测口保持断电", p3["status"] == "off")
    status, _, _ = req("POST", "/api/cable/stop", {})
    check("无进行中测线时停测返回 409", status == 409)

    # 14. 重新测线：四对全部正常的完整报告
    status, _, _ = req("POST", "/api/cable/test",
                       {"port_id": "Gi1/0/3", "readback_delay": 0.02, "scenario": "normal"})
    check("中止后可重新发起测线", status == 200)
    state = wait_cable({"completed"})
    cable = state["cable"]
    check("四对线全部测完且均为正常",
          len(cable["pairs"]) == 4 and all(p["state"] == "normal" for p in cable["pairs"]))
    length = next(p["cable_length_m"] for p in state["ports"] if p["id"] == "Gi1/0/3")
    expect_rtt = 2.0 * length / VELOCITY * 1e6
    check("正常线对 RTT=2L/v 且距离列留空",
          all(abs(p["rtt_us"] - expect_rtt) < expect_rtt * 0.02 and p["distance_m"] is None
              for p in cable["pairs"]),
          f"expect_rtt={expect_rtt:.4f}")
    check("报告含 normal_count=4 且无故障",
          cable["report"]["normal_count"] == 4 and cable["report"]["faults"] == [])

    # 15. 开路 / 短路故障定位：d = v × RTT / 2
    for scenario, zh in (("open", "开路"), ("short", "短路")):
        req("POST", "/api/reset", {})
        req("POST", "/api/execute", payload_two)
        wait_phase({"ready_remove"})
        req("POST", "/api/cable/test", {
            "port_id": "Gi1/0/4", "readback_delay": 0.02, "scenario": scenario,
            "fault_pair": "2", "fault_distance_m": 18.0,
        })
        state = wait_cable({"completed"})
        fault = next(p for p in state["cable"]["pairs"] if p["pair"] == "2")
        check(f"{zh}故障：状态/RTT/距离公式一致（18m）",
              fault["state"] == scenario and abs(fault["distance_m"] - 18.0) < 0.05
              and abs(fault["rtt_us"] - 2.0 * 18.0 / VELOCITY * 1e6) < 0.01
              and zh in state["cable"]["report"]["summary"],
              f"rtt={fault['rtt_us']} dist={fault['distance_m']}")

    # 16. 故障距离不得超过线缆长度
    req("POST", "/api/reset", {})
    req("POST", "/api/execute", payload_two)
    wait_phase({"ready_remove"})
    req("POST", "/api/cable/test", {
        "port_id": "Gi1/0/3", "readback_delay": 0.02, "scenario": "open",
        "fault_pair": "1", "fault_distance_m": 999.0,
    })
    state = wait_cable({"completed"})
    fault_dist = state["cable"]["report"]["faults"][0]["distance_m"]
    check("超线长故障距离被截断到线缆长度 38.5m", abs(fault_dist - 38.5) < 0.05, str(fault_dist))
    # 页面与静态资源包含测线元素
    _, _, html = req("GET", "/")
    check("首页含网线测试卡片与传播速度文案", "网线测试" in html and "TDR" in html)

    reset()
    print(f"\n== 自测结果：{PASS} 通过 / {FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
