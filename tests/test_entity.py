"""Tests for telegram_bot_conversation entity."""

import asyncio
from collections.abc import Awaitable, Callable, Generator
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import async_capture_events, async_mock_service
from telegram.constants import InputMediaType
from telegramify_markdown import telegramify

from custom_components.telegram_bot_conversation.const import (
    CONF_ATTACHMENTS,
    CONF_CONVERSATION_AGENT,
    CONF_MERMAID,
    CONF_TMPDIR,
    DOMAIN,
)
from custom_components.telegram_bot_conversation.entity import (
    MAX_TELEGRAM_LENGTH,
    ConversationConfig,
)
from homeassistant.components import conversation
from homeassistant.components.conversation.const import ChatLogEventType
from homeassistant.components.telegram_bot.const import (
    DOMAIN as TELEGRAM_DOMAIN,
    TelegramBotChatAction,
    TelegramBotEvent,
    TelegramBotEventData,
    TelegramBotParseMode,
    TelegramBotService,
    TelegramBotServiceArgument,
    TelegramBotServiceResponse,
)
from homeassistant.const import CommonServiceArgument
from homeassistant.core import (
    Context,
    Event,
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers.chat_session import async_get_chat_session
from homeassistant.helpers.llm import ToolInput


def _first_chat_handler(mock_config_entry):
    """Return the first runtime chat handler."""
    subentry = next(iter(mock_config_entry.subentries.values()))
    return next(iter(mock_config_entry.runtime_data.chat_handlers.values())), subentry


@pytest.mark.parametrize("responses", [["Hello!"], ["First reply", "Second reply"]])
async def test_conversation_stream(
    hass: HomeAssistant,
    mock_receive_telegram_message: Callable[[str], Awaitable[None]],
    mock_conversation_agent: AsyncMock,
    mock_config_entry,
    responses: list[str],
) -> None:
    """Test plain text conversation using a streaming agent."""
    mock_conversation_agent.return_value = [
        conversation.AssistantContentDeltaDict(
            {"role": "assistant", "content": content}
        )
        for content in responses
    ]
    events = async_capture_events(hass, TelegramBotEvent.SENT)

    await mock_receive_telegram_message("Hi!")

    assert len(events) == len(responses)
    for event in events:
        assert event.data[TelegramBotEventData.CHAT_ID] == 12345678
        assert event.data[TelegramBotEventData.MESSAGE_THREAD_ID] == 0
        assert event.context.user_id is not None

    mock_conversation_agent.assert_awaited_once()
    user_content = mock_conversation_agent.await_args.args[0]
    assert user_content.role == "user"
    assert user_content.content == "Hi!"

    chat_log = next(iter(hass.data.get(conversation.chat_log.DATA_CHAT_LOGS).values()))

    assert len(chat_log.content) == len(responses) + 2
    assert chat_log.content[1].content == "Hi!"
    assert [content.content for content in chat_log.content[2:]] == responses
    assert all(content.agent_id == "Mock Agent ID" for content in chat_log.content[2:])

    # A later subscribed response must still be delivered, even with identical text.
    with (
        async_get_chat_session(hass, chat_log.conversation_id, context=None) as session,
        conversation.async_get_chat_log(hass, session) as chat_log,
    ):
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent("External agent", responses[-1])
        )
    await hass.async_block_till_done()
    assert len(events) == len(responses) + 1


@pytest.mark.parametrize("partial_text", [None, "Partial reply", "Agent failed"])
async def test_conversation_agent_error(
    hass: HomeAssistant,
    mock_receive_telegram_message: Callable[[str], Awaitable[None]],
    mock_conversation_agent: AsyncMock,
    mock_config_entry,
    partial_text: str | None,
) -> None:
    """Handled agent errors are sent once, including after a partial response."""

    def response() -> Generator[conversation.AssistantContentDeltaDict]:
        if partial_text is not None:
            yield conversation.AssistantContentDeltaDict(
                role="assistant", content=partial_text
            )
        raise HomeAssistantError("Agent failed")

    mock_conversation_agent.return_value = response()
    events = async_capture_events(hass, TelegramBotEvent.SENT)

    await mock_receive_telegram_message("Hi!")

    assert len(events) == 1
    assert events[0].data[TelegramBotEventData.CHAT_ID] == 12345678
    mock_conversation_agent.assert_awaited_once()
    chat_log = next(iter(hass.data[conversation.chat_log.DATA_CHAT_LOGS].values()))
    assert isinstance(chat_log.content[-1], conversation.AssistantContent)
    assert chat_log.content[-1].content == "Error: Agent failed"


async def test_conversation_nonstream(
    hass: HomeAssistant,
    mock_receive_telegram_message: Callable[[str], Awaitable[None]],
    mock_config_entry,
) -> None:
    """Test plain text conversation using a non-streaming agent."""
    subentry = next(iter(mock_config_entry.subentries.values()))
    hass.config_entries.async_update_subentry(
        mock_config_entry,
        subentry,
        data={k: v for k, v in subentry.data.items() if k != CONF_CONVERSATION_AGENT},
    )

    events = async_capture_events(hass, TelegramBotEvent.SENT)

    await mock_receive_telegram_message("Hi!")

    assert len(events) == 1
    event = events[0]
    assert event.data[TelegramBotEventData.CHAT_ID] == 12345678
    assert event.data[TelegramBotEventData.MESSAGE_THREAD_ID] == 0
    assert event.context.user_id is not None

    chat_log = next(iter(hass.data.get(conversation.chat_log.DATA_CHAT_LOGS).values()))

    assert len(chat_log.content) == 5
    assert chat_log.content[1].content == "Hi!"
    assert chat_log.content[-1].content == "Hello from Home Assistant."
    assert chat_log.content[-1].agent_id == "conversation.home_assistant"


async def test_conversation_rejects_another_user_before_adding_content(
    hass: HomeAssistant,
    mock_config_entry,
    mock_conversation_agent: AsyncMock,
) -> None:
    """A rejected conversation turn releases the lock and leaves history intact."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    conversation_id = f"telegram_{chat_handler.chat_id}"
    owner_context = Context(user_id=chat_handler.user_id)
    with (
        async_get_chat_session(hass, conversation_id, context=owner_context) as session,
        conversation.async_get_chat_log(hass, session) as chat_log,
    ):
        chat_log.async_add_user_content(conversation.UserContent("Owner question"))
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent("Mock Agent ID", "Owner reply")
        )
    original_content = list(chat_log.content)
    other_user = await hass.auth.async_create_user("Another user")
    receive_lock = asyncio.Lock()
    await receive_lock.acquire()

    with (
        patch.object(chat_handler, "send_message", AsyncMock()) as send_message,
        pytest.raises(Unauthorized),
    ):
        await chat_handler.async_process_message(
            Event(
                TelegramBotEvent.TEXT,
                {TelegramBotEventData.TEXT: "Another user's question"},
                context=Context(user_id=other_user.id),
            ),
            receive_lock,
        )

    assert not receive_lock.locked()
    assert chat_log.content == original_content
    assert session.user_id == chat_handler.user_id
    send_message.assert_awaited_once()
    mock_conversation_agent.assert_not_awaited()


async def test_external_message_does_not_claim_conversation_ownership(
    hass: HomeAssistant,
    mock_config_entry,
) -> None:
    """A notification does not assign its automation user's ownership to the chat."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    other_user = await hass.auth.async_create_user("Automation user")

    await chat_handler.async_handle_service_call(
        TelegramBotService.SEND_MESSAGE,
        {TelegramBotServiceArgument.MESSAGE: "An external notification"},
        Context(user_id=other_user.id),
    )

    with async_get_chat_session(
        hass,
        f"telegram_{chat_handler.chat_id}",
        context=Context(user_id=chat_handler.user_id),
    ) as session:
        assert session.user_id == chat_handler.user_id
    chat_log = hass.data[conversation.chat_log.DATA_CHAT_LOGS][session.conversation_id]
    assert chat_log.content[-1].content == "An external notification"


async def test_interrupted_tool_call_gets_an_error_result(
    hass: HomeAssistant,
    mock_config_entry,
) -> None:
    """Interrupted tool calls receive the structured error expected by HA agents."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    context = Context(user_id=chat_handler.user_id)
    chat_handler.conversations.setdefault(0, ConversationConfig())
    tool_call = ToolInput(tool_name="HassTurnOn", tool_args={}, id="interrupted-tool")

    with (
        async_get_chat_session(
            hass, f"telegram_{chat_handler.chat_id}", context=context
        ) as session,
        conversation.async_get_chat_log(hass, session) as chat_log,
        patch.object(chat_handler, "send_message", AsyncMock()),
        patch.object(chat_log, "llm_api", AsyncMock()) as llm_api,
    ):
        llm_api.async_call_tool.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            async for _ in chat_log.async_add_assistant_content(
                conversation.AssistantContent(
                    agent_id="Mock Agent ID", tool_calls=[tool_call]
                )
            ):
                pass
        await chat_handler.async_chat_log_delta_listener(
            chat_log, {"role": None}, 0, None, context
        )

    result = chat_log.content[-1]
    assert isinstance(result, conversation.ToolResultContent)
    assert result.tool_call_id == tool_call.id
    assert result.tool_name == tool_call.tool_name
    assert result.result.error is True
    assert "Conversation interrupted" in result.result.data["error"]


async def test_prompt(
    hass: HomeAssistant,
    mock_receive_telegram_message: Callable[[str], Awaitable[None]],
    mock_conversation_agent: AsyncMock,
    mock_config_entry,
) -> None:
    """Test prompt."""
    mock_conversation_agent.return_value = [
        conversation.AssistantContentDeltaDict(
            {"role": "assistant", "content": "Hello!"}
        )
    ]
    await mock_receive_telegram_message("Hi!")

    chat_log = next(iter(hass.data.get(conversation.chat_log.DATA_CHAT_LOGS).values()))

    prompt = chat_log.content[0].content

    assert (
        "The user is interacting through Telegram. Markdown is fully supported."
        in prompt
    )


async def test_model_command_changes_agent(
    hass: HomeAssistant,
    mock_config_entry,
    mock_conversation_agent: AsyncMock,
) -> None:
    """Test /model can switch the configured conversation agent."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    context = Context()

    with (
        patch.object(
            chat_handler, "_async_change_agent", AsyncMock(return_value=True)
        ) as change_agent,
        patch.object(chat_handler, "send_message", AsyncMock()) as send_message,
    ):
        await chat_handler.async_process_command(
            0,
            "/model",
            ["conversation.home_assistant"],
            context,
        )

    change_agent.assert_awaited_once_with("conversation.home_assistant")
    send_message.assert_awaited_once_with(
        message="Conversation agent switched to: `Home Assistant`",
        thread_id=0,
        context=context,
    )


async def test_model_command_shows_agent_keyboard(
    hass: HomeAssistant,
    mock_config_entry,
    mock_conversation_agent: AsyncMock,
) -> None:
    """Test /model without arguments sends an inline agent picker."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    context = Context()
    edit_reply_markup_calls = async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.EDIT_REPLYMARKUP,
    )

    with patch.object(
        chat_handler,
        "send_message",
        AsyncMock(
            return_value={
                TelegramBotServiceResponse.CHATS: [
                    {
                        TelegramBotServiceResponse.CHAT_ID: chat_handler.chat_id,
                        TelegramBotServiceResponse.MESSAGE_ID: 987,
                    }
                ]
            }
        ),
    ) as send_message:
        await chat_handler.async_process_command(0, "/model", [], context)

    send_message.assert_awaited_once_with(
        message="Current conversation agent: `Mock Agent ID`",
        thread_id=0,
        context=context,
    )
    assert len(edit_reply_markup_calls) == 1
    call = edit_reply_markup_calls[0]
    assert call.data[TelegramBotServiceArgument.MESSAGE_ID] == 987
    assert ("Home Assistant", "/model conversation.home_assistant") in [
        button
        for row in call.data[TelegramBotServiceArgument.INLINE_KEYBOARD]
        for button in row
    ]


async def test_reaction_prefix_is_sent_as_message_reaction(
    hass: HomeAssistant,
    mock_receive_telegram_message: Callable[[str], Awaitable[None]],
    mock_conversation_agent: AsyncMock,
    mock_config_entry,
) -> None:
    """Send a streamed response once and react to the incoming Telegram message."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    mock_conversation_agent.return_value = [
        conversation.AssistantContentDeltaDict(role="assistant"),
        conversation.AssistantContentDeltaDict(content="👍 Reaction accepted"),
    ]
    incoming_events = async_capture_events(hass, TelegramBotEvent.TEXT)
    reaction_calls = async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.SET_MESSAGE_REACTION,
    )
    message_calls = async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.SEND_MESSAGE,
        response={TelegramBotServiceResponse.CHATS: []},
    )

    await mock_receive_telegram_message("Hi!")

    assert len(reaction_calls) == 1
    assert (
        reaction_calls[0].data[TelegramBotServiceArgument.CHAT_ID]
        == chat_handler.chat_id
    )
    assert reaction_calls[0].data[TelegramBotServiceArgument.MESSAGE_ID] == 1
    assert reaction_calls[0].data[TelegramBotServiceArgument.REACTION] == "👍"
    assert reaction_calls[0].data[TelegramBotServiceArgument.IS_BIG] is True
    assert len(message_calls) == 1
    assert (
        message_calls[0].data[TelegramBotServiceArgument.MESSAGE] == "Reaction accepted"
    )
    assert message_calls[0].data[TelegramBotServiceArgument.MESSAGE_THREAD_ID] == 0
    assert len(incoming_events) == 1
    assert message_calls[0].context == incoming_events[0].context
    assert reaction_calls[0].context == incoming_events[0].context
    assert message_calls[0].context.user_id == chat_handler.user_id
    mock_conversation_agent.assert_awaited_once()


async def test_send_message_splits_long_text(
    hass: HomeAssistant,
    mock_config_entry,
) -> None:
    """Test long responses are split at Telegram's message length limit."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    context = Context()
    calls = async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.SEND_MESSAGE,
        response={TelegramBotServiceResponse.CHATS: []},
    )

    await chat_handler.send_message(
        message="x" * (MAX_TELEGRAM_LENGTH + 20),
        thread_id=0,
        context=context,
    )

    assert len(calls) == 2
    assert all(
        len(call.data[TelegramBotServiceArgument.MESSAGE]) <= MAX_TELEGRAM_LENGTH
        for call in calls
    )
    assert all(
        call.data[TelegramBotServiceArgument.PARSE_MODE]
        == TelegramBotParseMode.MARKDOWN_V2
        for call in calls
    )
    assert calls[0].data[TelegramBotServiceArgument.DISABLE_WEB_PAGE_PREVIEW] is True
    assert calls[1].data[TelegramBotServiceArgument.DISABLE_WEB_PAGE_PREVIEW] is False
    assert calls[0].data[TelegramBotServiceArgument.MESSAGE_TAG] == DOMAIN


@pytest.mark.parametrize(
    ("private_chat", "next_role", "attachment"),
    [
        (False, None, False),
        (True, None, False),
        (False, "assistant", False),
        (True, "assistant", False),
        (False, None, True),
    ],
)
async def test_queued_draft_does_not_resend_completed_response(
    hass: HomeAssistant,
    mock_config_entry,
    tmp_path: Path,
    *,
    next_role: str | None,
    private_chat: bool,
    attachment: bool,
) -> None:
    """A draft queued during the final send cannot resend a completed response."""
    chat_handler = next(
        handler
        for handler in mock_config_entry.runtime_data.chat_handlers.values()
        if (handler.chat_id > 0) == private_chat
    )
    message = '```python\nprint("hello")\n```' if attachment else "Reply"
    if attachment:
        chat_handler.config.update({CONF_ATTACHMENTS: 1, CONF_TMPDIR: tmp_path})
    current_conversation = ConversationConfig(
        draft=conversation.AssistantContentDeltaDict(
            role="assistant", content=message, thinking_content=""
        )
    )
    chat_handler.conversations[0] = current_conversation
    assistant_reply = conversation.AssistantContent("Mock Agent ID", message)
    chat_log = conversation.ChatLog(
        hass,
        f"telegram_{chat_handler.chat_id}",
        content=[assistant_reply],
    )
    final_send_started = asyncio.Event()
    finish_final_send = asyncio.Event()
    draft_snapshot_taken = asyncio.Event()
    finish_draft_format = asyncio.Event()
    draft_formatted = asyncio.Event()
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()
    calls: list[ServiceCall] = []

    async def capture_message(call: ServiceCall) -> dict[str, list[dict[str, int]]]:
        """Pause the final send while a draft queues behind it."""
        calls.append(call)
        if call.service != TelegramBotService.SEND_MESSAGE_DRAFT and len(calls) == 1:
            final_send_started.set()
            await finish_final_send.wait()
        message_id = len(calls)
        hass.bus.async_fire(
            TelegramBotEvent.SENT,
            {
                TelegramBotEventData.BOT: {
                    CommonServiceArgument.CONFIG_ENTRY_ID: chat_handler.telegram_entry_id
                },
                TelegramBotEventData.CHAT_ID: chat_handler.chat_id,
                TelegramBotEventData.MESSAGE_ID: message_id,
            },
        )
        return {
            TelegramBotServiceResponse.CHATS: [
                {
                    TelegramBotServiceResponse.CHAT_ID: chat_handler.chat_id,
                    TelegramBotServiceResponse.MESSAGE_ID: message_id,
                }
            ]
        }

    async def format_message(**kwargs):
        """Signal once the draft has captured the completed response."""
        items = await telegramify(**kwargs)
        if kwargs["min_file_lines"] == 0:
            draft_snapshot_taken.set()
            await finish_draft_format.wait()
            draft_formatted.set()
        return items

    async_add_executor_job = hass.async_add_executor_job

    async def pause_cleanup(func, *args):
        """Leave the finalized attachment waiting for cleanup without the send lock."""
        if attachment and func.__name__ == "cleanup_created_files":
            cleanup_started.set()
            await finish_cleanup.wait()
        return await async_add_executor_job(func, *args)

    async def finalize_reply() -> None:
        """Handle the completed chat-log event before the next delta role."""
        context = Context()
        await chat_handler.async_handle_chat_log_event(
            0,
            ChatLogEventType.CONTENT_ADDED,
            {"content": assistant_reply.as_dict()},
            context,
        )
        await chat_handler.async_chat_log_delta_listener(
            chat_log, {"role": next_role}, 0, None, context
        )

    for service in (
        TelegramBotService.SEND_MESSAGE,
        TelegramBotService.SEND_MESSAGE_DRAFT,
        TelegramBotService.SEND_DOCUMENT,
        TelegramBotService.EDIT_MESSAGE,
    ):
        hass.services.async_register(
            TELEGRAM_DOMAIN,
            service,
            capture_message,
            supports_response=SupportsResponse.OPTIONAL,
        )
    with (
        patch(
            "custom_components.telegram_bot_conversation.entity.telegramify",
            side_effect=format_message,
        ),
        patch.object(hass, "async_add_executor_job", side_effect=pause_cleanup),
    ):
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            draft_task = tasks.create_task(
                chat_handler.send_message(context=Context(), draft=True)
            )
            await draft_snapshot_taken.wait()
            final_task = tasks.create_task(finalize_reply())
            await final_send_started.wait()
            finish_draft_format.set()
            await draft_formatted.wait()
            finish_final_send.set()
            if attachment:
                await cleanup_started.wait()
                await draft_task
                finish_cleanup.set()
            await asyncio.gather(final_task, draft_task)

    assert len(calls) == 1
    if attachment:
        assert calls[0].service == TelegramBotService.SEND_DOCUMENT
        assert not Path(calls[0].data[TelegramBotServiceArgument.FILE]).exists()
    else:
        assert calls[0].data[TelegramBotServiceArgument.MESSAGE] == message
    if next_role == "assistant":
        assert current_conversation.draft is not None
        assert current_conversation.draft["content"] == ""
    else:
        assert current_conversation.draft is None


@pytest.mark.parametrize("media", ["file", "photo"])
@pytest.mark.parametrize("edit_draft", [False, True])
async def test_send_message_media_and_cleanup(
    hass: HomeAssistant,
    mock_config_entry,
    tmp_path: Path,
    media: str,
    edit_draft: bool,
) -> None:
    """Send extracted files and diagrams, then remove their temporary files."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    chat_handler.config.update(
        {CONF_ATTACHMENTS: 1, CONF_MERMAID: True, CONF_TMPDIR: tmp_path}
    )
    if edit_draft:
        current_conversation = ConversationConfig()
        current_conversation.sent_drafts = {456: "Previous draft"}
        chat_handler.conversations[0] = current_conversation

    is_photo = media == "photo"
    message = (
        "```mermaid\ngraph TD\nA-->B\n```"
        if is_photo
        else '```python\nprint("hello")\n```'
    )
    service = (
        TelegramBotService.EDIT_MESSAGE_MEDIA
        if edit_draft
        else TelegramBotService.SEND_PHOTO
        if is_photo
        else TelegramBotService.SEND_DOCUMENT
    )
    calls: list[ServiceCall] = []
    files: list[Path] = []
    contents: list[bytes] = []

    async def capture_media(call: ServiceCall) -> dict[str, list[dict[str, int]]]:
        """Read the temporary attachment while the service is sending it."""
        file = Path(call.data[TelegramBotServiceArgument.FILE])
        calls.append(call)
        files.append(file)
        contents.append(await hass.async_add_executor_job(file.read_bytes))
        return {TelegramBotServiceResponse.CHATS: []}

    hass.services.async_register(
        TELEGRAM_DOMAIN,
        service,
        capture_media,
        supports_response=SupportsResponse.OPTIONAL,
    )
    with patch(
        "telegramify_markdown.mermaid.render_mermaid",
        AsyncMock(return_value=(BytesIO(b"rendered diagram"), "")),
    ):
        await chat_handler.send_message(message=message, context=Context())

    assert len(calls) == 1
    assert contents == [b"rendered diagram" if is_photo else b'print("hello")']
    assert files[0].suffix == (".webp" if is_photo else ".py")
    assert not files[0].exists()
    assert (
        calls[0].data[TelegramBotServiceArgument.PARSE_MODE]
        == TelegramBotParseMode.MARKDOWN_V2
    )
    if is_photo:
        assert (
            calls[0]
            .data[TelegramBotServiceArgument.CAPTION]
            .startswith("[Edit on mermaid\\.live](https://mermaid.live/edit/#pako:")
        )
    else:
        assert calls[0].data[TelegramBotServiceArgument.CAPTION] == ""
    if edit_draft:
        assert calls[0].data[TelegramBotServiceArgument.MESSAGE_ID] == 456
        assert calls[0].data[TelegramBotServiceArgument.MEDIA_TYPE] == (
            InputMediaType.PHOTO if is_photo else InputMediaType.DOCUMENT
        )


@pytest.mark.parametrize(
    "message",
    ['```python\nprint("hello")\n```', "```mermaid\ngraph TD\nA-->B\n```"],
)
async def test_send_message_draft_keeps_code_inline(
    hass: HomeAssistant,
    mock_config_entry,
    tmp_path: Path,
    message: str,
) -> None:
    """Drafts retain code and Mermaid text even when media features are enabled."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    chat_handler.config.update(
        {CONF_ATTACHMENTS: 1, CONF_MERMAID: True, CONF_TMPDIR: tmp_path}
    )
    chat_handler.conversations[0] = ConversationConfig(draft={"content": message})
    calls = async_mock_service(
        hass, TELEGRAM_DOMAIN, TelegramBotService.SEND_MESSAGE_DRAFT
    )

    with patch("telegramify_markdown.mermaid.render_mermaid") as render_mermaid:
        await chat_handler.send_message(context=Context(), draft=True)

    render_mermaid.assert_not_called()
    assert len(calls) == 1
    assert calls[0].data[TelegramBotServiceArgument.MESSAGE] == message
    assert (
        calls[0].data[TelegramBotServiceArgument.PARSE_MODE]
        == TelegramBotParseMode.MARKDOWN_V2
    )
    assert not list(tmp_path.iterdir())


async def test_text_attachment_is_inserted_inline(
    hass: HomeAssistant,
    mock_config_entry,
    mock_conversation_agent: AsyncMock,
    tmp_path: Path,
) -> None:
    """Test text file attachments are passed to the agent as inline fenced text."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    attachment_path = tmp_path / "notes.py"
    attachment_path.write_text("print('hello')\n")
    mock_conversation_agent.return_value = [
        conversation.AssistantContentDeltaDict(
            {"role": "assistant", "content": "Read it."}
        )
    ]
    async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.DOWNLOAD_FILE,
        response={TelegramBotServiceResponse.FILE_PATH: attachment_path.as_posix()},
    )

    receive_lock = asyncio.Lock()
    await receive_lock.acquire()
    await chat_handler.async_process_message(
        Event(
            TelegramBotEvent.ATTACHMENT,
            {
                TelegramBotEventData.CHAT_ID: chat_handler.chat_id,
                TelegramBotEventData.FILE_ID: "telegram-file-id",
                TelegramBotEventData.FILE_MIME_TYPE: "text/x-python",
                TelegramBotEventData.TEXT: "Please review this",
                TelegramBotEventData.MESSAGE_THREAD_ID: 0,
            },
            context=Context(),
        ),
        receive_lock,
    )

    mock_conversation_agent.assert_awaited_once()
    user_content = mock_conversation_agent.await_args.args[0]
    assert user_content.content == (
        "notes.py:\n```x-python\nprint('hello')\n\n```\n\nPlease review this"
    )
    assert not receive_lock.locked()


async def test_threaded_message_uses_thread_specific_conversation(
    hass: HomeAssistant,
    mock_config_entry,
    mock_conversation_agent: AsyncMock,
) -> None:
    """Test Telegram topic messages use separate conversation history."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    thread_id = 77
    mock_conversation_agent.return_value = [
        conversation.AssistantContentDeltaDict(
            {"role": "assistant", "content": "Thread reply"}
        )
    ]
    context = Context()

    receive_lock = asyncio.Lock()
    await receive_lock.acquire()
    with patch.object(chat_handler, "send_message", AsyncMock()) as send_message:
        await chat_handler.async_process_message(
            Event(
                TelegramBotEvent.TEXT,
                {
                    TelegramBotEventData.CHAT_ID: chat_handler.chat_id,
                    TelegramBotEventData.TEXT: "Topic question",
                    TelegramBotEventData.MESSAGE_THREAD_ID: thread_id,
                },
                context=context,
            ),
            receive_lock,
        )

    mock_conversation_agent.assert_awaited_once()
    user_content = mock_conversation_agent.await_args.args[0]
    assert user_content.content == "Topic question"
    assert (
        f"telegram_{chat_handler.chat_id}_{thread_id}"
        in hass.data[conversation.chat_log.DATA_CHAT_LOGS]
    )
    assert (
        f"telegram_{chat_handler.chat_id}"
        not in hass.data[conversation.chat_log.DATA_CHAT_LOGS]
    )
    send_message.assert_any_await(
        message="Thread reply",
        thread_id=thread_id,
        context=context,
    )
    assert not receive_lock.locked()


async def test_callback_processes_command_and_acknowledges_query(
    hass: HomeAssistant,
    mock_config_entry,
) -> None:
    """Test inline keyboard callbacks dispatch commands and clear the keyboard."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    thread_id = 42
    answer_calls = async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.ANSWER_CALLBACK_QUERY,
    )
    edit_reply_markup_calls = async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.EDIT_REPLYMARKUP,
    )

    with patch.object(
        chat_handler,
        "async_process_command",
        AsyncMock(),
    ) as process_command:
        await chat_handler.async_handle_callback(
            Event(
                TelegramBotEvent.CALLBACK,
                {
                    TelegramBotEventData.CHAT_ID: chat_handler.chat_id,
                    TelegramBotEventData.DATA: "/model conversation.home_assistant",
                    TelegramBotEventData.MESSAGE: {
                        "message_id": 654,
                        "message_thread_id": thread_id,
                    },
                    TelegramBotEventData.ID: "callback-query-id",
                },
                context=Context(),
            )
        )

    process_command.assert_awaited_once()
    assert process_command.await_args.args[:3] == (
        thread_id,
        "/model",
        ["conversation.home_assistant"],
    )
    assert len(answer_calls) == 1
    assert (
        answer_calls[0].data[TelegramBotServiceArgument.CALLBACK_QUERY_ID]
        == "callback-query-id"
    )
    assert answer_calls[0].data[TelegramBotServiceArgument.MESSAGE] == "Done"
    assert len(edit_reply_markup_calls) == 1
    assert edit_reply_markup_calls[0].data[TelegramBotServiceArgument.MESSAGE_ID] == 654
    assert (
        edit_reply_markup_calls[0].data[TelegramBotServiceArgument.INLINE_KEYBOARD]
        == []
    )


async def test_binary_attachment_is_passed_to_agent(
    hass: HomeAssistant,
    mock_config_entry,
    mock_conversation_agent: AsyncMock,
    tmp_path: Path,
) -> None:
    """Test non-text attachments are attached to the conversation request."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    attachment_path = tmp_path / "image.png"
    attachment_path.write_bytes(b"not really a png")
    mock_conversation_agent.return_value = [
        conversation.AssistantContentDeltaDict(
            {"role": "assistant", "content": "Image noted."}
        )
    ]
    async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.DOWNLOAD_FILE,
        response={TelegramBotServiceResponse.FILE_PATH: attachment_path.as_posix()},
    )

    receive_lock = asyncio.Lock()
    await receive_lock.acquire()
    with patch.object(chat_handler, "send_message", AsyncMock()):
        await chat_handler.async_process_message(
            Event(
                TelegramBotEvent.ATTACHMENT,
                {
                    TelegramBotEventData.CHAT_ID: chat_handler.chat_id,
                    TelegramBotEventData.FILE_ID: "telegram-image-id",
                    TelegramBotEventData.FILE_MIME_TYPE: "image/png",
                    TelegramBotEventData.TEXT: "What is this?",
                    TelegramBotEventData.MESSAGE_THREAD_ID: 0,
                },
                context=Context(),
            ),
            receive_lock,
        )

    mock_conversation_agent.assert_awaited_once()
    user_content = mock_conversation_agent.await_args.args[0]
    assert user_content.content == "What is this?"
    assert len(user_content.attachments) == 1
    attachment = user_content.attachments[0]
    assert attachment.mime_type == "image/png"
    assert (
        attachment.media_content_id == "media-source://telegram_bot/telegram-image-id"
    )
    assert attachment.path == attachment_path
    assert not receive_lock.locked()


async def test_attachment_download_error_is_sent_to_chat(
    hass: HomeAssistant,
    mock_config_entry,
) -> None:
    """Test attachment download failures are reported back to Telegram."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.DOWNLOAD_FILE,
        response={},
    )

    receive_lock = asyncio.Lock()
    await receive_lock.acquire()
    with (
        patch.object(chat_handler, "send_message", AsyncMock()) as send_message,
        pytest.raises(KeyError),
    ):
        await chat_handler.async_process_message(
            Event(
                TelegramBotEvent.ATTACHMENT,
                {
                    TelegramBotEventData.CHAT_ID: chat_handler.chat_id,
                    TelegramBotEventData.FILE_ID: "telegram-file-id",
                    TelegramBotEventData.FILE_MIME_TYPE: "image/png",
                    TelegramBotEventData.MESSAGE_THREAD_ID: 0,
                },
                context=Context(),
            ),
            receive_lock,
        )

    send_message.assert_awaited_once()
    assert send_message.await_args.kwargs["message"].startswith("Error:")
    assert send_message.await_args.kwargs["thread_id"] == 0
    assert not receive_lock.locked()


async def test_generate_image_handler_sends_photo(
    hass: HomeAssistant,
    mock_config_entry,
    tmp_path: Path,
) -> None:
    """Test image generation sends upload action and generated media."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    context = Context()
    image_path = tmp_path / "generated.png"
    image_path.write_bytes(b"png")
    chat_action_calls = async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.SEND_CHAT_ACTION,
    )
    photo_calls = async_mock_service(
        hass,
        TELEGRAM_DOMAIN,
        TelegramBotService.SEND_PHOTO,
        response={TelegramBotServiceResponse.CHATS: []},
    )

    with (
        patch(
            "custom_components.telegram_bot_conversation.entity.async_generate_image",
            AsyncMock(
                return_value={
                    "media_source_id": "media-source://generated/image",
                    "revised_prompt": "A clearer lighthouse prompt",
                }
            ),
        ) as generate_image,
        patch(
            "custom_components.telegram_bot_conversation.entity.async_resolve_media",
            AsyncMock(return_value=type("Media", (), {"path": image_path})()),
        ) as resolve_media,
    ):
        message = await chat_handler.handle_generate_image_intent(
            Event(
                TelegramBotEvent.TEXT,
                {
                    TelegramBotEventData.CHAT_ID: chat_handler.chat_id,
                    TelegramBotEventData.MESSAGE_THREAD_ID: 12,
                },
                context=context,
            ),
            context,
            "Draw a lighthouse",
        )

    generate_image.assert_awaited_once_with(
        hass,
        task_name=DOMAIN,
        entity_id=None,
        instructions="Draw a lighthouse",
        context=context,
    )
    resolve_media.assert_awaited_once_with(
        hass,
        "media-source://generated/image",
        None,
    )
    assert len(chat_action_calls) == 1
    assert (
        chat_action_calls[0].data[TelegramBotServiceArgument.CHAT_ACTION]
        == TelegramBotChatAction.UPLOAD_PHOTO
    )
    assert chat_action_calls[0].data[TelegramBotServiceArgument.MESSAGE_THREAD_ID] == 12
    assert len(photo_calls) == 1
    assert photo_calls[0].data[TelegramBotServiceArgument.FILE] == image_path.as_posix()
    assert photo_calls[0].data[TelegramBotServiceArgument.MESSAGE_THREAD_ID] == 12
    assert (
        message
        == "The image has been generated and sent to the user. Revised prompt: A clearer lighthouse prompt"
    )


async def test_new_text_cancels_active_conversation(
    hass: HomeAssistant,
    mock_config_entry,
) -> None:
    """Test a new Telegram message interrupts the active conversation task."""
    chat_handler, _ = _first_chat_handler(mock_config_entry)
    started = asyncio.Event()

    async def never_finish() -> None:
        started.set()
        await asyncio.Event().wait()

    old_task = hass.async_create_task(never_finish())
    await started.wait()
    current_conversation = chat_handler.conversations.setdefault(
        0, ConversationConfig()
    )
    current_conversation.task = old_task
    event = Event(
        TelegramBotEvent.TEXT,
        {
            TelegramBotEventData.CHAT_ID: chat_handler.chat_id,
            TelegramBotEventData.TEXT: "Interrupting question",
            TelegramBotEventData.MESSAGE_THREAD_ID: 0,
        },
        context=Context(),
    )

    with patch.object(
        chat_handler,
        "async_process_message",
        AsyncMock(),
    ) as process_message:
        await chat_handler.async_handle_text(event)
        await hass.async_block_till_done()

    assert old_task.cancelled()
    process_message.assert_awaited_once_with(event, current_conversation.receive_lock)
    assert current_conversation.task is None
