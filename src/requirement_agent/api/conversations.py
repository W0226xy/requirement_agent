import logging
from time import perf_counter
from typing import Annotated

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    Header,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
import json
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from requirement_agent.api.dependencies import get_actor_id, get_ingestion_service
from requirement_agent.api.schemas.analysis import ReanalyzeResponse
from requirement_agent.api.schemas.conversations import (
    ChatQueryRequest,
    ChatQueryResponse,
    ConversationListResponse,
    ConversationMessageListResponse,
    ConversationMessageResponse,
    ConversationResponse,
    CreateConversationMessageResponse,
    CreateConversationRequest,
    UpdateConversationRequest,
)
from requirement_agent.ai.llm.factory import get_embedding_model, get_llm
from requirement_agent.ai.retrieval.hybrid import HybridRetriever, RetrievalWeights
from requirement_agent.application.chat_agent import ChatAgentService
from requirement_agent.application.chat_tools import ChatToolService
from requirement_agent.api.schemas.reviews import ReviewTaskResponse
from requirement_agent.api.schemas.sources import SourceRecordResponse
from requirement_agent.application.conversations import ConversationService
from requirement_agent.application.conversations.intent import (
    ConversationIntent,
    IntentClassifier,
)
from requirement_agent.application.general_assistant import GeneralAssistantService
from requirement_agent.infrastructure.tavily_mcp import TavilyMCPClient
from requirement_agent.application.ingestion.dispatcher import (
    TaskDispatcher,
    get_task_dispatcher,
)
from requirement_agent.application.ingestion.service import IngestionService
from requirement_agent.domain.sources.entities import AttachmentInput
from requirement_agent.infrastructure.database.models import (
    AnalysisResult,
    ConversationMessage,
    RequirementConversation,
    ReviewTask,
    SourceRecord,
)
from requirement_agent.infrastructure.database.session import get_session
from requirement_agent.shared.config import get_settings
from requirement_agent.shared.enums import AnalysisType, ProcessingStatus
from requirement_agent.shared.errors import FileTooLargeError
from requirement_agent.infrastructure.events import ConversationEventService

#这份代码是 requirement_agent 项目的“会话接口层”，可以理解为前端和后端业务逻辑之间的入口文件。
#它负责提供 /api/v1/conversations 下的接口：创建会话、发送消息、查询历史消息、实时接收回答进度、上传需求文件、重新分析等。

#本文件的所有接口都以/api/v1/conversations为前缀，使用 FastAPI 框架实现。
# 它依赖于 ConversationService、IngestionService、IntentClassifier 等后端服务来处理业务逻辑。
router = APIRouter(prefix="/api/v1/conversations", tags=["conversations"])
logger = logging.getLogger(__name__)

#创建会话业务对象，每次接口需要操作会话时，就创建 ConversationService。它把两个依赖传进去：
#session：异步数据库会话，用于读写 PostgreSQL。
#ingestion_service：需求入库服务，用于把用户提交的需求文本或文件，转成 SourceRecord 并入库。
#这样路由函数本身只负责“接收请求和返回结果”，真正业务逻辑交给 ConversationService
def _service(
    session: AsyncSession,
    ingestion_service: IngestionService,
) -> ConversationService:
    return ConversationService(session, ingestion_service)


def get_intent_classifier() -> IntentClassifier:
    return IntentClassifier(get_llm())

#根据当前用户actor_id创建一个新会话，会话标题来源于前端提交的payload.title，成功后返回201created。
@router.post("", response_model=ConversationResponse, status_code=status.HTTP_201_CREATED)
async def create_conversation(
    payload: Annotated[
        CreateConversationRequest,
        Body(default_factory=CreateConversationRequest),
    ],
    actor_id: Annotated[str, Depends(get_actor_id)],#表示 FastAPI 会自动调用 get_actor_id() 获取当前登录用户。也就是说，前端不能随便指定“这个会话属于谁”，后端会从认证信息中确定用户身份。
    session: Annotated[AsyncSession, Depends(get_session)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
) -> ConversationResponse:
    conversation = await _service(session, ingestion_service).create(
        owner_id=actor_id,
        title=payload.title,
    )
    return ConversationResponse.model_validate(conversation)

#分页查询会话列表（页面左侧会话列表），返回当前用户所有会话的简要信息，包括会话标题、最后更新时间、未读消息数等。支持 page 和 page_size 参数控制分页。
@router.get("", response_model=ConversationListResponse)
async def list_conversations(
    actor_id: Annotated[str, Depends(get_actor_id)],
    session: Annotated[AsyncSession, Depends(get_session)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ConversationListResponse:
    owner_filter = (
        RequirementConversation.owner_id == actor_id,#只查询当前用户的会话
        RequirementConversation.deleted_at.is_(None),#只查询未删除的会话
    )
    total = await session.scalar(
        select(func.count(RequirementConversation.id)).where(*owner_filter)
    )
    conversations = (
        await session.execute(
            select(RequirementConversation)
            .where(*owner_filter)
            .order_by(#最新会话排前面
                RequirementConversation.updated_at.desc(),
                RequirementConversation.id.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars()
    return ConversationListResponse(
        items=[ConversationResponse.model_validate(item) for item in conversations],
        total=total or 0,
        page=page,
        page_size=page_size,
    )

#根据会话键获取单个会话的详细信息
@router.get("/{conversation_key}", response_model=ConversationResponse)
async def get_conversation(
    conversation_key: str,
    actor_id: Annotated[str, Depends(get_actor_id)],
    session: Annotated[AsyncSession, Depends(get_session)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
) -> ConversationResponse:
    conversation = await _service(session, ingestion_service).get(
        conversation_key,
        actor_id,
    )
    return ConversationResponse.model_validate(conversation)

#根据会话键更新会话标题，前端传入 payload.title，成功后返回更新后的会话信息
@router.patch("/{conversation_key}", response_model=ConversationResponse)
async def update_conversation(
    conversation_key: str,
    payload: UpdateConversationRequest,
    actor_id: Annotated[str, Depends(get_actor_id)],
    session: Annotated[AsyncSession, Depends(get_session)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
) -> ConversationResponse:
    conversation = await _service(session, ingestion_service).rename(
        conversation_key,
        actor_id,
        payload.title,
    )
    return ConversationResponse.model_validate(conversation)

#根据会话键删除会话
@router.delete("/{conversation_key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    conversation_key: str,
    actor_id: Annotated[str, Depends(get_actor_id)],
    session: Annotated[AsyncSession, Depends(get_session)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
) -> Response:
    await _service(session, ingestion_service).delete(conversation_key, actor_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)

#清空会话上下文
@router.post("/{conversation_key}/clear-context", response_model=ConversationResponse)
async def clear_conversation_context(
    conversation_key: str,
    actor_id: Annotated[str, Depends(get_actor_id)],
    session: Annotated[AsyncSession, Depends(get_session)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
) -> ConversationResponse:
    conversation = await _service(session, ingestion_service).clear_model_context(
        conversation_key, actor_id
    )
    return ConversationResponse.model_validate(conversation)

#同步的只读问答,这个接口用于“直接提问”
#用户提问-IntentClassifier 判断意图-普通问题 → GeneralAssistantService
#需求查询问题 → ChatAgentService 返回答案、工具调用记录、参考来源
@router.post("/{conversation_key}/chat", response_model=ChatQueryResponse)
async def query_conversation_agent(
    conversation_key: str,
    payload: ChatQueryRequest,
    actor_id: Annotated[str, Depends(get_actor_id)],
    session: Annotated[AsyncSession, Depends(get_session)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
    intent_classifier: Annotated[IntentClassifier, Depends(get_intent_classifier)],
) -> ChatQueryResponse:
    """Read-only Q&A endpoint; it never creates a SourceRecord or dispatches Celery."""
    service = _service(session, ingestion_service)
    await service.get(conversation_key, actor_id)
    settings = get_settings()
    classification = await intent_classifier.classify(#结合当前输入，最近上下文，附件，判断意图
        payload.message,
        recent_context=await service.recent_chat_context(
            conversation_key=conversation_key, owner_id=actor_id
        ),
        has_attachment=False,
    )
    #如果意图是普通问题（GENERAL_QUERY），就调用 GeneralAssistantService 处理，返回答案、工具调用记录、参考来源
    if classification.intent == ConversationIntent.GENERAL_QUERY:
        answer, tool_calls, references = await GeneralAssistantService(
            get_llm(), TavilyMCPClient(settings), conversation_key=conversation_key,
            tool_timeout_seconds=settings.tavily_mcp_timeout_seconds,
        ).answer(
            payload.message,
            history=await service.recent_chat_context(
                conversation_key=conversation_key, owner_id=actor_id
            ),
            requires_web_search=classification.requires_web_search,#按 requires_web_search 决定是否调用 Tavily 联网检索
        )
        return ChatQueryResponse(answer=answer, tool_calls=tool_calls, references=references)
    #如果意图是需求查询问题（TRACEABILITY_QUERY、REPORTING_QUERY、CLARIFICATION），就调用 ChatAgentService 处理，返回答案、工具调用记录、参考来源
    retriever = HybridRetriever(session, get_embedding_model(), RetrievalWeights(
        keyword=settings.retrieval_keyword_weight, vector=settings.retrieval_vector_weight,
        business=settings.retrieval_business_weight), candidate_limit=settings.retrieval_candidate_limit,
        min_similarity_score=settings.retrieval_min_similarity_score)
    tool_service = ChatToolService(session, retriever, actor_id)
    answer, tool_calls, references = await ChatAgentService(
        session, get_llm(), tool_service, actor_id, conversation_key
    ).answer(payload.message)
    return ChatQueryResponse(answer=answer, tool_calls=tool_calls, references=references)


#查询一段会话的消息记录
@router.get(
    "/{conversation_key}/messages",
    response_model=ConversationMessageListResponse,
)
async def list_conversation_messages(
    conversation_key: str,
    actor_id: Annotated[str, Depends(get_actor_id)],
    session: Annotated[AsyncSession, Depends(get_session)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 100,
) -> ConversationMessageListResponse:
    service = _service(session, ingestion_service)
    conversation = await service.get(conversation_key, actor_id)
    total = await session.scalar(
        select(func.count(ConversationMessage.id)).where(
            ConversationMessage.conversation_id == conversation.id
        )
    )
    messages = (
        await session.execute(
            select(ConversationMessage)
            .options(
                selectinload(ConversationMessage.source_record).selectinload(
                    SourceRecord.attachments
                )
            )
            .where(ConversationMessage.conversation_id == conversation.id)
            .order_by(ConversationMessage.sequence_number, ConversationMessage.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    projected = await _project_messages(session, list(messages))
    return ConversationMessageListResponse(
        items=projected,
        total=total or 0,
        page=page,
        page_size=page_size,
    )

#SSE（Server-Sent Events） 将后台处理进度实时推送给前端。
#前端与后端之间的实时进度/流式回答通道。
#前端不需要反复请求“任务完成了吗”，而是建立一个 SSE 长连接，后端有新进度就主动推送。
@router.get("/{conversation_key}/messages/{message_key}/events")
async def stream_conversation_message_events(
    conversation_key: str,#会话唯一标识,用于定位哪个会话
    message_key: str,#消息唯一标识,用于定位哪个消息。
    actor_id: Annotated[str, Depends(get_actor_id)],#表示 FastAPI 会自动调用 get_actor_id() 获取当前登录用户。也就是说，前端不能随便指定“这个会话属于谁”，后端会从认证信息中确定用户身份。
    session: Annotated[AsyncSession, Depends(get_session)],#SQLAlchemy 的异步数据库会话，后面会用于检查消息是否存在，确认会话归属等
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],#需求入库服务，用于把用户提交的需求文本或文件，转成 SourceRecord 并入库。
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,#HTTP Header 中的 Last-Event-ID，用于 SSE 客户端断线重连时，告诉服务端上次收到的事件 ID，从而避免重复接收事件。
    cursor: Annotated[str | None, Query()] = None,#HTTP Query 参数 cursor，用于指定从哪个事件 ID 开始接收 SSE 事件。与 last_event_id 类似，但更灵活。
) -> StreamingResponse:
    """Authenticated Redis-Streams subscription; DB snapshots cover expired streams."""
    #先验证用户是否能访问该消息
    message = await _service(session, ingestion_service).load_message(conversation_key, actor_id, message_key)
    #确定读取事件的起点，优先级：cursor > last_event_id > "0-0"。如果都没有，就从最早的事件开始读取。
    start = cursor or last_event_id or "0-0"
    #定义一个异步生成器 body()，用于从事件流中读取事件并通过 SSE 推送给前端。
    #body() 不是一次性 return 全部内容，而是不断 yield 内容
    #普通接口：
    # 请求 → 计算完成 → 一次性返回 JSON → 连接结束

    # SSE 接口：
    # 请求 → 建立连接 → 不断 yield 新事件 → 完成后结束连接
    async def body():
        #创建 Redis 事件服务
        events = ConversationEventService()#用于和 Redis Streams 通信；
        current = start#当前读到的最后一个事件 ID。
        try:
            # xread from the supplied id is atomic with the next blocking read,
            # avoiding the replay/live hand-off gap.
            while True:#不断循环读取事件流，直到连接关闭或任务完成
                try:
                    rows = await events.read(message_key, current)
                #如果读取事件流失败（例如 Redis 连接断开），就返回一个 SSE 错误事件，告诉前端“实时连接暂不可用，请继续等待状态刷新”，然后结束循环。
                except Exception:
                    yield _sse("error", None, {"message_key": message_key, "code": "event_unavailable", "message": "实时连接暂不可用，请继续等待状态刷新"})
                    return
                if not rows:#如果没有新事件，就发送一个 SSE 心跳事件，告诉前端“连接还活着”，然后继续循环等待新事件。 
                    yield ": heartbeat\n\n"
                    # A completed record is authoritative even after stream expiry.
                    await session.refresh(message)
                    if message.chat_status in {"completed", "failed"}:
                        event = "done" if message.chat_status == "completed" else "error"
                        data: dict[str, object] = {"message_key": message_key, "snapshot": True, "status": message.chat_status}
                        #成功完成时，补发完整结果
                        if event == "done":
                            data.update({"content": message.content, "references": message.references})
                        else:#失败时，补发错误信息
                            data.update({"code": "chat_failed", "message": message.content})
                        yield _sse(event, None, data)
                        return
                    if message.source_record_id:
                        source = await session.get(SourceRecord, message.source_record_id)
                        #如果 source.processing_status 是 PENDING_REVIEW、VERSIONED、REJECTED 或 RETURNED，说明需求处理已经完成，就发送一个 SSE done 事件，告诉前端“需求处理完成”，然后结束循环。
                        if source and source.processing_status in {
                            ProcessingStatus.PENDING_REVIEW, ProcessingStatus.VERSIONED,
                            ProcessingStatus.REJECTED, ProcessingStatus.RETURNED,
                        }:
                            yield _sse("done", None, {"message_key": message_key, "snapshot": True, "status": "completed"})
                            return
                        if source and source.processing_status in {
                            ProcessingStatus.PARSE_FAILED, ProcessingStatus.EXTRACTION_FAILED,
                            ProcessingStatus.ANALYSIS_FAILED,
                        }:
                            yield _sse("error", None, {"message_key": message_key, "code": "source_failed", "message": "需求处理失败，请重新分析"})
                            return
                    continue
                #如果有新事件，就遍历事件流中的每一条事件，发送给前端。每条事件包含 event_id、event 类型和 data 数据。
                for event_id, event, data in rows:
                    current = event_id
                    if event == "delta":#如果事件类型是 delta，说明是增量更新，就记录日志，打印消息长度，方便调试和监控。
                        text = data.get("text")
                        logger.info(
                            "conversation_sse_sent message_key=%s event_id=%s length=%d",
                            message_key, event_id, len(text) if isinstance(text, str) else 0,
                        )
                    yield _sse(event, event_id, data)
                    if event in {"done", "error"}:
                        return
        finally:
            await events.close()

    return StreamingResponse(body(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })


def _sse(event: str, event_id: str | None, data: dict[str, object]) -> str:
    prefix = f"id: {event_id}\n" if event_id else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


#发送消息的核心入口
@router.post(
    "/{conversation_key}/messages",
    response_model=CreateConversationMessageResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_conversation_message(
    conversation_key: str,
    response: Response,
    actor_id: Annotated[str, Depends(get_actor_id)],
    session: Annotated[AsyncSession, Depends(get_session)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
    dispatcher: Annotated[TaskDispatcher, Depends(get_task_dispatcher)],
    intent_classifier: Annotated[IntentClassifier, Depends(get_intent_classifier)],
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=8, max_length=255),
    ],
    actor_name: Annotated[str | None, Form(min_length=1, max_length=255)] = None,
    raw_text: Annotated[str, Form(max_length=200_000)] = "",
    file: Annotated[UploadFile | None, File()] = None,
) -> CreateConversationMessageResponse:
    text = raw_text.strip()
    #读取并校验附件
    attachment = await _attachment_input(file)
    #不允许文本和文件同时为空
    if not text and attachment is None:
        from requirement_agent.shared.errors import ConnectorVerificationError

        raise ConnectorVerificationError("a message requires raw_text or a file")
    service = _service(session, ingestion_service)
    #根据当前输入、最近上下文、是否有附件，判断用户意图
    classification = await intent_classifier.classify(
        text,
        recent_context=await service.recent_chat_context(
            conversation_key=conversation_key, owner_id=actor_id
        ),
        has_attachment=attachment is not None,
    )
    intent = classification.intent
    #如果意图是需求查询问题（TRACEABILITY_QUERY、REPORTING_QUERY、CLARIFICATION、GENERAL_QUERY），就调用 ChatAgentService 处理，返回答案、工具调用记录、参考来源
    if intent in (
        ConversationIntent.TRACEABILITY_QUERY,
        ConversationIntent.REPORTING_QUERY,
        ConversationIntent.CLARIFICATION,
        ConversationIntent.GENERAL_QUERY,
    ):
        started = perf_counter()
        logger.info("chat_query_submit_started conversation_key=%s", conversation_key)
        #在数据库中创建一条“用户消息”，role="user"，content=text
        #在数据库中创建一条“助手消息”，role="assistant"，content=_pending_message(intent)，chat_status="pending"，reply_to_message_id=用户消息的ID
        user_message = await service.add_chat_message(
            conversation_key=conversation_key, owner_id=actor_id, role="user", content=text
        )
        logger.info("chat_query_user_persisted conversation_key=%s elapsed_ms=%d", conversation_key, round((perf_counter() - started) * 1000))
        assistant_message = await service.add_chat_message(
            conversation_key=conversation_key, owner_id=actor_id, role="assistant",
            content=_pending_message(intent), chat_status="pending",
            reply_to_message_id=user_message.id,
        )
        logger.info("chat_query_placeholder_persisted conversation_key=%s elapsed_ms=%d", conversation_key, round((perf_counter() - started) * 1000))
        try:
            dispatcher.dispatch_chat_query(
                conversation_key, user_message.id, assistant_message.id, actor_id,
                intent.value, classification.requires_web_search,
            )
            logger.info("chat_query_task_dispatched conversation_key=%s elapsed_ms=%d", conversation_key, round((perf_counter() - started) * 1000))
        except Exception:
            assistant_message.chat_status = "failed"
            assistant_message.content = "查询处理失败，请重试"
            await session.commit()
            raise
        projected = await _project_messages(session, [user_message, assistant_message])
        response.status_code = status.HTTP_202_ACCEPTED
        logger.info("chat_query_submit_accepted conversation_key=%s elapsed_ms=%d", conversation_key, round((perf_counter() - started) * 1000))
        return CreateConversationMessageResponse(
            message=projected[0], assistant_message=projected[1], replayed=False,
            intent=intent.value,
        )
    #需求提交型消息
    message, result = await service.add_message(
        conversation_key=conversation_key,
        owner_id=actor_id,
        actor_name=actor_name or actor_id,
        idempotency_key=idempotency_key,#用于幂等控制，避免重复提交
        raw_text=text,
        attachment=attachment,
    )
    loaded = (
        await session.execute(
            select(ConversationMessage)
            .options(
                selectinload(ConversationMessage.source_record).selectinload(
                    SourceRecord.attachments
                )
            )
            .where(ConversationMessage.id == message.id)
        )
    ).scalar_one()
    if result.replayed:
        response.status_code = status.HTTP_200_OK
    projected = await _project_messages(session, [loaded])
    if loaded.source_record_id:
        # Best effort: failure here never changes the accepted ingestion result.
        event_service = ConversationEventService()
        try:
            await event_service.publish(
                loaded.message_key, "status",
                {"stage": "queued", "message": "需求已保存，等待后台处理"},
                execution_id=f"source-{loaded.source_record_id}",
            )
        finally:
            await event_service.close()
    return CreateConversationMessageResponse(
        message=projected[0],
        replayed=result.replayed,
        intent=intent.value,
    )


def _pending_message(intent: ConversationIntent) -> str:
    if intent == ConversationIntent.REPORTING_QUERY:
        return "正在生成需求报告…"
    if intent == ConversationIntent.TRACEABILITY_QUERY:
        return "正在检索历史需求…"
    if intent == ConversationIntent.GENERAL_QUERY:
        return "正在思考…"
    return "正在结合会话上下文回答…"

#重新分析需求,用于需求分析失败、模型更新、或用户希望重新解析时
@router.post(
    "/{conversation_key}/messages/{message_key}/reanalyze",
    response_model=ReanalyzeResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def reanalyze_conversation_message(
    conversation_key: str,
    message_key: str,
    actor_id: Annotated[str, Depends(get_actor_id)],
    session: Annotated[AsyncSession, Depends(get_session)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
    dispatcher: Annotated[TaskDispatcher, Depends(get_task_dispatcher)],
) -> ReanalyzeResponse:
    message = await _service(session, ingestion_service).load_message(
        conversation_key,
        actor_id,
        message_key,
    )
    source = message.source_record
    source.processing_status = ProcessingStatus.PARSING
    await session.commit()
    dispatcher.dispatch_source(source.id)
    return ReanalyzeResponse(source_record_id=source.id, queued=True)


async def _attachment_input(file: UploadFile | None) -> AttachmentInput | None:
    if file is None:
        return None
    settings = get_settings()
    content = await file.read(settings.max_upload_size_bytes + 1)
    if len(content) > settings.max_upload_size_bytes:
        raise FileTooLargeError(
            f"file exceeds maximum size of {settings.max_upload_size_bytes} bytes"
        )
    return AttachmentInput(
        file_name=file.filename or "unnamed",
        file_type=file.content_type or "application/octet-stream",
        content=content,
    )

#把数据库对象整理成接口返回格式
async def _project_messages(
    session: AsyncSession,
    messages: list[ConversationMessage],
) -> list[ConversationMessageResponse]:
    if not messages:
        return []
    source_ids = [message.source_record_id for message in messages if message.source_record_id]
    analyses = (
        await session.execute(
            select(AnalysisResult)
            .where(
                AnalysisResult.source_record_id.in_(source_ids),
                AnalysisResult.error_message.is_(None),
                AnalysisResult.result_json.is_not(None),
            )
            .order_by(AnalysisResult.id.desc())
        )
    ).scalars().all()
    reviews = (
        await session.execute(
            select(ReviewTask)
            .where(ReviewTask.source_record_id.in_(source_ids))
            .order_by(ReviewTask.id.desc())
        )
    ).scalars().all()
    latest_analysis: dict[tuple[int, AnalysisType], dict[str, object]] = {}
    for analysis in analyses:
        key = (analysis.source_record_id, analysis.analysis_type)
        if key not in latest_analysis and analysis.result_json is not None:
            latest_analysis[key] = analysis.result_json
    latest_review: dict[int, ReviewTask] = {}
    for review in reviews:
        latest_review.setdefault(review.source_record_id, review)

    return [
        ConversationMessageResponse(
            message_key=message.message_key,
            sequence_number=message.sequence_number,
            role=message.role,
            created_at=message.created_at,
            source=(SourceRecordResponse.from_model(message.source_record, include_attachments=True)
                    if message.source_record else None),
            content=message.content or (message.source_record.raw_text if message.source_record else ""),
            tool_calls=message.tool_calls,
            references=message.references,
            chat_status=message.chat_status,
            latest_extraction=latest_analysis.get(
                (message.source_record_id, AnalysisType.EXTRACTION)
            ),
            latest_conflict_analysis=latest_analysis.get(
                (message.source_record_id, AnalysisType.CONFLICT_RISK)
            ),
            review_task=(
                ReviewTaskResponse.model_validate(latest_review[message.source_record_id])
                if message.source_record_id in latest_review
                else None
            ),
        )
        for message in messages
    ]
