import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from services.events.config import EventsConfig
from services.events.event_service import EventsService


def _config():
    return EventsConfig(
        sheet_id="",
        service_account_file="",
        announcement_channel_id=321,
        coordinator_role_id=40,
        leader_role_id=50,
        staff_role_id=60,
        executive_role_id=70,
        manager_role_id=80,
        owner_user_id=10,
        marketing_manager_user_id=20,
        column_map={},
        embed_colour=0x6A0C2C,
    )


def _publication(thread_id="111"):
    return {
        "week_id": "2026-W48",
        "week_start": date(2026, 11, 23),
        "status": "published",
        "channel_id": "321",
        "message_id": "654",
        "thread_id": thread_id,
        "thread_status": "created",
    }


def _not_found():
    return discord.NotFound(
        MagicMock(status=404, reason="Not Found", headers={}),
        "thread not found",
    )


def _discord_error(error_type, status, message):
    return error_type(
        MagicMock(status=status, reason=message, headers={}),
        message,
    )


def _service(*, publication=None, fetch_error=None, clear_result=True,
             begin_result=True, refreshed=None, cached_channels=None):
    model = SimpleNamespace(
        clear_missing_thread=AsyncMock(return_value=clear_result),
        try_begin_thread=AsyncMock(return_value=begin_result),
        set_thread=AsyncMock(),
        set_thread_error=AsyncMock(),
        get_week=AsyncMock(return_value=refreshed),
    )
    channels = iter(cached_channels or [])
    bot = SimpleNamespace(
        get_channel=MagicMock(
            side_effect=lambda _channel_id: next(channels, None)
        ),
        fetch_channel=AsyncMock(side_effect=fetch_error),
    )
    service = EventsService(bot, model, _config())
    return service, model, bot


def _announcement_message(thread=None):
    message = SimpleNamespace(
        thread=thread,
        content="Weekly announcement",
    )

    async def edit(*, content, allowed_mentions):
        message.content = content

    message.edit = AsyncMock(side_effect=edit)
    return message


class EventThreadRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_deleted_saved_thread_is_cleared_and_recreated(self):
        publication = _publication()
        new_thread = SimpleNamespace(id=222)
        message = _announcement_message()
        message.create_thread = AsyncMock(return_value=new_thread)
        service, model, _ = _service(
            publication=publication,
            fetch_error=_not_found(),
        )

        result = await service.ensure_week_thread(publication, message=message)

        self.assertIs(result, new_thread)
        model.clear_missing_thread.assert_awaited_once_with("2026-W48", 111)
        model.try_begin_thread.assert_awaited_once_with("2026-W48")
        message.create_thread.assert_awaited_once()
        model.set_thread.assert_awaited_once_with("2026-W48", 222)
        self.assertIn("<#222>", message.content)
        message.edit.assert_awaited_once()
        self.assertEqual(
            message.edit.await_args.kwargs["allowed_mentions"].to_dict()["parse"],
            [],
        )

    async def test_conditional_clear_refuses_to_erase_newer_thread(self):
        publication = _publication()
        newer_thread = SimpleNamespace(id=222)
        refreshed = {**publication, "thread_id": "222"}
        service, model, _ = _service(
            publication=publication,
            fetch_error=_not_found(),
            clear_result=False,
            refreshed=refreshed,
            cached_channels=[None, newer_thread],
        )
        message = _announcement_message()
        message.create_thread = AsyncMock()

        result = await service.ensure_week_thread(publication, message=message)

        self.assertIs(result, newer_thread)
        model.clear_missing_thread.assert_awaited_once_with("2026-W48", 111)
        model.try_begin_thread.assert_not_awaited()
        message.create_thread.assert_not_awaited()

    async def test_losing_creation_guard_reuses_winners_saved_thread(self):
        publication = _publication()
        winning_thread = SimpleNamespace(id=333)
        refreshed = {**publication, "thread_id": "333"}
        service, model, _ = _service(
            publication=publication,
            fetch_error=_not_found(),
            begin_result=False,
            refreshed=refreshed,
            cached_channels=[None, winning_thread],
        )
        message = _announcement_message()
        message.create_thread = AsyncMock()

        result = await service.ensure_week_thread(publication, message=message)

        self.assertIs(result, winning_thread)
        model.try_begin_thread.assert_awaited_once_with("2026-W48")
        message.create_thread.assert_not_awaited()

    async def test_forbidden_and_api_errors_leave_saved_thread_untouched(self):
        errors = (
            _discord_error(discord.Forbidden, 403, "Forbidden"),
            _discord_error(discord.HTTPException, 500, "API failure"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                publication = _publication()
                service, model, _ = _service(
                    publication=publication,
                    fetch_error=error,
                )
                message = _announcement_message()
                message.create_thread = AsyncMock()

                with self.assertRaises(type(error)):
                    await service.ensure_week_thread(
                        publication, message=message
                    )

                model.clear_missing_thread.assert_not_awaited()
                model.try_begin_thread.assert_not_awaited()
                message.create_thread.assert_not_awaited()
                self.assertEqual(publication["thread_id"], "111")

    async def test_existing_valid_thread_is_reused(self):
        publication = _publication()
        valid_thread = SimpleNamespace(id=111)
        service, model, bot = _service(
            publication=publication,
            cached_channels=[valid_thread],
        )
        message = _announcement_message()
        message.create_thread = AsyncMock()

        result = await service.ensure_week_thread(publication, message=message)

        self.assertIs(result, valid_thread)
        bot.fetch_channel.assert_not_awaited()
        model.clear_missing_thread.assert_not_awaited()
        model.try_begin_thread.assert_not_awaited()
        message.create_thread.assert_not_awaited()
        self.assertIn("<#111>", message.content)

    async def test_thread_reference_is_appended_exactly_once(self):
        publication = _publication()
        valid_thread = SimpleNamespace(id=111)
        message = _announcement_message(thread=valid_thread)
        service, _, _ = _service(
            publication=publication,
            cached_channels=[valid_thread, valid_thread],
        )

        await service.ensure_week_thread(publication, message=message)
        await service.ensure_week_thread(publication, message=message)

        self.assertEqual(message.content.count("<#111>"), 1)
        message.edit.assert_awaited_once()

    async def test_failed_thread_creation_does_not_add_thread_reference(self):
        publication = _publication(thread_id=None)
        message = _announcement_message()
        message.create_thread = AsyncMock(
            side_effect=_discord_error(discord.Forbidden, 403, "Forbidden")
        )
        service, model, _ = _service(publication=publication)

        result = await service.ensure_week_thread(publication, message=message)

        self.assertIsNone(result)
        self.assertEqual(message.content, "Weekly announcement")
        message.edit.assert_not_awaited()
        model.set_thread.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
