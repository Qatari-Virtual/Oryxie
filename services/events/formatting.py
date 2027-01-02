import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

import discord

from services.events.config import EventsConfig
from services.events.parser import (
    Event,
    display_event_time,
    event_departure_datetime,
)


def event_record_date(row: Dict) -> date:
    event_date = row["event_date"]
    if isinstance(event_date, datetime):
        return event_date.date()
    return event_date


def event_from_record(row: Dict) -> Event:
    event_date = event_record_date(row)
    return Event(
        event_id=row["event_id"],
        row_reference=row["row_reference"],
        name=row["event_name"],
        event_date=event_date,
        route=row.get("route") or "",
        aircraft=row.get("aircraft") or "",
        event_time=row.get("event_time") or "",
        lead=row.get("event_lead") or "",
        description=row.get("description") or "",
    )


def clean_claimant_name(value) -> Optional[str]:
    if value is None:
        return None
    clean_name = str(value).split("|", 1)[0].strip()
    return clean_name or None


def lead_name(value) -> Optional[str]:
    """A name as it is written in the Lead text, where commas separate the hosts."""
    return clean_claimant_name(str(value or "").replace(",", " "))


def hidden_text_marker(marker_input: str) -> str:
    digest = hashlib.sha256(marker_input.encode("ascii")).digest()[:8]
    return "\u2063" + "".join(
        chr(0xFE00 + nibble)
        for byte in digest
        for nibble in (byte >> 4, byte & 0x0F)
    )


def hidden_message_marker(claim_id: int, purpose: str = "claim") -> str:
    marker_input = (
        str(claim_id) if purpose == "claim" else f"{purpose}:{claim_id}"
    )
    return hidden_text_marker(marker_input)


def build_claim_notification_mentions(
    config: EventsConfig, claim: Dict
) -> tuple[str, discord.AllowedMentions]:
    role_ids = list(
        dict.fromkeys(
            role_id
            for role_id in (
                config.cmo_role_id,
                config.marketing_manager_role_id,
            )
            if role_id
        )
    )
    user_id = int(claim["claimed_by"])
    mentions = [f"<@&{role_id}>" for role_id in role_ids]
    mentions.append(f"Lead: <@{user_id}>")
    allowed_mentions = discord.AllowedMentions(
        roles=[discord.Object(id=role_id) for role_id in role_ids],
        users=[discord.Object(id=user_id)],
        everyone=False,
        replied_user=False,
    )
    return " ".join(mentions), allowed_mentions


def build_claim_notification_embed(
    config: EventsConfig, claim: Dict
) -> discord.Embed:
    selected_time = claim.get("selected_time")
    event_date = event_record_date(claim)
    reminder_at = claim.get("reminder_at")
    if not selected_time:
        description = (
            "The departure time is missing. The bot will not schedule a reminder "
            "until the Event Coordinator confirms a time."
        )
    elif reminder_at:
        description = (
            "The bot will remind the claimant 1 hour before departure."
        )
    else:
        description = (
            "The departure time is set, but the one-hour reminder time has passed; "
            "no reminder will be scheduled."
        )
    embed = discord.Embed(
        title="Event claimed",
        description=description,
        color=config.embed_colour,
    )
    embed.add_field(
        name="Event name",
        value=claim["event_name"][:1024],
        inline=False,
    )
    embed.add_field(
        name="Event date",
        value=event_date.strftime("%d %B %Y"),
        inline=True,
    )
    if claim.get("route"):
        embed.add_field(name="Route", value=claim["route"][:1024], inline=True)
    if claim.get("aircraft"):
        embed.add_field(
            name="Aircraft/Livery",
            value=claim["aircraft"][:1024],
            inline=True,
        )
    embed.add_field(
        name="Lead",
        value=f"<@{claim['claimed_by']}>",
        inline=True,
    )
    if selected_time:
        embed.add_field(
            name="Departure time",
            value=display_event_time(selected_time)[:1024],
            inline=True,
        )
    embed.set_footer(text=f"Claim ID: {claim['id']}")
    return embed


def build_missing_time_request_parts(
    config: EventsConfig, claim: Dict
) -> tuple[str, discord.AllowedMentions]:
    event_date = event_record_date(claim)
    user_id = int(claim["claimed_by"])
    allowed_mentions = discord.AllowedMentions(
        users=[discord.Object(id=user_id)],
        roles=False,
        everyone=False,
        replied_user=False,
    )
    content = (
        f"Lead: <@{user_id}> Departure time needed for **{claim['event_name']}** "
        f"on **{event_date.strftime('%d %B %Y')}**. The Event Time cell is "
        "blank or has no valid Zulu time in Google Sheets. Please confirm the "
        f"departure time using `/set_event_time` with claim ID `{claim['id']}`."
    )
    content += hidden_message_marker(claim["id"], "missing-time")
    return content, allowed_mentions


def build_claim_cancellation_parts(
    config: EventsConfig, claim: Dict
) -> tuple[str, discord.AllowedMentions]:
    event_date = event_record_date(claim)
    actor_id = int(claim["cancelled_by"])
    coordinator_id = config.coordinator_role_id
    role_mention = f"<@&{coordinator_id}> " if coordinator_id else ""
    content = (
        f"{role_mention}**Event Claim Cancelled**\n\n"
        f"<@{actor_id}> cancelled the claim for **{claim['event_name']}** "
        f"on **{event_date.strftime('%d %B %Y')}**.\n\n"
        "This event is now available for another staff member to claim."
    )
    role_ids = [coordinator_id] if coordinator_id else []
    departure = event_departure_datetime(
        event_date, claim.get("selected_time") or ""
    )
    if departure is None:
        content += "\n\nDeparture time is not set."
    else:
        departure_timestamp = int(
            departure.astimezone(timezone.utc).timestamp()
        )
        content += (
            f"\n\nDeparture: <t:{departure_timestamp}:F> "
            f"(<t:{departure_timestamp}:R>)"
        )
    content += "\nDeparture time: Can still be changed in the Google Sheet."
    content += hidden_message_marker(claim["id"], "cancellation")
    allowed_mentions = discord.AllowedMentions(
        users=[discord.Object(id=actor_id)],
        roles=[discord.Object(id=role_id) for role_id in role_ids] or False,
        everyone=False,
        replied_user=False,
    )
    return content, allowed_mentions


def build_reminder_content(reminder: Dict) -> str:
    selected_time = reminder.get("selected_time")
    display_time = selected_time or "Unavailable"
    if selected_time:
        display_time = display_event_time(selected_time) or "Unavailable"
    content = (
        f"<@{reminder['claimed_by']}>\n\n"
        "Your event is starting in 1 hour!\n\n"
        "Please start preparing for your event.\n\n"
        f"Event: {reminder['event_name']}\n"
        f"Departure: {display_time}"
    )
    return content + hidden_message_marker(reminder["id"])


ANNOUNCEMENT_REMINDER_HEADING = "📢 **Announcement time!**"


def build_announcement_reminder(claim: Dict, departure: datetime) -> str:
    """Ask the lead to announce their event, 24 hours before it starts."""
    timestamp = int(departure.timestamp())
    return (
        f"<@{claim['claimed_by']}>\n\n"
        f"{ANNOUNCEMENT_REMINDER_HEADING}\n\n"
        f"Your event starts <t:{timestamp}:R>. Please announce it now.\n\n"
        f"Event: **{claim['event_name']}**\n"
        f"Date: {event_record_date(claim).strftime('%d %B %Y')}\n"
        f"Departure: <t:{timestamp}:F>\n"
        f"-# Claim ID: {claim['id']}"
    )


UNCLAIMED_EVENT_HEADING = "⚠️ **Nobody has claimed this event yet!**"


def _unclaimed_event_lines(event: Dict) -> List[str]:
    """The lines that show which event an unclaimed event ping is about."""
    lines = [
        UNCLAIMED_EVENT_HEADING,
        f"Event: **{' '.join(event['event_name'].split())[:200]}**",
        f"Date: {event_record_date(event).strftime('%d %B %Y')}",
    ]
    if event["route"]:
        lines.append(f"Route: {' '.join(event['route'].split())[:300]}")
    return lines


def build_unclaimed_event_ping(
    role_ids: Iterable[int], event: Dict, departure: Optional[datetime]
) -> str:
    """Ask for a host shortly before the event. `departure` is None without a time."""
    heading, *details = _unclaimed_event_lines(event)
    if departure is None:
        details.append("Departure: not set yet")
    else:
        timestamp = int(departure.timestamp())
        details.append(f"Departure: <t:{timestamp}:F> (<t:{timestamp}:R>)")
    return "\n".join(
        [
            " ".join(f"<@&{role_id}>" for role_id in role_ids),
            "",
            heading,
            "",
            *details,
            "",
            "Take it with `/claim_event`.",
        ]
    )


def is_unclaimed_event_ping(content: str, event: Dict) -> bool:
    """Whether a message is the ping of this event for its current date."""
    lines = content.splitlines()
    return all(line in lines for line in _unclaimed_event_lines(event))


def build_discord_event_tip(
    host_ids: Iterable[int], event_name: str, create_at: datetime, *, is_late: bool
) -> str:
    """Tell the lead when the Discord event is made. Sent with `event_details_view`."""
    when = (
        "in a minute"
        if is_late
        else f"<t:{int(create_at.timestamp())}:F>, 30 hours before departure"
    )
    return (
        f"{' '.join(f'<@{host_id}>' for host_id in host_ids)} I'll create the Discord "
        f"event for **{event_name}** {when}, and send you its link in a DM. Please put "
        "that link in your event announcement, because I don't post one for you.\n"
        "Press the button to add details, like the aircraft. They're only shown in the "
        "description of the Discord event."
    )


def event_details_view(week_id: str, event_id: str) -> discord.ui.View:
    """The button that opens the form. `EventDiscordEventsCog` handles the click."""
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Add Event Details",
            style=discord.ButtonStyle.primary,
            custom_id=f"event_details:{week_id}:{event_id}",
        )
    )
    return view


def is_announcement_reminder(content: str, claim: Dict) -> bool:
    """Whether a message is this claim's reminder for its current date."""
    lines = content.splitlines()
    return (
        ANNOUNCEMENT_REMINDER_HEADING in lines
        and f"-# Claim ID: {claim['id']}" in lines
        and f"Date: {event_record_date(claim).strftime('%d %B %Y')}" in lines
    )


def _line_text(line: str) -> str:
    return line.rstrip("\r\n").rstrip()


def _find_announcement_event(
    lines: List[str], week_start: date, event: Dict, event_index: int
) -> Optional[Tuple[int, int]]:
    """The Time and Lead line of an event, or None if the text doesn't match it."""
    event_date = event_record_date(event)
    day_headings = {
        f"**{(week_start + timedelta(days=offset)).strftime('%A %d/%m')}**"
        for offset in range(7)
    }

    heading = f"**{event_date.strftime('%A %d/%m')}**"
    heading_indexes = [
        index for index, line in enumerate(lines)
        if _line_text(line) in day_headings
    ]
    matching_headings = [
        index for index in heading_indexes
        if _line_text(lines[index]) == heading
    ]
    if len(matching_headings) != 1:
        return None

    section_start = matching_headings[0] + 1
    section_end = next(
        (index for index in heading_indexes if index > section_start),
        len(lines),
    )
    lead_indexes = [
        index
        for index in range(section_start, section_end)
        if _line_text(lines[index]).startswith("Lead:")
    ]
    if event_index >= len(lead_indexes):
        return None

    lead_index = lead_indexes[event_index]
    block_start = (
        lead_indexes[event_index - 1] + 1
        if event_index
        else section_start
    )
    time_indexes = [
        index
        for index in range(block_start, lead_index)
        if _line_text(lines[index]).startswith("> Time:")
    ]
    if len(time_indexes) != 1:
        return None
    time_index = time_indexes[0]
    actual_static_lines = [
        _line_text(lines[index])
        for index in range(block_start, lead_index)
        if index != time_index and _line_text(lines[index])
    ]
    expected_static_lines = []
    if event.get("event_name"):
        expected_static_lines.append(f"> **{event['event_name']}**")
    if event.get("route"):
        expected_static_lines.append(f"> {event['route']}")
    if event.get("aircraft"):
        expected_static_lines.append(
            f"> Aircraft/Livery: {event['aircraft']}"
        )
    if actual_static_lines != expected_static_lines:
        return None
    return time_index, lead_index


def announcement_event_lead(
    content: str, week_start: date, event: Dict, event_index: int
) -> Optional[str]:
    """The Lead text that the announcement shows for an event now."""
    lines = content.splitlines(keepends=True)
    found = _find_announcement_event(lines, week_start, event, event_index)
    if found is None:
        return None
    return _line_text(lines[found[1]]).removeprefix("Lead:").strip()


def replace_announcement_event(
    content: str,
    week_start: date,
    event: Dict,
    event_index: int,
    lead: str,
) -> Optional[str]:
    lines = content.splitlines(keepends=True)
    found = _find_announcement_event(lines, week_start, event, event_index)
    if found is None:
        return None
    time_index, lead_index = found

    for line_index, text in (
        (
            time_index,
            f"> Time: {display_event_time(str(event.get('event_time') or ''))}",
        ),
        (lead_index, f"Lead: {lead}"),
    ):
        original_line = lines[line_index]
        line_ending = original_line[len(original_line.rstrip("\r\n")):]
        lines[line_index] = f"{text}{line_ending}"
    return "".join(lines)
