"""Run all three experiments offline on evaluation_data/pr_diff_100.jsonl."""
import argparse
import json
import os
import sys


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from evoagent.evaluation.experiments import (  # noqa: E402
    AccuracyExperimentSuite,
    ControlledExperimentClient,
    ControlledSkillReviewer,
    SkillEvolutionExperimentSuite,
    prepare_controlled_experiment_cases,
)
from evoagent.evaluation.harness import load_jsonl  # noqa: E402
from evoagent.evaluation.v2 import (  # noqa: E402
    FairAblationSuite,
    experiment_reviewer_factories,
)
from evoagent.evaluation.skill_evolution import SkillEvolutionEngine  # noqa: E402


def render_summary(report):
    def pct(value):
        return "N/A" if value is None else "%.2f%%" % (100.0 * value)

    def number(value, fmt):
        return "N/A" if value is None else fmt % value

    lines = [
        "# EvoReview 受控集实验结果", "",
        "> 执行模式：`controlled-offline-no-llm`。本报告没有调用大模型，",
        "> 只验证确定性规则、Agent 编排计数和 Skill 选择门禁。", "",
        "## 数据", "",
        "- 总样本数为 %s" % report["dataset"]["cases"],
        "- Train / Validation / Holdout 按仓库隔离，样本数为 "
        "%(train)d / %(validation)d / %(holdout)d" % report["dataset"]["split_counts"], "",
        "## 实验一：规则基线", "",
        "样本修复只做静态检查。未执行仓库行为测试，不能据此认定修复已通过验证。", "",
        "| Precision | Recall | F1 | 高风险召回 | Clean accuracy | 静态修复通过率 |",
        "|---:|---:|---:|---:|---:|---:|",
    ]
    first = report["experiment_one"]["metrics"]
    lines.append("| %s | %s | %s | %s | %s | %s |" % tuple(
        pct(first[name]) for name in (
            "precision", "recall", "f1", "high_risk_recall", "clean_accuracy",
            "static_repair_rate",
        )
    ))
    lines.extend([
        "", "已匹配问题中，严重度完全一致率为 %s，达到标注等级的比例为 %s。" % (
            pct(first.get("severity_accuracy")), pct(first.get("severity_threshold_rate")),
        ),
        "", "## 实验二：受控离线五臂消融", "",
        "| 实验臂 | Precision | Recall | F1 | 高风险召回 | Clean accuracy | 无效评论/PR | 模拟角色调用/PR |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for name in (
        "single-llm", "single-llm-scanner", "multi-llm-no-critic",
        "full-agentic", "full-agentic-evolved-skill",
    ):
        metrics = report["experiment_two"]["arms"][name]["metrics"]
        lines.append(
            "| `%s` | %s | %s | %s | %s | %s | %s | %s |" % (
                name, pct(metrics["precision"]), pct(metrics["recall"]),
                pct(metrics["f1"]), pct(metrics["high_risk_recall"]),
                pct(metrics["clean_accuracy"]), number(metrics["invalid_comments_per_pr"], "%.4f"),
                number(metrics["average_llm_calls_per_pr"], "%.2f"),
            )
        )
    comparisons = report["experiment_two"]["comparisons"]
    lines.append("")
    for key, label in (
        ("scanner_vs_single", "Scanner 相对单模型"),
        ("multi_agent_vs_single_scanner", "多 Agent 相对单模型加 Scanner"),
        ("critic_vs_no_critic", "加入 Critic"),
        ("evolved_skill_vs_full_agentic", "使用进化后的 Skill"),
    ):
        if key in comparisons:
            delta = comparisons[key]["f1"]["delta"]
            change = "N/A" if delta is None else "%+.2f 个百分点" % (delta * 100)
            lines.append("- %s的留出集 F1 变化为 %s" % (label, change))
    lines.extend([
        "",
        "## 实验三：Skill 自进化", "",
        "| 实验臂 | Precision | Recall | F1 | 高风险召回 | Clean accuracy |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    skill_run = report["experiment_three"]["runs"][0]
    for name in ("static-skill", "evolved-skill", "random-feedback-skill"):
        metrics = skill_run["arms"][name]["metrics"]
        lines.append("| `%s` | %s | %s | %s | %s | %s |" % (
            name, pct(metrics["precision"]), pct(metrics["recall"]),
            pct(metrics["f1"]), pct(metrics["high_risk_recall"]),
            pct(metrics["clean_accuracy"]),
        ))
    first_round = skill_run["rounds"][0]
    evolved = first_round.get("evolved", first_round)
    learned = evolved.get("learned_rule_ids", [])
    lines.extend([
        "", "- 第 1 轮学习规则为 %s" % (", ".join(learned) or "N/A"),
        "- 第 1 轮验证结果为 %s" % evolved["decision"],
        "- 留出集准入结果为 %s" % skill_run["release_gate"]["evolved_skill"]["decision"], "",
    ])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run accuracy, orchestration ablation and Skill controls without an LLM."
    )
    parser.add_argument(
        "--dataset", default=os.path.join(ROOT, "evaluation_data", "pr_diff_100.jsonl"),
    )
    parser.add_argument("--bootstrap-iterations", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20260819)
    parser.add_argument(
        "--output", default=os.path.join(
            ROOT, "output", "controlled-experiments", "evaluation.json",
        ),
    )
    args = parser.parse_args()
    original = load_jsonl(args.dataset)
    cases = prepare_controlled_experiment_cases(original)

    experiment_one = AccuracyExperimentSuite().run_controlled(cases)
    skill_suite = SkillEvolutionExperimentSuite(
        lambda artifact: ControlledSkillReviewer(artifact, cases),
        minimum_real_cases=100,
        min_validation_f1_improvement=.01,
        max_rounds=3,
        repeats=1,
        bootstrap_iterations=args.bootstrap_iterations,
        random_seed=args.seed,
        require_production_ready=False,
    )
    experiment_three = skill_suite.run(
        cases, SkillEvolutionEngine.empty_artifact("controlled-review"),
    )
    evolved_artifact = experiment_three["runs"][0]["final_artifacts"]["evolved"]

    client = ControlledExperimentClient()
    experiment_two = FairAblationSuite(
        experiment_reviewer_factories(client, 40, evolved_artifact),
        client.model, 4096,
        require_production_ready=False,
        bootstrap_iterations=args.bootstrap_iterations,
        bootstrap_seed=args.seed,
    ).run(cases)
    report = {
        "schema_version": 1,
        "execution_mode": "controlled-offline-no-llm",
        "model": None,
        "dataset": {
            "path": os.path.abspath(args.dataset),
            "cases": len(cases),
            "split_counts": {
                split: sum(item["split"] == split for item in cases)
                for split in ("train", "validation", "holdout")
            },
        },
        "experiment_one": experiment_one,
        "experiment_two": experiment_two,
        "experiment_three": experiment_three,
        "claim_scope": (
            "This run validates deterministic rules, orchestration accounting and Skill "
            "selection gates. It is not evidence about any large language model."
        ),
    }
    output = os.path.abspath(args.output)
    os.makedirs(os.path.dirname(output), exist_ok=True)
    summary_path = os.path.join(os.path.dirname(output), "summary.md")
    report["summary_markdown"] = summary_path
    with open(output, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    with open(summary_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(render_summary(report))
    print(output)


if __name__ == "__main__":
    main()
