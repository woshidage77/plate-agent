"""SSE recognition plus a real human-review interrupt/resume endpoint."""
import json
import uuid
import logging
from pathlib import Path
from typing import AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException
from sse_starlette.sse import EventSourceResponse
from trpc_agent_sdk.dsl.graph import EventUtils
from trpc_agent_sdk.dsl.graph._constants import STATE_KEY_PENDING_INTERRUPT_ID
from trpc_agent_sdk.events import LongRunningEvent
from trpc_agent_sdk.runners import Runner
from trpc_agent_sdk.types import Content, FunctionResponse, Part

from server.schemas import RecognizeRequest, RecognizeReviewRequest
from server.dependencies import get_runner, get_app_name
from agent.graph_agent import recognition_agent

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["recognize"])

_PROJECT_ROOT = Path(__file__).parent.parent.parent


def _resolve_path(image_path: str) -> str:
    """Resolve an existing image while enforcing the local PoC path boundary."""

    candidate = Path(image_path)
    resolved = candidate.resolve() if candidate.is_absolute() else (_PROJECT_ROOT / candidate).resolve()
    try:
        resolved.relative_to(_PROJECT_ROOT.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="image_path must be inside the PlateAgent project") from exc
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="image file not found")
    if resolved.suffix.lower() not in {".jpg", ".jpeg", ".png", ".bmp", ".webp"}:
        raise HTTPException(status_code=400, detail="unsupported image type")
    return str(resolved)


def _create_recognition_runner(chat_runner) -> Runner:
    """Create a short-lived Graph runner without closing shared services."""

    return Runner(
        app_name=get_app_name(),
        agent=recognition_agent,
        session_service=chat_runner.session_service,
        memory_service=chat_runner.memory_service,
        close_session_service_on_close=False,
        close_memory_service_on_close=False,
    )


async def _stream_recognize_events(
    runner,
    app_name: str,
    user_id: str,
    session_id: str,
    user_content: Content,
) -> AsyncGenerator[dict, None]:
    review_required = False
    stream_error = False

    try:
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=user_content,
        ):
            if isinstance(event, LongRunningEvent):
                review_required = True
                response = event.function_response.response
                payload = response if isinstance(response, dict) else {"value": response}
                yield {
                    "event": "review_required",
                    "data": json.dumps({
                        "session_id": session_id,
                        "interrupt_id": event.function_response.id,
                        **payload,
                    }, ensure_ascii=False),
                }
                continue

            if EventUtils.is_graph_event(event):
                continue

            if not event.content or not event.content.parts:
                continue

            if event.partial:
                for part in event.content.parts:
                    if part.text:
                        yield {
                            "event": "text_delta",
                            "data": json.dumps({"content": part.text}, ensure_ascii=False),
                        }
                continue

            for part in event.content.parts:
                if part.thought:
                    continue

                if part.function_call:
                    yield {
                        "event": "tool_call",
                        "data": json.dumps({
                            "name": part.function_call.name,
                            "args": part.function_call.args,
                        }, ensure_ascii=False),
                    }

                elif part.function_response:
                    resp = part.function_response.response
                    resp_str = json.dumps(resp, ensure_ascii=False) if isinstance(resp, dict) else str(resp)
                    yield {
                        "event": "tool_result",
                        "data": json.dumps({
                            "name": part.function_response.name,
                            "result": resp_str[:500],
                        }, ensure_ascii=False),
                    }

                elif part.text:
                    yield {
                        "event": "text_delta",
                        "data": json.dumps({"content": part.text}, ensure_ascii=False),
                    }

    except Exception as e:
        stream_error = True
        logger.exception("recognition pipeline error: %s", e)
        yield {
            "event": "error",
            "data": json.dumps({"message": str(e)}, ensure_ascii=False),
        }

    try:
        session = await runner.session_service.get_session(
            app_name=app_name, user_id=user_id, session_id=session_id
        )
        final_plate = ""
        blacklist_hit = False
        if session and session.state and not review_required and not stream_error:
            final_plate = str(session.state.get("final_plate", ""))
            last_response = str(session.state.get("last_response", ""))
            blacklist_result = session.state.get("blacklist_result", {})
            blacklist_hit = bool(
                isinstance(blacklist_result, dict)
                and blacklist_result.get("status") == "ok"
                and blacklist_result.get("hit")
            )

            yield {
                "event": "final",
                "data": json.dumps({
                    "plate_number": final_plate,
                    "full_response": last_response,
                    "blacklist_hit": blacklist_hit,
                }, ensure_ascii=False),
            }
    except Exception as exc:
        stream_error = True
        logger.exception("failed to read recognition result: %s", exc)
        yield {
            "event": "error",
            "data": json.dumps({"message": "failed to read recognition result"}, ensure_ascii=False),
        }

    yield {
        "event": "done",
        "data": json.dumps({
            "session_id": session_id,
            "status": (
                "review_required" if review_required
                else "error" if stream_error
                else "completed"
            ),
        }),
    }


@router.post("/recognize")
async def recognize(
    req: RecognizeRequest,
    chat_runner=Depends(get_runner),
):
    app_name = get_app_name()
    user_id = req.user_id
    session_id = req.session_id or str(uuid.uuid4())

    session_service = chat_runner.session_service

    recognize_runner = _create_recognition_runner(chat_runner)

    resolved_path = _resolve_path(req.image_path)

    await session_service.create_session(
        app_name=app_name,
        user_id=user_id,
        session_id=session_id,
        state={"image_path": resolved_path},
    )

    async def event_generator():
        try:
            message = "please recognize this plate image: " + resolved_path
            user_content = Content(parts=[Part.from_text(text=message)])
            async for sse_dict in _stream_recognize_events(
                runner=recognize_runner,
                app_name=app_name,
                user_id=user_id,
                session_id=session_id,
                user_content=user_content,
            ):
                yield sse_dict
        finally:
            await recognize_runner.close()

    return EventSourceResponse(event_generator())


@router.post("/recognize/review")
async def review_recognition(
    req: RecognizeReviewRequest,
    chat_runner=Depends(get_runner),
):
    """Resume the exact Graph checkpoint referenced by ``interrupt_id``."""

    app_name = get_app_name()
    session = await chat_runner.session_service.get_session(
        app_name=app_name,
        user_id=req.user_id,
        session_id=req.session_id,
    )
    if session is None:
        raise HTTPException(status_code=404, detail="recognition session not found")

    pending_id = session.state.get(STATE_KEY_PENDING_INTERRUPT_ID) if session.state else None
    if not pending_id:
        raise HTTPException(status_code=409, detail="session is not waiting for human review")
    if pending_id != req.interrupt_id:
        raise HTTPException(status_code=409, detail="interrupt_id does not match pending review")
    if req.status == "approved" and not (req.corrected_plate or "").strip():
        raise HTTPException(status_code=422, detail="corrected_plate is required when approved")

    decision = {
        "status": req.status,
        "corrected_plate": (req.corrected_plate or "").strip(),
    }
    resume_content = Content(
        role="user",
        parts=[Part(function_response=FunctionResponse(
            id=req.interrupt_id,
            name="graph_interrupt",
            response=decision,
        ))],
    )
    recognize_runner = _create_recognition_runner(chat_runner)

    async def event_generator():
        try:
            async for sse_dict in _stream_recognize_events(
                runner=recognize_runner,
                app_name=app_name,
                user_id=req.user_id,
                session_id=req.session_id,
                user_content=resume_content,
            ):
                yield sse_dict
        finally:
            await recognize_runner.close()

    return EventSourceResponse(event_generator())
