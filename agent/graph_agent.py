"""PlateAgent GraphAgent — seven-node recognition and review workflow.

The Graph control flow mirrors real data dependencies:

    preprocess -> locate -> recognize -> validate
                                         |
                    +--------------------+--------------------+
                    |                    |                    |
                 human                verify               output/error
                    |                    |
                    +------ human <-----+
                              |
                           output

The vertical-projection segmentation tool remains available to the chat Agent
for experiments, but it is not presented as a mandatory OCR dependency until
an evaluation proves that its output improves recognition.
"""

from trpc_agent_sdk.agents import LlmAgent
from trpc_agent_sdk.dsl.graph import GraphAgent, NodeConfig, StateGraph
from trpc_agent_sdk.models import OpenAIModel
from trpc_agent_sdk.tools import FunctionTool

from .config import get_model_config
from .graph_nodes import (
    format_output_node,
    human_review_node,
    llm_verify_node,
    locate_node,
    preprocess_node,
    recognize_node,
    validate_result_node,
)
from .graph_state import PlateState
from .tools.knowledge import tool_lookup_confusion, tool_query_history, tool_search_blacklist
from .tools.locate import tool_color_locate, tool_morphology_locate
from .tools.preprocess import (
    tool_affine_correct,
    tool_binarize_otsu,
    tool_edge_detect_canny,
    tool_gaussian_blur,
    tool_grayscale,
)
from .tools.recognize import tool_tesseract_ocr
from .tools.segment import tool_vertical_projection


def _create_chat_agent() -> LlmAgent:
    """Create the flexible chat/tool entry point."""

    api_key, base_url, model_name = get_model_config()
    model = OpenAIModel(model_name=model_name, api_key=api_key, base_url=base_url)

    tools = [
        FunctionTool(tool_gaussian_blur),
        FunctionTool(tool_grayscale),
        FunctionTool(tool_binarize_otsu),
        FunctionTool(tool_edge_detect_canny),
        FunctionTool(tool_affine_correct),
        FunctionTool(tool_morphology_locate),
        FunctionTool(tool_color_locate),
        FunctionTool(tool_vertical_projection),
        FunctionTool(tool_tesseract_ocr),
        FunctionTool(tool_search_blacklist),
        FunctionTool(tool_lookup_confusion),
        FunctionTool(tool_query_history),
    ]

    return LlmAgent(
        name="plate_chat",
        description="PlateAgent chat entry point for explanations and registered tools",
        model=model,
        instruction=(
            "你是 PlateAgent 对话助手。车牌识别必须使用确定性识别流水线；"
            "不要把向量候选描述为权威黑名单命中，也不要声称文本模型看过图片。"
            "一般问题直接简洁回答。"
        ),
        tools=tools,
    )


def _route_after_validate(state: PlateState) -> str:
    """Route using the explicit decision produced by validate_result_node."""

    decision = state.get("route_decision", "error")
    return decision if decision in {"human", "verify", "output", "error"} else "error"


def _route_after_verify(state: PlateState) -> str:
    """Only evidence marked verified may bypass human review."""

    return "output" if state.get("verification_status") == "verified" else "human"


def _build_recognition_graph() -> StateGraph:
    """Build the seven-node deterministic recognition/review graph."""

    graph = StateGraph(PlateState)

    graph.add_node(
        "preprocess",
        preprocess_node,
        config=NodeConfig(
            name="preprocess",
            description="为定位生成降噪、灰度、二值和边缘图，同时保留原图",
        ),
    )
    graph.add_node(
        "locate",
        locate_node,
        config=NodeConfig(
            name="locate",
            description="在检测图上找候选坐标，并从原始彩色图裁剪车牌区域",
        ),
    )
    graph.add_node(
        "recognize",
        recognize_node,
        config=NodeConfig(
            name="recognize",
            description="对定位后的车牌区域生成并选择Tesseract OCR候选",
        ),
    )
    graph.add_node(
        "validate",
        validate_result_node,
        config=NodeConfig(
            name="validate",
            description="确定性车牌格式与置信度校验",
        ),
    )
    graph.add_node(
        "human_review",
        human_review_node,
        config=NodeConfig(
            name="human_review",
            description="格式非法或证据不足时interrupt暂停并等待人工回填",
        ),
    )
    graph.add_node(
        "llm_verify",
        llm_verify_node,
        config=NodeConfig(
            name="llm_verify",
            description="收集混淆候选；没有视觉证据时转人工，不自动改字",
        ),
    )
    graph.add_node(
        "format_output",
        format_output_node,
        config=NodeConfig(
            name="format_output",
            description="校验后输出并执行权威黑名单精确查询",
        ),
    )

    graph.set_entry_point("preprocess")
    graph.set_finish_point("format_output")

    graph.add_edge("preprocess", "locate")
    graph.add_edge("locate", "recognize")
    graph.add_edge("recognize", "validate")
    graph.add_conditional_edges(
        "validate",
        _route_after_validate,
        {
            "human": "human_review",
            "verify": "llm_verify",
            "output": "format_output",
            "error": "format_output",
        },
    )
    graph.add_conditional_edges(
        "llm_verify",
        _route_after_verify,
        {
            "human": "human_review",
            "output": "format_output",
        },
    )
    graph.add_edge("human_review", "format_output")

    return graph


def create_graph_agent() -> GraphAgent:
    """Create the PlateAgent recognition workflow."""

    return GraphAgent(
        name="plate_recognition",
        description="车牌识别PoC：预处理->定位裁剪->OCR->校验->{候选/人工}复核->输出",
        graph=_build_recognition_graph().compile(),
    )


root_agent = _create_chat_agent()
recognition_agent = create_graph_agent()
