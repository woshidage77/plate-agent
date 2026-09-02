"""PlateAgent 评测引擎

批量运行 GraphAgent 识别流水线，对比 ground truth 计算准确率。

评测指标：
    - 整体准确率（完全匹配）
    - 字符级准确率（每个位置）
    - 按条件分组准确率（clear / blur / tilt / noise）
    - 黑名单命中率
    - 平均置信度
"""

import asyncio
import json
import os
import time
import logging
from typing import Optional
from dataclasses import dataclass, field

from trpc_agent_sdk.dsl.graph import ExecutionPhase, NodeExecutionMetadata
from trpc_agent_sdk.events import LongRunningEvent
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.types import Content, Part

logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger(__name__)


def _levenshtein_distance(left: str, right: str) -> int:
    """Return insertion/deletion/substitution distance for two plate strings."""

    previous = list(range(len(right) + 1))
    for left_index, left_char in enumerate(left, start=1):
        current = [left_index]
        for right_index, right_char in enumerate(right, start=1):
            current.append(min(
                current[-1] + 1,
                previous[right_index] + 1,
                previous[right_index - 1] + (left_char != right_char),
            ))
        previous = current
    return previous[-1]


def _nearest_rank_percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, int((percentile * len(ordered) + 0.999999)))
    return ordered[min(rank - 1, len(ordered) - 1)]


def _state_from_interrupt(event: LongRunningEvent) -> dict:
    """Convert the public HITL payload into evaluator-visible partial state."""

    response = event.function_response.response
    payload = response if isinstance(response, dict) else {}
    current_plate = str(payload.get("current_plate") or payload.get("ocr_plate") or "")
    validation = payload.get("validation", {})
    return {
        "final_plate": current_plate,
        "ocr_plate": str(payload.get("ocr_plate", current_plate)),
        "validation_result": validation if isinstance(validation, dict) else {},
        "pipeline_status": "review_required",
        "route_decision": "human",
        "awaiting_human": True,
        "review_reason": str(payload.get("reason", "human_review_required")),
        "review_payload": payload,
        "artifact_dir": str(payload.get("artifact_dir", "")),
    }


@dataclass
class SingleResult:
    """单张图像的评测结果。"""
    image_id: int
    image_path: str
    ground_truth: str
    predicted: str = ""
    ocr_plate: str = ""
    ocr_source: str = ""
    ocr_candidates: list[dict] = field(default_factory=list)
    route_decision: str = ""
    pipeline_status: str = ""
    validation_result: dict = field(default_factory=dict)
    verification_status: str = ""
    awaiting_human: bool = False
    review_reason: str = ""
    correct: bool = False
    char_correct: int = 0
    char_total: int = 0
    edit_distance: int = 0
    blacklist_expected: bool = False
    blacklist_hit: bool = False
    blacklist_result: dict = field(default_factory=dict)
    full_response: str = ""
    pipeline_time_ms: float = 0.0
    error: Optional[str] = None
    error_stage: str = ""
    conditions: dict = field(default_factory=dict)
    # LLM Judge 评分（仅 --judge 模式填充）
    judge_recognition: float = -1.0
    judge_blacklist: float = -1.0
    judge_response: float = -1.0
    judge_reasons: dict = field(default_factory=dict)


@dataclass
class EvalReport:
    """评测汇总报告。"""
    total: int = 0
    correct: int = 0
    accuracy: float = 0.0
    char_accuracy: float = 0.0
    char_error_rate: float = 0.0
    avg_time_ms: float = 0.0
    p95_time_ms: float = 0.0
    successful_runs: int = 0
    system_errors: int = 0
    review_required: int = 0
    pipeline_success_rate: float = 0.0
    automatic_decisions: int = 0
    automatic_correct: int = 0
    automatic_coverage: float = 0.0
    automatic_precision: float = 0.0
    incorrect_predictions: int = 0
    reviewed_incorrect: int = 0
    over_reviewed_correct: int = 0
    error_interception_rate: float = 0.0
    by_condition: dict = field(default_factory=dict)
    blacklist_hits: int = 0
    blacklist_total: int = 0
    details: list[SingleResult] = field(default_factory=list)
    # LLM Judge 汇总
    avg_judge_recognition: float = -1.0
    avg_judge_blacklist: float = -1.0
    avg_judge_response: float = -1.0
    judge_enabled: bool = False


class PlateEvaluator:
    """批量评测器。

    使用示例：
        evaluator = PlateEvaluator(
            gt_path="eval/dataset/ground_truth.json",
            session_service=session_service,
            memory_service=memory_service,
        )
        report = await evaluator.run()
        print(f"Accuracy: {report.accuracy:.1%}")
    """

    def __init__(
        self,
        gt_path: str,
        session_service,
        memory_service,
        app_name: str = "plate_eval",
    ):
        self.gt_path = gt_path
        self.session_service = session_service
        self.memory_service = memory_service
        self.app_name = app_name

        with open(gt_path, "r", encoding="utf-8") as f:
            self.ground_truth = json.load(f)

    async def run_single(self, item: dict) -> SingleResult:
        """对单张图像运行识别流水线。"""
        from agent.graph_agent import recognition_agent

        runner = Runner(
            app_name=self.app_name,
            agent=recognition_agent,
            session_service=self.session_service,
            memory_service=self.memory_service,
            close_session_service_on_close=False,
            close_memory_service_on_close=False,
        )

        image_path = item["image"]
        ground_truth = item["plate_number"]
        session_id = f"eval_{item['id']}"

        # 确保绝对路径：ground truth 中的相对路径基于项目根目录
        if not os.path.isabs(image_path):
            project_root = os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)
            ))
            image_path = os.path.join(project_root, image_path)

        message = "请识别这张车牌图片"
        user_content = Content(parts=[Part.from_text(text=message)])

        session_state: dict = {}
        interrupt_state: dict = {}
        error: Optional[str] = None
        error_stage = ""
        start = time.perf_counter()

        try:
            await self.session_service.create_session(
                app_name=self.app_name,
                user_id="eval_user",
                session_id=session_id,
                state={"image_path": image_path},
            )

            async for event in runner.run_async(
                user_id="eval_user",
                session_id=session_id,
                new_message=user_content,
            ):
                if isinstance(event, LongRunningEvent):
                    interrupt_state = _state_from_interrupt(event)
                    continue

                node_metadata = NodeExecutionMetadata.from_event(event)
                if (
                    node_metadata
                    and node_metadata.phase == ExecutionPhase.ERROR
                    and error is None
                ):
                    error_stage = str(node_metadata.node_id or "graph_node")
                    error = str(node_metadata.error or "graph node failed")

            session = await self.session_service.get_session(
                app_name=self.app_name,
                user_id="eval_user",
                session_id=session_id,
            )
            if session and session.state:
                session_state = dict(session.state)
            # A paused graph has not emitted its graph-complete state delta yet.
            # The LongRunningEvent is the public source of truth until resume.
            if interrupt_state:
                session_state.update(interrupt_state)

            if not session_state.get("pipeline_status") and error is None:
                error = "graph finished without a public pipeline state"
                error_stage = "graph_state"

            if interrupt_state.get("artifact_dir"):
                from agent.graph_nodes import cleanup_artifact_dir

                cleaned = cleanup_artifact_dir(interrupt_state["artifact_dir"])
                session_state["artifacts_cleaned"] = cleaned
                if cleaned:
                    session_state["artifact_dir"] = ""

        except Exception as e:
            logger.exception("识别失败: %s", image_path)
            error = f"{type(e).__name__}: {e}"
            error_stage = "runner"
        finally:
            try:
                await runner.close()
            except Exception as close_error:
                logger.warning("Runner close failed: %s", close_error)

        elapsed_ms = (time.perf_counter() - start) * 1000

        predicted = str(session_state.get("final_plate", ""))
        pipeline_status = str(session_state.get("pipeline_status", ""))
        state_error = str(session_state.get("error_message", ""))
        if state_error and error is None:
            error = state_error
            error_stage = str(session_state.get("error_stage", "pipeline"))

        # 计算正确性
        correct = (predicted == ground_truth)
        char_correct = sum(
            1 for i, c in enumerate(predicted)
            if i < len(ground_truth) and c == ground_truth[i]
        )
        char_total = len(ground_truth)
        edit_distance = _levenshtein_distance(predicted, ground_truth)

        full_response = str(session_state.get("last_response", ""))
        blacklist_result = session_state.get("blacklist_result", {})
        if not isinstance(blacklist_result, dict):
            blacklist_result = {}
        blacklist_hit = bool(
            blacklist_result.get("status") == "ok" and blacklist_result.get("hit")
        )

        expected_value = item.get("blacklist_expected")
        if expected_value is None:
            try:
                from agent.knowledge.loader import find_blacklist_exact

                expected_value = find_blacklist_exact(ground_truth) is not None
            except Exception as authority_error:
                logger.warning("Cannot resolve blacklist ground truth: %s", authority_error)
                expected_value = False

        return SingleResult(
            image_id=item["id"],
            image_path=item["image"],
            ground_truth=ground_truth,
            predicted=predicted,
            ocr_plate=str(session_state.get("ocr_plate", "")),
            ocr_source=str(session_state.get("ocr_source", "")),
            ocr_candidates=list(session_state.get("ocr_candidates", [])),
            route_decision=str(session_state.get("route_decision", "")),
            pipeline_status=pipeline_status,
            validation_result=dict(session_state.get("validation_result", {})),
            verification_status=str(session_state.get("verification_status", "")),
            awaiting_human=bool(session_state.get("awaiting_human", False)),
            review_reason=str(session_state.get("review_reason", "")),
            correct=correct,
            char_correct=char_correct,
            char_total=char_total,
            edit_distance=edit_distance,
            blacklist_expected=bool(expected_value),
            blacklist_hit=blacklist_hit,
            blacklist_result=blacklist_result,
            full_response=full_response,
            pipeline_time_ms=elapsed_ms,
            error=error,
            error_stage=error_stage,
            conditions=item.get("conditions", {}),
        )

    async def run(
        self,
        limit: Optional[int] = None,
        verbose: bool = True,
        judge: Optional["LLMJudge"] = None,
    ) -> EvalReport:
        """批量运行评测。

        Args:
            limit: 限制评测数量（None=全部）
            verbose: 是否打印进度

        Returns:
            EvalReport: 完整评测报告
        """
        items = self.ground_truth[:limit] if limit else self.ground_truth
        report = EvalReport(total=len(items))

        for item in items:
            if verbose:
                print(f"  [{item['id']:02d}/{len(items)}] {item['plate_number']} ... ", end="", flush=True)

            result = await self.run_single(item)
            report.details.append(result)

            if verbose:
                if result.error:
                    status = f"ERROR ({result.error_stage}: {result.error})"
                elif result.awaiting_human:
                    status = f"REVIEW (got: {result.predicted})"
                else:
                    status = "OK" if result.correct else f"MISS (got: {result.predicted})"
                print(f"{status}  {result.pipeline_time_ms:.0f}ms")

        # 汇总
        report.correct = sum(1 for r in report.details if r.correct)
        report.accuracy = report.correct / report.total if report.total > 0 else 0.0

        total_char_correct = sum(r.char_correct for r in report.details)
        total_char = sum(r.char_total for r in report.details)
        report.char_accuracy = total_char_correct / total_char if total_char > 0 else 0.0
        total_edit_distance = sum(r.edit_distance for r in report.details)
        report.char_error_rate = total_edit_distance / total_char if total_char > 0 else 0.0

        report.system_errors = sum(1 for r in report.details if r.error)
        report.successful_runs = report.total - report.system_errors
        report.review_required = sum(1 for r in report.details if r.awaiting_human)
        report.pipeline_success_rate = (
            report.successful_runs / report.total if report.total > 0 else 0.0
        )
        automatic_results = [
            r for r in report.details if not r.error and not r.awaiting_human
        ]
        report.automatic_decisions = len(automatic_results)
        report.automatic_correct = sum(1 for r in automatic_results if r.correct)
        report.automatic_coverage = (
            report.automatic_decisions / report.successful_runs
            if report.successful_runs > 0
            else 0.0
        )
        report.automatic_precision = (
            report.automatic_correct / report.automatic_decisions
            if report.automatic_decisions > 0
            else 0.0
        )
        report.incorrect_predictions = sum(
            1 for r in report.details if not r.error and not r.correct
        )
        report.reviewed_incorrect = sum(
            1 for r in report.details
            if not r.error and r.awaiting_human and not r.correct
        )
        report.over_reviewed_correct = sum(
            1 for r in report.details
            if not r.error and r.awaiting_human and r.correct
        )
        report.error_interception_rate = (
            report.reviewed_incorrect / report.incorrect_predictions
            if report.incorrect_predictions > 0
            else 1.0
        )

        timings = [r.pipeline_time_ms for r in report.details]
        report.avg_time_ms = (
            sum(timings) / report.total
            if report.total > 0
            else 0.0
        )
        report.p95_time_ms = _nearest_rank_percentile(timings, 0.95)

        # 按条件分组
        for r in report.details:
            cond_type = r.conditions.get("type", "unknown")
            if cond_type not in report.by_condition:
                report.by_condition[cond_type] = {"total": 0, "correct": 0}
            report.by_condition[cond_type]["total"] += 1
            if r.correct:
                report.by_condition[cond_type]["correct"] += 1

        # ── LLM Judge 评分 ──
        if judge is not None:
            report.judge_enabled = True
            print("\n  [Judge] LLM 评测中...")
            from eval.judge import JudgeScores
            for i, r in enumerate(report.details):
                if verbose:
                    print(f"    [{i+1:02d}/{report.total}] judging {r.ground_truth} ... ", end="", flush=True)
                try:
                    scores = await judge.evaluate_all(
                        ground_truth=r.ground_truth,
                        predicted=r.predicted,
                        blacklist_result=r.blacklist_result if r.blacklist_result else None,
                        full_response=r.full_response,
                    )
                    r.judge_recognition = scores.recognition_score
                    r.judge_blacklist = scores.blacklist_score
                    r.judge_response = scores.response_score
                    r.judge_reasons = {
                        "recognition": scores.recognition_reason,
                        "blacklist": scores.blacklist_reason,
                        "response": scores.response_reason,
                    }
                    if verbose:
                        print(f"rec={scores.recognition_score:.1f}")
                except Exception as e:
                    logger.error("Judge 评测失败: %s", e)
                    if verbose:
                        print(f"error: {e}")

            # 汇总 Judge 评分
            valid_rec = [r.judge_recognition for r in report.details if r.judge_recognition >= 0]
            valid_bl = [r.judge_blacklist for r in report.details if r.judge_blacklist >= 0]
            valid_resp = [r.judge_response for r in report.details if r.judge_response >= 0]
            report.avg_judge_recognition = sum(valid_rec) / len(valid_rec) if valid_rec else -1.0
            report.avg_judge_blacklist = sum(valid_bl) / len(valid_bl) if valid_bl else -1.0
            report.avg_judge_response = sum(valid_resp) / len(valid_resp) if valid_resp else -1.0

        # 黑名单
        report.blacklist_total = sum(1 for r in report.details if r.blacklist_expected)
        report.blacklist_hits = sum(
            1 for r in report.details
            if r.blacklist_expected and r.blacklist_hit
        )

        return report



