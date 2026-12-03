"""请求/响应数据模型。"""
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class ValidateIn(BaseModel):
    """方案校验入参：剩余电源预算 + 拟断电端口。"""

    budget_w: float = Field(..., gt=0, le=100000, description="剩余电源可承担的 PoE 功率预算（W）")
    port_ids: list[str] = Field(default_factory=list, description="拟断电的端口 ID 列表")


class ExecuteIn(ValidateIn):
    """执行断电入参：在校验参数之外附加样例交换机的时序/故障模拟参数。"""

    delay_min: float = Field(0.3, ge=0, le=10, description="单端口断电延迟下限（秒）")
    delay_max: float = Field(1.2, ge=0, le=10, description="单端口断电延迟上限（秒）")
    restore_delay: float = Field(0.5, ge=0, le=10, description="单端口恢复供电基础延迟（秒）")
    fault_port_id: Optional[str] = Field(None, description="指定必然断电失败的端口；空表示无故障")
    fault_mode: Literal["timeout", "rejected"] = Field(
        "timeout", description="失败模拟类型：超时无响应 / 指令被拒"
    )

    @field_validator("fault_port_id", mode="before")
    @classmethod
    def _empty_string_to_none(cls, value):
        if value is None or value == "":
            return None
        return str(value)

    @model_validator(mode="after")
    def _delay_range_valid(self):
        if self.delay_max < self.delay_min:
            raise ValueError("断电延迟上限不能小于下限")
        return self


class CableTestIn(BaseModel):
    """网线测试（TDR 仿真）入参。

    仅允许对已确认断电（off / testing）的端口发起；同一时刻全机只测一个端口；
    四对线（pair 1..4）在同一次连续断电中按序测完，每对之间等待可配置的回读延迟。
    """

    port_id: str = Field(..., min_length=1, description="受测端口 ID（必须已确认断电）")
    readback_delay: float = Field(
        0.4, ge=0, le=10, description="每对线故障回波的模拟回读延迟（秒），可在线调整"
    )
    scenario: Literal["auto", "normal", "open", "short"] = Field(
        "auto", description="测线场景：auto 随机故障 / normal 全正常 / open 指定开路 / short 指定短路"
    )
    fault_pair: Optional[Literal["1", "2", "3", "4"]] = Field(
        None, description="open/short 场景下指定的故障线对（1-4）；空则由样例交换机随机选一对"
    )
    fault_distance_m: Optional[float] = Field(
        None, ge=0, le=100000, description="指定故障点离交换机的距离（米）；空则随机，且不超过线缆长度"
    )

    @field_validator("port_id", "fault_pair", mode="before")
    @classmethod
    def _empty_string_to_none(cls, value):
        if value is None or value == "":
            return None
        return str(value)
