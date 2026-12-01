"""
快慢双路径之慢路径执行器：有界并发 Tool-Calling Agent (Bounded Tool-Calling Executor)
核心设计原则（对齐工业级 Agent 规范）：
1. 读自由、写受控：只读工具 (query_order / search_knowledge / check_after_sales_eligibility) 允许单轮并发调用；
   写操作 (request_refund_card) 严禁直接改库，只允许触发并移交至 LangGraph interrupt() 人工确认卡片门控。
2. 有界预算：严格限制 max_steps (默认 3) 与单工具超时，超出步数强制收敛输出，杜绝死循环与 Token 爆炸。
"""

import asyncio
import json
import time
from typing import Any, Dict, List, Optional, Tuple

from config import settings
from core.llm import deepseek_client
from core.qdrant_store import qdrant_store
from services.order_service import order_service
from workflow.state import Hit

AGENT_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "query_order",
            "description": "只读查询归属当前客户的订单详情、商品明细、实付金额与最新快递物流轨迹。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id_or_keyword": {
                        "type": "string",
                        "description": "订单编号（如 ORD-2026-8801）或商品关键词/别名（如 扫地机器人、降噪耳机）",
                    }
                },
                "required": ["order_id_or_keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "只读检索 XX商城售后服务与退换货政策知识库（支持按子问题拆词多次或并发检索）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "需要检索的政策子问题或核心关键词",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "返回条款条数（1~5，默认3）",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_after_sales_eligibility",
            "description": "只读核验订单的 7 天无理由退货期、会员退货运费补贴、15 天免费换新/1 年联保资格以及退款审批门槛。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id_or_keyword": {
                        "type": "string",
                        "description": "订单编号或商品关键词",
                    }
                },
                "required": ["order_id_or_keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_refund_card",
            "description": "触发退款二次确认卡片门控（写操作安全边界）。不会直接执行扣款，仅在客户明确提出立即退款/退货退款时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id_or_keyword": {
                        "type": "string",
                        "description": "待退款的订单编号或商品关键词",
                    },
                },
                "required": ["order_id_or_keyword"],
            },
        },
    },
]

_TOOL_AGENT_SYSTEM_PROMPT = (
    "你是 XX商城 的资深售后智能体规划器，负责处理包含多个诉求或需要跨系统取证的复杂客户咨询。\n"
    "请遵守以下执行纪律：\n"
    "1. 如需同时查询订单物流、检索售后条款或核验保修/退换资格，请在单轮中并发调用多个只读工具收集完整证据，避免串行浪费轮次；\n"
    "2. 严格依据工具返回的真实订单数据与知识库条款逐条作答，严禁编造订单号、金额、时效或服务承诺；\n"
    "3. 写操作安全边界：只有当客户明确要求“立即发起/提交退款或退货退款”时才调用 request_refund_card；"
    "若客户只是咨询政策、运费或询问“能不能退/怎么修”，严禁调用 request_refund_card；\n"
    "4. 信息收集完毕后，直接给出清晰、分点、有温度的中文回复。"
)


def _safe_parse_args(raw_args: Any) -> Dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if not isinstance(raw_args, str) or not raw_args.strip():
        return {}
    try:
        parsed = json.loads(raw_args)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


async def _run_single_tool(
    tool_call: Dict[str, Any],
    *,
    user_profile: Dict[str, Any],
) -> Dict[str, Any]:
    fn = tool_call.get("function") or {}
    name = fn.get("name", "")
    args = _safe_parse_args(fn.get("arguments"))
    timeout_sec = settings.AGENT_TOOL_TIMEOUT_SECONDS

    async def _dispatch() -> Dict[str, Any]:
        if name == "query_order":
            kw = str(args.get("order_id_or_keyword") or "").strip()
            order = await asyncio.to_thread(order_service.detect_and_query_order, kw, user_profile)
            if not order:
                return {"tool": name, "ok": True, "order_id": None, "payload": {"found": False, "message": "未命中归属当前客户的订单"}}
            summary = order_service.format_order_summary_text(order)
            return {
                "tool": name,
                "ok": True,
                "order_id": order.get("orderId"),
                "payload": {"found": True, "orderId": order.get("orderId"), "summary": summary},
            }

        if name == "search_knowledge":
            q = str(args.get("query") or "").strip()
            raw_k = args.get("top_k", settings.TOP_K_RETRIEVAL)
            try:
                k = max(1, min(5, int(raw_k)))
            except Exception:
                k = settings.TOP_K_RETRIEVAL

            raw_hits = await asyncio.to_thread(qdrant_store.similarity_search, q, k=k)
            filtered: List[Hit] = qdrant_store.format_filtered_hits(raw_hits)
            return {
                "tool": name,
                "ok": True,
                "hits": filtered,
                "payload": {
                    "count": len(filtered),
                    "clauses": [{"title": h["title"], "score": h["score"], "content": h["snippet"]} for h in filtered],
                },
            }

        if name == "check_after_sales_eligibility":
            kw = str(args.get("order_id_or_keyword") or "").strip()
            elig = await asyncio.to_thread(order_service.check_after_sales_eligibility, kw, user_profile)
            return {
                "tool": name,
                "ok": True,
                "order_id": elig.get("orderId") if elig.get("found") else None,
                "payload": elig,
            }

        if name == "request_refund_card":
            kw = str(args.get("order_id_or_keyword") or "").strip()
            order = await asyncio.to_thread(order_service.detect_and_query_order, kw, user_profile)
            if not order:
                return {
                    "tool": name,
                    "ok": True,
                    "refund_gate": False,
                    "payload": {"accepted": False, "message": "未找到归属当前客户的有效订单，请提示用户提供准确订单编号"},
                }
            return {
                "tool": name,
                "ok": True,
                "refund_gate": True,
                "order_id": order.get("orderId"),
                "payload": {
                    "accepted": True,
                    "orderId": order.get("orderId"),
                    "message": "已通过安全门控校验，即将移交 LangGraph interrupt() 弹出退款确认卡片",
                },
            }

        return {"tool": name, "ok": False, "payload": {"error": f"未知或未授权的工具: {name}"}}

    try:
        result = await asyncio.wait_for(_dispatch(), timeout=timeout_sec)
    except Exception as exc:
        result = {"tool": name, "ok": False, "payload": {"error": f"工具执行异常: {type(exc).__name__}: {exc}"}}

    result["tool_call_id"] = tool_call.get("id", "")
    return result


async def run_bounded_tool_agent(
    *,
    user_message: str,
    rewritten_query: str,
    user_profile: Optional[Dict[str, Any]],
    memory_summary: str,
    recent_messages: Optional[List[Dict[str, Any]]],
    initial_intent: str,
) -> Dict[str, Any]:
    """
    执行有界并发 Tool-Calling 循环（最多 settings.AGENT_MAX_STEPS 轮）：
    返回字段可直接合并至 LangGraph AgentState。
    """
    profile = user_profile or {}
    recent_order = profile.get("recentOrder") if isinstance(profile.get("recentOrder"), dict) else {}
    bound_oid = profile.get("orderId") or recent_order.get("orderId") or "暂无"

    user_context = (
        f"客户称呼：{profile.get('name') or profile.get('userName') or '尊敬的客户'}\n"
        f"会员等级：{profile.get('vipLevel') or profile.get('tier') or '普通会员'}\n"
        f"画像关联订单号：{bound_oid}\n"
        f"历史摘要：{memory_summary.strip() or '无'}\n"
        f"NLU 语境改写：{rewritten_query or user_message}\n"
        f"原始客户提问：{user_message}"
    )

    turns = deepseek_client.extract_recent_turns(
        recent_messages,
        current_user_message=user_message,
        max_history=4,
    )
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": _TOOL_AGENT_SYSTEM_PROMPT},
        *turns,
        {"role": "user", "content": user_context},
    ]

    max_steps = max(1, settings.AGENT_MAX_STEPS)
    hits_by_id: Dict[str, Hit] = {}
    resolved_order_id: Optional[str] = None
    traces: List[str] = []
    final_reply: Optional[str] = None
    refund_gate_triggered = False

    def _build_result(
        *,
        intent: str = initial_intent,
        reply: Optional[str] = None,
        handoff: bool = False,
    ) -> Dict[str, Any]:
        sorted_hits = sorted(hits_by_id.values(), key=lambda x: x["score"], reverse=True)[: settings.TOP_K_RETRIEVAL]
        out: Dict[str, Any] = {
            "intent": intent,
            "order_id": resolved_order_id,
            "hits": sorted_hits,
            "handoff": handoff,
            "trace": traces,
        }
        if reply is not None:
            out["reply"] = reply
        return out

    for step in range(1, max_steps + 1):
        res = await deepseek_client.chat_with_tools(messages, tools=AGENT_TOOLS, tool_choice="auto")
        if not res.ok:
            traces.append(f"bounded_agent[step{step}]: LLM 调用失败 ({res.error})，终止循环")
            break

        if not res.tool_calls:
            final_reply = res.content
            traces.append(f"bounded_agent[step{step}]: 直接收敛生成答复 ({res.latency_ms}ms)")
            break

        if res.assistant_message:
            messages.append(res.assistant_message)

        t_tools = time.perf_counter()
        outcomes = await asyncio.gather(
            *[_run_single_tool(tc, user_profile=profile) for tc in res.tool_calls]
        )
        tools_ms = int((time.perf_counter() - t_tools) * 1000)
        tool_names: List[str] = []

        for out in outcomes:
            tool_names.append(out["tool"])
            if out.get("order_id"):
                resolved_order_id = out["order_id"]
            for h in out.get("hits") or []:
                prev = hits_by_id.get(h["id"])
                if prev is None or h["score"] > prev["score"]:
                    hits_by_id[h["id"]] = h
            if out.get("refund_gate"):
                refund_gate_triggered = True

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": out["tool_call_id"],
                    "content": json.dumps(out["payload"], ensure_ascii=False),
                }
            )

        mode_tag = "并发调用" if len(tool_names) > 1 else "调用"
        traces.append(
            f"bounded_agent[step{step}]: {mode_tag} [{', '.join(tool_names)}] (LLM={res.latency_ms}ms, Tools={tools_ms}ms)"
        )

        if refund_gate_triggered and resolved_order_id:
            traces.append(
                f"bounded_agent: 捕获写操作 request_refund_card，移交订单 [{resolved_order_id}] 至 order_refund interrupt() 安全门控"
            )
            return _build_result(intent="退款申请与审批")

    # 达到 max_steps 仍未产文：强制无工具收敛调用，防死循环
    if not final_reply and len(messages) > 2:
        messages.append(
            {
                "role": "user",
                "content": "已达到工具调用步数上限，请立即停止调用任何工具，直接基于上述已获取的事实给出完整准确的最终答复。",
            }
        )
        conv_res = await deepseek_client.chat_with_tools(messages, tools=None, tool_choice=None)
        if conv_res.ok and conv_res.content:
            final_reply = conv_res.content
            traces.append(f"bounded_agent[converge]: 达到 max_steps={max_steps} 步数封顶，强制收敛输出 ({conv_res.latency_ms}ms)")

    if final_reply:
        return _build_result(reply=final_reply)

    traces.append("bounded_agent[escalation]: 未能收敛有效答复，升级人工坐席兜底")
    return _build_result(handoff=True)
