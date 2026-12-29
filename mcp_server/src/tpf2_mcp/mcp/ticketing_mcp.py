"""MCP tool contracts for Phase 2 native B+ passenger ticketing & dynamic overflow rerouting."""
from __future__ import annotations

from tpf2_mcp.services.ticketing import TicketingService

_OD_PAIR_SCHEMA = {
    "oneOf": [
        {
            "type": "array",
            "minItems": 2,
            "maxItems": 2,
            "items": {"type": "integer", "minimum": 1},
        },
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "origin_group_id": {"type": "integer", "minimum": 1},
                "dest_group_id": {"type": "integer", "minimum": 1},
            },
            "required": ["origin_group_id", "dest_group_id"],
        },
    ]
}

TICKETING_TOOLS = [
    {
        "name": "get_passenger_ticketing_status",
        "title": "获取客票与动态余座分流状态",
        "description": (
            "读取原生 B+ 客票与动态余座分流系统的实时运行状态：当前模式（OFF/SHADOW/ACTIVE）、Hook 与线程熔断健康度、"
            "预约账本闭环计数（Pending/Waiting/Leaving/Matched/Released）、分流与防抢客门禁统计、单批寻路耗时、"
            "已补全站名与线路名的近期分流决策，以及可选的平行走廊实时候车与净余座概览。只读操作，不会修改游戏状态。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "include_corridors": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否附带全网受控客运铁路平行走廊与停站净余座概览（默认 true）。",
                },
            },
            "required": [],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "schema_version": {"type": "integer"},
                "available": {"type": "boolean"},
            },
            "required": ["schema_version", "available"],
        },
    },
    {
        "name": "get_passenger_ticketing_corridors",
        "title": "获取客运铁路平行走廊与实时余座",
        "description": (
            "按 B+ 有向区间模型实时查询受控客运铁路线的停站候车人数、下一班列车净余座及可用平行替代线路余座，"
            "支持按 line_id、仅看拥堵走廊（only_congested）或仅看存在平行替代线（only_parallel）过滤，用于定位客流积压区间与标定分流白名单。只读。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "line_id": {"type": "integer", "minimum": 1, "description": "可选，仅返回指定源线路 ID。"},
                "only_congested": {"type": "boolean", "default": False, "description": "仅返回源线净余座为 0 或候车≥50 的拥堵走廊。"},
                "only_parallel": {"type": "boolean", "default": False, "description": "仅返回存在平行客运铁路替代线的走廊。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
            },
            "required": [],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "schema_version": {"type": "integer"},
                "total_corridors": {"type": "integer"},
            },
            "required": ["schema_version", "total_corridors"],
        },
    },
    {
        "name": "configure_passenger_ticketing",
        "title": "配置客票与动态余座分流策略",
        "description": (
            "通过原生 Controller IPC 热更新客票分流模式（off/shadow/active）与参数（无需重启游戏）。"
            "shadow 为纯只读观测；active 仅对源线下一班有向区段净余座为 0 的首程铁路旅客触发隔离二次寻路，并严格保证 C2 < C_other - mode_margin 不抢客至私家车/步行。"
            "未传出的数值参数会沿用当前生效配置；推荐实机参数 max_cost_ratio=1.50, max_cost_delta=450, mode_margin=1.0。"
            "传 dry_run=true 可仅校验参数不实际下发。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["off", "shadow", "active"],
                    "description": "目标运行模式：off 关闭、shadow 影子观测、active 主动余座分流。",
                },
                "max_cost_ratio": {
                    "type": "number",
                    "minimum": 1.0,
                    "maximum": 10.0,
                    "description": "替代线路允许的最大代价比 k（默认沿用当前配置或 1.50）。",
                },
                "max_cost_delta": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 100000.0,
                    "description": "替代线路允许的最大绝对代价增量 Δmax（默认沿用当前配置或 450.0）。",
                },
                "mode_margin": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 10000.0,
                    "description": "防抢客安全边际 ε，确保 C2 <= C_other - ε（默认 1.0）。",
                },
                "safety_margin": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 500,
                    "description": "安全留座余量 S（默认 0）。",
                },
                "pending_ttl_ms": {
                    "type": "integer",
                    "minimum": 5000,
                    "maximum": 3600000,
                    "description": "Pending 预约超时时间（仿真毫秒，默认 600000 即 10 分钟）。",
                },
                "od_allowlist": {
                    "type": "array",
                    "maxItems": 32,
                    "items": _OD_PAIR_SCHEMA,
                    "description": "可选 OD 站组白名单（最多 32 对，传空数组 [] 清空并恢复全网）。",
                },
                "line_allowlist": {
                    "type": "array",
                    "maxItems": 32,
                    "items": {"type": "integer", "minimum": 1},
                    "description": "可选源线路 ID 白名单（最多 32 条，传空数组 [] 清空并恢复全网）。",
                },
                "reset_stats": {
                    "type": "boolean",
                    "default": False,
                    "description": "应用配置时是否同步清零统计计数器。",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "为 true 时仅校验并预览负载，不向游戏发送 IPC。",
                },
            },
            "required": ["mode"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "schema_version": {"type": "integer"},
                "ok": {"type": "boolean"},
            },
            "required": ["schema_version", "ok"],
        },
    },
]

TICKETING_TOOL_NAMES = {tool["name"] for tool in TICKETING_TOOLS}
TICKETING_WRITES = {"configure_passenger_ticketing"}

__all__ = ["TicketingService", "TICKETING_TOOLS", "TICKETING_TOOL_NAMES", "TICKETING_WRITES"]
