"""控制层命令行：让外置总控（会话里的强 agent / 脚本 / 模型服务）逐步驱动编排。

典型一轮：

    python -m control.cli submit --goal "调研三家竞品的定价并给出结论"
    python -m control.cli show <id> plan-request      # 看系统给了什么能力
    python -m control.cli plan <id> --file plan.json  # 交计划
    python -m control.cli advance <id>                # 跑到等验收
    python -m control.cli review <id> --file r.json   # 交验收
    python -m control.cli advance <id>                # 收尾

每条命令都立刻返回，不阻塞等待——总控可以在两次命令之间做任意长的事情。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from control.orchestrator import Orchestrator
from control.planner import PlanError, validate_plan, validate_review
from runtime.bootstrap import DEFAULT_DATA_DIR, build_runtime

PHASE_LABEL = {
    "planning": "等计划",
    "running": "执行中",
    "reviewing": "等验收",
    "done": "已完成",
    "aborted": "已中止",
    "failed": "失败",
}


def _build(data_dir: Path) -> Orchestrator:
    rt = build_runtime(data_dir, session_id="control")
    return Orchestrator(
        rt.session,
        root=data_dir / "control",
        capabilities=rt.capabilities(),
    )


def _render(orch) -> str:
    lines = [
        f"编排 {orch.id}  [{PHASE_LABEL.get(orch.phase, orch.phase)}]  {orch.goal}",
    ]
    counts = orch.counts()
    lines.append(
        f"步骤 {len(orch.steps)}：成功 {counts['ok']} / 失败 {counts['failed']} / "
        f"跳过 {counts['skipped']} / 待跑 {counts['pending']}    轮次 {orch.rounds}/{orch.max_rounds}"
    )
    for s in orch.steps:
        cost = f"{s.consumed:g}" if s.consumed else "-"
        dep = f" ← {','.join(s.depends_on)}" if s.depends_on else ""
        lines.append(f"  [{s.status:<7}] {s.step_id} {s.capability}{dep}  额度 {cost}")
        if s.error:
            lines.append(f"            ! {s.error}")
        if s.output:
            text = json.dumps(s.output, ensure_ascii=False)
            lines.append(f"            → {text[:400]}{'…' if len(text) > 400 else ''}")
    tail = orch.log[-1] if orch.log else None
    if tail:
        lines.append(f"最近事件：{tail.get('event')} {json.dumps({k: v for k, v in tail.items() if k not in ('ts', 'event')}, ensure_ascii=False)[:200]}")
    review = orch.review
    if orch.phase == "done" and review and review.get("answer"):
        lines.append(f"验收答复：{review['answer']}")
    return "\n".join(lines)


def cmd_submit(args) -> int:
    orch = _build(args.data_dir).submit(args.goal, max_steps=args.max_steps)
    print(f"已提交编排 {orch.id}")
    print(f"计划请求：{args.data_dir / 'control' / orch.id / 'plan_request.json'}")
    return 0


def cmd_show(args) -> int:
    orch_repo = _build(args.data_dir)
    path = (
        orch_repo.bridge.plan_request_path(args.orch_id)
        if args.kind == "plan-request"
        else orch_repo.bridge.review_request_path(args.orch_id)
    )
    payload = orch_repo.bridge.read_json(path)
    if payload is None:
        print(f"还没有 {args.kind}：{path}")
        return 0
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_plan(args) -> int:
    orch_repo = _build(args.data_dir)
    raw = json.loads(Path(args.file).read_text(encoding="utf-8"))
    try:
        steps, _ = validate_plan(raw, orch_repo.capabilities, orch_repo.max_steps)
    except PlanError as exc:
        print(f"计划被拒：{exc}")
        return 2
    orch_repo.bridge.write_json(orch_repo.bridge.plan_path(args.orch_id), raw)
    print(f"计划已写入，共 {len(steps)} 步：{', '.join(s.step_id for s in steps)}")
    return 0


def cmd_review(args) -> int:
    orch_repo = _build(args.data_dir)
    raw = json.loads(Path(args.file).read_text(encoding="utf-8"))
    try:
        review = validate_review(raw)
    except PlanError as exc:
        print(f"验收被拒：{exc}")
        return 2
    orch_repo.bridge.write_json(orch_repo.bridge.review_path(args.orch_id), review)
    print(f"验收已写入：action={review['action']}")
    return 0


def cmd_advance(args) -> int:
    orch_repo = _build(args.data_dir)
    try:
        orch = orch_repo.advance(args.orch_id)
    except FileNotFoundError as exc:
        print(str(exc))
        return 1
    if args.json:
        print(json.dumps(orch.summary(), ensure_ascii=False, indent=2))
    else:
        print(_render(orch))
    return 0


def cmd_status(args) -> int:
    orch_repo = _build(args.data_dir)
    try:
        orch = orch_repo.load(args.orch_id)
    except FileNotFoundError as exc:
        print(str(exc))
        return 1
    if args.json:
        print(json.dumps(orch.summary(), ensure_ascii=False, indent=2))
    else:
        print(_render(orch))
    return 0


def cmd_list(args) -> int:
    rows = _build(args.data_dir).list(limit=args.limit)
    if not rows:
        print("暂无编排记录")
        return 0
    for orch in rows:
        counts = orch.counts()
        print(
            f"{orch.id}  [{PHASE_LABEL.get(orch.phase, orch.phase)}]  "
            f"ok {counts['ok']} / failed {counts['failed']}  {orch.goal[:50]}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="control.cli", description="目标级编排的命令行驱动")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("submit", help="提交一个目标，等总控出计划")
    p.add_argument("--goal", required=True)
    p.add_argument("--max-steps", type=int, default=None)
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("show", help="查看 plan_request / review_request")
    p.add_argument("orch_id")
    p.add_argument("kind", choices=["plan-request", "review-request"])
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("plan", help="写入计划")
    p.add_argument("orch_id")
    p.add_argument("--file", required=True)
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("review", help="写入验收结论")
    p.add_argument("orch_id")
    p.add_argument("--file", required=True)
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("advance", help="推进一步")
    p.add_argument("orch_id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_advance)

    p = sub.add_parser("status", help="查看编排状态")
    p.add_argument("orch_id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("list", help="列出近期编排")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=cmd_list)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
