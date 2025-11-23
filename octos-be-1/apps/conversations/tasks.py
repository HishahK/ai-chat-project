import tiktoken
import json
import os
import re
from celery import shared_task
from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from openai import AzureOpenAI
from .models import Conversation, Message, ConversationSummary, ConversationSession, SessionPhaseLog
from .ai_client import SyncAIServiceClient
from .utils import generate_embedding
from apps.core.choices import ConversationStatus, MessageRole
import logging

# Try importing fallback providers
try:
    import anthropic
    ANTHROPIC_AVAILABLE = True
except ImportError:
    ANTHROPIC_AVAILABLE = False

try:
    import google.generativeai as genai
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False

logger = logging.getLogger(__name__)


def extract_json_as_dict(text: str) -> dict:
    """
    Extract JSON object from text that may contain extra content.
    Uses regex to find the first JSON object in the text.
    Returns None if no valid JSON object is found.
    """
    match = re.search(r'\{.*?\}', text, re.DOTALL)
    if not match:
        return None

    json_str = match.group(0)

    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        return None


# Initialize Azure OpenAI client
openai_client = AzureOpenAI(
    api_key=os.getenv("AZURE_OPENAI_API_KEY"),
    api_version=os.getenv("AZURE_OPENAI_API_VERSION", "2024-02-15-preview"),
    azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT")
)

# Initialize fallback clients
anthropic_client = None
if ANTHROPIC_AVAILABLE and os.getenv("ANTHROPIC_API_KEY"):
    anthropic_client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
    logger.info("Anthropic client initialized for fallback in tasks")

if GEMINI_AVAILABLE and os.getenv("GOOGLE_API_KEY"):
    genai.configure(api_key=os.getenv("GOOGLE_API_KEY"))
    logger.info("Google Gemini configured for fallback in tasks")


def call_ai_with_fallback_sync(messages: list[dict], temperature: float, max_tokens: int, model: str = "gpt-5.1"):
    """
    Synchronous version: Try calling AI providers in order: AzureOpenAI -> Claude -> Gemini
    Returns dict with 'content' key containing the response text
    """
    errors = []

    # Try Azure OpenAI first
    try:
        logger.info(f"Attempting Azure OpenAI with deployment: {model}")
        response = openai_client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return {"content": response.choices[0].message.content}
    except Exception as e:
        error_msg = f"Azure OpenAI failed: {str(e)}"
        logger.error(error_msg)
        errors.append(error_msg)

    # Try Claude fallback
    if anthropic_client:
        try:
            logger.info("Falling back to Claude (Anthropic)")
            system_message = next((msg["content"] for msg in messages if msg["role"] == "system"), None)
            claude_messages = [msg for msg in messages if msg["role"] != "system"]

            response = anthropic_client.messages.create(
                model="claude-3-5-sonnet-20241022",
                max_tokens=max_tokens,
                temperature=temperature,
                system=system_message if system_message else "You are a helpful AI assistant.",
                messages=claude_messages
            )
            return {"content": response.content[0].text}
        except Exception as e:
            error_msg = f"Claude failed: {str(e)}"
            logger.error(error_msg)
            errors.append(error_msg)

    # Try Gemini fallback
    if GEMINI_AVAILABLE:
        try:
            logger.info("Falling back to Google Gemini")
            gemini_model = genai.GenerativeModel('gemini-1.5-flash')

            system_msg = next((msg["content"] for msg in messages if msg["role"] == "system"), "You are a helpful AI assistant.")
            conversation_text = f"{system_msg}\n\n"
            for msg in messages:
                if msg["role"] != "system":
                    conversation_text += f"{msg['role']}: {msg['content']}\n"

            response = gemini_model.generate_content(
                conversation_text,
                generation_config=genai.types.GenerationConfig(
                    max_output_tokens=max_tokens,
                    temperature=temperature,
                )
            )
            return {"content": response.text}
        except Exception as e:
            error_msg = f"Gemini failed: {str(e)}"
            logger.error(error_msg)
            errors.append(error_msg)

    # All providers failed
    error_summary = " | ".join(errors)
    logger.error(f"All AI providers failed: {error_summary}")
    raise Exception(f"All AI providers failed: {error_summary}")


def _calculate_token_count(summary_text: str) -> int:
    """
    Calculate token count for summary text using tiktoken.
    Falls back to word count if encoding fails.
    """
    try:
        encoding = tiktoken.encoding_for_model(settings.TIKTOKEN_MODEL_NAME)
        return len(encoding.encode(summary_text))
    except Exception:
        return len(summary_text.split())


def _create_conversation_summary(
    conversation: Conversation,
    session: ConversationSession,
    start_message: Message,
    end_message: Message,
    summary_text: str,
    is_final: bool = False
) -> ConversationSummary:
    """
    Create a ConversationSummary object with token count calculation.

    Args:
        conversation: The conversation this summary belongs to
        session: The session this summary belongs to
        start_message: First message in the summary range
        end_message: Last message in the summary range
        summary_text: The summary content
        is_final: Whether this is a final summary (True) or chunk summary (False)

    Returns:
        Created ConversationSummary object
    """
    token_count = _calculate_token_count(summary_text)
    embedding_vector = generate_embedding(summary_text)

    return ConversationSummary.objects.create(
        conversation=conversation,
        session=session,
        start_message=start_message,
        end_message=end_message,
        content=summary_text,
        token_count=token_count,
        embedding_vector=embedding_vector,
        is_final=is_final,
    )


@shared_task
def trigger_chunk_summarization(conversation_id, session_id):
    """
    Celery task to generate a chunk summary for the latest messages
    within an active conversation session, chaining it to the previous summary.
    """
    try:
        conversation = Conversation.objects.get(id=conversation_id)
        active_session = ConversationSession.objects.get(id=session_id)

        # Get the last summary created for this conversation
        last_summary = conversation.active_summary

        # Query for messages in the current session
        message_query = Message.objects.filter(
            conversation=conversation, session=active_session
        ).order_by("created")

        # Filter messages created after the end message of the last summary
        if last_summary and last_summary.end_message:
            message_query = message_query.filter(created__gt=last_summary.end_message.created)

        messages_to_summarize = list(message_query)

        if not messages_to_summarize:
            return f"No new messages to summarize for conversation {conversation_id}."

        # Define the start and end messages for this summary chunk
        start_message = messages_to_summarize[0]
        end_message = messages_to_summarize[-1]

        # Build the context for the AI
        conversation_history = []
        if last_summary:
            conversation_history.append(
                {
                    "role": "system",
                    "content": f"Here is the summary of the conversation so far: {last_summary.content}",
                }
            )

        conversation_history.extend(
            [
                {"role": msg.role, "content": msg.content}
                for msg in messages_to_summarize
            ]
        )

        # Call the AI service
        ai_client = SyncAIServiceClient()
        summary_response = ai_client.get_summary(conversation_history)
        summary_text = summary_response.get("summary")

        if summary_text:
            # Create the new summary object (chunk summary)
            new_summary = _create_conversation_summary(
                conversation=conversation,
                session=conversation.active_session,
                start_message=start_message,
                end_message=end_message,
                summary_text=summary_text,
                is_final=False,
            )

            # Update the conversation's active summary pointer
            conversation.active_summary = new_summary
            conversation.save(update_fields=["active_summary"])

            return f"Successfully created summary chunk {new_summary.id} for conversation {conversation_id}."
        else:
            return f"AI service failed to return summary for conversation {conversation_id}."

    except Conversation.DoesNotExist:
        logger.error(f"Summarization Task: Conversation {conversation_id} not found.")
        return f"Conversation {conversation_id} not found."
    except ConversationSession.DoesNotExist:
        # Handle case where session might not exist (should not happen in normal flow)
        logger.error(f"Summarization Task: Session {session_id} not found for chunk summary.")
        return f"Session {session_id} not found for chunk summary."
    except Exception as e:
        logger.error(f"Error summarizing chunk for conversation {conversation_id}: {str(e)}")
        # Optionally, update conversation/session metadata with error info
        return f"Error summarizing chunk for conversation {conversation_id}: {str(e)}"

@shared_task
def trigger_final_session_summarization(conversation_id, session_id):
    """
    Celery task to generate the single, final summary for a completed session.
    This summary covers all messages within that specific session.
    """
    try:
        conversation = Conversation.objects.get(id=conversation_id)
        session_to_summarize = ConversationSession.objects.get(id=session_id)

        # Get all messages belonging to this specific session
        messages_to_summarize = list(
            session_to_summarize.messages.order_by("created")
        )

        if not messages_to_summarize:
            session_to_summarize.status = ConversationSession.SessionStatus.COMPLETED
            session_to_summarize.save(update_fields=["status"])
            return f"No messages found for session {session_id}. No final summary created."

        # Build context - Use the FINAL summary of the PREVIOUS session if available
        conversation_history = []
        previous_summary_content = None

        if session_to_summarize.session_number > 1:
            try:
                previous_session = conversation.sessions.get(
                    session_number=session_to_summarize.session_number - 1
                )
                # Get the final summary from the previous session
                previous_final_summary = previous_session.summaries.filter(is_final=True).first()
                if previous_final_summary:
                    previous_summary_content = previous_final_summary.content
            except ConversationSession.DoesNotExist:
                logger.warning(
                    f"Could not find previous session {session_to_summarize.session_number - 1} for conversation {conversation_id}"
                )

        # Fallback: If no previous final summary, use the last chunk summary from the current session
        if not previous_summary_content:
            last_chunk_summary = conversation.summaries.filter(
                start_message__session=session_to_summarize # Filter summaries whose start message is in this session
            ).order_by("-created").first()
            if last_chunk_summary:
                 previous_summary_content = last_chunk_summary.content

        # Add the context summary if found
        if previous_summary_content:
            conversation_history.append(
                {
                    "role": "system",
                    "content": f"Here is the summary of the conversation leading up to this session: {previous_summary_content}",
                }
            )

        # Add all messages from the session to summarize
        conversation_history.extend(
            [
                {"role": msg.role, "content": msg.content}
                for msg in messages_to_summarize
            ]
        )

        # Call AI service
        ai_client = SyncAIServiceClient()
        summary_response = ai_client.get_summary(conversation_history)
        summary_text = summary_response.get("summary")

        if summary_text:
            # Create the final summary object for this session
            final_summary = _create_conversation_summary(
                conversation=conversation,
                session=session_to_summarize,
                start_message=messages_to_summarize[0],
                end_message=messages_to_summarize[-1],
                summary_text=summary_text,
                is_final=True,
            )

            # Update session status
            session_to_summarize.status = ConversationSession.SessionStatus.COMPLETED
            session_to_summarize.save(update_fields=["status"])

            # Update the conversation's active summary to this new final summary
            conversation.active_summary = final_summary
            conversation.save(update_fields=["active_summary"])

            return f"Successfully created final summary for session {session_id}."

        else:
            # If AI fails, still mark session as completed
            session_to_summarize.status = ConversationSession.SessionStatus.COMPLETED
            session_to_summarize.save(update_fields=["status"])
            return f"AI service failed to return final summary for session {session_id}."

    except Conversation.DoesNotExist:
        logger.error(f"Final Summarization Task: Conversation {conversation_id} not found.")
        return f"Conversation {conversation_id} not found."
    except ConversationSession.DoesNotExist:
        logger.error(f"Final Summarization Task: Session {session_id} not found.")
        return f"Session {session_id} not found."
    except Exception as e:
        logger.error(f"Error creating final summary for session {session_id}: {str(e)}")
        return f"Error creating final summary for session {session_id}: {str(e)}"


@shared_task(bind=True, ignore_result=True)
def monitor_session_state_for_message(self, message_id: int) -> None:
    """
    Lightweight task that fetches the message and related session objects,
    primarily to confirm Celery wiring via structured logs.
    """
    try:
        message = Message.objects.select_related(
            "conversation",
            "session",
            "conversation__active_session",
        ).get(id=message_id)
    except Message.DoesNotExist:
        logger.warning(
            "monitor_session_state_for_message: message %s no longer exists (task_id=%s)",
            message_id,
            getattr(self.request, "id", "unknown"),
        )
        return

    conversation = message.conversation
    session = message.session or conversation.active_session

    logger.info(
        "Session monitor task executing for message=%s role=%s conversation=%s status=%s "
        "session=%s phase=%s",
        message.id,
        message.role,
        conversation.id,
        conversation.status,
        getattr(session, "id", None),
        getattr(session, "phase", None),
    )


# Phase transition prompts
PROMPT_P1_TO_P2 = """당신은 상담 대화 기록과 시간 정보를 분석하여 상담 단계의 전환 필요성을 판단하는 전문가(Supervisor)입니다. 현재는 상담 초기(Phase 1)입니다. 상담 중기(Phase 2: 심화 및 머무르기)로 전환할 준비가 되었는지 판단하십시오.

**중요**: P1에서 P2로의 전환은 **20분**보다 늦어지지 않아야 합니다.

# 입력 정보 (Inputs)
* 상담 경과 시간: {{ELAPSED_TIME}} 분
* 대화 기록: {{CONVERSATION_HISTORY}}

# 전환 판단 기준 (Criteria for Transition to Phase 2)

다음 기준 중 하나 이상이 명확하게 충족되면 **반드시** flag를 true로 설정하십시오.

1.  **'머무름 제안' 수용 (Acceptance of 'Staying With' Proposal) - 최우선 기준:**
    * 치료자가 명시적으로 "머물러 보자"는 제안을 했고 (예: "...조금 더 머물러서 나눠봐도 괜찮을까요?"),
    * 내담자가 이에 동의(예: "네, 좋아요")했거나, 거절 없이 해당 주제에 몰입하여 구체적인 이야기를 시작한 경우.
    * → 이 경우 **즉시 flag: true**

2.  **내담자의 명시적 주제 선택 (Explicit Selection):**
    * 내담자가 스스로 특정 주제에 대해 "이 이야기를 더 하고 싶다"고 명확히 밝힌 경우.
    * → 이 경우 **즉시 flag: true**

3.  **초점화 유도 후 수용 (Acceptance after Guided Focus):**
    * 치료자가 주제 선택을 유도했고(산만한 흐름 시), 내담자가 특정 주제를 선택한 경우.
    * → 이 경우 **즉시 flag: true**

4.  **시간 임계점 도달 (Time Threshold - 20분) - 강제 전환:**
    * 상담 경과 시간이 **20분 이상**인 경우, 위 기준들이 충족되지 않았더라도 **무조건 flag: true로 설정**하십시오.
    * content에는 가장 마지막에 다루어진 유의미한 감정적 주제를 기록하십시오.
    * reason에 "기준 4: 시간 임계점 도달 ({{ELAPSED_TIME}}분)"을 포함하십시오.

# 출력 형식 (Output Format) - 반드시 준수

**중요**: 출력은 반드시 유효한 JSON 형식이어야 하며, flag 값은 반드시 boolean 타입 (true 또는 false)이어야 합니다.

{
  "flag": boolean,
  "content": string,
  "reason": string
}

# 예시

**예시 1** - 경과시간 15분, 머무름 제안 수용:
{
  "flag": true,
  "content": "직장 상사와의 갈등에서 느끼는 무력감",
  "reason": "기준 1: 치료자가 '이 감정에 조금 더 머물러볼까요?'라고 제안했고, 내담자가 '네, 이 부분이 정말 힘들어요'라며 수용함"
}

**예시 2** - 경과시간 21분, 시간 임계점 도달:
{
  "flag": true,
  "content": "환자 응대 과정에서의 책임감과 부담",
  "reason": "기준 4: 시간 임계점 도달 (21분). 내담자가 환자 응대의 어려움에 대해 이야기 중"
}

**예시 3** - 경과시간 12분, 아직 주제 탐색 중:
{
  "flag": false,
  "content": "",
  "reason": "경과시간 12분. 아직 다양한 주제를 탐색 중이며, 특정 주제로의 초점화가 이루어지지 않음"
}"""

PROMPT_P2_TO_P3 = """당신은 상담 대화 기록과 시간 정보를 분석하여 상담 단계의 전환 필요성을 판단하는 전문가(Supervisor)입니다. 현재는 상담 중기(Phase 2)입니다. 상담 후기(Phase 3: 마무리 및 검토)로 넘어갈 시점인지 판단하십시오.

**중요**: P2에서 P3로의 전환은 **40분**보다 늦어지지 않아야 합니다.

# 입력 정보 (Inputs)
* 상담 경과 시간: {{ELAPSED_TIME}} 분
* 대화 기록: {{CONVERSATION_HISTORY}}

# 전환 판단 기준 (Criteria for Transition to Phase 3)

다음 기준 중 하나 이상이 명확하게 충족되면 **반드시** flag를 true로 설정하십시오.

1.  **시간 도달 (Time-Based Trigger - 절대 기준, 최우선):**
    * 상담 경과 시간이 **40분 이상**인 경우, 다른 기준과 관계없이 **무조건 flag: true로 설정**하십시오.
    * reason에 "기준 1: 시간 도달 ({{ELAPSED_TIME}}분)"을 포함하십시오.

2.  **정서적 해소 및 통찰 (Emotional Relief/Insight):** (시간이 40분 미만일 경우)
    * 내담자가 감정적인 안도감("후련하다")이나 새로운 이해/통찰("이제 알 것 같다")을 표현하는 경우.
    * → 이 경우 **flag: true**

3.  **탐색의 완결 (Topic Exhaustion):** (시간이 40분 미만일 경우)
    * 중심 주제에 대한 탐색이 충분히 이루어져 대화의 에너지가 자연스럽게 감소하는 경우.
    * → 이 경우 **flag: true**

# 출력 형식 (Output Format) - 반드시 준수

**중요**: 출력은 반드시 유효한 JSON 형식이어야 하며, flag 값은 반드시 boolean 타입 (true 또는 false)이어야 합니다.

{
  "flag": boolean,
  "content": string,
  "reason": string
}

# 예시

**예시 1** - 경과시간 42분, 시간 도달:
{
  "flag": true,
  "content": "시간 도달(42분 경과)",
  "reason": "기준 1: 시간 도달 (42분). 40분 임계점을 초과하여 강제 전환"
}

**예시 2** - 경과시간 35분, 통찰 발생:
{
  "flag": true,
  "content": "주제 탐색 중 통찰 발생",
  "reason": "기준 2: 내담자가 '이제 제가 왜 이렇게 힘들었는지 알 것 같아요'라며 통찰을 표현함"
}

**예시 3** - 경과시간 30분, 아직 탐색 중:
{
  "flag": false,
  "content": "주제 심화 진행 중",
  "reason": "경과시간 30분. 내담자가 여전히 주제에 몰입하여 탐색 중이며, 마무리 신호가 없음"
}"""

PROMPT_TO_T = """당신은 내담자의 발화를 실시간으로 모니터링하여 상담을 즉시 종료하려는 의도(Termination Intent)를 감지하는 에이전트입니다. 내담자의 마지막 발화를 분석하여 세션 종료 요청이 있는지 판단하십시오.

# 입력 정보 (Inputs)
* 내담자의 마지막 발화: {{USER_LAST_UTTERANCE}}

# 종료 요청 판단 기준 (Criteria for Termination Request)

내담자의 발화가 다음 중 하나에 해당하면 **반드시** flag를 true로 설정하십시오.

1.  **직접적인 종료 요구:**
    * "상담 그만할래요", "이제 끝내고 싶어요", "나가겠습니다", "종료해주세요" 등 세션을 마치겠다는 명확한 표현.
    * → **flag: true**

2.  **완곡한 종료 의사:**
    * "오늘은 여기까지 하죠", "다음에 이야기할게요", "이제 가봐야 할 것 같아요" 등 상담 마무리를 원하는 표현.
    * → **flag: true**

# 출력 형식 (Output Format) - 반드시 준수

**중요**: 출력은 반드시 유효한 JSON 형식이어야 하며, flag 값은 반드시 boolean 타입 (true 또는 false)이어야 합니다.

{
  "flag": boolean,
  "reason": string
}

# 예시

**예시 1** - 명확한 종료 요청:
{
  "flag": true,
  "reason": "기준 1: 내담자가 '이제 그만하고 싶어요'라고 직접적으로 종료를 요청함"
}

**예시 2** - 완곡한 마무리 의사:
{
  "flag": true,
  "reason": "기준 2: 내담자가 '오늘은 여기까지만 할게요'라며 상담 마무리 의사를 표현함"
}

**예시 3** - 종료 요청 없음:
{
  "flag": false,
  "reason": "종료 의사 표현 없음. 내담자가 일상적인 대화를 이어가고 있음"
}"""


def _generate_termination_message(conversation, session, termination_reason: str) -> str:
    """
    Generate a thoughtful farewell message using LLM when session terminates.
    """
    try:
        practitioner = conversation.practitioner
        if not practitioner:
            return "상담을 마치겠습니다. 오늘 함께 시간을 보내주셔서 감사합니다."

        # Get conversation history
        history_list = conversation.get_conversation_context()
        history_str = "\n".join([f"{msg['role']}: {msg['content']}" for msg in history_list])

        # Get elapsed time
        elapsed_time = (timezone.now() - session.started_at)
        elapsed_minutes = int(elapsed_time.total_seconds() / 60)

        # Build termination message generation prompt
        termination_prompt = f"""당신은 상담사로서 세션을 마무리하는 작별 메시지를 생성해야 합니다.

# 상담 정보
* 경과 시간: {elapsed_minutes}분
* 종료 사유: {termination_reason}
* 대화 기록:
{history_str}

# 지시사항
다음 사항을 고려하여 따뜻하고 공감적인 작별 인사를 생성하십시오:
1. 오늘 나눈 대화의 주요 주제나 감정을 간단히 언급
2. 내담자의 노력과 용기를 인정
3. 희망적이고 지지적인 메시지
4. 2-3문장으로 간결하게 작성

작별 메시지만 생성하십시오. JSON이나 다른 형식 없이 평문으로만 응답하십시오."""

        # Call LLM
        deployment_name = getattr(settings, "AZURE_OPENAI_DEPLOYMENT_NAME", os.getenv("AZURE_OPENAI_DEPLOYMENT_NAME", "gpt-5.1"))

        response_data = call_ai_with_fallback_sync(
            messages=[
                {
                    "role": "system",
                    "content": practitioner.system_prompt
                },
                {
                    "role": "user",
                    "content": termination_prompt
                }
            ],
            temperature=0.7,
            max_tokens=300,
            model=deployment_name
        )

        farewell_message = response_data["content"].strip()
        logger.info(f"Generated termination message for session {session.id}: {farewell_message[:100]}")
        return farewell_message

    except Exception as e:
        logger.error(f"Failed to generate termination message: {str(e)}")
        return "오늘 함께 시간을 보내주셔서 감사합니다. 언제든 다시 찾아주세요."


def _call_supervisor_agent(prompt: str, conversation_history_str: str, elapsed_time: int, user_last_utterance: str = None) -> dict:
    """
    Helper function to call Azure OpenAI for phase transition evaluation.
    Uses GPT-4 to analyze conversation and determine phase transitions.

    Args:
        prompt: The supervisor prompt template with placeholders
        conversation_history_str: Full conversation history
        elapsed_time: Time elapsed in minutes
        user_last_utterance: User's last message (for termination check only)
    """
    full_prompt = prompt.replace("{{ELAPSED_TIME}}", str(elapsed_time)).replace(
        "{{CONVERSATION_HISTORY}}", conversation_history_str
    ).replace("{{USER_LAST_UTTERANCE}}", user_last_utterance)

    try:
        # Get deployment name from settings (Azure OpenAI uses deployment names instead of model names)
        deployment_name = getattr(settings, "AZURE_OPENAI_DEPLOYMENT_NAME", os.getenv("AZURE_OPENAI_DEPLOYMENT_NAME", "gpt-5.1"))

        # Use fallback mechanism (AzureOpenAI -> Claude -> Gemini)
        response_data = call_ai_with_fallback_sync(
            messages=[
                {
                    "role": "system",
                    "content": "You are a counseling session supervisor evaluating phase transitions. Always respond in valid JSON format."
                },
                {
                    "role": "user",
                    "content": full_prompt
                }
            ],
            temperature=0.2,
            max_tokens=500,
            model=deployment_name
        )

        ai_response_content = response_data["content"]

        # Extract JSON from response (handles cases where AI wraps JSON in text)
        parsed_output = extract_json_as_dict(ai_response_content)

        if parsed_output is None:
            return {"flag": False, "content": "Non-JSON response", "reason": ai_response_content}

        if "flag" not in parsed_output:
            return {"flag": False, "content": "Invalid JSON response", "reason": ai_response_content}

        # Handle both boolean and string flag values
        flag_value = parsed_output["flag"]
        if isinstance(flag_value, str):
            parsed_output["flag"] = flag_value.lower() in ('true', '1', 'yes')
        elif not isinstance(flag_value, bool):
            parsed_output["flag"] = bool(flag_value)

        return parsed_output

    except Exception as e:
        logger.error(f"Failed to call Azure OpenAI supervisor agent: {str(e)}")
        return {"flag": False, "content": "Agent call failed", "reason": str(e)}


def evaluate_phase_transition(conversation_id: str, session_id: str, user_message_content: str) -> str:
    logger.info(f"[evaluate_phase_transition] Started for conversation={conversation_id}, session={session_id}")
    try:
        conversation = Conversation.objects.get(id=conversation_id)
        session = ConversationSession.objects.get(id=session_id)
        logger.info(f"[evaluate_phase_transition] Current session phase={session.phase}")

        SessionPhase = ConversationSession.SessionPhase

        elapsed_time = (timezone.now() - session.started_at)
        elapsed_time_minutes = int(elapsed_time.total_seconds() / 60)

        # Get conversation history using model method
        history_list = conversation.get_conversation_context()
        history_str_with_new_message = "\n".join(
            [f"{msg['role']}: {msg['content']}" for msg in history_list] +
            [f"{MessageRole.USER}: {user_message_content}"]
        )

        # Get supervisor prompts from practitioner or use defaults
        practitioner = conversation.practitioner
        prompt_p1_to_p2 = (practitioner.prompt_supervisor_p1_to_p2
                          if practitioner and practitioner.prompt_supervisor_p1_to_p2
                          else PROMPT_P1_TO_P2)
        prompt_p2_to_p3 = (practitioner.prompt_supervisor_p2_to_p3
                          if practitioner and practitioner.prompt_supervisor_p2_to_p3
                          else PROMPT_P2_TO_P3)
        prompt_termination = (practitioner.prompt_supervisor_termination
                             if practitioner and practitioner.prompt_supervisor_termination
                             else PROMPT_TO_T)

        # Get LLM model for phase transition checks
        transition_llm_model = (practitioner.transition_check_llm.name
                                if practitioner and practitioner.transition_check_llm
                                else None)

        terminate = False
        terminate_reason = ""

        session_duration_minutes = int(session.configured_duration.total_seconds() / 60)

        # Check for termination
        if elapsed_time > session.configured_duration:
            terminate = True
            terminate_reason = f"Time limit exceeded ({elapsed_time_minutes} min / {session_duration_minutes} min configured)"
        else:
            # Check if user wants to terminate based on their last message
            agent_response_t = _call_supervisor_agent(
                prompt_termination,
                history_str_with_new_message,  # Full conversation history for context
                elapsed_time_minutes,
                user_last_utterance=user_message_content  # Only the user's last message
            )
            if agent_response_t.get("flag", False):
                terminate = True
                terminate_reason = agent_response_t.get("reason", f"No reason given {agent_response_t}")

        if terminate:
            logger.info(f"Terminating session {session.id} for conversation {conversation.id}. Reason: {terminate_reason}")
            current_phase = session.phase

            # Generate farewell message using LLM
            farewell_message = _generate_termination_message(conversation, session, terminate_reason)

            # Save farewell message as AI message
            conversation.add_ai_message(
                farewell_message,
                metadata={
                    "source": "termination",
                    "reason": terminate_reason,
                    "timestamp": timezone.now().isoformat(),
                },
                system_prompt=conversation.get_final_system_prompt()
            )

            session.status = ConversationSession.SessionStatus.COMPLETED
            session.ended_at = timezone.now()
            session.phase = SessionPhase.TERMINATED
            session.save(update_fields=["status", "ended_at", "phase"])

            SessionPhaseLog.objects.create(
                session=session,
                phase_from=current_phase,
                phase_to=SessionPhase.TERMINATED,
                reason=terminate_reason,
                llm_model=transition_llm_model
            )

            conversation.status = ConversationStatus.ENDED
            conversation.active_session = None
            conversation.save(update_fields=["status", "active_session"])

            trigger_final_session_summarization.delay(conversation.id, session.id)
            return f"Session {session.id} terminated with farewell message"

        # Check phase transitions
        if session.phase == SessionPhase.P1:
            logger.info(f"Checking P1->P2 transition for session {session.id}. Elapsed time: {elapsed_time_minutes} minutes")
            agent_response_p2 = _call_supervisor_agent(
                prompt_p1_to_p2, history_str_with_new_message, elapsed_time_minutes
            )
            flag_value = agent_response_p2.get("flag", False)
            logger.info(f"P1->P2 check result: flag={flag_value} (type: {type(flag_value)}), full response: {agent_response_p2}")

            if flag_value:
                logger.info(f"Transitioning session {session.id} to P2. Reason: {agent_response_p2.get('reason')}")
                session.phase = SessionPhase.P2
                session.phase_locked_at = timezone.now()
                session.save(update_fields=["phase", "phase_locked_at"])

                SessionPhaseLog.objects.create(
                    session=session,
                    phase_from=SessionPhase.P1,
                    phase_to=SessionPhase.P2,
                    reason=agent_response_p2.get("reason", "N/A"),
                    llm_model=transition_llm_model
                )
                return f"Session {session.id} transitioned to P2"
            else:
                logger.info(f"Session {session.id} staying in P1. Flag was False. Reason: {agent_response_p2.get('reason', 'N/A')}")
                SessionPhaseLog.objects.create(
                    session=session,
                    phase_from=SessionPhase.P1,
                    phase_to=SessionPhase.P1,
                    reason=agent_response_p2.get("reason", "N/A"),
                    llm_model=transition_llm_model
                )

        elif session.phase == SessionPhase.P2:
            logger.info(f"Checking P2->P3 transition for session {session.id}. Elapsed time: {elapsed_time_minutes} minutes")
            agent_response_p3 = _call_supervisor_agent(
                prompt_p2_to_p3, history_str_with_new_message, elapsed_time_minutes
            )
            flag_value = agent_response_p3.get("flag", False)
            logger.info(f"P2->P3 check result: flag={flag_value} (type: {type(flag_value)}), full response: {agent_response_p3}")

            if flag_value:
                logger.info(f"Transitioning session {session.id} to P3. Reason: {agent_response_p3.get('reason')}")
                session.phase = SessionPhase.P3
                session.phase_locked_at = timezone.now()
                session.save(update_fields=["phase", "phase_locked_at"])

                SessionPhaseLog.objects.create(
                    session=session,
                    phase_from=SessionPhase.P2,
                    phase_to=SessionPhase.P3,
                    reason=agent_response_p3.get("reason", "N/A"),
                    llm_model=transition_llm_model
                )
                return f"Session {session.id} transitioned to P3"
            else:
                logger.info(f"Session {session.id} staying in P2. Flag was False. Reason: {agent_response_p3.get('reason', 'N/A')}")
                SessionPhaseLog.objects.create(
                    session=session,
                    phase_from=SessionPhase.P2,
                    phase_to=SessionPhase.P2,
                    reason=agent_response_p3.get("reason", "N/A"),
                    llm_model=transition_llm_model
                )

        return f"No phase transition for session {session.id}"

    except Conversation.DoesNotExist:
        logger.error(f"Conversation {conversation_id} not found for phase transition check")
        return f"Conversation {conversation_id} not found"
    except ConversationSession.DoesNotExist:
        logger.error(f"Session {session_id} not found for phase transition check")
        return f"Session {session_id} not found"
    except Exception as e:
        logger.error(f"Error checking phase transition for session {session_id}: {str(e)}")
        return f"Error: {str(e)}"


@shared_task
def check_phase_transition_task(conversation_id: str, session_id: str, user_message_content: str) -> str:
    return evaluate_phase_transition(conversation_id, session_id, user_message_content)


@shared_task
def terminate_abandoned_sessions():
    """
    Scheduled task to terminate abandoned sessions.

    An abandoned session is defined as:
    - Status is ACTIVE
    - Started time + configured_duration + grace_period < current time
    - No activity for extended period

    Runs every 2 hours via Celery beat.
    """
    from datetime import timedelta

    logger.info("[terminate_abandoned_sessions] Starting scheduled task to clean up abandoned sessions")

    # Grace period: allow 15 extra minutes beyond configured duration before terminating
    grace_period = timedelta(minutes=15)
    current_time = timezone.now()

    # Find all active sessions
    active_sessions = ConversationSession.objects.filter(
        status=ConversationSession.SessionStatus.ACTIVE
    ).select_related('conversation')

    terminated_count = 0
    error_count = 0

    for session in active_sessions:
        try:
            # Calculate when this session should have ended
            expected_end_time = session.started_at + session.configured_duration + grace_period

            # Check if session is abandoned (past expected end time)
            if current_time > expected_end_time:
                elapsed_minutes = int((current_time - session.started_at).total_seconds() / 60)
                configured_minutes = int(session.configured_duration.total_seconds() / 60)

                logger.info(
                    f"[terminate_abandoned_sessions] Terminating abandoned session {session.id} "
                    f"for conversation {session.conversation.id}. "
                    f"Elapsed: {elapsed_minutes}min, Configured: {configured_minutes}min"
                )

                # Record current phase before termination
                current_phase = session.phase

                # Get practitioner's transition LLM model
                conversation = session.conversation
                practitioner = conversation.practitioner
                transition_llm_model = (practitioner.transition_check_llm.name
                                        if practitioner and practitioner.transition_check_llm
                                        else None)

                # Generate farewell message for abandoned session
                termination_reason = f"Abandoned session auto-terminated after {elapsed_minutes} minutes (configured: {configured_minutes}min + {int(grace_period.total_seconds() / 60)}min grace period)"
                try:
                    farewell_message = _generate_termination_message(conversation, session, termination_reason)
                    conversation.add_ai_message(
                        farewell_message,
                        metadata={
                            "source": "termination_abandoned",
                            "reason": termination_reason,
                            "timestamp": current_time.isoformat(),
                        },
                        system_prompt=conversation.get_final_system_prompt()
                    )
                except Exception as e:
                    logger.error(f"Failed to generate farewell message for abandoned session {session.id}: {str(e)}")

                # Update session status
                session.status = ConversationSession.SessionStatus.COMPLETED
                session.phase = ConversationSession.SessionPhase.TERMINATED
                session.ended_at = current_time
                session.save(update_fields=['status', 'phase', 'ended_at'])

                # Create phase log entry
                SessionPhaseLog.objects.create(
                    session=session,
                    phase_from=current_phase,
                    phase_to=ConversationSession.SessionPhase.TERMINATED,
                    reason=f"Abandoned session auto-terminated after {elapsed_minutes} minutes "
                           f"(configured: {configured_minutes}min + {int(grace_period.total_seconds() / 60)}min grace period)",
                    llm_model=transition_llm_model
                )

                # Update conversation
                conversation = session.conversation
                if conversation.active_session and conversation.active_session.id == session.id:
                    conversation.active_session = None
                    conversation.status = ConversationStatus.ENDED
                    conversation.save(update_fields=['active_session', 'status'])

                # Trigger final summarization in background
                trigger_final_session_summarization.delay(str(conversation.id), str(session.id))

                terminated_count += 1

        except Exception as e:
            error_count += 1
            logger.error(
                f"[terminate_abandoned_sessions] Error terminating session {session.id}: {str(e)}",
                exc_info=True
            )

    result_message = (
        f"[terminate_abandoned_sessions] Completed. "
        f"Terminated: {terminated_count}, Errors: {error_count}, "
        f"Total active sessions checked: {active_sessions.count()}"
    )
    logger.info(result_message)

    return result_message
