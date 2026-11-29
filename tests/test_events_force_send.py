import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from services.events.config import EventsConfig
from services.events.event_service import EventsService


def _config(channel_id=321):
    return EventsConfig(
        sheet_id="",
        service_account_file="",
        announcement_channel_id=channel_id,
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


def _publication(channel_id="321", message_id="654"):
    return {
        "week_id": "2026-W48",
        "week_start": date(2026, 11, 23),
        "status": "published",
        "channel_id": channel_id,
        "message_id": message_id,
        "thread_id": "888",
    }


def _discord_error(error_type, status, message):
    response = MagicMock(status=status, reason=message, headers={})
    return error_type(response, message)


async def _empty_history(*, limit):
    if False:
        yield None


def _service(channel, publication=None, config=None):
    publication = publication or _publication()

    async def try_begin_replacement(week_id, channel_id, message_id):
        if (
            publication["status"] != "published"
            or publication["channel_id"] != str(channel_id)
            or publication["message_id"] != str(message_id)
        ):
            return False
        publication["status"] = "publishing"
        publication["last_error"] = (
            "deleted_announcement_replacement_in_progress"
        )
        return True

    async def mark_published(
        week_id,
        channel_id,
        message_id,
        published_at,
        **metadata,
    ):
        publication.update(
            status="published",
            channel_id=str(channel_id),
            message_id=str(message_id),
            **metadata,
        )

    model = SimpleNamespace(
        get_week=AsyncMock(return_value=publication),
        add_force_send_audit=AsyncMock(),
        save_week_events=AsyncMock(),
        update_published_snapshot=AsyncMock(),
        try_begin_deleted_announcement_replacement=AsyncMock(
            side_effect=try_begin_replacement
        ),
        mark_published=AsyncMock(side_effect=mark_published),
    )
    bot = SimpleNamespace(
        user=SimpleNamespace(id=999),
        get_channel=MagicMock(return_value=channel),
        fetch_channel=AsyncMock(),
    )
    service = EventsService(bot, model, config or _config())
    service.fetch_week_events = AsyncMock(
        return_value=([], datetime(2026, 11, 28, tzinfo=timezone.utc))
    )
    service.reconcile_claims_after_republish = AsyncMock()
    service.ensure_week_thread = AsyncMock()
    if not hasattr(channel, "history"):
        channel.history = _empty_history
    return service, model, bot


class EventForceSendTests(unittest.IsolatedAsyncioTestCase):
    async def test_published_week_is_not_changed_by_default(self):
        channel = SimpleNamespace(id=321, fetch_message=AsyncMock())
        service, _, _ = _service(channel)

        result = await service.force_send(date(2026, 11, 23), 987)

        self.assertEqual(result, "already_published")
        channel.fetch_message.assert_not_awaited()
        service.fetch_week_events.assert_not_awaited()

    async def test_matching_channel_fetches_and_updates_saved_message(self):
        message = SimpleNamespace(edit=AsyncMock())
        channel = SimpleNamespace(
            id=321,
            fetch_message=AsyncMock(return_value=message),
        )
        service, _, bot = _service(channel)

        result = await service.force_send(
            date(2026, 11, 23), 987, republish=True
        )

        self.assertEqual(result, "republished")
        bot.get_channel.assert_called_once_with(321)
        channel.fetch_message.assert_awaited_once_with(654)
        message.edit.assert_awaited_once()

    async def test_channel_mismatch_fails_before_fetch_or_sheet_read(self):
        channel = SimpleNamespace(id=321, fetch_message=AsyncMock())
        service, _, bot = _service(
            channel,
            publication=_publication(channel_id="999"),
        )

        with self.assertRaisesRegex(RuntimeError, "does not match"):
            await service.force_send(
                date(2026, 11, 23), 987, replace_deleted=True
            )

        bot.get_channel.assert_not_called()
        channel.fetch_message.assert_not_awaited()
        service.fetch_week_events.assert_not_awaited()

    async def test_not_found_reports_missing_saved_message_and_preserves_cause(self):
        error = _discord_error(discord.NotFound, 404, "Not Found")
        channel = SimpleNamespace(
            id=321,
            fetch_message=AsyncMock(side_effect=error),
        )
        service, _, _ = _service(channel)

        with self.assertRaisesRegex(RuntimeError, "was not found") as raised:
            await service.force_send(
                date(2026, 11, 23), 987, republish=True
            )

        self.assertIs(raised.exception.__cause__, error)

    async def test_not_found_replaces_only_when_explicitly_authorized(self):
        error = _discord_error(discord.NotFound, 404, "Not Found")
        replacement = SimpleNamespace(id=777)
        channel = SimpleNamespace(
            id=321,
            fetch_message=AsyncMock(side_effect=error),
            send=AsyncMock(return_value=replacement),
        )
        service, model, _ = _service(channel)

        result = await service.force_send(
            date(2026, 11, 23), 987, replace_deleted=True
        )

        self.assertEqual(result, "replaced_deleted")
        model.try_begin_deleted_announcement_replacement.assert_awaited_once_with(
            "2026-W48", 321, 654
        )
        model.mark_published.assert_awaited_once()
        self.assertEqual(model.mark_published.await_args.args[2], 777)
        channel.send.assert_awaited_once()
        thread_call = service.ensure_week_thread.await_args
        self.assertEqual(thread_call.args[0]["thread_id"], "888")
        self.assertIs(thread_call.kwargs["message"], replacement)

    async def test_replacement_is_not_allowed_when_message_access_is_forbidden(self):
        error = _discord_error(discord.Forbidden, 403, "Forbidden")
        channel = SimpleNamespace(
            id=321,
            fetch_message=AsyncMock(side_effect=error),
            send=AsyncMock(),
        )
        service, model, _ = _service(channel)

        with self.assertRaisesRegex(RuntimeError, "Missing permission"):
            await service.force_send(
                date(2026, 11, 23), 987, replace_deleted=True
            )

        model.try_begin_deleted_announcement_replacement.assert_not_awaited()
        channel.send.assert_not_awaited()

    async def test_replacement_send_failure_keeps_lock_and_retry_does_not_duplicate(self):
        not_found = _discord_error(discord.NotFound, 404, "Not Found")
        send_error = _discord_error(
            discord.HTTPException, 500, "Internal Server Error"
        )
        channel = SimpleNamespace(
            id=321,
            fetch_message=AsyncMock(side_effect=not_found),
            send=AsyncMock(side_effect=send_error),
        )
        service, model, _ = _service(channel)

        with self.assertRaises(discord.HTTPException):
            await service.force_send(
                date(2026, 11, 23), 987, replace_deleted=True
            )

        self.assertEqual(model.get_week.return_value["status"], "publishing")
        self.assertEqual(model.get_week.return_value["message_id"], "654")
        model.mark_published.assert_not_awaited()

        result = await service.force_send(
            date(2026, 11, 23), 987, replace_deleted=True
        )

        self.assertEqual(result, "publication_in_progress")
        channel.send.assert_awaited_once()

    async def test_retry_recovers_sent_replacement_without_sending_again(self):
        not_found = _discord_error(discord.NotFound, 404, "Not Found")
        replacement_content = (
            "**EVENTS November 23rd - November 29th**\n"
            "Coordinator: <@&40> | Event Leader: <@&50>"
        )

        async def history(*, limit):
            yield SimpleNamespace(
                id=777,
                author=SimpleNamespace(id=999),
                content=replacement_content,
                role_mentions=[],
                created_at=datetime(2026, 11, 28, tzinfo=timezone.utc),
            )

        channel = SimpleNamespace(
            id=321,
            fetch_message=AsyncMock(side_effect=not_found),
            send=AsyncMock(),
            history=history,
        )
        publication = _publication()
        publication.update(
            status="publishing",
            last_error="deleted_announcement_replacement_in_progress",
        )
        service, model, _ = _service(channel, publication=publication)

        result = await service.force_send(
            date(2026, 11, 23), 987, replace_deleted=True
        )

        self.assertEqual(result, "replacement_recovered")
        model.mark_published.assert_awaited_once()
        self.assertEqual(publication["status"], "published")
        channel.send.assert_not_awaited()

    async def test_forbidden_reports_missing_access_and_preserves_cause(self):
        error = _discord_error(discord.Forbidden, 403, "Forbidden")
        channel = SimpleNamespace(
            id=321,
            fetch_message=AsyncMock(side_effect=error),
        )
        service, _, _ = _service(channel)

        with self.assertRaisesRegex(RuntimeError, "Missing permission") as raised:
            await service.force_send(
                date(2026, 11, 23), 987, republish=True
            )

        self.assertIs(raised.exception.__cause__, error)

    async def test_http_error_reports_api_failure_and_preserves_cause(self):
        error = _discord_error(discord.HTTPException, 500, "Internal Server Error")
        channel = SimpleNamespace(
            id=321,
            fetch_message=AsyncMock(side_effect=error),
            send=AsyncMock(),
        )
        service, model, _ = _service(channel)

        with self.assertRaisesRegex(RuntimeError, "Discord/API failure") as raised:
            await service.force_send(
                date(2026, 11, 23), 987, replace_deleted=True
            )

        self.assertIs(raised.exception.__cause__, error)
        model.try_begin_deleted_announcement_replacement.assert_not_awaited()
        channel.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
