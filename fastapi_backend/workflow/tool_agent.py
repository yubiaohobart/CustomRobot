"""
快慢双路径之慢路径执行器：LangGraph 子图 + @tool + ToolNode 有界并发 Agent
1. 原生子图：局部 StateGraph (无 Checkpointer) 注册 "agent" 与 "tools" (ToolNode)，
   利用内置 tools_condition 与写门控条件边实现 START -> agent <-> tools -> END。
2. 声明式工具：使用 @tool 与 convert_to_openai_tool 自动导出 AGENT_TOOLS Schema，
   客户画像仅通过 RunnableConfig 注入，对大模型不可见。
3. 有界与安全：request_refund_card 命中后立即退出子图移交主图 interrupt()；
   严格受 max_steps 与单工具超时约束，超步强制无工具收敛输出。
"""

import asyncio
import json
from typing import Annotated, Any, Dict, List, Optional, Tuple, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition

from config import settings
from core.llm import deepseek_client
from core.qdrant_store import qdrant_store
from services.order_service import order_service
from workflow.state import Hit


async def _fetch_owned_order(
    order_id_or_keyword: str,
    config: RunnableConfig,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    cfg = (config or {}).get("configurable") or {}
    profile = cfg.get("user_profile") if isinstance(cfg.get("user_profile"), dict) else {}
    kw = (order_id_or_keyword or "").strip()
    if not kw:
        return profile, None
    order = await asyncio.wait_for(
        asyncio.to_thread(order_service.detect_and_query_order, kw, profile),
        timeout=settings.AGENT_TOOL_TIMEOUT_SECONDS,
    )
    return profile, order


@tool
async def query_order(
    order_id_or_keyword: Annotated[str, "订单编号（如 ORD-2026-8801）或商品关键词/别名（如 扫地机器人、降噪耳机）"],
    config: RunnableConfig,
) -> str:
    """只读查询归属当前客户的订单详情、商品明细、实付金额与最新快递物流轨迹。"""
    _, order = await _fetch_owned_order(order_id_or_keyword, config)
    if not order:
        return json.dumps({"found": False, "message": "未命中归属当前客户的订单"}, ensure_ascii=False)
    return json.dumps(
        {"found": True, "orderId": order.get("orderId"), "summary": order_service.format_order_summary_text(order)},
        ensure_ascii=False,
    )


@tool
async def search_knowledge(
    query: Annotated[str, "需要检索的政策子问题或核心关键词"],
    config: RunnableConfig,
    top_k: Annotated[int, "返回条款条数（1~5，默认3）"] = 3,
) -> str:
    """只读检索 XX商城售后服务与退换货政策知识库（支持按子问题拆词多次或并发检索）。"""
    del config
    try:
        k = max(1, min(5, int(top_k)))
    except Exception:
        k = settings.TOP_K_RETRIEVAL

    raw_hits = await asyncio.wait_for(
        asyncio.to_thread(qdrant_store.similarity_search, query.strip(), k=k),
        timeout=settings.AGENT_TOOL_TIMEOUT_SECONDS,
    )
    filtered: List[Hit] = qdrant_store.format_filtered_hits(raw_hits)
    return json.dumps(
        {
            "count": len(filtered),
            "clauses": [
                {"id": h["id"], "title": h["title"], "score": h["score"], "content": h["snippet"]}
                for h in filtered
            ],
        },
        ensure_ascii=False,
    )


@tool
async def check_after_sales_eligibility(
    order_id_or_keyword: Annotated[str, "订单编号或商品关键词"],
    config: RunnableConfig,
) -> str:
    """只读核验订单的 7 天无理由退货期、会员退货运费补贴、15 天免费换新/1 年联保资格以及退款审批门槛。"""
    profile, order = await _fetch_owned_order(order_id_or_keyword, config)
    elig = order_service.check_after_sales_eligibility(order_id_or_keyword, profile, order=order)
    return json.dumps(elig, ensure_ascii=False)


@tool
async def request_refund_card(
    order_id_or_keyword: Annotated[str, "待退款的订单编号或商品关键词"],
    config: RunnableConfig,
) -> str:
    """触发退款二次确认卡片门控（写操作安全边界）。不会直接执行扣款，仅在客户明确提出立即退款/退货退款时调用。"""
    _, order = await _fetch_owned_order(order_id_or_keyword, config)
    if not order:
        return json.dumps(
            {"accepted": False, "refundGate": False, "message": "未找到归属当前客户的有效订单，请提示用户提供准确订单编号"},
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "accepted": True,
            "refundGate": True,
            "orderId": order.get("orderId"),
            "message": "已通过安全门控校验，即将移交 LangGraph interrupt() 弹出退款确认卡片",
        },
        ensure_ascii=False,
    )


_TOOLS = [query_order, search_knowledge, check_after_sales_eligibility, request_refund_card]
AGENT_TOOLS: List[Dict[str, Any]] = [convert_to_openai_tool(t) for t in _TOOLS]

_TOOL_AGENT_SYSTEM_PROMPT = (
    "你是 XX商城 的资深售后智能体规划器，负责处理包含多个诉求或需要跨系统取证的复杂客户咨询。\n"
    "请遵守以下执行纪律：\n"
    "1. 如需同时查询订单物流、检索售后条款或核验保修/退换资格，请在单轮中并发调用多个只读工具收集完整证据，避免串行浪费轮次；\n"
    "2. 严格依据工具返回的真实订单数据与知识库条款逐条作答，严禁编造订单号、金额、时效或服务承诺；\n"
    "3. 写操作安全边界：只有当客户明确要求“立即发起/提交退款或退货退款”时才调用 request_refund_card；"
    "若客户只是咨询政策、运费或询问“能不能退/怎么修”，严禁调用 request_refund_card；\n"
    "4. 信息收集完毕后，直接给出清晰、分点、有温度的中文回复。"
)


def _safe_parse_json(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


class _ToolAgentState(TypedDict, total=False):
    messages: Annotated[List[AnyMessage], add_messages]
    step: int
    max_steps: int
    reply: Optional[str]
    handoff: bool
    trace: List[str]


def _to_openai_messages(lc_messages: List[AnyMessage]) -> List[Dict[str, Any]]:
    oai: List[Dict[str, Any]] = []
    for msg in lc_messages:
        if isinstance(msg, SystemMessage):
            oai.append({"role": "system", "content": str(msg.content or "")})
        elif isinstance(msg, AIMessage):
            item: Dict[str, Any] = {"role": "assistant", "content": str(msg.content or "")}
            if getattr(msg, "tool_calls", None):
                item["tool_calls"] = [
                    {
                        "id": tc.get("id", ""),
                        "type": "function",
                        "function": {"name": tc.get("name", ""), "arguments": json.dumps(tc.get("args") or {}, ensure_ascii=False)},
                    }
                    for tc in msg.tool_calls
                ]
            oai.append(item)
        elif isinstance(msg, ToolMessage):
            oai.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id,
                    "content": msg.content if isinstance(msg.content, str) else json.dumps(msg.content, ensure_ascii=False),
                }
            )
        else:
            oai.append({"role": "user", "content": str(msg.content or "")})
    return oai


async def _agent_llm_node(state: _ToolAgentState) -> Dict[str, Any]:
    step = int(state.get("step") or 0) + 1
    max_steps = max(1, int(state.get("max_steps") or settings.AGENT_MAX_STEPS))
    traces = list(state.get("trace") or [])
    oai_messages = _to_openai_messages(list(state.get("messages") or []))

    if step > max_steps:
        converge_prompt = "已达到工具调用步数上限，请立即停止调用任何工具，直接基于上述已获取的事实给出完整准确的最终答复。"
        oai_messages.append({"role": "user", "content": converge_prompt})
        conv_res = await deepseek_client.chat_with_tools(oai_messages, tools=None, tool_choice=None)
        if conv_res.ok and conv_res.content:
            traces.append(f"bounded_agent[converge]: 达到 max_steps={max_steps} 步数封顶，强制收敛输出 ({conv_res.latency_ms}ms)")
            return {"messages": [HumanMessage(content=converge_prompt), AIMessage(content=conv_res.content)], "reply": conv_res.content, "trace": traces}
        traces.append("bounded_agent[escalation]: 强制收敛失败，升级人工坐席兜底")
        return {"handoff": True, "trace": traces}

    res = await deepseek_client.chat_with_tools(oai_messages, tools=AGENT_TOOLS, tool_choice="auto")
    if not res.ok:
        traces.append(f"bounded_agent[step{step}]: LLM 调用失败 ({res.error})，升级人工坐席兜底")
        return {"step": step, "handoff": True, "trace": traces}

    if not res.tool_calls:
        traces.append(f"bounded_agent[step{step}]: 直接收敛生成答复 ({res.latency_ms}ms)")
        return {"messages": [AIMessage(content=res.content)], "step": step, "reply": res.content, "trace": traces}

    tool_calls = [
        {
            "id": tc.get("id", ""),
            "name": (tc.get("function") or {}).get("name", ""),
            "args": _safe_parse_json((tc.get("function") or {}).get("arguments")),
            "type": "tool_call",
        }
        for tc in res.tool_calls
    ]
    names = [tc["name"] for tc in tool_calls]
    mode_tag = "ToolNode并发" if len(names) > 1 else "ToolNode调用"
    traces.append(f"bounded_agent[step{step}]: {mode_tag} [{', '.join(names)}] (LLM={res.latency_ms}ms)")
    return {"messages": [AIMessage(content=res.content or "", tool_calls=tool_calls)], "step": step, "trace": traces}


def _route_after_tools(state: _ToolAgentState) -> str:
    for msg in reversed(state.get("messages") or []):
        if not isinstance(msg, ToolMessage):
            break
        parsed = _safe_parse_json(msg.content)
        if parsed.get("refundGate") and parsed.get("orderId"):
            return "end"
    return "agent"


_sub_builder = StateGraph(_ToolAgentState)
_sub_builder.add_node("agent", _agent_llm_node)
_sub_builder.add_node("tools", ToolNode(_TOOLS, handle_tool_errors=True))
_sub_builder.add_edge(START, "agent")
_sub_builder.add_conditional_edges("agent", tools_condition)
_sub_builder.add_conditional_edges("tools", _route_after_tools, {"agent": "agent", "end": END})
_TOOL_AGENT_GRAPH = _sub_builder.compile()


def _extract_tool_artifacts(messages: List[AnyMessage]) -> Tuple[Optional[str], List[Hit], bool]:
    resolved_order_id: Optional[str] = None
    hits_by_id: Dict[str, Hit] = {}
    refund_gate = False

    for msg in messages:
        if not isinstance(msg, ToolMessage):
            continue
        parsed = _safe_parse_json(msg.content)
        if parsed.get("orderId"):
            resolved_order_id = parsed["orderId"]
        if parsed.get("refundGate"):
            refund_gate = True
        for clause in parsed.get("clauses") or []:
            cid = clause.get("id")
            if not cid:
                continue
            hit: Hit = {
                "id": cid,
                "title": clause.get("title", ""),
                "score": float(clause.get("score") or 0.0),
                "snippet": clause.get("content", ""),
            }
            prev = hits_by_id.get(cid)
            if prev is None or hit["score"] > prev["score"]:
                hits_by_id[cid] = hit

    sorted_hits = sorted(hits_by_id.values(), key=lambda x: x["score"], reverse=True)[: settings.TOP_K_RETRIEVAL]
    return resolved_order_id, sorted_hits, refund_gate


async def run_bounded_tool_agent(
    *,
    user_message: str,
    rewritten_query: str,
    user_profile: Optional[Dict[str, Any]],
    memory_summary: str,
    recent_messages: Optional[List[Dict[str, Any]]],
    initial_intent: str,
) -> Dict[str, Any]:
    """执行基于 LangGraph 子图 (agent <-> ToolNode) 的有界并发循环，返回主图 AgentState 增量"""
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

    turns = deepseek_client.extract_recent_turns(recent_messages, current_user_message=user_message, max_history=4)
    initial_messages: List[AnyMessage] = [SystemMessage(content=_TOOL_AGENT_SYSTEM_PROMPT)]
    initial_messages.extend(
        AIMessage(content=t["content"]) if t["role"] == "assistant" else HumanMessage(content=t["content"])
        for t in turns
    )
    initial_messages.append(HumanMessage(content=user_context))

    max_steps = max(1, settings.AGENT_MAX_STEPS)
    final_state = await _TOOL_AGENT_GRAPH.ainvoke(
        {"messages": initial_messages, "step": 0, "max_steps": max_steps, "trace": []},
        config={"recursion_limit": max(12, max_steps * 3 + 4), "configurable": {"user_profile": profile}},
    )

    resolved_order_id, sorted_hits, refund_gate = _extract_tool_artifacts(final_state.get("messages") or [])
    traces = list(final_state.get("trace") or [])
    reply = final_state.get("reply")
    handoff = bool(final_state.get("handoff"))
    intent = initial_intent

    if refund_gate and resolved_order_id:
        intent = "退款申请与审批"
        traces.append(f"bounded_agent: 捕获写操作 request_refund_card，移交订单 [{resolved_order_id}] 至 order_refund interrupt() 安全门控")
    elif not reply and not handoff:
        traces.append("bounded_agent[escalation]: 未能收敛有效答复，升级人工坐席兜底")
        handoff = True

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
