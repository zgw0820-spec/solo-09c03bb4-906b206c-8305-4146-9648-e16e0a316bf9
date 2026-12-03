"""样例 PoE 交换机仿真引擎与演练状态机。

业务规则（服务端权威，前端只做展示与交互）：
1. 按每个端口的 **PoE 协商功率** 核算，而不是 PoE 等级上限。
2. 勾选端口中若包含门禁等关键端口 -> 方案退回，不改变任何供电状态。
3. 断开所选端口后，剩余协商负载仍大于剩余电源预算 -> 方案退回，保持原供电。
4. 方案通过后并发执行各端口断电，每个端口带可配置的模拟延迟；
   可注入一个端口断电失败（超时 / 被拒）。
5. 全部所选端口确认断电 -> 阶段 ``ready_remove``，页面提示可以拆卸电源。
6. 任一断电失败 -> 进入 ``rolling_back``：等待所有断电作业落定（包含延迟较晚、
   稍后才断电的端口），把所有处于 off 的端口逐一恢复供电；失败端口本就仍供电。
   回滚完成前禁止再次执行；完成后阶段 ``restored``，才允许重试。
7. 断电演练提示可拆电源后，可对 **已确认断电** 的端口做网线测试（TDR 仿真）：
   全机同一时间只测一个端口；四对线在同一次连续断电中按序测完才出报告；
   逐对给出正常 / 开路 / 短路与故障回波往返时间（RTT），按样例给定传播速度
   ``v`` 计算故障距离 ``d = v × RTT / 2``；提前停测标记为中止（不出报告）。
8. 测线期间重置演练：其他端口照常立即复电，受测端口须等测线作业结束才复电；
   重置期间新的测线请求一律退回（阶段 ``resetting``）。

状态字符串（端口实际供电状态）：
    powered     供电中（含断电失败但实际仍供电的端口）
    shutting    断电指令已下发，延迟等待中（实际尚未断电）
    off         已确认断电，无 PoE 输出
    error       断电失败，端口仍实际供电
    restoring   回滚恢复供电中
    testing     测线作业中（端口保持断电，负载统计口径与 off 一致）
"""
from __future__ import annotations

import asyncio
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional


def _now() -> float:
    return time.time()


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) + f".{int((ts % 1) * 1000):03d}"


# 四对双绞线定义（T568B 线序与引脚对应）。
CABLE_PAIRS: list[dict[str, str]] = [
    {"pair": "1", "pins": "1-2", "label": "第 1 对 · 引脚 1/2（白橙/橙）"},
    {"pair": "2", "pins": "3-6", "label": "第 2 对 · 引脚 3/6（白绿/绿）"},
    {"pair": "3", "pins": "4-5", "label": "第 3 对 · 引脚 4/5（白蓝/蓝）"},
    {"pair": "4", "pins": "7-8", "label": "第 4 对 · 引脚 7/8（白棕/棕）"},
]


@dataclass
class Port:
    """交换机端口台账 + 运行时实际状态。"""

    id: str
    name: str
    location: str
    device_type: str
    negotiated_w: float
    poe_class: str
    cable_length_m: float = 50.0
    critical: bool = False
    critical_note: str = ""
    status: str = "powered"
    message: str = "供电正常"
    updated_at: float = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "location": self.location,
            "device_type": self.device_type,
            "negotiated_w": round(self.negotiated_w, 2),
            "poe_class": self.poe_class,
            "cable_length_m": round(self.cable_length_m, 2),
            "critical": self.critical,
            "critical_note": self.critical_note,
            "status": self.status,
            "message": self.message,
            "updated_at": round(self.updated_at, 3),
        }


@dataclass
class Run:
    """一次断电演练（含失败回滚）的运行态。"""

    run_id: str
    budget_w: float
    port_ids: list[str]
    delay_min: float
    delay_max: float
    restore_delay: float
    fault_port_id: Optional[str]
    fault_mode: str
    phase: str = "executing"  # executing | ready_remove | rolling_back | restored
    started_at: float = field(default_factory=_now)
    finished_at: Optional[float] = None
    off_confirmed: list[str] = field(default_factory=list)
    restored_ports: list[str] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    failure_summary: Optional[str] = None
    tasks: set[asyncio.Task] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "budget_w": round(self.budget_w, 2),
            "port_ids": self.port_ids,
            "delay_min": self.delay_min,
            "delay_max": self.delay_max,
            "restore_delay": self.restore_delay,
            "fault_port_id": self.fault_port_id,
            "fault_mode": self.fault_mode,
            "phase": self.phase,
            "started_at": round(self.started_at, 3),
            "finished_at": round(self.finished_at, 3) if self.finished_at else None,
            "off_confirmed": self.off_confirmed,
            "restored_ports": self.restored_ports,
            "failures": self.failures,
            "failure_summary": self.failure_summary,
        }


@dataclass
class CableTest:
    """一次网线测试（TDR 仿真）的运行态与报告。

    四对线必须在同一次连续断电中测完；``status`` 取值：
        running    测线进行中（可能已有部分线对落结果）
        completed  四对全部测完，已生成报告
        aborted    提前停测（不出报告，已测线对结果保留）
    """

    test_id: str
    port_id: str
    port_name: str
    readback_delay: float
    scenario: str
    velocity_mps: float
    cable_length_m: float
    status: str = "running"
    abort_requested: bool = False
    reset_pending: bool = False
    started_at: float = field(default_factory=_now)
    finished_at: Optional[float] = None
    abort_reason: Optional[str] = None
    pairs: list[dict[str, Any]] = field(default_factory=list)
    report: Optional[dict[str, Any]] = None
    fault_plan: Optional[dict[str, Any]] = None
    task: Optional[asyncio.Task] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "test_id": self.test_id,
            "port_id": self.port_id,
            "port_name": self.port_name,
            "readback_delay": self.readback_delay,
            "scenario": self.scenario,
            "velocity_mps": self.velocity_mps,
            "cable_length_m": round(self.cable_length_m, 2),
            "status": self.status,
            "abort_requested": self.abort_requested,
            "reset_pending": self.reset_pending,
            "started_at": round(self.started_at, 3),
            "finished_at": round(self.finished_at, 3) if self.finished_at else None,
            "abort_reason": self.abort_reason,
            "pairs": self.pairs,
            "report": self.report,
        }


class PlanRejected(Exception):
    """方案核算未通过（关键端口 / 超预算 / 端口不存在等）。"""

    def __init__(self, report: dict[str, Any]):
        self.report = report
        super().__init__("plan rejected")


class BusyError(RuntimeError):
    """当前演练尚未到达可再次执行的阶段。"""


class CableError(RuntimeError):
    """测线请求被退回（端口未断电 / 全机忙 / 重置中 / 无进行中测线等）。"""

    def __init__(self, status_code: int, code: str, message: str):
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


class DrillEngine:
    """单例式仿真引擎：端口台账、演练运行态、测线运行态、事件日志。"""

    def __init__(self) -> None:
        self.ports: dict[str, Port] = {}
        for port in self._seed_ports():
            self.ports[port.id] = port
        self.run: Optional[Run] = None
        # cable：当前（最近一次）测线作业；last_cable：最近一笔已结束的测线（含中止），
        # 受测口复电 / 演练重置后仍可查询。
        self.cable: Optional[CableTest] = None
        self.last_cable: Optional[CableTest] = None
        self.logs: list[dict[str, Any]] = []
        self._log_seq = 0
        self.sim_defaults: dict[str, Any] = {
            "delay_min": 0.3,
            "delay_max": 1.2,
            "restore_delay": 0.5,
            "fault_mode": "timeout",
            "cable_readback_delay": 0.4,
        }
        self.switch: dict[str, Any] = {
            "name": "POE-SW-24P-G2",
            "vendor": "样例接入交换机（仿真）",
            "location": "一楼弱电间",
            "psu_a": {"id": "PSU1", "role": "故障电源模块 · 待更换", "state": "faulty"},
            "psu_b": {"id": "PSU2", "role": "剩余电源模块 · 本次承载 PoE", "state": "active"},
            # TDR 仿真给定参数：六类非屏蔽双绞线标称传播速度约 0.65c。
            "cable": {
                "pair_count": 4,
                "pairs": CABLE_PAIRS,
                "propagation_velocity_mps": 1.95e8,
                "velocity_note": "样例给定传播速度 v=1.95×10^8 m/s（约 0.65 倍光速，六类 UTP 典型值）",
                "distance_formula": "故障距离 d = v × RTT / 2（RTT 为故障回波往返时间）",
            },
        }
        total = sum(p.negotiated_w for p in self.ports.values())
        self.add_log(
            "info",
            f"演练台已就绪：{len(self.ports)} 个 PoE 端口在线，按协商功率合计 {total:.2f}W。",
        )
        self.add_log("info", "操作流程：填写 PSU2 功率预算 → 勾选拟断电端口 → 校验方案 → 执行断电。")
        self.add_log(
            "info",
            "所选端口全部确认断电后可发起网线测试（TDR 仿真）：四对线逐对测量，"
            "全机同一时间只测一个端口。",
        )

    # ---------------------------------------------------------------- 台账
    @staticmethod
    def _seed_ports() -> list[Port]:
        return [
            Port("Gi1/0/1", "东门门禁控制器", "一楼东门", "门禁控制器", 6.5, "Class 3",
                 cable_length_m=45.0,
                 critical=True, critical_note="门禁系统（安防关键设备，断电会导致出入口失控）"),
            Port("Gi1/0/2", "西门门禁控制器", "一楼西门", "门禁控制器", 6.5, "Class 3",
                 cable_length_m=52.0,
                 critical=True, critical_note="门禁系统（安防关键设备，断电会导致出入口失控）"),
            Port("Gi1/0/3", "大厅高清球机", "一楼大厅", "PoE 球型摄像机", 18.0, "Class 4",
                 cable_length_m=38.5),
            Port("Gi1/0/4", "走廊半球摄像机", "二层走廊", "PoE 半球摄像机", 7.2, "Class 3",
                 cable_length_m=67.2),
            Port("Gi1/0/5", "办公区无线 AP", "二层办公区", "Wi-Fi 6 AP", 12.95, "Class 4",
                 cable_length_m=29.8),
            Port("Gi1/0/6", "前台 IP 话机", "一层前台", "IP 电话", 6.3, "Class 2",
                 cable_length_m=55.0),
            Port("Gi1/0/7", "会议室视频终端", "三层会议室", "视频会议终端", 8.5, "Class 3",
                 cable_length_m=73.4),
            Port("Gi1/0/8", "仓库半球摄像机", "负一层仓库", "PoE 半球摄像机", 7.0, "Class 3",
                 cable_length_m=88.6),
            Port("Gi1/0/9", "弱电间接入交换机", "一楼弱电间", "下级 PoE 交换机", 3.8, "Class 2",
                 cable_length_m=12.5),
            Port("Gi1/0/10", "茶水间半球摄像机", "二层茶水间", "PoE 半球摄像机", 5.5, "Class 3",
                 cable_length_m=61.7),
        ]

    # ---------------------------------------------------------------- 日志
    def add_log(self, level: str, msg: str) -> dict[str, Any]:
        self._log_seq += 1
        entry = {
            "id": self._log_seq,
            "ts": _now(),
            "time": _clock(_now()),
            "level": level,  # info | success | warn | error
            "msg": msg,
        }
        self.logs.append(entry)
        if len(self.logs) > 400:
            self.logs = self.logs[-400:]
        return entry

    # ------------------------------------------------------------- 方案核算
    def evaluate(
        self, budget_w: float, port_ids: list[str], *, require_selection: bool = False
    ) -> dict[str, Any]:
        """纯函数式核算（不改变任何运行状态），返回结构化报告。"""
        raw_ids = [str(x) for x in port_ids]
        unique_ids: list[str] = []
        duplicates: list[str] = []
        seen: set[str] = set()
        for pid in raw_ids:
            if pid in seen:
                duplicates.append(pid)
                continue
            seen.add(pid)
            unique_ids.append(pid)

        reasons: list[str] = []
        warnings: list[str] = []

        unknown = [pid for pid in unique_ids if pid not in self.ports]
        if unknown:
            reasons.append("以下端口不存在：" + "、".join(unknown))
        valid_ids = [pid for pid in unique_ids if pid in self.ports]

        if not valid_ids:
            warnings.append("未勾选任何端口：不会断开任何 PoE 设备。")
            if require_selection:
                reasons.append("请至少勾选一个拟断电端口。")
        if duplicates:
            warnings.append("重复勾选已自动去重：" + "、".join(duplicates))

        critical_selected = [
            {
                "id": pid,
                "name": self.ports[pid].name,
                "critical_note": self.ports[pid].critical_note,
            }
            for pid in valid_ids
            if self.ports[pid].critical
        ]
        for item in critical_selected:
            reasons.append(
                f"端口 {item['id']}（{item['name']}）是关键端口（{item['critical_note']}），"
                "按规程禁止断电；方案退回，交换机保持原供电。"
            )

        current_load = round(sum(p.negotiated_w for p in self.ports.values()), 2)
        selected_load = round(sum(self.ports[pid].negotiated_w for pid in valid_ids), 2)
        after_load = round(current_load - selected_load, 2)
        budget = round(float(budget_w), 2)
        headroom = round(budget - after_load, 2)

        if after_load > budget + 1e-9:
            reasons.append(
                f"按端口协商功率核算：断开所选端口后剩余负载 {after_load:.2f}W，"
                f"仍超过剩余电源预算 {budget:.2f}W（超出 {after_load - budget:.2f}W）；"
                "方案退回并保持原供电，请增加断电端口或据实调整预算。"
            )

        ok = not reasons
        if ok and valid_ids:
            summary = (
                f"方案可行：断开 {len(valid_ids)} 个端口（合计 {selected_load:.2f}W）后，"
                f"剩余协商负载 {after_load:.2f}W ≤ 预算 {budget:.2f}W，余量 {headroom:.2f}W；"
                "且未选中关键端口。"
            )
        elif ok:
            summary = "空方案：当前总负载未超过预算，无需断电。"
        else:
            summary = "方案未通过核算，未对交换机做任何改动。"

        return {
            "ok": ok,
            "summary": summary,
            "reasons": reasons,
            "warnings": warnings,
            "unique_ids": unique_ids,
            "valid_ids": valid_ids,
            "critical_selected": critical_selected,
            "budget_w": budget,
            "current_load_w": current_load,
            "selected_load_w": selected_load,
            "after_load_w": after_load,
            "headroom_w": headroom,
        }

    # --------------------------------------------------------------- 快照
    def _totals(self) -> dict[str, int | float]:
        total = round(sum(p.negotiated_w for p in self.ports.values()), 2)
        # off/testing 之外的状态都视为“实际仍在供电/恢复中”，用于页面实际负载展示。
        # testing（测线中）端口保持断电，口径与 off 一致。
        active = round(
            sum(
                p.negotiated_w
                for p in self.ports.values()
                if p.status not in ("off", "testing")
            ),
            2,
        )
        return {
            "total_negotiated_w": total,
            "active_load_w": active,
            "off_load_w": round(total - active, 2),
            "port_count": len(self.ports),
            "powered_count": sum(1 for p in self.ports.values() if p.status == "powered"),
            "off_count": sum(1 for p in self.ports.values() if p.status in ("off", "testing")),
            "busy_count": sum(
                1 for p in self.ports.values() if p.status in ("shutting", "restoring")
            ),
            "testing_count": sum(1 for p in self.ports.values() if p.status == "testing"),
            "error_count": sum(1 for p in self.ports.values() if p.status == "error"),
        }

    def _current_phase(self) -> str:
        """对外阶段：测线中收到重置 -> resetting；否则沿用断电演练阶段。"""
        if self.cable is not None and self.cable.status == "running" and self.cable.reset_pending:
            return "resetting"
        return self.run.phase if self.run is not None else "idle"

    def snapshot(self) -> dict[str, Any]:
        return {
            "server_time": _now(),
            "switch": self.switch,
            "phase": self._current_phase(),
            "run": self.run.to_dict() if self.run is not None else None,
            "ports": [p.to_dict() for p in self.ports.values()],
            "totals": self._totals(),
            "logs": list(self.logs[-200:]),
            "sim_defaults": self.sim_defaults,
            "cable": self.cable.to_dict() if self.cable is not None else None,
            "last_cable": self.last_cable.to_dict() if self.last_cable is not None else None,
            "cable_busy": self.cable is not None and self.cable.status == "running",
        }

    # ------------------------------------------------------------- 执行断电
    async def start_execution(
        self,
        *,
        budget_w: float,
        port_ids: list[str],
        delay_min: float,
        delay_max: float,
        restore_delay: float,
        fault_port_id: Optional[str],
        fault_mode: str,
    ) -> Run:
        # 测线重置待复电期间（resetting），新的断电演练同样退回，等受测口复电回到 idle。
        if (
            self.cable is not None
            and self.cable.status == "running"
            and self.cable.reset_pending
        ):
            raise BusyError(
                "测线重置进行中：受测端口须等测线作业结束才复电，期间新的断电/测线请求一律退回。"
            )
        if self.run is not None and self.run.phase in ("executing", "rolling_back"):
            raise BusyError("当前演练正在执行（断电或回滚中），请等待本次流程结束后再操作。")
        if self.run is not None and self.run.phase == "ready_remove":
            raise BusyError(
                "所选端口已全部确认断电并满足拆卸条件；请先“重置演练”开始下一轮。"
            )

        report = self.evaluate(budget_w, port_ids, require_selection=True)
        if not report["ok"]:
            raise PlanRejected(report)

        ids: list[str] = report["valid_ids"]
        fault = fault_port_id or None
        if fault is not None and fault not in ids:
            self.add_log(
                "warn",
                f"故障注入端口 {fault} 不在本次勾选列表中，本次按无故障执行。",
            )
            fault = None

        run = Run(
            run_id=uuid.uuid4().hex[:12],
            budget_w=float(budget_w),
            port_ids=ids,
            delay_min=float(delay_min),
            delay_max=float(delay_max),
            restore_delay=float(restore_delay),
            fault_port_id=fault,
            fault_mode=fault_mode,
        )
        self.run = run

        self.add_log(
            "info",
            f"演练 {run.run_id} 开始：预算 {run.budget_w:.2f}W，拟断电 {len(ids)} 个端口"
            f"（{'、'.join(ids)}）。",
        )
        self.add_log(
            "success",
            f"服务端核算通过：断电后剩余 {report['after_load_w']:.2f}W ≤ 预算 "
            f"{run.budget_w:.2f}W，余量 {report['headroom_w']:.2f}W；未选中关键端口。",
        )

        worker_tasks: list[asyncio.Task] = []
        for pid in ids:
            delay = (
                random.uniform(run.delay_min, run.delay_max)
                if run.delay_max > run.delay_min
                else run.delay_min
            )
            will_fail = pid == fault
            port = self.ports[pid]
            port.status = "shutting"
            port.message = f"断电指令已下发，模拟 {delay:.2f}s 延迟后生效"
            port.updated_at = _now()
            task = asyncio.create_task(
                self._shutdown_worker(run, pid, delay, will_fail)
            )
            run.tasks.add(task)
            worker_tasks.append(task)

        supervisor = asyncio.create_task(self._supervisor(run, worker_tasks))
        run.tasks.add(supervisor)

        fault_desc = (
            f"；故障注入：{fault}（{'超时无响应' if fault_mode == 'timeout' else '指令被拒'}）"
            if fault
            else "；无故障注入"
        )
        self.add_log(
            "info",
            f"已并发下发 {len(ids)} 路断电指令，单口延迟区间 "
            f"[{run.delay_min:.2f}, {run.delay_max:.2f}]s{fault_desc}。",
        )
        return run

    async def _shutdown_worker(
        self, run: Run, pid: str, delay: float, will_fail: bool
    ) -> dict[str, Any]:
        port = self.ports[pid]
        try:
            await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            port.status = "powered"
            port.message = "断电作业随演练重置被取消，端口保持供电"
            port.updated_at = _now()
            raise

        if will_fail:
            if run.fault_mode == "rejected":
                detail = "交换机拒绝断电指令（模拟失败）"
                msg = f"端口 {pid}（{port.name}）断电失败：{detail}，端口仍实际供电。"
            else:
                detail = "断电确认超时无响应（模拟失败）"
                msg = f"端口 {pid}（{port.name}）断电失败：{detail}，端口仍实际供电。"
            port.status = "error"
            port.message = "断电失败，仍在供电"
            port.updated_at = _now()
            run.failures.append(
                {"port_id": pid, "name": port.name, "mode": run.fault_mode,
                 "detail": detail, "at": _now()}
            )
            run.failure_summary = f"{pid} {port.name}：{detail}"
            self.add_log("error", msg)
            return {"port_id": pid, "result": "failed"}

        port.status = "off"
        port.message = "已确认断电，PoE 输出关闭"
        port.updated_at = _now()
        if pid not in run.off_confirmed:
            run.off_confirmed.append(pid)
        self.add_log(
            "success",
            f"端口 {pid}（{port.name}）已确认断电，协商功率 {port.negotiated_w:.2f}W "
            "已从实际负载中移除。",
        )
        return {"port_id": pid, "result": "off"}

    async def _supervisor(self, run: Run, worker_tasks: list[asyncio.Task]) -> None:
        results = await asyncio.gather(*worker_tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                self.add_log("error", f"断电作业发生未预期异常：{result!r}")
                run.failures.append(
                    {"port_id": "unknown", "name": "-", "mode": "exception",
                     "detail": repr(result), "at": _now()}
                )

        if run.failures:
            await self._rollback(run)
            return

        run.phase = "ready_remove"
        run.finished_at = _now()
        active = self._totals()["active_load_w"]
        self.add_log(
            "success",
            f"全部 {len(run.port_ids)} 个所选端口均已确认断电；页面实际在供负载 "
            f"{active:.2f}W ≤ 剩余电源预算 {run.budget_w:.2f}W。",
        )
        self.add_log(
            "success",
            "拆卸条件满足：所选端口全部确认断电，现在可以拆卸故障电源 PSU1。"
            "更换完成前请勿恢复这些端口；如需测网线，可在网页对已确认断电的端口发起测线。",
        )

    # ------------------------------------------------------------- 失败回滚
    async def _rollback(self, run: Run) -> None:
        run.phase = "rolling_back"
        failed_ids = [f["port_id"] for f in run.failures if f.get("port_id") in self.ports]
        self.add_log(
            "warn",
            f"检测到断电失败（{'、'.join(failed_ids) if failed_ids else '未知端口'}），"
            "启动整体回滚：已断电的端口、以及延迟较晚才断电的端口都要恢复供电；"
            "回滚完成前重试入口保持锁定。",
        )

        # 所有断电作业均已在 supervisor 中落定，off 集合同时包含“先断”和“晚断”的端口。
        off_ids = [pid for pid in run.port_ids if self.ports[pid].status == "off"]
        error_ids = [pid for pid in run.port_ids if self.ports[pid].status == "error"]
        if off_ids:
            self.add_log(
                "info",
                f"回滚清单：{len(off_ids)} 个端口已断电（{'、'.join(off_ids)}），"
                f"将逐口恢复；失败端口（{'、'.join(error_ids) if error_ids else '无'}）"
                "断电未生效，本就保持供电。",
            )
        else:
            self.add_log(
                "info",
                f"回滚清单：没有端口处于断电状态；失败端口"
                f"（{'、'.join(error_ids) if error_ids else '无'}）保持供电。",
            )

        restore_tasks: list[asyncio.Task] = []
        for pid in off_ids:
            delay = max(0.0, run.restore_delay) * (0.7 + 0.6 * random.random())
            task = asyncio.create_task(self._restore_worker(run, pid, delay))
            run.tasks.add(task)
            restore_tasks.append(task)

        if restore_tasks:
            await asyncio.gather(*restore_tasks, return_exceptions=True)

        # 兜底 sweep：回滚结束后所选端口都应处于“实际供电中”。
        # 断电失败的端口本就未断电（error 仅表示断电动作失败），这里归一化为 powered；
        # 失败事实保留在 run.failures 与事件日志中供页面展示。
        for pid in run.port_ids:
            port = self.ports[pid]
            if port.status == "error":
                port.status = "powered"
                port.message = "断电未生效，回滚后确认供电正常"
                port.updated_at = _now()
            elif port.status != "powered":
                port.status = "powered"
                port.message = "已恢复供电"
                port.updated_at = _now()
                if pid not in run.restored_ports:
                    run.restored_ports.append(pid)

        run.phase = "restored"
        run.finished_at = _now()
        active = self._totals()["active_load_w"]
        self.add_log(
            "success",
            f"回滚完成：{len(run.restored_ports)} 个断电端口已全部恢复，所选端口均为实际供电中"
            f"（当前在供负载 {active:.2f}W，回到演练前水平）。",
        )
        self.add_log(
            "info",
            "重试已解锁：可调整勾选/预算，或把故障注入改为“无故障”，重新校验后再次执行。",
        )

    async def _restore_worker(self, run: Run, pid: str, delay: float) -> None:
        port = self.ports[pid]
        port.status = "restoring"
        port.message = f"恢复供电指令已下发，模拟 {delay:.2f}s 后恢复"
        port.updated_at = _now()
        self.add_log(f"info", f"端口 {pid}（{port.name}）开始恢复供电（模拟延迟 {delay:.2f}s）。")
        try:
            await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            port.status = "powered"
            port.message = "恢复作业随演练重置被取消，端口保持供电"
            port.updated_at = _now()
            raise
        port.status = "powered"
        port.message = "供电正常（回滚恢复完成）"
        port.updated_at = _now()
        if pid not in run.restored_ports:
            run.restored_ports.append(pid)
        self.add_log("success", f"端口 {pid}（{port.name}）已恢复供电，页面实际状态：供电中。")

    # ============================================================ 网线测试
    def start_cable_test(
        self,
        *,
        port_id: str,
        readback_delay: float,
        scenario: str,
        fault_pair: Optional[str],
        fault_distance_m: Optional[float],
    ) -> CableTest:
        """发起一次网线测试（同步完成入参/状态闸门，异步测量在后台任务中进行）。"""
        pid = str(port_id)
        port = self.ports.get(pid)
        if port is None:
            raise CableError(400, "CABLE_PORT_UNKNOWN", f"端口 {pid} 不存在，无法测线。")

        # 重置期间收到测线请求就退回（优先于通用互斥，返回专用错误码）。
        if self.cable is not None and self.cable.status == "running" and self.cable.reset_pending:
            raise CableError(
                409,
                "CABLE_RESET_PENDING",
                "演练重置进行中：受测端口须等本次测线作业结束才复电，期间新的测线请求一律退回。",
            )
        # 全机同一时间只测一个端口。
        if self.cable is not None and self.cable.status == "running":
            raise CableError(
                409,
                "CABLE_BUSY",
                f"全机同一时间只测一个端口：端口 {self.cable.port_id} 正在测线，"
                "请等待其测线作业结束后再发起。",
            )
        # 只能挑已确认断电的端口测网线（带电端口禁止 TDR）。
        if port.status != "off":
            raise CableError(
                409,
                "CABLE_PORT_NOT_OFF",
                f"端口 {pid} 当前为“{port.status}”，未确认断电；只能对已确认断电的端口测网线。",
            )

        velocity = float(self.switch["cable"]["propagation_velocity_mps"])
        cable = CableTest(
            test_id=uuid.uuid4().hex[:12],
            port_id=pid,
            port_name=port.name,
            readback_delay=float(readback_delay),
            scenario=scenario,
            velocity_mps=velocity,
            cable_length_m=float(port.cable_length_m),
            pairs=[
                {
                    "pair": item["pair"],
                    "pins": item["pins"],
                    "label": item["label"],
                    "state": "pending",
                    "rtt_us": None,
                    "distance_m": None,
                    "note": "等待测量",
                }
                for item in CABLE_PAIRS
            ],
        )
        # 预生成这次测量的故障剧本（auto 随机 / normal 全正常 / open|short 指定）。
        cable.fault_plan = self._plan_faults(
            cable, fault_pair=fault_pair, fault_distance_m=fault_distance_m
        )
        self.cable = cable
        cable.task = asyncio.create_task(self._cable_worker(cable))

        port.status = "testing"
        port.message = f"测线作业中（4 对线，回读延迟 {readback_delay:.2f}s/对），端口保持断电"
        port.updated_at = _now()

        self.add_log(
            "info",
            f"测线 {cable.test_id} 开始：受测端口 {pid}（{port.name}），线缆标称长度 "
            f"{cable.cable_length_m:.1f}m；四对线将在同一次连续断电中按序测完，"
            f"每对回读延迟 {readback_delay:.2f}s，场景={scenario}。",
        )
        self.add_log(
            "info",
            f"距离口径：{self.switch['cable']['distance_formula']}；"
            f"{self.switch['cable']['velocity_note']}。",
        )
        return cable

    def _plan_faults(
        self,
        cable: CableTest,
        *,
        fault_pair: Optional[str],
        fault_distance_m: Optional[float],
    ) -> dict[str, Any]:
        """决定每对线的测量剧本：normal/open/short + 故障距离（米）。"""
        rng = random.Random(f"{cable.test_id}:{cable.port_id}")
        length = cable.cable_length_m
        plan: dict[str, dict[str, Any]] = {}

        if cable.scenario == "normal":
            chosen_pair: Optional[str] = None
            fault_state: Optional[str] = None
        elif cable.scenario in ("open", "short"):
            chosen_pair = fault_pair or str(rng.randint(1, 4))
            fault_state = cable.scenario
        else:  # auto：约 60% 概率随机一对出故障，故障类型随机
            if rng.random() < 0.6:
                chosen_pair = str(rng.randint(1, 4))
                fault_state = rng.choice(["open", "short"])
            else:
                chosen_pair = None
                fault_state = None

        for item in CABLE_PAIRS:
            pair = item["pair"]
            if chosen_pair is not None and pair == chosen_pair:
                if fault_distance_m is not None:
                    distance = min(float(fault_distance_m), length)
                else:
                    # 故障点落在距交换机 15%~95% 线长之间。
                    distance = round(rng.uniform(0.15, 0.95) * length, 2)
                plan[pair] = {"state": fault_state, "fault_distance_m": distance}
            else:
                plan[pair] = {"state": "normal", "fault_distance_m": None}
        return {
            "fault_pair": chosen_pair,
            "fault_state": fault_state,
            "pairs": plan,
        }

    async def _cable_worker(self, cable: CableTest) -> None:
        """四对线在同一次连续断电中按序测量；任一时刻全机只有这一个测线作业。"""
        port = self.ports[cable.port_id]
        plan = cable.fault_plan
        assert plan is not None
        try:
            for pair_view in cable.pairs:
                # 提前停测：在每对线开工前检查中止标志，已测结果保留。
                if cable.abort_requested:
                    break
                pair = pair_view["pair"]
                pair_view["state"] = "measuring"
                pair_view["note"] = "正在发脉冲并等待故障回波…"
                port.message = (
                    f"测线中：第 {pair} 对（{pair_view['pins']}）测量中，"
                    f"已完成 {sum(1 for p in cable.pairs if p['state'] in ('normal', 'open', 'short'))}/4 对"
                )
                port.updated_at = _now()

                # 可调“回读延迟”：模拟交换机逐对回报状态与 RTT 的等待时间。
                await asyncio.sleep(max(0.0, cable.readback_delay))
                if cable.abort_requested:
                    pair_view["state"] = "pending"
                    pair_view["note"] = "中止时尚未回报"
                    break

                spec = plan["pairs"][pair]
                if spec["state"] == "normal":
                    # 正常线对：回波来自线缆末端，RTT = 2L / v。
                    rtt_us = 2.0 * cable.cable_length_m / cable.velocity_mps * 1e6
                    pair_view["state"] = "normal"
                    pair_view["rtt_us"] = round(rtt_us, 4)
                    pair_view["distance_m"] = None
                    pair_view["note"] = (
                        f"正常：末端回波 RTT={rtt_us:.4f}μs（对应线长 "
                        f"{cable.velocity_mps * rtt_us / 2 / 1e6:.2f}m）"
                    )
                    self.add_log(
                        "info",
                        f"测线 {cable.test_id} · {cable.port_id} 第 {pair} 对（{pair_view['pins']}）"
                        f"回报正常，回波 RTT={rtt_us:.4f}μs。",
                    )
                else:
                    distance = float(spec["fault_distance_m"])
                    rtt_us = 2.0 * distance / cable.velocity_mps * 1e6
                    # 故障距离严格按样例给定传播速度由未舍入 RTT 反算：d = v × RTT / 2。
                    calc_distance = cable.velocity_mps * rtt_us / 2.0 / 1e6
                    state_text = "开路" if spec["state"] == "open" else "短路"
                    pair_view["state"] = spec["state"]
                    pair_view["rtt_us"] = round(rtt_us, 4)
                    pair_view["distance_m"] = round(calc_distance, 2)
                    pair_view["note"] = (
                        f"{state_text}：故障回波 RTT={rtt_us:.4f}μs，"
                        f"按 d=v×RTT/2 算得故障离交换机 {calc_distance:.2f}m"
                    )
                    self.add_log(
                        "warn",
                        f"测线 {cable.test_id} · {cable.port_id} 第 {pair} 对（{pair_view['pins']}）"
                        f"回报{state_text}，RTT={rtt_us:.4f}μs，故障距离 {calc_distance:.2f}m。",
                    )

            finished = sum(
                1 for p in cable.pairs if p["state"] in ("normal", "open", "short")
            )
            if cable.abort_requested or finished < 4:
                self._finalize_cable_aborted(cable, finished)
            else:
                self._finalize_cable_completed(cable)
        finally:
            # 测线期间收到过重置：测线作业一结束，受测端口立即复电（其他端口此前已复电）。
            if cable.reset_pending:
                cable.reset_pending = False
                port.status = "powered"
                port.message = "测线作业结束，受测端口随演练重置恢复供电"
                port.updated_at = _now()
                self.run = None
                # 当前作业引用清空；最近一笔（completed/aborted）保留在 last_cable 供查询。
                self.cable = None
                self.add_log(
                    "success",
                    f"受测端口 {cable.port_id} 的测线作业已结束并恢复供电；"
                    "最近一笔测线报告/中止状态仍可在网页查询。",
                )
            else:
                port.status = "off"
                port.message = (
                    "测线已中止，端口保持断电，可重新发起测线或重置演练复电"
                    if cable.status == "aborted"
                    else "测线完成（四对已测完），端口保持断电，等待重置演练复电"
                )
                port.updated_at = _now()

    def _finalize_cable_completed(self, cable: CableTest) -> None:
        cable.status = "completed"
        cable.finished_at = _now()
        normal_count = sum(1 for p in cable.pairs if p["state"] == "normal")
        open_count = sum(1 for p in cable.pairs if p["state"] == "open")
        short_count = sum(1 for p in cable.pairs if p["state"] == "short")
        faults = [
            {
                "pair": p["pair"],
                "pins": p["pins"],
                "state": p["state"],
                "rtt_us": p["rtt_us"],
                "distance_m": p["distance_m"],
            }
            for p in cable.pairs
            if p["state"] in ("open", "short")
        ]
        if faults:
            fault_text = "；".join(
                f"第 {f['pair']} 对（{f['pins']}）{'开路' if f['state'] == 'open' else '短路'}"
                f" {f['distance_m']:.2f}m（RTT {f['rtt_us']:.2f}μs）"
                for f in faults
            )
            summary = (
                f"四对线测线完成：正常 {normal_count} 对、开路 {open_count} 对、"
                f"短路 {short_count} 对；故障定位 —— {fault_text}。"
            )
        else:
            summary = (
                f"四对线测线完成：{normal_count} 对全部正常，未发现开路/短路；"
                f"各线对末端回波 RTT 已按传播速度 {cable.velocity_mps:.2e} m/s 回报。"
            )
        cable.report = {
            "test_id": cable.test_id,
            "port_id": cable.port_id,
            "port_name": cable.port_name,
            "status": "completed",
            "summary": summary,
            "pair_count": 4,
            "normal_count": normal_count,
            "open_count": open_count,
            "short_count": short_count,
            "faults": faults,
            "pairs": cable.pairs,
            "velocity_mps": cable.velocity_mps,
            "cable_length_m": round(cable.cable_length_m, 2),
            "readback_delay": cable.readback_delay,
            "started_at": round(cable.started_at, 3),
            "finished_at": round(cable.finished_at, 3),
        }
        self.last_cable = cable
        self.add_log("success", f"测线 {cable.test_id} 完成：{summary}")

    def _finalize_cable_aborted(self, cable: CableTest, finished: int) -> None:
        cable.status = "aborted"
        cable.finished_at = _now()
        cable.abort_reason = "人工提前停测：四对线未在同一次连续断电中测完，不出具测线报告"
        cable.report = None
        self.last_cable = cable
        self.add_log(
            "warn",
            f"测线 {cable.test_id} 已中止：仅完成 {finished}/4 对线，按规程标记为“中止”，"
            "不出报告；受测端口保持断电，已测线对结果与中止状态保留可查。",
        )

    def stop_cable_test(self, port_id: Optional[str] = None) -> CableTest:
        """提前停测（中止）：不取消测线任务，由测线协程在对线边界落定中止状态。"""
        cable = self.cable
        if cable is None or cable.status != "running":
            raise CableError(
                409, "NO_CABLE_RUNNING", "当前没有正在进行的测线作业，无需停测。"
            )
        if port_id and str(port_id) != cable.port_id:
            raise CableError(
                409,
                "CABLE_PORT_MISMATCH",
                f"正在测线的是端口 {cable.port_id}，与请求停测的端口 {port_id} 不一致。",
            )
        if cable.abort_requested:
            return cable
        cable.abort_requested = True
        self.add_log(
            "warn",
            f"收到停测请求：测线 {cable.test_id}（端口 {cable.port_id}）将在当前线对回报后中止，"
            "已标记为提前停测；受测端口继续保持断电。",
        )
        return cable

    def latest_cable(self, port_id: Optional[str] = None) -> Optional[CableTest]:
        """查询最近一笔测线（完成报告或中止状态）；可按端口过滤。"""
        if port_id:
            pid = str(port_id)
            if self.last_cable is not None and self.last_cable.port_id == pid:
                return self.last_cable
            if self.cable is not None and self.cable.port_id == pid:
                return self.cable
            return None
        return self.last_cable or self.cable

    # ---------------------------------------------------------------- 重置
    async def reset(self) -> dict[str, Any]:
        """取消未完成作业并把全部端口恢复到初始供电状态（用于开始下一轮演练）。

        测线作业进行中触发重置时：不取消测线任务（受测口须等测线作业结束才复电），
        其他端口立即复电，阶段进入 ``resetting``，期间新的测线请求退回；
        测线协程结束后自行把受测口复电并回到 idle。
        """
        cable = self.cable
        if cable is not None and cable.status == "running":
            cable.reset_pending = True
            tested = cable.port_id
            run = self.run
            # 先取消断电演练自身的在途任务（执行/回滚 worker、supervisor），
            # 测线任务挂在 cable.task 上，不在 run.tasks 中，不会被取消。
            if run is not None:
                tasks = [t for t in list(run.tasks) if t is not cable.task]
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                self.run = None
            # 其他端口照常复电；受测端口保持断电（testing），等测线作业结束。
            for pid, port in self.ports.items():
                if pid == tested:
                    continue
                port.status = "powered"
                port.message = "演练重置：非受测端口立即恢复供电"
                port.updated_at = _now()
            self.add_log(
                "warn",
                f"测线进行中收到重置：除受测端口 {tested} 外的其他端口立即复电；"
                f"受测端口须等测线作业（{cable.test_id}）结束才复电。重置期间新的测线请求退回。",
            )
            return self.snapshot()

        run = self.run
        if run is not None:
            tasks = list(run.tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        for port in self.ports.values():
            port.status = "powered"
            port.message = "供电正常（演练已重置）"
            port.updated_at = _now()
        self.run = None
        # 非测线场景下当前测线引用也清空（历史报告仍保留在 last_cable）。
        self.cable = None
        self.add_log("info", "演练已重置：未完成作业已取消，全部端口恢复初始供电状态。")
        return self.snapshot()
