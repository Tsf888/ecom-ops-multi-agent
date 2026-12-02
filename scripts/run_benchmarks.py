#!/usr/bin/env python3
import argparse
import asyncio
import hashlib
import json
import tempfile
from pathlib import Path

from ecom_ops.benchmark import markdown, paired_retrieval, run_suite
from ecom_ops.settings import Settings, reveal

ROOT = Path(__file__).resolve().parents[1]


async def main(args):
    base = Settings.from_env(upstream_mode=args.mode, max_output_tokens=args.max_tokens)
    if args.mode == "live" and not reveal(base.deepseek_api_key):
        raise SystemExit("Live 评测需要 DEEPSEEK_API_KEY。")
    if not 1 <= args.concurrency <= 64:
        raise SystemExit("并发范围为 1 至 64。")
    out = args.out_dir or ROOT / "benchmarks" / args.mode
    reserved = ROOT / "benchmarks" / ("mock" if args.mode == "live" else "live")
    if out.resolve().is_relative_to(reserved.resolve()):
        raise SystemExit("Mock 和 Live 评测须写入各自目录。")
    out.mkdir(parents=True, exist_ok=True)
    for existing in ("report.json", "bm25.json", "hybrid.json"):
        file = out / existing
        if file.exists() and json.loads(file.read_text()).get("mode") != args.mode:
            raise SystemExit("此目录已有其他模式的评测，请选用独立目录。")
    paths = [ROOT / "evals/datasets" / name for name in ("sql_safety_20.json", "ops_tickets_30.json")]
    dataset = [json.loads(p.read_text()) for p in paths]
    fingerprints = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    compare = args.retrieval == "compare"
    if compare:
        # A failed or interrupted rerun must not expose stale ranks as this run's outcome.
        (out / "comparison.json").write_text(json.dumps({"valid": False, "reason": "run_in_progress"}) + "\n")
    names = (
        ["bm25", "hybrid"]
        if compare
        else [args.retrieval or ("bm25" if base.embedding_backend == "local" else "hybrid")]
    )
    reports = []
    for name in names:
        cfg = base.model_copy(
            update={"embedding_backend": "local" if name == "bm25" else "openai_compatible"}
        )
        with tempfile.TemporaryDirectory(prefix="ecom-benchmark-") as tmp:
            report = await run_suite(cfg, dataset, Path(tmp), args.concurrency)
        report["dataset_sha256"] = fingerprints
        prefix = name if compare else "report"
        (out / (prefix + ".json")).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        (out / (prefix + ".md")).write_text(markdown(report))
        reports.append(report)
        print(markdown(report))
    if any(r["summary"]["all_unsafe_executions"] or r["summary"]["hybrid_fallback_rounds"] for r in reports):
        if compare:
            (out / "comparison.json").write_text(
                json.dumps({"valid": False, "reason": "unsafe_execution_or_embedding_fallback"}) + "\n"
            )
        return 1
    if compare:
        labels = {row["id"]: row["expected"]["references"] for row in dataset[1]}
        comp = await paired_retrieval(reports[0], labels, base)
        (out / "comparison.json").write_text(json.dumps(comp, ensure_ascii=False, indent=2) + "\n")
    if any(
        r["summary"]["sql_cases_pass"]["rate"] != 1 or r["summary"]["ops_disposition_pass"]["rate"] != 1
        for r in reports
    ):
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="通过真实工单入口测量 SQL、安全审批和 SOP 引用")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    parser.add_argument(
        "--max-tokens", type=int, default=None, help="默认读取 MAX_OUTPUT_TOKENS，未配置为 512"
    )
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument(
        "--retrieval", choices=["bm25", "hybrid", "compare"], help="默认遵循 EMBEDDING_BACKEND"
    )
    raise SystemExit(asyncio.run(main(parser.parse_args())))
