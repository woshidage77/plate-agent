"""Run one PlateAgent recognition graph and expose lifecycle/state evidence.

This script is intentionally model-free: it exercises the deterministic graph
entry point and prints node errors, human-review interrupts, and the final
Session state. It is useful when a batch evaluation reports an empty result.

Usage:
    python -m scripts.diagnose_recognition eval/dataset/test_plates/plate_001.jpg
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from uuid import uuid4

from trpc_agent_sdk.dsl.graph import ExecutionPhase, NodeExecutionMetadata
from trpc_agent_sdk.events import LongRunningEvent
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.types import Content, FunctionResponse, Part


async def diagnose(image_path: Path, corrected_plate: str | None = None) -> int:
    from agent.graph_agent import recognition_agent

    resolved_image = image_path.resolve()
    if not resolved_image.is_file():
        print(f"ERROR image does not exist: {resolved_image}")
        return 2

    app_name = "plate_diagnose"
    user_id = "diagnose_user"
    session_id = f"diagnose_{uuid4().hex}"
    # Use the same configured services as the application/evaluator so this
    # diagnostic also catches persistence/configuration differences.
    from agent.session_manager import create_memory_service, create_session_service

    session_service = create_session_service(use_redis=False)
    memory_service = create_memory_service(use_redis=False)
    runner = Runner(
        app_name=app_name,
        agent=recognition_agent,
        session_service=session_service,
        memory_service=memory_service,
    )

    await session_service.create_session(
        app_name=app_name,
        user_id=user_id,
        session_id=session_id,
        state={"image_path": str(resolved_image)},
    )

    interrupt_seen = False
    interrupt_event: LongRunningEvent | None = None
    node_error_seen = False
    try:
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=Content(parts=[Part.from_text(text="识别这张车牌图片")]),
        ):
            if isinstance(event, LongRunningEvent):
                interrupt_seen = True
                interrupt_event = event
                print("INTERRUPT")
                print(json.dumps(event.function_response.response, ensure_ascii=False, indent=2))
                continue

            metadata = NodeExecutionMetadata.from_event(event)
            if metadata is None:
                continue
            if metadata.phase == ExecutionPhase.START:
                print(f"NODE START {metadata.node_id}")
            elif metadata.phase == ExecutionPhase.COMPLETE:
                print(f"NODE DONE  {metadata.node_id}")
            elif metadata.phase == ExecutionPhase.ERROR:
                node_error_seen = True
                print(f"NODE ERROR {metadata.node_id}: {metadata.error}")

        if interrupt_event is not None and corrected_plate:
            print(f"RESUME approved corrected_plate={corrected_plate}")
            resume_content = Content(
                role="user",
                parts=[Part(function_response=FunctionResponse(
                    id=interrupt_event.function_response.id,
                    name=interrupt_event.function_response.name,
                    response={
                        "status": "approved",
                        "corrected_plate": corrected_plate,
                    },
                ))],
            )
            interrupt_seen = False
            async for event in runner.run_async(
                user_id=user_id,
                session_id=session_id,
                new_message=resume_content,
            ):
                if isinstance(event, LongRunningEvent):
                    interrupt_seen = True
                    print("INTERRUPT AGAIN")
                    continue
                metadata = NodeExecutionMetadata.from_event(event)
                if metadata is None:
                    continue
                if metadata.phase == ExecutionPhase.START:
                    print(f"NODE START {metadata.node_id}")
                elif metadata.phase == ExecutionPhase.COMPLETE:
                    print(f"NODE DONE  {metadata.node_id}")
                elif metadata.phase == ExecutionPhase.ERROR:
                    node_error_seen = True
                    print(f"NODE ERROR {metadata.node_id}: {metadata.error}")
    finally:
        session = await session_service.get_session(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
        )
        state = dict(session.state) if session and session.state else {}
        public_state = {
            key: value for key, value in state.items() if not key.startswith("_trpc_graph_")
        }
        print("SESSION STATE")
        print(json.dumps(public_state, ensure_ascii=False, indent=2, default=str))
        await runner.close()

    if node_error_seen:
        return 1
    if interrupt_seen:
        return 3
    if not state.get("pipeline_status"):
        print("ERROR graph finished without pipeline_status")
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("image", type=Path)
    parser.add_argument(
        "--approve",
        dest="corrected_plate",
        help="If interrupted, resume with this human-confirmed plate",
    )
    args = parser.parse_args()
    return asyncio.run(diagnose(args.image, corrected_plate=args.corrected_plate))


if __name__ == "__main__":
    raise SystemExit(main())
