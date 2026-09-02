"""PlateAgent Graph State — deterministic recognition and review state.

GraphAgent 中每个节点都接收 State，返回 dict 增量更新。
State 是节点间唯一的通信方式——没有全局变量、没有共享内存。

Each field has one meaning so evaluation can distinguish OCR, verification,
human review, and final business output.
"""

from typing import Any

from trpc_agent_sdk.dsl.graph import State


class PlateState(State):
    """车牌识别流水线的完整状态。

    Current data contract:
        image_path -> preprocess_output -> locate_output -> ocr_plate
        -> validation_result -> {human_review | llm_verify | output}
        -> final_plate
    """

    # 输入
    image_path: str = ""

    # 预处理
    preprocess_output: str = ""
    preprocess_artifacts: dict[str, str] = {}
    artifact_dir: str = ""
    artifacts_cleaned: bool = False

    # 定位
    locate_output: str = ""
    locate_region: dict[str, Any] = {}
    locate_status: str = ""

    # 分割工具保留为实验能力，但不再伪装成主链必需输入
    segment_chars: list[str] = []

    # 识别
    ocr_plate: str = ""
    ocr_source: str = ""
    ocr_candidates: list[dict[str, Any]] = []
    recognize_chars: list[dict[str, Any]] = []
    """Expanded Tesseract token confidences, one item per output character.
    [{"char": "京", "confidence": 0.92, "needs_verify": False}, ...]"""

    needs_llm_verify: bool = False
    """是否有字符置信度 < 0.85"""

    # 确定性校验与路由
    validation_result: dict[str, Any] = {}
    route_decision: str = ""
    pipeline_status: str = "pending"
    error_stage: str = ""
    error_message: str = ""

    # VLM / 候选复核
    verification_candidates: list[dict[str, Any]] = []
    verification_status: str = "not_started"
    vlm_result: dict[str, Any] = {}

    # Human-in-the-loop
    awaiting_human: bool = False
    """Whether graph execution is waiting for a human correction."""

    low_confidence_chars: list[dict[str, Any]] = []
    review_reason: str = ""
    review_status: str = "not_required"

    # 最终结果
    final_plate: str = ""
    blacklist_result: dict[str, Any] = {}
