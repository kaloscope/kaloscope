"""Persist account-owned assistant conversations and immutable graph snapshots."""

import hashlib
from contextlib import suppress
from datetime import timedelta
from typing import Any
from uuid import UUID

from tortoise import timezone
from tortoise.expressions import Q
from tortoise.transactions import in_transaction

from app.core.dl.access import ADMIN_PREVIEW
from app.core.exceptions import (
    BadRequestException,
    ErrorCode,
    ForbiddenException,
    KaloscopeException,
    NotFoundException,
)
from app.core.flow.validation import compress_document
from app.models.assistant import (
    MAX_SNAPSHOT_BYTES,
    TURN_TIMEOUT,
    AssistantConversation,
    AssistantSnapshot,
    AssistantToolCall,
    AssistantTurn,
    AssistantTurnRequest,
    ConversationCreate,
    MediaItemContext,
    MediaLibraryContext,
    WorkflowDesignerContext,
    media_resource,
)
from app.models.download import DownloadPlan
from app.models.flow import FlowJob, GraphDocument
from app.models.media import MediaLib
from app.models.user import UserInfo, UserRole
from app.services.flow import FlowGraphService
from app.services.media import MediaLibService
from app.services.review_common import reserve_writer
from app.services.subscription_choices import first_check_pending, first_check_summary
from app.utils.json import dumps, loads

# retain ownership while a reasoning model has no public text to checkpoint
LEASE_SECONDS = TURN_TIMEOUT + 60
_MEDIA_REVIEW_BY_ACTION = {
    "scan": "review_library_scan",
    "rescrape": "review_media_rescrape",
    "configure": "review_library_config",
    "batch": "review_media_batch",
}


def resource_order(resource_id: int | str) -> tuple[bool, int | str]:
    """Sort workflow IDs numerically before typed media library references.

    Args:
        resource_id: Bare workflow ID or typed reference from `media_resource`.

    Returns:
        A key that never compares integers with strings.
    """
    return isinstance(resource_id, str), resource_id


class AssistantSessionService:
    """Apply ownership checks to every persistent conversation operation."""

    @classmethod
    async def locked_tool(
        cls, conversation_id: int, call_id: str, name: str, user: UserInfo
    ) -> tuple[AssistantToolCall, AssistantTurn]:
        """Lock an owned conversation and recheck access to a successful tool result.

        Args:
            conversation_id: Account-owned conversation.
            call_id: Server-issued tool call identity.
            name: Expected tool type.
            user: Account submitting an interaction inside a write transaction.

        Returns:
            The authorized tool record and its originating turn.

        Raises:
            NotFoundException: If the interaction is absent or belongs to another user.
            ForbiddenException: If access to the originating turn was revoked.
        """
        # reserve the SQLite writer before reading an answer another worker can update
        locked = await reserve_writer(
            AssistantConversation.filter(id=conversation_id, user_id=user.id),
            field="active_request",
        )
        if not locked:
            raise NotFoundException
        record = await AssistantToolCall.filter(
            call_id=call_id,
            name=name,
            status="complete",
            turn__conversation_id=conversation_id,
        ).first()
        if not record or not (record.result or {}).get("ok"):
            raise NotFoundException
        turn = await AssistantTurn.get(id=record.turn_id)
        if not await cls.allowed(turn.resource_ids, user):
            raise ForbiddenException
        return record, turn

    @classmethod
    async def record_device_result(
        cls, conversation_id: int, call_id: str, opened: bool, user: UserInfo
    ) -> str:
        """Record whether the user's device opened its authorized destination.

        Args:
            conversation_id: Account-owned conversation.
            call_id: Navigation call addressed by this report.
            opened: Whether the current page or viewer acknowledged opening.
            user: Signed-in account.

        Returns:
            Observed outcome; a confirmed opening remains valid across retries.
        """
        async with in_transaction():
            record, _ = await cls.locked_tool(
                conversation_id, call_id, "navigate", user
            )
            data = record.result["data"]
            if data.get("device_outcome") == "opened":
                return "opened"
            outcome = "opened" if opened else "unconfirmed"
            await AssistantToolCall.filter(id=record.id).update(
                result={**record.result, "data": {**data, "device_outcome": outcome}}
            )
            return outcome

    @classmethod
    async def owned(cls, conversation_id: int, user: UserInfo) -> AssistantConversation:
        """Load a conversation only within the current account.

        Args:
            conversation_id: Conversation identifier supplied by the caller.
            user: Authenticated account, including administrators.

        Returns:
            The account's conversation.

        Raises:
            NotFoundException: If the conversation is absent or belongs to another
                account.
        """
        result = await AssistantConversation.get_or_none(
            id=conversation_id, user_id=user.id
        )
        if result is None:
            raise NotFoundException
        return result

    @staticmethod
    def describe(conversation: AssistantConversation) -> dict:
        """Return public conversation metadata without exposing checkpoint contents.

        Args:
            conversation: An already authorized conversation.

        Returns:
            Metadata for the history selector.
        """
        return {
            "id": conversation.id,
            "title": conversation.title,
            "model": conversation.model,
            "updated_at": conversation.updated_at,
            "compacted": bool(conversation.summary),
            "busy": bool(
                conversation.active_request
                and conversation.lease_until
                and conversation.lease_until > timezone.now()
            ),
        }

    @classmethod
    async def create(cls, body: ConversationCreate, user: UserInfo) -> dict:
        """Create a conversation owned by the authenticated account.

        Args:
            body: Initial title and selected model.
            user: Authenticated owner.

        Returns:
            Public conversation metadata.
        """
        return cls.describe(
            await AssistantConversation.create(
                user_id=user.id, title=body.title.strip(), model=body.model.model_dump()
            )
        )

    @classmethod
    async def list_conversations(
        cls, user: UserInfo, before: int | None = None
    ) -> dict:
        """List bounded pages of owned conversations in stable creation order.

        Args:
            user: Authenticated owner.
            before: Exclusive conversation cursor for older records.

        Returns:
            Conversation metadata and a continuation cursor.
        """
        query = AssistantConversation.filter(user_id=user.id)
        if before is not None:
            query = query.filter(id__lt=before)

        items = await query.order_by("-id").limit(31)
        return {
            "items": [cls.describe(item) for item in items[:30]],
            "next_before": items[29].id if len(items) > 30 else None,
        }

    @classmethod
    async def rename(cls, conversation_id: int, title: str, user: UserInfo) -> dict:
        """Rename an owned conversation without modifying its history.

        Args:
            conversation_id: Conversation to rename.
            title: Nonblank bounded title.
            user: Authenticated owner.

        Returns:
            Updated conversation metadata.

        Raises:
            KaloscopeException: If the title is blank.
        """
        conversation = await cls.owned(conversation_id, user)
        if not title.strip():
            raise KaloscopeException(ErrorCode.BAD_REQUEST, status_code=400)

        conversation.title = title.strip()
        await conversation.save(update_fields=["title", "updated_at"])
        return cls.describe(conversation)

    @classmethod
    async def delete(cls, conversation_id: int, user: UserInfo) -> None:
        """Delete an idle owned conversation with its dependent records.

        Args:
            conversation_id: Conversation to delete.
            user: Authenticated owner.

        Raises:
            NotFoundException: If the conversation is absent or belongs to another
                account.
            KaloscopeException: If a generation is still active.
        """
        await cls.delete_many([conversation_id], user)

    @classmethod
    async def delete_many(cls, conversation_ids: list[int], user: UserInfo) -> None:
        """Delete owned idle conversations and their records as one transaction.

        Args:
            conversation_ids: Selected conversations; repeated IDs are deleted once.
            user: Authenticated owner, including administrators.

        Raises:
            BadRequestException: If no conversations are selected.
            NotFoundException: If any conversation is absent or belongs to another
                account.
            KaloscopeException: If any generation is active; the entire batch is
                retained.
        """
        ids = set(conversation_ids)
        if not ids:
            raise BadRequestException

        async with in_transaction():
            conversations = AssistantConversation.filter(id__in=ids, user_id=user.id)
            if await conversations.count() != len(ids):
                raise NotFoundException

            await conversations.filter(
                Q(active_request=None) | Q(lease_until__lt=timezone.now())
            ).delete()

            # sqlite deletion counts include cascaded records, so inspect the parents
            if await conversations.exists():
                raise KaloscopeException(ErrorCode.ASSISTANT_BUSY, status_code=409)

    @classmethod
    async def allowed(
        cls, resource_ids: list[int | str], user: UserInfo, *, existing: bool = False
    ) -> bool:
        """Recheck historical business resources before revealing their stored content.

        Args:
            resource_ids: Resources contributing to one record or checkpoint: bare
                workflow IDs, media library references, or the download task grant.
            user: Account with current permissions.
            existing: Whether every resource must still exist, as for the page
                submitted with a new request.

        Returns:
            Whether all source resources remain accessible. A deleted resource
            keeps its history readable to administrators, who need no grant for it.
            Other accounts lose that history, and unknown reference types are
            treated as inaccessible.
        """
        for resource_id in set(resource_ids):
            try:
                if resource_id in ("admin:downloads", "admin:workspace"):
                    ADMIN_PREVIEW.require(user)
                elif isinstance(resource_id, str):
                    kind, _, value = resource_id.partition(":")
                    if kind != "media_lib" or not value.isdecimal():
                        return False
                    await MediaLibService.get_accessible(int(value), user)
                else:
                    await FlowGraphService.get_accessible(resource_id, user)
            except KaloscopeException as exc:
                if exc.status_code not in (403, 404):
                    raise
                if (
                    exc.status_code == 404
                    and user.role == UserRole.ADMIN
                    and not existing
                ):
                    continue
                return False
        return True

    @classmethod
    async def readable_turn_ids(
        cls, page: list[AssistantTurn], user: UserInfo
    ) -> set[int]:
        """Recheck each distinct resource once within an owned history page.

        Args:
            page: Turns already scoped to the caller's conversation.
            user: Account with current resource permissions.

        Returns:
            IDs of turns whose contributing resources are all still accessible.
            Decisions are discarded after this page, including denials.
        """
        access: dict[int | str, bool] = {}
        readable = set()
        for turn in page:
            for ref in turn.resource_ids:
                if ref not in access:
                    access[ref] = await cls.allowed([ref], user)
                if not access[ref]:
                    break
            else:
                readable.add(turn.id)
        return readable

    @classmethod
    async def calls_by_turn(
        cls, readable: set[int], *, include_running: bool
    ) -> dict[int, list[AssistantToolCall]]:
        """Read one authorized page of tool results in execution order.

        Args:
            readable: IDs returned by `readable_turn_ids` for the current page.
            include_running: Include pending calls for browser history.

        Returns:
            Calls grouped by turn without raw tool arguments or empty groups.
        """
        grouped: dict[int, list[AssistantToolCall]] = {}
        if readable:
            query = AssistantToolCall.filter(turn_id__in=readable)
            if not include_running:
                query = query.exclude(status="running")
            for call in await query.only(
                "turn_id", "call_id", "name", "status", "offset", "result"
            ).order_by("id"):
                grouped.setdefault(call.turn_id, []).append(call)
        return grouped

    @classmethod
    async def request_ids(cls, readable: set[int]) -> dict[str, str]:
        """Find the reviewed changes that calls of unfinished turns tried to apply.

        Repeating a change with its original request ID returns the stored outcome,
        so a later turn needs that ID when the first response was lost.

        Args:
            readable: Unfinished turns among those from `readable_turn_ids`.

        Returns:
            Valid request IDs by call ID; calls without one are omitted.
        """
        found = {}
        if readable:
            rows = await AssistantToolCall.filter(
                turn_id__in=readable, arguments__contains='"request_id"'
            ).values_list("call_id", "arguments")
            for call_id, arguments in rows:
                # the model wrote these arguments, so they can be malformed
                with suppress(ValueError, TypeError, AttributeError):
                    found[call_id] = str(UUID(loads(arguments).get("request_id")))
        return found

    @classmethod
    async def turns(
        cls, conversation_id: int, user: UserInfo, before: int | None = None
    ) -> dict:
        """Read a bounded page of persisted turns and authorized tool results.

        Args:
            conversation_id: Owned conversation to read.
            user: Account with current resource permissions.
            before: Exclusive turn cursor for earlier history.

        Returns:
            Chronological turns with redacted inaccessible historical material.
        """
        conversation = await cls.owned(conversation_id, user)
        await cls.recover(conversation)

        query = AssistantTurn.filter(conversation_id=conversation_id)
        if before is not None:
            query = query.filter(id__lt=before)
        records = await query.order_by("-id").limit(21)

        retry_ids = {turn.retry_of for turn in records[:20] if turn.retry_of}
        answer_ids = (
            set(
                await AssistantTurn.filter(
                    conversation_id=conversation_id,
                    id__in=retry_ids,
                    request_id__startswith="answer-",
                ).values_list("id", flat=True)
            )
            if retry_ids
            else set()
        )

        page = list(reversed(records[:20]))
        readable = await cls.readable_turn_ids(page, user)
        calls_by_turn = await cls.calls_by_turn(readable, include_running=True)

        items = []
        visible = []
        for turn in page:
            allowed = turn.id in readable
            calls = calls_by_turn.get(turn.id, [])
            visible.extend(call.call_id for call in calls)
            items.append(
                {
                    "id": str(turn.id),
                    "request_id": turn.request_id,
                    "is_answer_turn": turn.request_id.startswith("answer-")
                    or turn.retry_of in answer_ids,
                    "prompt": turn.prompt
                    if allowed
                    or (
                        turn.retry_of is None
                        and not turn.request_id.startswith("answer-")
                    )
                    else "",
                    "content": turn.content if allowed else "",
                    "context": turn.context if allowed else None,
                    "status": turn.status if allowed else "error",
                    "error": turn.error if allowed else "permission_denied",
                    "tools": [
                        {
                            "id": call.call_id,
                            "name": call.name,
                            "offset": call.offset,
                            "status": call.status,
                            "result": call.result,
                        }
                        for call in calls
                    ],
                    "usage": turn.usage,
                    "retry_of": turn.retry_of,
                }
            )
        from app.services.assistant_proposals import AssistantProposalService

        # attach each preview's latest decision so reloads restore its outcome
        proposals = await AssistantProposalService.latest(conversation_id, visible)
        for item in items:
            for tool in item["tools"]:
                data = (tool.get("result") or {}).get("data") or {}
                if (
                    item["status"] == "complete"
                    and user.role == UserRole.ADMIN
                    and tool["name"] == "create_download_plan"
                    and data.get("created")
                    and data.get("follow_first_check")
                ):
                    # recover results that arrived after the conversation closed
                    from app.services.download import DownloadPlanService

                    try:
                        first = (
                            await DownloadPlanService.get_creation(
                                data["plan_id"], user
                            )
                        )["first_execution"]
                    except (NotFoundException, ForbiddenException):
                        continue
                    if not first_check_pending(first):
                        chinese = data.get("follow_language") == "zh"
                        item["content"] += (
                            "" if chinese else " "
                        ) + first_check_summary(first, chinese=chinese)
                        tool["result"] = {
                            **tool["result"],
                            "data": {
                                **data,
                                "first_execution": first,
                                "follow_first_check": False,
                                "show_first_check": False,
                            },
                        }
                if tool["id"] in proposals:
                    tool["proposal"] = proposals[tool["id"]]

        return {
            "conversation": cls.describe(conversation),
            "items": items,
            "next_before": records[19].id if len(records) > 20 else None,
        }

    @classmethod
    async def recover(cls, conversation: AssistantConversation) -> None:
        """Interrupt expired attempts without affecting a new lease owner.

        Args:
            conversation: Last observed conversation lease.
        """
        if (
            not conversation.active_request
            or not conversation.lease_until
            or conversation.lease_until >= timezone.now()
        ):
            return

        async with in_transaction():
            released = await AssistantConversation.filter(
                id=conversation.id,
                active_request=conversation.active_request,
                lease_until__lt=timezone.now(),
            ).update(active_request=None, lease_until=None)
            if released:
                await cls._interrupt(conversation_id=conversation.id)

    @classmethod
    async def recover_all(cls) -> None:
        """Interrupt every attempt left behind by the previous server process.

        Call this only before workers start. A lease that still has time left
        would otherwise block its conversation until it expires.
        """
        async with in_transaction():
            await AssistantConversation.exclude(active_request=None).update(
                active_request=None, lease_until=None
            )
            await cls._interrupt()

    @staticmethod
    async def _interrupt(**filters: Any) -> None:
        """Mark unfinished turns and their running tool calls as interrupted.

        Args:
            **filters: Turn conditions limiting which attempts are affected.
        """
        turns = AssistantTurn.filter(status="streaming", **filters)
        ids = await turns.values_list("id", flat=True)
        await turns.update(status="interrupted", error="assistant_stream_interrupted")
        await AssistantToolCall.filter(turn_id__in=ids, status="running").update(
            status="interrupted"
        )

    @classmethod
    async def snapshot(
        cls,
        conversation_id: int,
        workflow_id: int,
        version: int,
        document: GraphDocument,
        origin: str,
        user: UserInfo,
    ) -> AssistantSnapshot:
        """Persist an immutable graph after both ownership and resource authorization.

        Args:
            conversation_id: Conversation owning the snapshot.
            workflow_id: Referenced business resource.
            version: Saved version underlying the document.
            document: Complete graph copied from the page or authorized storage.
            origin: Source label, such as `canvas`, `saved`, or `proposal`.
            user: Authenticated owner.

        Returns:
            A stored snapshot deduplicated within this conversation.

        Raises:
            KaloscopeException: If the document exceeds the attachment budget.
        """
        await cls.owned(conversation_id, user)
        await FlowGraphService.get_accessible(workflow_id, user)

        data = compress_document(document)
        encoded = dumps(data)
        if len(encoded) > MAX_SNAPSHOT_BYTES:
            raise KaloscopeException(ErrorCode.ASSISTANT_CONTEXT_LIMIT)

        record, _ = await AssistantSnapshot.get_or_create(
            conversation_id=conversation_id,
            workflow_id=workflow_id,
            draft_version=version,
            digest=hashlib.sha256(encoded).hexdigest(),
            defaults={"document": data, "origin": origin},
        )
        return record

    @classmethod
    async def read_snapshot(
        cls, conversation_id: int, snapshot_id: int, user: UserInfo
    ) -> AssistantSnapshot:
        """Resolve an owned snapshot with current resource permissions.

        Args:
            conversation_id: Conversation using the reference.
            snapshot_id: Immutable graph identifier.
            user: Authenticated owner with current resource permissions.

        Returns:
            The original complete graph snapshot.

        Raises:
            NotFoundException: If the snapshot is not part of this conversation.
        """
        await cls.owned(conversation_id, user)
        record = await AssistantSnapshot.get_or_none(
            id=snapshot_id, conversation_id=conversation_id
        )
        if record is None:
            raise NotFoundException

        await FlowGraphService.get_accessible(record.workflow_id, user)
        return record

    @classmethod
    async def reviewed(cls, turn: AssistantTurn) -> set[str]:
        """Name prior results that support continuing a review or download setup.

        Args:
            turn: Active turn whose conversation history is read.

        Returns:
            Review tools and download setup tools whose results may be confirmed
            or continued in this turn. Completed creation ends download setup;
            uncertain submissions retain its recovery tools. Successful media
            applications retain the review tool for their own action.
        """
        previous = (
            await AssistantTurn.filter(
                conversation_id=turn.conversation_id, id__lt=turn.id, status="complete"
            )
            .order_by("-id")
            .first()
        )
        if previous is None:
            return set()

        calls = await AssistantToolCall.filter(
            turn_id=previous.id,
            name__in=[
                "review_workflow_schedule",
                "review_download_plan_change",
                "review_download_task_action",
                "review_library_scan",
                "review_media_rescrape",
                "review_library_config",
                "review_media_batch",
                "apply_media_change",
                "get_download_plan_options",
                "search_indexer",
                "validate_download_plan",
                "validate_download_task",
                "create_download_plan",
                "create_download_task",
            ],
        )

        download_created = any(
            call.name in {"create_download_plan", "create_download_task"}
            and (data := (call.result or {}).get("data") or {}).get("created")
            and not data.get("uncertain")
            for call in calls
        )
        download_setup = {
            "get_download_plan_options",
            "search_indexer",
            "validate_download_plan",
            "validate_download_task",
        }

        return {
            # a completed action keeps its own management tools available
            _MEDIA_REVIEW_BY_ACTION[data["action"]]
            if call.name == "apply_media_change"
            else call.name
            for call in calls
            if not (download_created and call.name in download_setup)
            if (call.result or {}).get("ok")
            # candidates or current settings let the user choose in this turn
            if (
                (data := (call.result or {}).get("data") or {}).get("valid")
                and call.name != "apply_media_change"
            )
            or (call.name == "review_media_rescrape" and data.get("candidates"))
            or (call.name == "review_library_config" and "bindings" in data)
            # a listing lets the user choose what to do with the matches
            or (call.name == "review_media_batch" and "matched" in data)
            or (
                call.name == "apply_media_change"
                and data.get("action") in _MEDIA_REVIEW_BY_ACTION
                and data.get("applied")
            )
            or (call.name == "get_download_plan_options" and data.get("published"))
            or (call.name == "search_indexer" and data.get("status") == "ok")
            or (
                call.name in {"create_download_plan", "create_download_task"}
                and data.get("uncertain")
            )
        }

    @classmethod
    async def begin(
        cls, conversation_id: int, body: AssistantTurnRequest, user: UserInfo
    ) -> AssistantTurn:
        """Claim a conversation and persist the request before generation.

        Args:
            conversation_id: Owned conversation receiving the request.
            body: New message and independently captured current page.
            user: Authenticated account.

        Returns:
            The persisted turn in the claimed conversation. Its page context leaves
            out deleted dashboard works, and is empty once the page's library is
            deleted.

        Raises:
            KaloscopeException: If the request is active or duplicated.
            BadRequestException: If a snapshot, selected node, schedule or plan
                reference does not match its workflow.
            NotFoundException: If a retry references another conversation.
        """
        conversation = await cls.owned(conversation_id, user)
        await cls.recover(conversation)

        context = body.context.model_dump(mode="json") if body.context else None
        if isinstance(body.context, MediaLibraryContext | MediaItemContext):
            library_id = (
                body.context.library_id
                if isinstance(body.context, MediaItemContext)
                else body.context.resource_id
            )
            if not await MediaLib.exists(id=library_id):
                # the page stays open after its library is deleted
                context = None
        resource_ids: list[int | str] = []
        if context:
            # page references are rechecked now and with every later history read
            if context["page_type"] == "dashboard":
                from app.services.media import MediaItemService

                missing = set()
                for item_id in {*context["watch_ids"], *context["read_ids"]}:
                    try:
                        item = await MediaItemService.get_accessible(item_id, user)
                    except NotFoundException:
                        # the page may still show works deleted since it loaded
                        missing.add(item_id)
                    else:
                        resource_ids.append(media_resource(item.lib_id))
                for key in ("watch_ids", "read_ids"):
                    context[key] = [i for i in context[key] if i not in missing]
            elif context["page_type"] == "web_search":
                if context["workflow_id"]:
                    resource_ids.append(context["workflow_id"])
            elif context["page_type"] == "workflows":
                resource_ids = context["selected_ids"]
            elif context["page_type"] == "workflow_designer":
                resource_ids = [context["resource_id"]]
            elif context["page_type"] == "media_library":
                resource_ids = [media_resource(context["resource_id"])]
            elif context["page_type"] == "media_item":
                resource_ids = [media_resource(context["library_id"])]
            elif context["page_type"] == "workflow_jobs" and context["selected_job"]:
                resource_ids = [context["selected_job"]["workflow_id"]]
            elif context["page_type"] == "download_plans":
                if context["filters"]["workflow_id"]:
                    resource_ids = [context["filters"]["workflow_id"]]
                if selected := context["selected_plan"]:
                    resource_ids.append(selected["workflow_id"])
                    if user.role != UserRole.ADMIN and not await cls.allowed(
                        resource_ids, user
                    ):
                        raise KaloscopeException(
                            ErrorCode.PERMISSION_DENIED, status_code=403
                        )
                    plan = await DownloadPlan.get_or_none(
                        id=selected["plan_id"], graph_id=selected["workflow_id"]
                    )
                    if plan is None:
                        raise BadRequestException
                    # a selected plan also reveals the library it transfers to
                    if plan.transfer_lib_id:
                        resource_ids.append(media_resource(plan.transfer_lib_id))

            elif context["page_type"] in {"active_downloads", "completed_downloads"}:
                resource_ids.append("admin:downloads")

            if not await cls.allowed(resource_ids, user, existing=True):
                raise KaloscopeException(ErrorCode.PERMISSION_DENIED, status_code=403)
            if context["page_type"] == "workflow_jobs" and context["selected_job"]:
                selected = context["selected_job"]
                if not await FlowJob.filter(
                    id=selected["job_id"], graph_id=selected["workflow_id"]
                ).exists():
                    raise BadRequestException

        async with in_transaction():
            claimed = await AssistantConversation.filter(
                id=conversation_id, user_id=user.id, active_request=None
            ).update(
                active_request=body.request_id,
                lease_until=timezone.now() + timedelta(seconds=LEASE_SECONDS),
                updated_at=timezone.now(),
                model=body.model.model_dump(),
            )
            if not claimed:
                raise KaloscopeException(ErrorCode.ASSISTANT_BUSY, status_code=409)
            if await AssistantTurn.filter(
                conversation_id=conversation_id, request_id=body.request_id
            ).exists():
                raise KaloscopeException(
                    ErrorCode.ASSISTANT_REQUEST_EXISTS, status_code=409
                )
            retry_id = body.retry_of
            answered_retry = None
            if retry_id is not None:
                previous = (
                    await AssistantTurn.filter(
                        id=retry_id, conversation_id=conversation_id
                    )
                    .exclude(status="complete")
                    .first()
                )
                if previous is None:
                    raise NotFoundException
                if previous.request_id.startswith("answer-"):
                    answered_retry = previous
                elif previous.retry_of:
                    answered_retry = await AssistantTurn.get_or_none(
                        id=previous.retry_of,
                        conversation_id=conversation_id,
                        request_id__startswith="answer-",
                    )
                if answered_retry:
                    if not await cls.allowed(answered_retry.resource_ids, user):
                        raise ForbiddenException
                    retry_id = answered_retry.id
                    resource_ids.extend(answered_retry.resource_ids)

            if isinstance(body.context, WorkflowDesignerContext):
                if context is None:
                    raise BadRequestException
                snapshot = await cls.read_snapshot(
                    conversation_id, body.context.snapshot_id, user
                )
                if (
                    snapshot.workflow_id != body.context.resource_id
                    or snapshot.draft_version != body.context.draft_version
                    or not set(body.context.selected_node_ids).issubset(
                        {node["id"] for node in snapshot.document["nodes"]}
                    )
                ):
                    raise BadRequestException
                context.update(
                    editable=await cls.direct_edit(body.context, user),
                    graph={
                        "node_count": len(snapshot.document["nodes"]),
                        "edge_count": len(snapshot.document["edges"]),
                    },
                )

            prompt = answered_retry.prompt if answered_retry else body.prompt.strip()
            if body.answer_to:
                from app.services.assistant_questions import continuation_prompt

                prompt, provenance = await continuation_prompt(
                    conversation_id, body.answer_to, user
                )
                resource_ids.extend(provenance)
            turn = await AssistantTurn.create(
                conversation_id=conversation_id,
                request_id=body.request_id,
                prompt=prompt,
                model=body.model.model_dump(),
                context=context,
                resource_ids=resource_ids,
                retry_of=retry_id,
            )
            turn.timezone = body.timezone
            if not conversation.title:
                await AssistantConversation.filter(id=conversation_id).update(
                    title=body.prompt.strip()[:120]
                )

        return turn

    @staticmethod
    async def direct_edit(context: WorkflowDesignerContext, user: UserInfo) -> bool:
        """Decide whether a designer turn may create saveable canvas edits.

        The page reports only its own mode; current editor rights and workflow
        editability can narrow it but never widen it. Tools still recheck both
        when a preview runs.

        Args:
            context: Validated designer context captured when the request was sent.
            user: Authenticated account with current permissions.

        Returns:
            Whether previews in this turn may become direct edits of the canvas.
        """
        if not context.editable:
            return False
        try:
            FlowGraphService.require_editor(user)
            graph = await FlowGraphService.get_accessible(context.resource_id, user)
        except (ForbiddenException, NotFoundException):
            return False
        return graph.editable

    @classmethod
    async def checkpoint(cls, turn: AssistantTurn, **values: Any) -> None:
        """Persist progress only while this turn still owns the conversation lease.

        Args:
            turn: Active persisted attempt.
            **values: Updated text, usage, state, or error fields.

        Raises:
            KaloscopeException: If another attempt owns the conversation.
        """
        async with in_transaction():
            claimed = await AssistantConversation.filter(
                id=turn.conversation_id, active_request=turn.request_id
            ).update(
                lease_until=timezone.now() + timedelta(seconds=LEASE_SECONDS),
                updated_at=timezone.now(),
            )
            if not claimed:
                raise KaloscopeException(ErrorCode.ASSISTANT_BUSY, status_code=409)
            await AssistantTurn.filter(id=turn.id, status="streaming").update(**values)

    @classmethod
    async def finish(cls, turn: AssistantTurn, **values: Any) -> None:
        """Finalize an owned attempt and release its lease in the same transaction.

        Args:
            turn: Active persisted attempt.
            **values: Final text, terminal state, error, and usage.
        """
        async with in_transaction():
            await cls.checkpoint(turn, **values)
            await AssistantToolCall.filter(turn_id=turn.id, status="running").update(
                status="interrupted"
            )
            await AssistantConversation.filter(
                id=turn.conversation_id, active_request=turn.request_id
            ).update(active_request=None, lease_until=None)

    @classmethod
    async def record_resources(
        cls, turn: AssistantTurn, resource_ids: list[int | str]
    ) -> None:
        """Track business resources contributing data to this attempt.

        Args:
            turn: Active persisted attempt.
            resource_ids: Workflow IDs or typed media library references returned
                by authorized tools.
        """
        turn.resource_ids = sorted(
            set(turn.resource_ids) | set(resource_ids), key=resource_order
        )
        await cls.checkpoint(turn, resource_ids=turn.resource_ids)
