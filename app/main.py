"""FastAPI 应用：PoE 交换机换电源功率核验 + 断电后网线测试演练台。

启动（开发/自测）：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
交付启动：
    docker compose up --build
"""
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .engine import BusyError, CableError, DrillEngine, PlanRejected
from .models import CableTestIn, ExecuteIn, ValidateIn

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(
    title="PoE 交换机换电源 · 功率核验与网线测试演练台",
    version="1.1.0",
    description=(
        "接入交换机更换电源前的演练：填写剩余电源功率预算、勾选拟断电端口，"
        "按端口 PoE 协商功率核算；选中门禁等关键端口或断电后仍超预算即退回并保持原供电；"
        "样例交换机模拟端口断电延迟与失败；失败时所有已断/晚断端口自动恢复，恢复后才可重试。"
        "确认断电的端口还可发起 TDR 网线测试：四对线逐对回报正常/开路/短路与回波 RTT，"
        "按传播速度计算故障距离；全机同一时间只测一个端口，支持中途停测（中止）与重置语义。"
    ),
)

engine = DrillEngine()

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    """演练页面（单页应用）。"""
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health", tags=["meta"])
def health() -> dict[str, str]:
    return {"status": "ok", "service": "poe-psu-drill"}


@app.get("/api/state", tags=["drill"])
def get_state() -> dict:
    """完整演练快照：阶段、运行态、每端口实际状态、核算汇总、测线作业与最近一笔测线、事件日志。"""
    return engine.snapshot()


@app.get("/api/ports", tags=["drill"])
def get_ports() -> dict:
    """端口台账 + 实时状态（轻量接口）。"""
    snapshot = engine.snapshot()
    return {
        "switch": snapshot["switch"],
        "ports": snapshot["ports"],
        "totals": snapshot["totals"],
        "sim_defaults": snapshot["sim_defaults"],
    }


@app.post("/api/plan/validate", tags=["drill"])
def validate_plan(body: ValidateIn) -> dict:
    """只做方案核算，不改变任何供电状态。"""
    report = engine.evaluate(body.budget_w, body.port_ids)
    if report["ok"]:
        engine.add_log("info", "方案校验通过：" + report["summary"])
    else:
        engine.add_log("warn", "方案校验未通过（保持原供电）：" + "；".join(report["reasons"]))
    return report


@app.post("/api/execute", tags=["drill"])
async def execute(body: ExecuteIn) -> dict:
    """校验并启动断电演练（异步执行，进度走 GET /api/state 轮询）。"""
    try:
        run = await engine.start_execution(
            budget_w=body.budget_w,
            port_ids=body.port_ids,
            delay_min=body.delay_min,
            delay_max=body.delay_max,
            restore_delay=body.restore_delay,
            fault_port_id=body.fault_port_id,
            fault_mode=body.fault_mode,
        )
    except PlanRejected as exc:
        engine.add_log(
            "warn", "执行被拒绝，交换机保持原供电：" + "；".join(exc.report["reasons"])
        )
        raise HTTPException(
            status_code=400,
            detail={"code": "PLAN_REJECTED", "report": exc.report},
        ) from exc
    except BusyError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "RUN_BUSY",
                "message": str(exc),
                "phase": engine.run.phase if engine.run is not None else None,
            },
        ) from exc
    return {"ok": True, "run_id": run.run_id, "phase": run.phase}


@app.post("/api/reset", tags=["drill"])
async def reset() -> dict:
    """重置演练：取消在途作业，全部端口恢复初始供电。

    若测线作业进行中：其他端口立即复电，受测端口保持断电直到测线作业结束才复电，
    阶段进入 resetting，期间新的测线请求被退回。
    """
    return await engine.reset()


# ============================================================ 网线测试（TDR 仿真）
@app.post("/api/cable/test", tags=["cable-test"])
async def start_cable_test(body: CableTestIn) -> dict:
    """对一个已确认断电的端口发起网线测试（四对线逐对测量，异步执行，进度走轮询）。"""
    try:
        cable = engine.start_cable_test(
            port_id=body.port_id,
            readback_delay=body.readback_delay,
            scenario=body.scenario,
            fault_pair=body.fault_pair,
            fault_distance_m=body.fault_distance_m,
        )
    except CableError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return {
        "ok": True,
        "test_id": cable.test_id,
        "port_id": cable.port_id,
        "status": cable.status,
    }


@app.post("/api/cable/stop", tags=["cable-test"])
async def stop_cable_test(port_id: Optional[str] = Query(default=None)) -> dict:
    """提前停测：标记中止，四对线未测完不出报告；受测端口保持断电。"""
    try:
        cable = engine.stop_cable_test(port_id=port_id)
    except CableError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return {
        "ok": True,
        "test_id": cable.test_id,
        "port_id": cable.port_id,
        "status": cable.status,
        "abort_requested": cable.abort_requested,
    }


@app.get("/api/cable/latest", tags=["cable-test"])
def get_latest_cable(port_id: Optional[str] = Query(default=None)) -> dict:
    """查询最近一笔测线（完成报告或中止状态）；受测口复电/重置后仍可查询。"""
    cable = engine.latest_cable(port_id=port_id)
    if cable is None:
        return {"cable": None}
    return {"cable": cable.to_dict()}
