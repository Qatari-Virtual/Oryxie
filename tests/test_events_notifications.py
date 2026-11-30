import unittest
import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from services.events.config import EventsConfig
from services.events.event_service import EventsService


def _config():
    return EventsConfig(
        sheet_id="",
        service_account_file="",
        announcement_channel_id=1,
        coordinator_role_id=40,
        leader_role_id=50,
        staff_role_id=60,
        executive_role_id=70,
        manager_role_id=80,
        owner_user_id=10,
        marketing_manager_user_id=20,
        column_map={},
        embed_colour=0x6A0C2C,
        claim_notification_user_one_id=10,
        claim_notification_user_two_id=20,
    )


def _claim():
    return {
        "id": 9,
        "week_id": "2026-W48",
        "event_name": "Doha to London",
        "event_date": date(2026, 11, 26),
        "route": "OTHH-EGLL",
        "aircraft": "Qatar Airways A350",
        "claimed_by": "30",
        "selected_time": "1800Z",
        "thread_id": "77",
        "reminder_at": datetime(2026, 11, 26, 17, tzinfo=timezone.utc),
        "notification_mention_message_id": None,
    }


async def _empty_history(*, limit):
    if False:
        yield None


def _service(thread, existing_history=None):
    bot = SimpleNamespace(user=SimpleNamespace(id=999))
    model = SimpleNamespace(
        try_start_claim_notification=AsyncMock(return_value=True),
        is_claim_active_for_notification=AsyncMock(return_value=True),
        get_claim_by_id=AsyncMock(
            return_value={
                "id": 9,
                "claimed_by": "30",
                "claim_status": "claimed",
                "active_claim": 1,
            }
        ),
        mark_claim_mention_sent=AsyncMock(),
        mark_claim_time_request_sent=AsyncMock(),
        mark_claim_notified=AsyncMock(),
        mark_claim_notification_failed=AsyncMock(),
        try_start_claim_cancellation=AsyncMock(return_value=True),
        mark_claim_cancellation_sent=AsyncMock(),
        mark_claim_cancellation_failed=AsyncMock(),
        due_reminders=AsyncMock(),
        try_start_reminder=AsyncMock(return_value=True),
        is_claim_reminder_active=AsyncMock(return_value=True),
        mark_reminder_sent=AsyncMock(),
        mark_reminder_failed=AsyncMock(),
        cancel_claim=AsyncMock(return_value=True),
    )
    service = EventsService(bot, model, _config())
    service._fetch_thread = AsyncMock(return_value=thread)
    thread.history = existing_history or _empty_history
    thread.send = AsyncMock(
        side_effect=[
            SimpleNamespace(id=101),
            SimpleNamespace(id=102),
        ]
    )
    return service, model


def _discord_not_found():
    response = MagicMock(status=404, reason="Not Found", headers={})
    return discord.NotFound(response, "message not found")


class EventNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_sends_scoped_mentions_and_burgundy_embed_to_thread(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim["claimed_by"] = "9876"

        await service.send_claim_notification(claim)

        thread.send.assert_awaited_once()
        notification_call = thread.send.await_args
        mention_content = notification_call.kwargs["content"]
        self.assertTrue(mention_content.startswith("<@10> <@20> <@9876>"))
        self.assertNotIn("<@&40>", mention_content)

        allowed = notification_call.kwargs["allowed_mentions"].to_dict()
        self.assertEqual(allowed["users"], [10, 20, 9876])
        self.assertFalse(allowed.get("roles"))
        self.assertNotIn("everyone", allowed["parse"])
        self.assertNotIn("roles", allowed["parse"])

        embed = notification_call.kwargs["embed"]
        self.assertEqual(embed.color.value, 0x6A0C2C)
        fields = {field.name: field.value for field in embed.fields}
        self.assertEqual(fields["Event name"], "Doha to London")
        self.assertEqual(fields["Event date"], "26 November 2026")
        self.assertEqual(fields["Route"], "OTHH-EGLL")
        self.assertEqual(fields["Aircraft/Livery"], "Qatar Airways A350")
        self.assertEqual(fields["Claimant"], "<@9876>")
        self.assertEqual(fields["Departure time"], "1800Z")
        self.assertIn("1 hour before", embed.description)
        self.assertIn("content", notification_call.kwargs)
        self.assertIn("embed", notification_call.kwargs)
        self.assertTrue(
            notification_call.kwargs["content"].startswith(
                "<@10> <@20> <@9876>"
            )
        )
        model.mark_claim_mention_sent.assert_awaited_once_with(9, 101)
        model.mark_claim_notified.assert_awaited_once_with(9, 101, None)

    async def test_claim_mentions_fail_explicitly_when_required_user_id_is_missing(self):
        thread = SimpleNamespace()
        service, _ = _service(thread)
        service.config = replace(service.config, claim_notification_user_one_id=0)

        with self.assertRaisesRegex(
            RuntimeError, "EVENT_CLAIM_NOTIFICATION_USER_ONE_ID"
        ):
            service._claim_notification_parts(_claim())

    async def test_retry_after_existing_mention_still_sends_embed(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        mention_content, _, _ = service._claim_notification_parts(claim)
        existing_mention = SimpleNamespace(
            id=101,
            author=SimpleNamespace(id=999),
            content=mention_content,
            embeds=[],
        )

        async def history(*, limit):
            yield existing_mention

        thread.history = history
        thread.send = AsyncMock(return_value=SimpleNamespace(id=102))

        await service.send_claim_notification(claim)

        thread.send.assert_awaited_once()
        self.assertIn("embed", thread.send.await_args.kwargs)
        self.assertNotIn("content", thread.send.await_args.kwargs)
        model.mark_claim_mention_sent.assert_awaited_once_with(9, 101)
        model.mark_claim_notified.assert_awaited_once_with(9, 102, None)
        model.mark_claim_notification_failed.assert_not_awaited()

    async def test_retry_recovers_existing_embed_without_sending_a_duplicate(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        _, existing_embed, _ = service._claim_notification_parts(claim)
        existing_message = SimpleNamespace(
            id=102,
            author=SimpleNamespace(id=999),
            content="",
            embeds=[existing_embed],
        )
        mention_content, _, _ = service._claim_notification_parts(claim)
        existing_mention = SimpleNamespace(
            id=101,
            author=SimpleNamespace(id=999),
            content=mention_content,
            embeds=[],
        )

        async def history(*, limit):
            yield existing_mention
            yield existing_message

        thread.history = history
        thread.send = AsyncMock()

        await service.send_claim_notification(claim)

        thread.send.assert_not_awaited()
        model.mark_claim_notified.assert_awaited_once_with(9, 102, None)

    async def test_retry_recovers_existing_combined_message_without_duplicate(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        mention_content, embed, _ = service._claim_notification_parts(claim)
        combined_message = SimpleNamespace(
            id=101,
            author=SimpleNamespace(id=999),
            content=mention_content,
            embeds=[embed],
        )

        async def history(*, limit):
            yield combined_message

        thread.history = history
        thread.send = AsyncMock()

        await service.send_claim_notification(claim)

        thread.send.assert_not_awaited()
        model.mark_claim_mention_sent.assert_awaited_once_with(9, 101)
        model.mark_claim_notified.assert_awaited_once_with(9, 101, None)

    async def test_saved_combined_message_recovers_after_partial_persistence(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim["notification_mention_message_id"] = "101"
        mention_content, embed, _ = service._claim_notification_parts(claim)
        combined_message = SimpleNamespace(
            id=101,
            author=SimpleNamespace(id=999),
            content=mention_content,
            embeds=[embed],
        )
        thread.fetch_message = AsyncMock(return_value=combined_message)

        async def history(*, limit):
            raise AssertionError("The saved combined message should be sufficient.")
            yield None

        thread.history = history
        thread.send = AsyncMock()

        await service.send_claim_notification(claim)

        thread.fetch_message.assert_awaited_once_with(101)
        thread.send.assert_not_awaited()
        model.mark_claim_mention_sent.assert_awaited_once_with(9, 101)
        model.mark_claim_notified.assert_awaited_once_with(9, 101, None)

    async def test_saved_claim_messages_are_fetched_outside_recent_history(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim["notification_mention_message_id"] = "101"
        claim["notification_message_id"] = "102"
        mention_content, embed, _ = service._claim_notification_parts(claim)
        messages = {
            101: SimpleNamespace(
                id=101,
                author=SimpleNamespace(id=999),
                content=mention_content,
                embeds=[],
            ),
            102: SimpleNamespace(
                id=102,
                author=SimpleNamespace(id=999),
                content="",
                embeds=[embed],
            ),
        }
        thread.fetch_message = AsyncMock(side_effect=lambda message_id: messages[message_id])

        async def history(*, limit):
            raise AssertionError("Saved messages must not depend on recent history.")
            yield None

        thread.history = history
        thread.send = AsyncMock()

        await service.send_claim_notification(claim)

        self.assertEqual(
            [call.args[0] for call in thread.fetch_message.await_args_list],
            [101, 102],
        )
        thread.send.assert_not_awaited()
        model.mark_claim_notified.assert_awaited_once_with(9, 102, None)

    async def test_saved_missing_time_request_is_fetched_outside_recent_history(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim["selected_time"] = None
        claim["reminder_at"] = None
        claim["notification_mention_message_id"] = "101"
        claim["notification_message_id"] = "102"
        claim["notification_time_request_message_id"] = "103"
        mention_content, embed, _ = service._claim_notification_parts(claim)
        request_content, _ = service._missing_time_request_parts(claim)
        messages = {
            101: SimpleNamespace(
                id=101,
                author=SimpleNamespace(id=999),
                content=mention_content,
                embeds=[],
            ),
            102: SimpleNamespace(
                id=102,
                author=SimpleNamespace(id=999),
                content="",
                embeds=[embed],
            ),
            103: SimpleNamespace(
                id=103,
                author=SimpleNamespace(id=999),
                content=request_content,
                embeds=[],
            ),
        }
        thread.fetch_message = AsyncMock(side_effect=lambda message_id: messages[message_id])

        async def history(*, limit):
            raise AssertionError("Saved messages must not depend on recent history.")
            yield None

        thread.history = history
        thread.send = AsyncMock()

        await service.send_claim_notification(claim)

        self.assertEqual(
            [call.args[0] for call in thread.fetch_message.await_args_list],
            [101, 102, 103],
        )
        thread.send.assert_not_awaited()
        model.mark_claim_notified.assert_awaited_once_with(9, 102, 103)

    async def test_deleted_saved_claim_messages_are_resent(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim["notification_mention_message_id"] = "101"
        claim["notification_message_id"] = "102"
        thread.fetch_message = AsyncMock(side_effect=_discord_not_found())
        thread.send = AsyncMock(
            side_effect=[
                SimpleNamespace(id=201),
                SimpleNamespace(id=202),
            ]
        )

        await service.send_claim_notification(claim)

        self.assertEqual(thread.fetch_message.await_count, 2)
        self.assertEqual(thread.send.await_count, 1)
        model.mark_claim_mention_sent.assert_awaited_once_with(9, 201)
        model.mark_claim_notified.assert_awaited_once_with(9, 201, None)

    async def test_saved_message_fetch_permission_error_defers_without_sending(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim["notification_mention_message_id"] = "101"
        thread.fetch_message = AsyncMock(
            side_effect=discord.Forbidden(
                MagicMock(status=403, reason="Forbidden", headers={}),
                "permission denied",
            )
        )

        with self.assertRaises(discord.Forbidden):
            await service.send_claim_notification(claim)

        thread.send.assert_not_awaited()
        model.mark_claim_notification_failed.assert_awaited_once()

    async def test_legacy_embed_from_previous_claim_does_not_match_reclaim(self):
        thread = SimpleNamespace()
        service, _ = _service(thread)
        new_claim = _claim()
        new_claim["id"] = 10
        new_claim["claimed_at"] = datetime(2026, 11, 25, 16, tzinfo=timezone.utc)
        legacy_embed = discord.Embed(title="Event claimed")
        legacy_embed.add_field(name="Event claimed by", value="<@30>")
        legacy_embed.add_field(name="Time chosen", value="1800Z")
        legacy_embed.add_field(name="Event date", value="26 November 2026")
        legacy_embed.add_field(name="Event name", value="Doha to London")
        old_claim_report = SimpleNamespace(
            id=90,
            author=SimpleNamespace(id=999),
            content="",
            embeds=[legacy_embed],
            created_at=new_claim["claimed_at"] - timedelta(minutes=1),
        )

        async def history(*, limit):
            yield old_claim_report

        thread.history = history
        thread.send = AsyncMock(
            side_effect=[
                SimpleNamespace(id=201),
                SimpleNamespace(id=202),
            ]
        )

        await service.send_claim_notification(new_claim)

        self.assertEqual(thread.send.await_count, 1)
        self.assertIn("content", thread.send.await_args_list[0].kwargs)
        self.assertIn("embed", thread.send.await_args_list[0].kwargs)

    async def test_legacy_embed_after_claim_time_remains_recoverable(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim["claimed_at"] = datetime(2026, 11, 25, 16, tzinfo=timezone.utc)
        legacy_embed = discord.Embed(title="Event claimed")
        legacy_embed.add_field(name="Event claimed by", value="<@30>")
        legacy_embed.add_field(name="Time chosen", value="1800Z")
        legacy_embed.add_field(name="Event date", value="26 November 2026")
        legacy_embed.add_field(name="Event name", value="Doha to London")
        legacy_report = SimpleNamespace(
            id=102,
            author=SimpleNamespace(id=999),
            content="",
            embeds=[legacy_embed],
            created_at=claim["claimed_at"] + timedelta(seconds=1),
        )
        mention_content, _, _ = service._claim_notification_parts(claim)
        mention = SimpleNamespace(
            id=101,
            author=SimpleNamespace(id=999),
            content=mention_content,
            embeds=[],
        )

        async def history(*, limit):
            yield mention
            yield legacy_report

        thread.history = history
        thread.send = AsyncMock()

        await service.send_claim_notification(claim)

        thread.send.assert_not_awaited()
        model.mark_claim_notified.assert_awaited_once_with(9, 102, None)

    async def test_claim_notifications_are_ordered_per_thread(self):
        thread = SimpleNamespace()
        service, _ = _service(thread)
        sent = []

        async def send(**kwargs):
            claimant = "30" if "<@30>" in kwargs["content"] else "31"
            embed_claimant = next(
                field.value.strip("<@>")
                for field in kwargs["embed"].fields
                if field.name == "Claimant"
            )
            sent.append((claimant, embed_claimant))
            await asyncio.sleep(0)
            return SimpleNamespace(id=100 + len(sent))

        thread.send = AsyncMock(side_effect=send)
        first = _claim()
        second = _claim()
        second.update(id=10, claimed_by="31")

        await asyncio.gather(
            service.send_claim_notification(first),
            service.send_claim_notification(second),
        )

        self.assertEqual(sent, [("30", "30"), ("31", "31")])
        self.assertEqual(thread.send.await_count, 2)

    async def test_notifications_for_separate_threads_do_not_block_each_other(self):
        first_thread = SimpleNamespace()
        second_thread = SimpleNamespace()
        service, _ = _service(first_thread)
        service._fetch_thread = AsyncMock(
            side_effect=lambda thread_id: (
                first_thread if thread_id == "77" else second_thread
            )
        )
        second_thread.history = _empty_history
        first_send_started = asyncio.Event()
        release_first_send = asyncio.Event()

        async def first_send(**kwargs):
            first_send_started.set()
            await release_first_send.wait()
            return SimpleNamespace(id=101)

        first_thread.send = AsyncMock(side_effect=first_send)
        second_thread.send = AsyncMock(return_value=SimpleNamespace(id=201))
        second = _claim()
        second.update(id=10, thread_id="88", claimed_by="31")
        first_task = asyncio.create_task(service.send_claim_notification(_claim()))
        second_task = None
        try:
            await asyncio.wait_for(first_send_started.wait(), timeout=1)
            second_task = asyncio.create_task(
                service.send_claim_notification(second)
            )
            await asyncio.wait_for(second_task, timeout=1)
        finally:
            release_first_send.set()
            await first_task
            if second_task is not None and not second_task.done():
                await second_task

        self.assertEqual(second_thread.send.await_count, 1)

    async def test_claim_without_selected_time_omits_time_field_and_reminder_claim(self):
        thread = SimpleNamespace()
        service, _ = _service(thread)
        claim = _claim()
        claim["selected_time"] = None
        claim["reminder_at"] = None

        _, embed, _ = service._claim_notification_parts(claim)

        field_names = {field.name for field in embed.fields}
        self.assertNotIn("Departure time", field_names)
        self.assertIn("Event name", field_names)
        self.assertIn("Event date", field_names)
        self.assertIn("Claimant", field_names)
        self.assertIn("will not schedule a reminder", embed.description)

    async def test_claim_departure_time_sync_edits_existing_report_embed(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim.update(
            claim_status="claimed",
            selected_time="1900Z",
            reminder_at=datetime(2026, 11, 26, 18, tzinfo=timezone.utc),
            notification_status="sent",
            notification_message_id="101",
            active_claim=1,
        )
        model.get_claim_by_id = AsyncMock(return_value=claim)
        old_embed = service._claim_notification_parts(
            {**claim, "selected_time": "1800Z"}
        )[1]
        message = SimpleNamespace(
            id=101,
            author=SimpleNamespace(id=999),
            embeds=[old_embed],
            edit=AsyncMock(),
        )
        thread.fetch_message = AsyncMock(return_value=message)

        updated = await service.sync_claim_departure_time(9)

        self.assertTrue(updated)
        message.edit.assert_awaited_once()
        edited_embed = message.edit.await_args.kwargs["embed"]
        fields = {field.name: field.value for field in edited_embed.fields}
        self.assertEqual(fields["Departure time"], "1900Z")
        self.assertEqual(edited_embed.color.value, 0x6A0C2C)
        model.is_claim_active_for_notification.assert_awaited_once_with(9)

    async def test_missing_time_sends_coordinator_request_after_combined_claim(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim["selected_time"] = None
        claim["reminder_at"] = None
        thread.send = AsyncMock(
            side_effect=[
                SimpleNamespace(id=101),
                SimpleNamespace(id=102),
            ]
        )

        await service.send_claim_notification(claim)

        self.assertEqual(thread.send.await_count, 2)
        notification_call, request_call = thread.send.await_args_list
        self.assertNotIn("<@&40>", notification_call.kwargs["content"])
        self.assertIn("embed", notification_call.kwargs)
        self.assertTrue(
            request_call.kwargs["content"].startswith("<@10> <@20> <@30>")
        )
        self.assertNotIn("<@&40>", request_call.kwargs["content"])
        self.assertIn("Doha to London", request_call.kwargs["content"])
        self.assertIn("26 November 2026", request_call.kwargs["content"])
        self.assertIn("blank", request_call.kwargs["content"])
        request_allowed = request_call.kwargs["allowed_mentions"].to_dict()
        self.assertEqual(request_allowed["users"], [10, 20, 30])
        self.assertNotIn("roles", request_allowed)
        self.assertNotIn("everyone", request_allowed["parse"])
        model.mark_claim_mention_sent.assert_awaited_once_with(9, 101)
        model.mark_claim_time_request_sent.assert_awaited_once_with(9, 102)
        model.mark_claim_notified.assert_awaited_once_with(9, 101, 102)

    async def test_missing_time_retry_recovers_all_messages_without_duplicates(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = _claim()
        claim["selected_time"] = None
        claim["reminder_at"] = None
        mention_content, embed, _ = service._claim_notification_parts(claim)
        request_content, _ = service._missing_time_request_parts(claim)
        history_messages = [
            SimpleNamespace(
                id=101,
                author=SimpleNamespace(id=999),
                content=mention_content,
                embeds=[],
            ),
            SimpleNamespace(
                id=102,
                author=SimpleNamespace(id=999),
                content="",
                embeds=[embed],
            ),
            SimpleNamespace(
                id=103,
                author=SimpleNamespace(id=999),
                content=request_content,
                embeds=[],
            ),
        ]

        async def history(*, limit):
            for message in history_messages:
                yield message

        thread.history = history
        thread.send = AsyncMock()

        await service.send_claim_notification(claim)

        thread.send.assert_not_awaited()
        model.mark_claim_time_request_sent.assert_awaited_once_with(9, 103)
        model.mark_claim_notified.assert_awaited_once_with(9, 102, 103)

    async def test_cancellation_posts_public_thread_message_with_scoped_mention(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = {
            "id": 9,
            "thread_id": "77",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 26),
            "cancelled_by": "30",
        }

        await service.send_claim_cancellation_notification(claim)

        thread.send.assert_awaited_once()
        call = thread.send.await_args
        self.assertIn("Event Claim Cancelled", call.kwargs["content"])
        self.assertIn("<@30>", call.kwargs["content"])
        self.assertIn("Doha to London", call.kwargs["content"])
        self.assertIn("26 November 2026", call.kwargs["content"])
        allowed = call.kwargs["allowed_mentions"].to_dict()
        self.assertEqual(allowed["users"], [30])
        self.assertNotIn("roles", allowed["parse"])
        self.assertNotIn("everyone", allowed["parse"])
        model.mark_claim_cancellation_sent.assert_awaited_once_with(9, 101)

    async def test_claimant_cancellation_notifies_coordinator_with_utc_timestamps(self):
        thread = SimpleNamespace()
        service, _ = _service(thread)
        claim = {
            "id": 9,
            "thread_id": "77",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 26),
            "claimed_by": "30",
            "cancelled_by": "30",
            "selected_time": "1800Z",
            "original_event_time": "",
        }

        await service.send_claim_cancellation_notification(claim)

        call = thread.send.await_args
        content = call.kwargs["content"]
        expected_timestamp = int(
            datetime(2026, 11, 26, 18, tzinfo=timezone.utc).timestamp()
        )
        self.assertIn("<@&40>", content)
        self.assertIn("Doha to London", content)
        self.assertIn("26 November 2026", content)
        self.assertIn(f"<t:{expected_timestamp}:F>", content)
        self.assertIn(f"<t:{expected_timestamp}:R>", content)
        self.assertIn(
            "Departure time: Can be changed by the Event Coordinator.", content
        )
        allowed = call.kwargs["allowed_mentions"].to_dict()
        self.assertEqual(allowed["roles"], [40])

    async def test_claimant_cancellation_says_when_departure_time_is_not_set(self):
        thread = SimpleNamespace()
        service, _ = _service(thread)
        claim = {
            "id": 9,
            "thread_id": "77",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 26),
            "claimed_by": "30",
            "cancelled_by": "30",
            "selected_time": None,
            "original_event_time": "",
        }

        await service.send_claim_cancellation_notification(claim)

        content = thread.send.await_args.kwargs["content"]
        self.assertIn("<@&40>", content)
        self.assertIn("Departure time is not set.", content)
        self.assertIn(
            "Departure time: Can be changed by the Event Coordinator.", content
        )
        self.assertNotIn("<t:", content)

    async def test_claimant_cancellation_marks_sheet_time_as_not_editable(self):
        thread = SimpleNamespace()
        service, _ = _service(thread)
        claim = {
            "id": 9,
            "thread_id": "77",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 26),
            "claimed_by": "30",
            "cancelled_by": "30",
            "selected_time": "1900Z",
            "original_event_time": "1800Z",
        }

        await service.send_claim_cancellation_notification(claim)

        content = thread.send.await_args.kwargs["content"]
        expected_timestamp = int(
            datetime(2026, 11, 26, 19, tzinfo=timezone.utc).timestamp()
        )
        self.assertIn("Departure time: Cannot be changed.", content)
        self.assertNotIn(
            "Departure time: Can be changed by the Event Coordinator.", content
        )
        self.assertIn(f"<t:{expected_timestamp}:F>", content)
        self.assertIn(f"<t:{expected_timestamp}:R>", content)

    async def test_manager_cancellation_does_not_add_coordinator_departure_timestamps(self):
        thread = SimpleNamespace()
        service, _ = _service(thread)
        claim = {
            "id": 9,
            "thread_id": "77",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 26),
            "claimed_by": "31",
            "cancelled_by": "30",
            "selected_time": "1800Z",
        }

        await service.send_claim_cancellation_notification(claim)

        content = thread.send.await_args.kwargs["content"]
        self.assertNotIn("<@&40>", content)
        self.assertNotIn("<t:", content)

    async def test_cancellation_retry_finds_existing_public_message(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = {
            "id": 9,
            "thread_id": "77",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 26),
            "cancelled_by": "30",
        }
        content, _ = service._claim_cancellation_parts(claim)
        existing = SimpleNamespace(
            id=101,
            author=SimpleNamespace(id=999),
            content=content,
        )

        async def history(*, limit):
            yield existing

        thread.history = history
        thread.send = AsyncMock()

        await service.send_claim_cancellation_notification(claim)

        thread.send.assert_not_awaited()
        model.mark_claim_cancellation_sent.assert_awaited_once_with(9, 101)

    async def test_saved_cancellation_message_is_fetched_before_history_scan(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        claim = {
            "id": 9,
            "thread_id": "77",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 26),
            "cancelled_by": "30",
            "cancellation_message_id": "101",
        }
        content, _ = service._claim_cancellation_parts(claim)
        thread.fetch_message = AsyncMock(
            return_value=SimpleNamespace(
                id=101,
                author=SimpleNamespace(id=999),
                content=content,
            )
        )

        async def history(*, limit):
            raise AssertionError("Saved messages must not depend on recent history.")
            yield None

        thread.history = history
        thread.send = AsyncMock()

        await service.send_claim_cancellation_notification(claim)

        thread.send.assert_not_awaited()
        model.mark_claim_cancellation_sent.assert_awaited_once_with(9, 101)

    async def test_cancelled_claim_does_not_send_a_reminder_after_cancellation(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        model.due_reminders.return_value = [
            {
                "id": 9,
                "thread_id": "77",
                "claimed_by": "30",
                "event_name": "Doha to London",
                "event_date": date(2026, 11, 26),
                "selected_time": "1800Z",
            }
        ]
        model.is_claim_reminder_active.return_value = False

        await service.deliver_due_reminders()

        thread.send.assert_not_awaited()
        model.mark_reminder_sent.assert_not_awaited()

    async def test_saved_reminder_is_recovered_without_recent_history(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        reminder = {
            "id": 9,
            "thread_id": "77",
            "claimed_by": "30",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 26),
            "selected_time": "1800Z",
            "reminder_message_id": "101",
        }
        model.due_reminders.return_value = [reminder]
        content = service._reminder_content(reminder)
        thread.fetch_message = AsyncMock(
            return_value=SimpleNamespace(
                id=101,
                author=SimpleNamespace(id=999),
                content=content,
            )
        )

        async def history(*, limit):
            raise AssertionError("Saved messages must not depend on recent history.")
            yield None

        thread.history = history
        thread.send = AsyncMock()

        await service.deliver_due_reminders()

        thread.send.assert_not_awaited()
        model.mark_reminder_sent.assert_awaited_once_with(9, 101)

    async def test_reminder_recovery_still_finds_message_without_saved_id(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        reminder = {
            "id": 9,
            "thread_id": "77",
            "claimed_by": "30",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 26),
            "selected_time": "1800Z",
        }
        model.due_reminders.return_value = [reminder]
        content = service._reminder_content(reminder)
        existing = SimpleNamespace(
            id=101,
            author=SimpleNamespace(id=999),
            content=content,
        )

        async def history(*, limit):
            yield existing

        thread.history = history
        thread.send = AsyncMock()

        await service.deliver_due_reminders()

        thread.send.assert_not_awaited()
        model.mark_reminder_sent.assert_awaited_once_with(9, 101)

    async def test_cancellation_serializes_with_reminder_start(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        model.cancel_claim = AsyncMock(return_value=True)
        model.due_reminders.return_value = [
            {
                "id": 9,
                "thread_id": "77",
                "claimed_by": "30",
                "event_name": "Doha to London",
                "event_date": date(2026, 11, 26),
                "selected_time": "1800Z",
            }
        ]
        model.try_start_reminder.return_value = False

        self.assertTrue(
            await service.cancel_claim(
                9,
                SimpleNamespace(id=30, roles=[]),
                datetime.now(timezone.utc),
            )
        )
        await service.deliver_due_reminders()

        model.cancel_claim.assert_awaited_once()
        model.try_start_reminder.assert_awaited_once()
        thread.send.assert_not_awaited()

    async def test_claimant_can_cancel_own_claim_without_staff_role(self):
        thread = SimpleNamespace()
        service, model = _service(thread)

        cancelled = await service.cancel_claim(
            9,
            SimpleNamespace(id=30, roles=[]),
            datetime.now(timezone.utc),
        )

        self.assertTrue(cancelled)
        model.cancel_claim.assert_awaited_once()
        self.assertFalse(
            model.cancel_claim.await_args.kwargs["allow_any_claim"]
        )

    async def test_managers_and_executives_can_cancel_another_claim(self):
        for role_id in (70, 80):
            with self.subTest(role_id=role_id):
                thread = SimpleNamespace()
                service, model = _service(thread)
                model.get_claim_by_id.return_value = {
                    "id": 9,
                    "claimed_by": "555",
                    "claim_status": "claimed",
                    "active_claim": 1,
                }

                cancelled = await service.cancel_claim(
                    9,
                    SimpleNamespace(
                        id=30,
                        roles=[SimpleNamespace(id=role_id)],
                    ),
                    datetime.now(timezone.utc),
                )

                self.assertTrue(cancelled)
                model.cancel_claim.assert_awaited_once()
                self.assertTrue(
                    model.cancel_claim.await_args.kwargs["allow_any_claim"]
                )

    async def test_unauthorized_user_cannot_cancel_another_claim_via_service(self):
        thread = SimpleNamespace()
        service, model = _service(thread)
        model.get_claim_by_id.return_value = {
            "id": 9,
            "claimed_by": "555",
            "claim_status": "claimed",
            "active_claim": 1,
        }

        cancelled = await service.cancel_claim(
            9,
            SimpleNamespace(id=30, roles=[]),
            datetime.now(timezone.utc),
        )

        self.assertFalse(cancelled)
        model.cancel_claim.assert_not_awaited()

if __name__ == "__main__":
    unittest.main()
