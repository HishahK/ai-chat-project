from django.conf import settings
from django.db.models import Count
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from django.http import StreamingHttpResponse
from django.utils.translation import gettext_lazy as _

from apps.conversations.models import (
    Conversation,
    ConversationShare,
    Message,
    ConversationSession,
)
from apps.conversations.serializers import (
    ConversationCreateSerializer,
    ConversationListSerializer,
    ConversationSerializer,
    MessageSerializer,
)
from apps.core.choices import ConversationStatus, MessageRole

import logging

logger = logging.getLogger(__name__)


class ConversationViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    filterset_fields = ["status"]
    search_fields = ["title"]
    ordering_fields = ["created", "modified"]
    ordering = ["-created"]

    def get_queryset(self):
        return (
            Conversation.objects.filter(user=self.request.user, is_removed=False)
            .select_related("active_session", "active_summary", "practitioner")
            .annotate(total_messages=Count("messages"))
        )

    def get_serializer_class(self):
        if self.action == "create":
            return ConversationCreateSerializer
        elif self.action == "list":
            return ConversationListSerializer
        return ConversationSerializer

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=True, methods=["post"])
    def summarize(self, request, pk=None):
        conversation = self.get_object()

        if not conversation.active_session:
            return Response(
                {"error": _("No active session to summarize.")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from ..tasks import trigger_chunk_summarization
        trigger_chunk_summarization.delay(conversation.id, conversation.active_session.id)

        logger.info(f"Manual chunk summarization triggered for conversation {conversation.id}, session {conversation.active_session.id}.")
        return Response(
            {"status": _("Chunk summarization task triggered.")},
            status=status.HTTP_202_ACCEPTED
        )

    @action(detail=True, methods=["post"])
    def end_session(self, request, pk=None):
        conversation = self.get_object()
        active_session = conversation.active_session

        if not active_session:
            return Response(
                {"error": _("No active session to end.")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        logger.info(f"Frontend timer expired. Forcing end of session {active_session.id} for conversation {conversation.id}.")

        ended_session, new_session = conversation.end_active_session_and_rotate()

        return Response(
            {
                "status": _("Session ended, final summarization triggered, and new session started."),
                "ended_session_id": str(ended_session.id),
                "new_session_id": str(new_session.id),
            },
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=["post"])
    def end(self, request, pk=None):
        conversation = self.get_object()
        conversation.end_conversation()
        return Response({"status": _("Conversation ended and final summarization triggered.")})

    @action(detail=True, methods=["post"])
    def archive(self, request, pk=None):
        conversation = self.get_object()
        conversation.archive_conversation()
        return Response(
            {"status": _("Conversation archived"), "archived_at": conversation.archived_at}
        )

    @action(detail=True, methods=["post"])
    def reactivate(self, request, pk=None):
        conversation = self.get_object()
        conversation.reactivate_conversation()
        return Response({"status": _("Conversation reactivated")})

    @action(detail=True, methods=["get"])
    def messages(self, request, pk=None):
        conversation = self.get_object()
        messages = conversation.messages.all()
        page = self.paginate_queryset(messages)
        if page is not None:
            serializer = MessageSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = MessageSerializer(messages, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["post"])
    def share(self, request, pk=None):
        conversation = self.get_object()
        share_info, created = conversation.create_or_update_share(
            user=request.user,
            shared_title=request.data.get("shared_title"),
            expires_at=request.data.get("expires_at"),
            is_public=request.data.get("is_public", True),
        )
        logger.info(f"Conversation {conversation.id} {'shared' if created else 'share updated'}.")
        return Response(
            {
                "status": _("Conversation shared") if created else _("Share updated"),
                "share_token": share_info.share_token,
                "public_url": share_info.public_url,
                "shared_title": share_info.shared_title or conversation.title,
                "is_public": share_info.is_public,
                "expires_at": share_info.expires_at,
                "view_count": share_info.view_count,
            }
        )

    @action(detail=True, methods=["delete"])
    def unshare(self, request, pk=None):
        conversation = self.get_object()
        if conversation.remove_share():
            logger.info(f"Sharing removed for conversation {conversation.id}.")
            return Response({"status": _("Sharing removed")})
        else:
            return Response(
                {"error": _("Conversation is not shared")},
                status=status.HTTP_404_NOT_FOUND,
            )

    @action(detail=True, methods=["get"])
    def share_info(self, request, pk=None):
        conversation = self.get_object()
        try:
            share_info = conversation.share_info
            return Response(
                {
                    "is_shared": True,
                    "share_token": share_info.share_token,
                    "public_url": share_info.public_url,
                    "shared_title": share_info.shared_title or conversation.title,
                    "is_public": share_info.is_public,
                    "expires_at": share_info.expires_at,
                    "view_count": share_info.view_count,
                    "last_viewed_at": share_info.last_viewed_at,
                    "is_expired": share_info.is_expired,
                    "is_accessible": share_info.is_accessible,
                }
            )
        except ConversationShare.DoesNotExist:
            return Response({"is_shared": False})

    @action(detail=True, methods=["post"])
    def send_message(self, request, pk=None):
        conversation = self.get_object()
        if conversation.status != ConversationStatus.ACTIVE:
            return Response(
                {"error": _("Cannot send message to inactive conversation")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        user_message_content = request.data.get("content", "").strip()
        if not user_message_content:
            return Response(
                {"error": _("Message content is required")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user_msg = conversation.add_user_message(user_message_content)
        session = conversation.active_session

        from apps.conversations.utils import execute_phase_transition
        execute_phase_transition(conversation, session, user_message_content, "send_message")


        history_before_new_message = conversation.get_conversation_context()

        history_for_token_check = history_before_new_message
        conversation.check_token_threshold_and_summarize(history_for_token_check)

        try:
            from apps.conversations.services import AIServiceClient

            ai_response_content = AIServiceClient.send_sync(
                conversation, user_message_content, history_before_new_message, self._get_webhook_url()
            )
            ai_msg = conversation.add_ai_message(
                ai_response_content,
                metadata={
                    "source": "ai_service",
                    "timestamp": timezone.now().isoformat(),
                },
                system_prompt=conversation.get_final_system_prompt()
            )
            logger.info(f"Message sent and AI response received for conversation {conversation.id}, session {session.id}.")
            return Response(
                {
                    "user_message": MessageSerializer(user_msg).data,
                    "ai_message": MessageSerializer(ai_msg).data,
                    "ai_response": MessageSerializer(ai_msg).data,
                    "status": "message_sent",
                },
                status=status.HTTP_201_CREATED,
            )
        except Exception as e:
            logger.error(f"Failed to get AI response for conversation {conversation.id}: {str(e)}")
            return Response(
                {
                    "error": _("Failed to get AI response: {error}").format(error=str(e)),
                    "user_message": MessageSerializer(user_msg).data,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def _get_webhook_url(self):
        base_url = getattr(settings, "WEBHOOK_BASE_URL", "http://localhost:8000")
        return f"{base_url}/api/v1/webhook/receive-message/"

    @action(detail=True, methods=["post"])
    async def stream_message(self, request, pk=None):
        conversation = self.get_object()
        if conversation.status != ConversationStatus.ACTIVE:
            return Response(
                {"error": _("Cannot send message to inactive conversation")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        user_message_content = request.data.get("content", "").strip()
        if not user_message_content:
            return Response(
                {"error": _("Message content is required")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user_msg = conversation.add_user_message(user_message_content)
        session = conversation.active_session

        from apps.conversations.utils import execute_phase_transition
        execute_phase_transition(conversation, session, user_message_content, "stream_message")


        history_before_new_message = conversation.get_conversation_context()
        history_for_token_check = history_before_new_message
        conversation.check_token_threshold_and_summarize(history_for_token_check)

        try:
            from apps.conversations.services import AIServiceClient

            final_system_prompt = conversation.get_final_system_prompt()

            async def streaming_generator():
                full_ai_message = ""
                async for chunk in AIServiceClient.send_stream(
                    conversation, user_message_content, history_before_new_message
                ):
                    full_ai_message += chunk
                    yield chunk
                conversation.add_ai_message(
                    full_ai_message,
                    metadata={
                        "source": "ai_service_stream",
                        "timestamp": timezone.now().isoformat(),
                    },
                    system_prompt=final_system_prompt
                )
                logger.info(f"Streaming complete for conversation {conversation.id}, session {session.id}.")

            return StreamingHttpResponse(streaming_generator(), content_type="text/plain")
        except Exception as e:
            logger.error(f"Failed to stream AI response for conversation {conversation.id}: {str(e)}")
            return Response(
                {
                    "error": _("Failed to stream AI response: {error}").format(error=str(e)),
                    "user_message": MessageSerializer(user_msg).data,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class MessageViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = MessageSerializer
    filterset_fields = ["conversation", "role", "session"]
    ordering_fields = ["created"]
    ordering = ["created"]

    def get_queryset(self):
        return Message.objects.filter(
            conversation__user=self.request.user, conversation__is_removed=False
        )

    def perform_update(self, serializer):
        serializer.save(is_edited=True, edited_at=timezone.now())

    @action(detail=False, methods=["get"])
    def by_conversation(self, request):
        conversation_id = request.query_params.get("conversation_id")
        if not conversation_id:
            return Response(
                {"error": _("conversation_id parameter is required")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        conversation = get_object_or_404(
            Conversation, id=conversation_id, user=request.user, is_removed=False
        )
        messages = self.get_queryset().filter(conversation=conversation)

        session_id = request.query_params.get("session_id")
        if session_id:
            messages = messages.filter(session_id=session_id)

        page = self.paginate_queryset(messages)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(messages, many=True)
        return Response(serializer.data)


class AdminConversationViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAdminUser]
    serializer_class = ConversationSerializer
    filterset_fields = ["status", "user", "practitioner"]
    search_fields = ["title", "user__username", "user__email"]
    ordering_fields = ["created", "modified"]
    ordering = ["-created"]

    def get_queryset(self):
        return (
            Conversation.objects.all()
            .annotate(total_messages=Count("messages"))
            .select_related("user", "practitioner", "active_session", "active_summary")
        )

    @action(detail=True, methods=["get"])
    def messages(self, request, pk=None):
        conversation = self.get_object()
        messages = conversation.messages.all()
        page = self.paginate_queryset(messages)
        if page is not None:
            serializer = MessageSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = MessageSerializer(messages, many=True)
        return Response(serializer.data)


class AdminMessageViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAdminUser]
    serializer_class = MessageSerializer
    filterset_fields = ["conversation", "role", "conversation__user", "session"]
    search_fields = ["content", "conversation__user__username"]
    ordering_fields = ["created"]
    ordering = ["created"]

    def get_queryset(self):
        return Message.objects.all().select_related(
            "conversation__user", "conversation__practitioner", "session"
        )


@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def webhook_receive_message(request):
    from apps.conversations.webhook_security import (
        WebhookSecurity,
        WebhookSecurityError,
        create_webhook_error_response,
    )

    try:
        webhook_security = WebhookSecurity()
        headers = {
            "X-Webhook-Signature": request.META.get("HTTP_X_WEBHOOK_SIGNATURE", ""),
            "X-Webhook-Timestamp": request.META.get("HTTP_X_WEBHOOK_TIMESTAMP", ""),
        }
        try:
            verification_result = webhook_security.verify_webhook_request(
                request.body, headers
            )
            payload = verification_result["payload"]
        except WebhookSecurityError as e:
            logger.warning(f"Webhook security verification failed: {str(e)}")
            return create_webhook_error_response(str(e))

        conversation_id = payload.get("conversation_id")
        message_content = payload.get("message")
        metadata = payload.get("metadata", {})

        if not conversation_id or not message_content:
            return Response(
                {"error": _("conversation_id and message are required in webhook payload")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            conversation = Conversation.objects.get(
                id=conversation_id, is_removed=False
            )
        except Conversation.DoesNotExist:
            logger.warning(f"Webhook received for non-existent conversation: {conversation_id}")
            return Response(
                {"error": _("Conversation not found")}, status=status.HTTP_404_NOT_FOUND
            )

        active_session = conversation.active_session
        if active_session and active_session.is_expired:
            logger.warning(f"Webhook received message for expired session {active_session.id} on conversation {conversation.id}. Message will be associated, but session is expired.")

        ai_message = conversation.add_ai_message(
            message_content,
            metadata=metadata,
            system_prompt=conversation.get_final_system_prompt()
        )
        logger.info(
            f"Webhook received AI response for conversation {conversation_id}, "
            f"message ID: {ai_message.id}, session ID: {active_session.id if active_session else 'None'}"
        )

        return Response(
            {
                "status": "success",
                "message_id": str(ai_message.id),
                "conversation_id": str(conversation.id),
                "verified_at": verification_result["timestamp"],
            },
            status=status.HTTP_201_CREATED,
        )
    except Exception as e:
        logger.error(f"Webhook processing error: {str(e)}", exc_info=True)
        return Response(
            {"error": _("Internal server error during webhook processing")},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@api_view(["GET"])
@permission_classes([AllowAny])
def shared_conversation(request, share_token):
    try:
        share_info = ConversationShare.objects.select_related(
            "conversation", "conversation__user"
        ).get(share_token=share_token)

        if not share_info.is_accessible:
            return Response(
                {"error": _("Shared conversation is not accessible or has expired")},
                status=status.HTTP_404_NOT_FOUND,
            )

        share_info.increment_view_count()

        conversation = share_info.conversation
        messages = conversation.messages.all()
        messages_data = MessageSerializer(messages, many=True).data

        return Response(
            {
                "id": conversation.id,
                "title": share_info.shared_title or conversation.title,
                "created": conversation.created,
                "modified": conversation.modified,
                "message_count": len(messages_data),
                "messages": messages_data,
                "share_info": {
                    "view_count": share_info.view_count,
                    "last_viewed_at": share_info.last_viewed_at,
                    "shared_title": share_info.shared_title,
                    "is_public": share_info.is_public,
                },
            }
        )
    except ConversationShare.DoesNotExist:
        return Response(
            {"error": _("Shared conversation not found")}, status=status.HTTP_404_NOT_FOUND
        )