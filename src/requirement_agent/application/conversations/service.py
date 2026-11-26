import hashlib
import re
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from requirement_agent.application.ingestion.service import (
    IngestionResult,
    IngestionService,
)
from requirement_agent.connectors.document import DocumentConnector
from requirement_agent.connectors.image import ImageConnector
from requirement_agent.connectors.web_form import WebFormConnector
from requirement_agent.domain.sources.entities import (
    AttachmentInput,
    FileConnectorRequest,
    WebFormConnectorRequest,
)
from requirement_agent.infrastructure.database.models import (
    ConversationMessage,
    RequirementConversation,
)
from requirement_agent.shared.errors import (
    ConversationNotFoundError,
    IdempotencyConflictError,
    UnsupportedFileError,
)

#负责管理一整个会话的生命周期，包括创建会话、保存需求消息、保存普通聊天消息、读取短期上下文、删除/重命名会话，以及保证重复提交和并发情况下的数据正确性。

class ConversationService:
    def __init__(
        self,
        session: AsyncSession,#：操作 PostgreSQL 的异步数据库对象
        ingestion_service: IngestionService,#负责把用户的需求文本、文件、图片等输入变成统一的 SourceRecord，并进入后续解析、OCR、需求提取、RAG 检索等流程
    ) -> None:
        self._session = session
        self._ingestion = ingestion_service

    async def create(
        self,
        *,
        owner_id: str,
        title: str | None,
    ) -> RequirementConversation:#创建一条 RequirementConversation 记录，会是生成类似CONV-6A7F的会话唯一标识
        custom_title = title.strip() if title else ""
        conversation = RequirementConversation(
            conversation_key=f"CONV-{uuid4().hex[:24].upper()}",#会话唯一标识，类似 CONV-6A7F
            owner_id=owner_id,#会话的拥有者 ID，通常是用户 ID
            title=custom_title or "New conversation",#如果没有自定义标题，就用默认标题
            title_is_custom=bool(custom_title),#标记标题是否为自定义
        )
        self._session.add(conversation)
        await self._session.commit()#真正写入数据库；
        await self._session.refresh(conversation)#刷新对象，使其包含数据库生成的默认值和主键
        return conversation

    async def get(#获取会话：`get` 方法根据会话唯一标识和拥有者 ID 查询数据库，如果找不到就抛出 ConversationNotFoundError 异常。
        self,
        conversation_key: str,
        owner_id: str,
        *,
        for_update: bool = False,
    ) -> RequirementConversation:
        query = select(RequirementConversation).where(
            RequirementConversation.conversation_key == conversation_key,
            RequirementConversation.owner_id == owner_id,
            RequirementConversation.deleted_at.is_(None),
        )
        if for_update:
            query = query.with_for_update()
        conversation = (await self._session.execute(query)).scalar_one_or_none()
        if conversation is None:
            raise ConversationNotFoundError(
                f"conversation {conversation_key} was not found"
            )
        return conversation

    async def rename(#重命名会话：`rename` 方法根据会话唯一标识和拥有者 ID 查询数据库，如果找不到就抛出 ConversationNotFoundError 异常。然后更新标题和更新时间，并提交事务。
        self,
        conversation_key: str,
        owner_id: str,
        title: str,
    ) -> RequirementConversation:
        conversation = await self.get(conversation_key, owner_id, for_update=True)
        conversation.title = title.strip()
        conversation.title_is_custom = True
        conversation.updated_at = datetime.now(UTC)
        await self._session.commit()
        await self._session.refresh(conversation)
        return conversation

    async def delete(self, conversation_key: str, owner_id: str) -> None:#删除会话：`delete` 方法根据会话唯一标识和拥有者 ID 查询数据库，如果找不到就抛出 ConversationNotFoundError 异常。然后设置删除时间和更新时间，并提交事务。
        conversation = await self.get(conversation_key, owner_id, for_update=True)
        now = datetime.now(UTC)
        conversation.deleted_at = now
        conversation.updated_at = now
        await self._session.commit()

    async def clear_model_context(#清除会话的模型上下文：`clear_model_context` 方法根据会话唯一标识和拥有者 ID 查询数据库，如果找不到就抛出 ConversationNotFoundError 异常。然后将摘要清空，业务上下文清空，覆盖的消息序号更新为最后一条消息的序号，内存版本号加一，并提交事务。
        self, conversation_key: str, owner_id: str
    ) -> RequirementConversation:
        """Forget prompt memory without deleting auditable business records."""
        conversation = await self.get(conversation_key, owner_id, for_update=True)
        last_sequence = await self._session.scalar(
            select(func.coalesce(func.max(ConversationMessage.sequence_number), 0)).where(
                ConversationMessage.conversation_id == conversation.id
            )
        )
        conversation.summary = ""
        conversation.business_context = {}
        conversation.memory_covered_sequence = last_sequence or 0
        conversation.memory_revision += 1
        conversation.updated_at = datetime.now(UTC)
        await self._session.commit()
        await self._session.refresh(conversation)
        return conversation

    async def add_message(#提交需求消息：`add_message` 方法根据会话唯一标识和拥有者 ID 查询数据库，如果找不到就抛出 ConversationNotFoundError 异常。然后根据是否有附件，创建不同的请求对象，并调用 IngestionService 进行处理。最后将消息与源记录关联，并返回消息和处理结果。
        self,
        *,
        conversation_key: str,
        owner_id: str,
        actor_name: str,
        idempotency_key: str,
        raw_text: str,
        attachment: AttachmentInput | None,
    ) -> tuple[ConversationMessage, IngestionResult]:
        conversation = await self.get(conversation_key, owner_id)
        metadata: dict[str, object] = {
            "input_surface": "conversation",
            "conversation_key": conversation.conversation_key,
        }
        external_event_id = self._external_event_id(owner_id, idempotency_key)
        received_at = datetime.now(UTC)
        if attachment is None:#如果没有附件，就创建 WebFormConnectorRequest 对象，并调用 IngestionService 进行处理。
            web_request = WebFormConnectorRequest(
                external_event_id=external_event_id,
                submitter_id=owner_id,
                submitter_name=actor_name,
                raw_text=raw_text,
                raw_metadata=metadata,
                received_at=received_at,
            )
            result = await self._ingestion.ingest(
                WebFormConnector(),
                web_request,
                dispatch=False,
            )
        else:#如果有附件，就创建 FileConnectorRequest 对象，并调用 IngestionService 进行处理。
            file_request = FileConnectorRequest(
                external_event_id=external_event_id,
                submitter_id=owner_id,
                submitter_name=actor_name,
                raw_text=raw_text,
                raw_metadata=metadata,
                received_at=received_at,
                attachment=attachment,
            )
            result = await self._ingestion.ingest(
                self._file_connector(attachment.file_type),
                file_request,
                dispatch=False,
            )
        #来源记录关联到会话
        message = await self._associate_source(
            conversation_key=conversation_key,
            owner_id=owner_id,
            source_record_id=result.source.id,
            title_text=raw_text or (attachment.file_name if attachment else ""),
        )
        self._ingestion.dispatch(result.source)
        return message, result

    #存“普通聊天消息”：`add_chat_message`这是普通问答使用的路径，例如：PostgreSQL 的 GIN 索引是什么？
    #它不会创建 SourceRecord，也不会进入需求提取和审核流程。
    async def add_chat_message(
        self, *, conversation_key: str, owner_id: str, role: str, content: str,
        tool_calls: list[dict[str, object]] | None = None,
        references: list[dict[str, object]] | None = None,
        chat_status: str = "submitted", reply_to_message_id: int | None = None,
    ) -> ConversationMessage:
        """Persist a query/answer turn without creating a SourceRecord."""
        conversation = await self.get(conversation_key, owner_id, for_update=True)
        maximum = await self._session.scalar(select(func.coalesce(
            func.max(ConversationMessage.sequence_number), 0
        )).where(ConversationMessage.conversation_id == conversation.id))
        message = ConversationMessage(
            message_key=f"MSG-{uuid4().hex[:24].upper()}",
            conversation_id=conversation.id,
            sequence_number=(maximum or 0) + 1,
            role=role,
            content=content,
            tool_calls=tool_calls or [],
            references=references or [],
            chat_status=chat_status,
            reply_to_message_id=reply_to_message_id,
        )
        self._session.add(message)
        conversation.updated_at = datetime.now(UTC)
        await self._session.commit()
        await self._session.refresh(message)
        return message
    
    #获取短期聊天上下文
    async def recent_chat_context(
        self,
        *,
        conversation_key: str,
        owner_id: str,
        before_sequence: int | None = None,
        limit: int = 6,
    ) -> list[dict[str, str]]:
        """Return a small conversational window only; it intentionally never uses RAG."""
        conversation = await self.get(conversation_key, owner_id)
        conditions = [ConversationMessage.conversation_id == conversation.id]
        if before_sequence is not None:
            conditions.append(ConversationMessage.sequence_number < before_sequence)
        messages = list(
            (
                await self._session.execute(
                    select(ConversationMessage)
                    .options(selectinload(ConversationMessage.source_record))
                    .where(*conditions)
                    .order_by(ConversationMessage.sequence_number.desc())
                    .limit(limit)
                )
            ).scalars()
        )
        return [
            {
                "role": message.role,
                "content": (
                    message.source_record.raw_text
                    if message.source_record is not None
                    else message.content
                )[:2_000],
            }
            for message in reversed(messages)
            if message.role in {"user", "assistant"}
        ]
    #查询一条具体消息，这里会限制消息必须属于指定会话和拥有者，否则抛出 ConversationNotFoundError 异常。
    async def load_message(
        self,
        conversation_key: str,
        owner_id: str,
        message_key: str,
    ) -> ConversationMessage:
        conversation = await self.get(conversation_key, owner_id)
        message = (
            await self._session.execute(
                select(ConversationMessage)
                .options(selectinload(ConversationMessage.source_record))
                .where(
                    ConversationMessage.conversation_id == conversation.id,
                    ConversationMessage.message_key == message_key,
                )
            )
        ).scalar_one_or_none()
        if message is None:
            raise ConversationNotFoundError(f"message {message_key} was not found")
        return message
#需求消息与会话关联
    async def _associate_source(
        self,
        *,
        conversation_key: str,
        owner_id: str,
        source_record_id: int,
        title_text: str,
    ) -> ConversationMessage:
        existing = await self._message_for_source(source_record_id)
        if existing is not None:
            conversation = await self.get(conversation_key, owner_id)
            if existing.conversation_id != conversation.id:
                raise IdempotencyConflictError(
                    "the idempotency key belongs to another conversation"
                )
            return existing

        for attempt in range(3):
            conversation = await self.get(conversation_key, owner_id, for_update=True)
            max_sequence = await self._session.scalar(
                select(func.coalesce(func.max(ConversationMessage.sequence_number), 0))
                .where(ConversationMessage.conversation_id == conversation.id)
            )
            sequence_number = (max_sequence or 0) + 1
            message = ConversationMessage(
                message_key=f"MSG-{uuid4().hex[:24].upper()}",
                conversation_id=conversation.id,
                source_record_id=source_record_id,
                sequence_number=sequence_number,
                role="user",
            )
            self._session.add(message)
            if (
                sequence_number == 1
                and not conversation.title_is_custom
                and title_text.strip()
            ):
                conversation.title = self._derived_title(title_text)
            conversation.updated_at = datetime.now(UTC)
            try:
                await self._session.commit()
                await self._session.refresh(message)
                return message
            except IntegrityError as exc:
                await self._session.rollback()
                existing = await self._message_for_source(source_record_id)
                if existing is not None:
                    if existing.conversation_id != conversation.id:
                        raise IdempotencyConflictError(
                            "the source is already associated with another conversation"
                        ) from exc
                    return existing
                if attempt == 2:
                    raise
        raise RuntimeError("unreachable")

    async def _message_for_source(
        self,
        source_record_id: int,
    ) -> ConversationMessage | None:
        return (
            await self._session.execute(
                select(ConversationMessage).where(
                    ConversationMessage.source_record_id == source_record_id
                )
            )
        ).scalar_one_or_none()

    #幂等请求标识
    @staticmethod
    def _external_event_id(owner_id: str, idempotency_key: str) -> str:
        digest = hashlib.sha256(f"{owner_id}\0{idempotency_key}".encode()).hexdigest()
        return f"conversation-{digest}"

    
    @staticmethod
    def _derived_title(value: str) -> str:
        return " ".join(value.split())[:255]

    #根据类型选择解析器
    @staticmethod
    def _file_connector(file_type: str) -> DocumentConnector | ImageConnector:
        if file_type in {#PDF 和 DOCX 走文档解析器。
            "application/pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }:
            return DocumentConnector()
        if file_type in {"image/jpeg", "image/png"}:#JPG 和 PNG 走图片解析器OCR。
            return ImageConnector()
        raise UnsupportedFileError(f"unsupported file type: {file_type}")
