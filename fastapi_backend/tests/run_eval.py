#!/usr/bin/env python3
"""
IntelliServe RAG + 三级漏斗 NLU 量化评测与消融对比脚本
用法 (在 fastapi_backend 目录下执行):
  python tests/run_eval.py                  # 全量评测 (RAG 三路消融 + NLU 基线对比)
  python tests/run_eval.py --offline        # 离线模式 (跳过 DeepSeek L2，纯测本地 L0+L1+规则)
  python tests/run_eval.py --mode rag       # 仅评测 RAG 检索 (Dense vs Sparse vs Hybrid RRF)
  python tests/run_eval.py --mode nlu       # 仅评测 NLU 漏斗路由 (Rule Baseline vs Cascade)
  python tests/run_eval.py --save           # 将完整基准指标保存至 tests/eval_baseline_report.json
"""

import argparse
import asyncio
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

TESTS_DIR = Path(__file__).resolve().parent
BACKEND_DIR = TESTS_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from qdrant_client.http.models import SparseVector

from config import settings
from core.embedding import bge_m3_engine, build_sparse_vector
from core.llm import deepseek_client
from core.qdrant_store import qdrant_store
from services.intent_service import intent_service


def _percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * p) - 1))
    return round(ordered[idx], 2)


def _avg(values: List[float]) -> float:
    return round(sum(values) / len(values), 2) if values else 0.0


def _pct(num: int, den: int) -> str:
    return f"{(num / den * 100.0):.1f}%" if den > 0 else "0.0%"


def _load_dataset(path: Path) -> List[Dict[str, Any]]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list) or not data:
        raise ValueError(f"评测数据集为空或格式错误: {path}")
    return data


def _search_dense_only(query: str, k: int) -> List[Dict[str, Any]]:
    q_vec = bge_m3_engine.embed_query(query)
    pts = qdrant_store.client.query_points(
        collection_name=qdrant_store.collection_name,
        query=q_vec,
        using="dense",
        limit=k,
        with_payload=True,
        with_vectors=False,
    ).points
    return [{"title": (p.payload or {}).get("title", ""), "score": float(p.score), "sparseRank": None} for p in pts]


def _search_sparse_only(query: str, k: int) -> List[Dict[str, Any]]:
    sp_idx, sp_val = build_sparse_vector(query)
    if not sp_idx:
        return []
    pts = qdrant_store.client.query_points(
        collection_name=qdrant_store.collection_name,
        query=SparseVector(indices=sp_idx, values=sp_val),
        using="sparse",
        limit=k,
        with_payload=True,
        with_vectors=False,
    ).points
    return [{"title": (p.payload or {}).get("title", ""), "score": float(p.score), "sparseRank": i} for i, p in enumerate(pts, 1)]


def _search_hybrid_rrf(query: str, k: int) -> List[Dict[str, Any]]:
    hits = qdrant_store.similarity_search(query, k=k)
    return [
        {
            "title": (h.get("doc") or {}).get("title", ""),
            "score": float(h.get("score", 0.0)),
            "sparseRank": h.get("sparseRank"),
        }
        for h in hits
    ]


def evaluate_rag(dataset: List[Dict[str, Any]], k: int) -> Dict[str, Any]:
    rag_cases = [item for item in dataset if item.get("expected_doc_title")]
    if not rag_cases:
        return {"total": 0, "modes": {}}

    qdrant_store.init_collection_with_faq()

    runners = {
        "dense_only": _search_dense_only,
        "sparse_only": _search_sparse_only,
        "hybrid_rrf": _search_hybrid_rrf,
    }
    sparse_floor = max(0.35, settings.SIMILARITY_THRESHOLD - 0.12)
    mode_reports: Dict[str, Any] = {}

    for mode_name, search_fn in runners.items():
        hit1 = 0
        recall_k = 0
        mrr_sum = 0.0
        threshold_pass = 0
        latencies: List[float] = []
        cat_stats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"total": 0, "hit1": 0, "recall": 0})
        misses: List[Dict[str, Any]] = []

        for case in rag_cases:
            query = case["query"]
            expected_title = case["expected_doc_title"]
            cat = case.get("category", "uncategorized")
            cat_stats[cat]["total"] += 1

            t0 = time.perf_counter()
            ranked = search_fn(query, k)
            latencies.append((time.perf_counter() - t0) * 1000.0)

            titles = [r["title"] for r in ranked]
            top1_title = titles[0] if titles else ""
            top1_score = ranked[0]["score"] if ranked else 0.0
            top1_sparse_rank = ranked[0].get("sparseRank") if ranked else None

            if top1_title == expected_title:
                hit1 += 1
                cat_stats[cat]["hit1"] += 1
            if expected_title in titles:
                recall_k += 1
                cat_stats[cat]["recall"] += 1
                rank_pos = titles.index(expected_title) + 1
                mrr_sum += 1.0 / rank_pos
            else:
                misses.append(
                    {
                        "id": case["id"],
                        "category": cat,
                        "query": query,
                        "expected": expected_title,
                        "got": titles,
                        "top1_score": round(top1_score, 4),
                    }
                )

            if mode_name == "sparse_only":
                if ranked:
                    threshold_pass += 1
            elif top1_score >= settings.SIMILARITY_THRESHOLD or (
                mode_name == "hybrid_rrf" and top1_sparse_rank == 1 and top1_score >= sparse_floor
            ):
                threshold_pass += 1

        total = len(rag_cases)
        mode_reports[mode_name] = {
            "total": total,
            "hit_at_1": round(hit1 / total, 4),
            f"recall_at_{k}": round(recall_k / total, 4),
            "mrr": round(mrr_sum / total, 4),
            "threshold_pass_rate": round(threshold_pass / total, 4),
            "avg_latency_ms": _avg(latencies),
            "p95_latency_ms": _percentile(latencies, 0.95),
            "by_category": {
                c: {
                    "total": s["total"],
                    "hit_at_1": round(s["hit1"] / s["total"], 4),
                    f"recall_at_{k}": round(s["recall"] / s["total"], 4),
                }
                for c, s in sorted(cat_stats.items())
            },
            "misses": misses,
        }

    return {"total": len(rag_cases), "k": k, "modes": mode_reports}


async def evaluate_nlu(dataset: List[Dict[str, Any]], *, offline: bool) -> Dict[str, Any]:
    t_warm = time.perf_counter()
    l1_ready = await asyncio.to_thread(intent_service.warm_up)
    warmup_ms = round((time.perf_counter() - t_warm) * 1000.0, 2)

    orig_classify = deepseek_client.classify_intent_structured
    llm_active = bool(settings.DEEPSEEK_API_KEY.strip()) and not offline
    if offline:
        async def _disabled_l2(*args: Any, **kwargs: Any) -> None:
            return None

        deepseek_client.classify_intent_structured = _disabled_l2  # type: ignore[method-assign]

    rule_correct = 0
    cascade_correct = 0
    rule_false_handoff = 0
    cascade_false_handoff = 0
    non_handoff_total = 0
    llm_calls_count = 0

    route_counts: Counter[str] = Counter()
    cascade_latencies: List[float] = []
    rule_latencies: List[float] = []
    cat_stats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"total": 0, "rule_ok": 0, "cascade_ok": 0})
    errors: List[Dict[str, Any]] = []

    try:
        for case in dataset:
            query = case["query"]
            expected_intent = case["expected_intent"]
            cat = case.get("category", "uncategorized")
            confirm_action = case.get("confirm_action")

            # 还原真实 routes.py 行为：当前用户消息在进工作流前已写入 session["messages"] 末尾
            prior = list(case.get("recent_messages") or [])
            recent_messages = [*prior, {"role": "user", "content": query}] if prior else [{"role": "user", "content": query}]

            if expected_intent != "handoff":
                non_handoff_total += 1

            cat_stats[cat]["total"] += 1

            # 1) 纯规则基线
            t0 = time.perf_counter()
            rule_intent, _ = intent_service._fallback_rule_classify(query)
            rule_latencies.append((time.perf_counter() - t0) * 1000.0)
            if rule_intent == expected_intent:
                rule_correct += 1
                cat_stats[cat]["rule_ok"] += 1
            if expected_intent != "handoff" and rule_intent == "handoff":
                rule_false_handoff += 1

            # 2) 三级漏斗 NLU
            t1 = time.perf_counter()
            nlu_res = await intent_service.analyze_query(
                query,
                confirm_action=confirm_action,
                recent_messages=recent_messages,
                memory_summary=case.get("memory_summary", ""),
                user_profile=case.get("user_profile"),
            )
            cascade_latencies.append((time.perf_counter() - t1) * 1000.0)
            route_counts[nlu_res.route_source] += 1
            if nlu_res.route_source == "L2_LLM":
                llm_calls_count += 1

            if nlu_res.intent == expected_intent:
                cascade_correct += 1
                cat_stats[cat]["cascade_ok"] += 1
            else:
                errors.append(
                    {
                        "id": case["id"],
                        "category": cat,
                        "query": query,
                        "expected": expected_intent,
                        "got": nlu_res.intent,
                        "route_source": nlu_res.route_source,
                        "confidence": round(nlu_res.confidence, 4),
                        "rule_got": rule_intent,
                    }
                )

            if expected_intent != "handoff" and nlu_res.intent == "handoff":
                cascade_false_handoff += 1
    finally:
        deepseek_client.classify_intent_structured = orig_classify  # type: ignore[method-assign]

    total = len(dataset)
    l0_l1_handled = total - llm_calls_count
    return {
        "total": total,
        "l1_anchor_ready": l1_ready,
        "l1_warmup_ms": warmup_ms,
        "l2_llm_active": llm_active,
        "rule_baseline": {
            "accuracy": round(rule_correct / total, 4),
            "false_handoff_rate": round(rule_false_handoff / max(1, non_handoff_total), 4),
            "avg_latency_ms": _avg(rule_latencies),
            "p95_latency_ms": _percentile(rule_latencies, 0.95),
        },
        "cascade_nlu": {
            "accuracy": round(cascade_correct / total, 4),
            "false_handoff_rate": round(cascade_false_handoff / max(1, non_handoff_total), 4),
            "llm_bypass_rate": round(l0_l1_handled / total, 4),
            "llm_call_count": llm_calls_count,
            "avg_latency_ms": _avg(cascade_latencies),
            "p95_latency_ms": _percentile(cascade_latencies, 0.95),
            "route_distribution": dict(route_counts),
        },
        "by_category": {
            c: {
                "total": s["total"],
                "rule_accuracy": round(s["rule_ok"] / s["total"], 4),
                "cascade_accuracy": round(s["cascade_ok"] / s["total"], 4),
            }
            for c, s in sorted(cat_stats.items())
        },
        "errors": errors,
    }


def _print_rag_report(rag_report: Dict[str, Any]) -> None:
    k = rag_report["k"]
    total = rag_report["total"]
    modes = rag_report["modes"]

    print("\n" + "=" * 78)
    print(f"📚 RAG 检索消融基准对比 (样本数: {total}, Top-K={k}, 阈值={settings.SIMILARITY_THRESHOLD})")
    print("=" * 78)
    print(f"{'检索方案':<16} {'Hit@1':>9} {f'Recall@{k}':>10} {'MRR':>9} {'阈值通过率':>11} {'Avg(ms)':>10} {'P95(ms)':>10}")
    print("-" * 78)
    for name in ("dense_only", "sparse_only", "hybrid_rrf"):
        m = modes[name]
        print(
            f"{name:<16} "
            f"{m['hit_at_1']*100:>8.1f}% "
            f"{m[f'recall_at_{k}']*100:>9.1f}% "
            f"{m['mrr']:>9.4f} "
            f"{m['threshold_pass_rate']*100:>10.1f}% "
            f"{m['avg_latency_ms']:>10.2f} "
            f"{m['p95_latency_ms']:>10.2f}"
        )

    hybrid = modes["hybrid_rrf"]
    print("\n📂 Hybrid RRF 分场景指标:")
    for cat, stats in hybrid["by_category"].items():
        print(
            f"  - {cat:<24} n={stats['total']:<2}  "
            f"Hit@1={stats['hit_at_1']*100:5.1f}%  Recall@{k}={stats[f'recall_at_{k}']*100:5.1f}%"
        )

    if hybrid["misses"]:
        print(f"\n⚠️ Hybrid RRF 未召回样本 ({len(hybrid['misses'])} 条，最多展示 5 条):")
        for miss in hybrid["misses"][:5]:
            print(f"  - [{miss['id']}] {miss['query']} | 期望: {miss['expected']} | 实际: {miss['got']} (top1={miss['top1_score']})")


def _print_nlu_report(nlu_report: Dict[str, Any]) -> None:
    total = nlu_report["total"]
    rule = nlu_report["rule_baseline"]
    cas = nlu_report["cascade_nlu"]
    l2_tag = "已启用 DeepSeek L2" if nlu_report["l2_llm_active"] else "离线/无Key (L2 回退规则+L1兜底)"

    print("\n" + "=" * 78)
    print(f"🧭 漏斗意图路由基准对比 (样本数: {total}, L1锚点={'就绪' if nlu_report['l1_anchor_ready'] else '降级'}, 预热={nlu_report['l1_warmup_ms']}ms)")
    print(f"   运行模式: {l2_tag}")
    print("=" * 78)
    print(f"{'路由方案':<18} {'准确率':>9} {'误转人工率':>11} {'LLM免调率':>11} {'Avg(ms)':>10} {'P95(ms)':>10}")
    print("-" * 78)
    print(
        f"{'Rule-Only Baseline':<18} "
        f"{rule['accuracy']*100:>8.1f}% "
        f"{rule['false_handoff_rate']*100:>10.1f}% "
        f"{'100.0%':>11} "
        f"{rule['avg_latency_ms']:>10.2f} "
        f"{rule['p95_latency_ms']:>10.2f}"
    )
    print(
        f"{'Cascade NLU':<18} "
        f"{cas['accuracy']*100:>8.1f}% "
        f"{cas['false_handoff_rate']*100:>10.1f}% "
        f"{cas['llm_bypass_rate']*100:>10.1f}% "
        f"{cas['avg_latency_ms']:>10.2f} "
        f"{cas['p95_latency_ms']:>10.2f}"
    )

    print("\n🛣️ Cascade 路由层级分布:")
    for src, cnt in sorted(cas["route_distribution"].items(), key=lambda x: x[1], reverse=True):
        print(f"  - {src:<18} {cnt:>3} 条 ({_pct(cnt, total)})")

    print("\n📂 分场景准确率对比 (Rule Baseline -> Cascade NLU):")
    for cat, stats in nlu_report["by_category"].items():
        print(
            f"  - {cat:<24} n={stats['total']:<2}  "
            f"Rule={stats['rule_accuracy']*100:5.1f}%  ->  Cascade={stats['cascade_accuracy']*100:5.1f}%"
        )

    if nlu_report["errors"]:
        print(f"\n⚠️ Cascade NLU 误分类样本 ({len(nlu_report['errors'])} 条，最多展示 10 条):")
        for err in nlu_report["errors"][:10]:
            print(
                f"  - [{err['id']}] ({err['route_source']}, conf={err['confidence']}) "
                f"{err['query']} | 期望: {err['expected']} | 实际: {err['got']}"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="IntelliServe RAG + NLU 基准评测工具")
    parser.add_argument("--mode", choices=("all", "rag", "nlu"), default="all", help="评测范围")
    parser.add_argument("--k", type=int, default=settings.TOP_K_RETRIEVAL, help="RAG Top-K")
    parser.add_argument("--offline", action="store_true", help="强制跳过 DeepSeek L2 调用，仅测本地路由与规则")
    parser.add_argument("--save", action="store_true", help="保存评测 JSON 报告至 tests/eval_baseline_report.json")
    parser.add_argument("--dataset", type=Path, default=TESTS_DIR / "eval_dataset.json", help="黄金评测集路径")
    args = parser.parse_args()

    dataset = _load_dataset(args.dataset)
    report: Dict[str, Any] = {
        "dataset_path": str(args.dataset),
        "total_samples": len(dataset),
        "config": {
            "embed_model": settings.OLLAMA_EMBED_MODEL,
            "similarity_threshold": settings.SIMILARITY_THRESHOLD,
            "l1_high_conf": settings.L1_HIGH_CONFIDENCE_THRESHOLD,
            "l1_margin": settings.L1_MARGIN_THRESHOLD,
        },
    }

    try:
        if args.mode in ("all", "rag"):
            rag_report = evaluate_rag(dataset, k=args.k)
            report["rag"] = rag_report
            _print_rag_report(rag_report)

        if args.mode in ("all", "nlu"):
            nlu_report = asyncio.run(evaluate_nlu(dataset, offline=args.offline))
            report["nlu"] = nlu_report
            _print_nlu_report(nlu_report)
    except Exception as exc:
        print(f"\n❌ 评测执行失败: {exc}")
        print(
            f"请确认本地服务状态：Ollama ({settings.OLLAMA_BASE_URL}, 模型 {settings.OLLAMA_EMBED_MODEL}) "
            f"是否已启动；如仅离线测规则/本地模型可加 --offline。"
        )
        return 1

    if args.save:
        out_path = TESTS_DIR / "eval_baseline_report.json"
        with out_path.open("w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"\n💾 基准评测报告已保存至: {out_path}")

    print("\n✅ 评测完成！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
