"""The Discord messages of Events v2. `cogs/events_messenger.py` sends them."""

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import discord

from database.events_v2_model import Event, EventLeader

COLOUR = 0x6A0C2C
WEBSITE = "Oryxspace"
DEFAULT_FLIGHT_TIME = timedelta(hours=4)
MAX_LISTED_EVENTS = 8
MAX_LISTED_AIRCRAFT = 3
MAX_AIRCRAFT_NAME = 80
# Limits set by Discord
MAX_MESSAGE = 2000
MAX_DESCRIPTION = 4096
MAX_EVENT_NAME = 100
MAX_EVENT_DESCRIPTION = 1000


def week_start_of(week_id: str) -> date:
    """The Monday of an ISO week like 2026-W53."""
    year, week = week_id.split("-W")
    return date.fromisocalendar(int(year), int(week), 1)


def mention_roles(role_ids: Iterable[int]) -> str:
    return " ".join(f"<@&{role_id}>" for role_id in role_ids)


def mention_leaders(leaders: Iterable[EventLeader]) -> str:
    return ", ".join(leader_text(leader) for leader in leaders)


def leader_text(leader: EventLeader) -> str:
    """A mention, or the name of a pilot who hasn't linked Discord."""
    if leader.discord_id:
        return f"<@{leader.discord_id}>"
    return f"{_plain(leader.name)} ({_plain(leader.callsign)})"


def leader_from_payload(payload: Dict[str, Any]) -> EventLeader:
    return EventLeader(
        name=payload["name"],
        callsign=payload["callsign"],
        discord_id=int(payload["discord_id"]) if payload["discord_id"] else None,
        gate=payload.get("gate"),
    )


# ==================== WEEKLY SCHEDULE ====================


def build_week_embed(
    week_id: str, events: Sequence[Event], thread_id: Optional[int]
) -> discord.Embed:
    monday = week_start_of(week_id)
    footer = "\n\nClaim an event on " + WEBSITE
    footer += f", and talk about it in <#{thread_id}>." if thread_id else "."
    for show_aircraft in (True, False):
        text = _schedule_text(monday, events, show_aircraft)
        if len(text) + len(footer) <= MAX_DESCRIPTION:
            break
    else:
        more = f"\n…the rest is on {WEBSITE}."
        text = text[: MAX_DESCRIPTION - len(footer) - len(more)].rpartition("\n")[0]
        text += more
    return discord.Embed(
        title=f"✈️ Events • {_week_text(monday)}",
        description=text + footer,
        color=COLOUR,
    )


def _schedule_text(
    monday: date, events: Sequence[Event], show_aircraft: bool
) -> str:
    days = []
    for offset in range(7):
        day = monday + timedelta(days=offset)
        blocks = [
            _schedule_entry(event, show_aircraft)
            for event in events
            if event.event_date == day
        ]
        days.append(
            f"**__{day.strftime('%A %d/%m')}__**\n"
            + ("\n".join(blocks) or "*No event*")
        )
    return "\n\n".join(days)


def _schedule_entry(event: Event, show_aircraft: bool) -> str:
    lines = [f"**{event_name(event)}**", f"> Route: {_route(event)}"]
    if show_aircraft and event.aircraft:
        lines.append(f"> Aircraft: {_aircraft(event)}")
    lines.append(f"> Time: {_schedule_time(event)}")
    lines.append(f"> Lead: {mention_leaders(event.leaders) or '*Nobody yet*'}")
    return "\n".join(lines)


def _schedule_time(event: Event) -> str:
    if event.start is None:
        return "*Not set yet*"
    return f"{event.start:%H:%M}Z ({discord.utils.format_dt(event.start, 't')})"


def week_thread_name(week_id: str) -> str:
    return f"Events {_week_text(week_start_of(week_id))}"


def week_thread_text(role_ids: Iterable[int]) -> str:
    return (
        f"{mention_roles(role_ids)} The events of this week are online! Claim one on "
        f"{WEBSITE}. Claims and reminders are posted here."
    ).strip()


def blank_schedule_text(
    role_ids: Iterable[int], week_id: str, publish_at: datetime
) -> str:
    return (
        f"{mention_roles(role_ids)} ⚠️ **There are no events for next week yet** "
        f"({_week_text(week_start_of(week_id))}).\n"
        f"Please add them on {WEBSITE}. The schedule is published "
        f"{discord.utils.format_dt(publish_at, 'R')}."
    ).strip()


# ==================== CLAIMS ====================


def build_claim_embed(event: Event, leader: EventLeader) -> discord.Embed:
    embed = discord.Embed(title="✅ Event Claimed", color=COLOUR)
    embed.add_field(name="Event", value=event_name(event), inline=False)
    embed.add_field(name="Lead", value=leader_text(leader))
    embed.add_field(name="Route", value=_route(event))
    if leader.gate:
        embed.add_field(name="Gate", value=_plain(leader.gate))
    embed.add_field(name="Departure", value=departure_text(event), inline=False)
    if event.aircraft:
        embed.add_field(name="Aircraft", value=_aircraft(event), inline=False)
    return embed


def claim_text(event: Event, leader: EventLeader) -> Optional[str]:
    """Pings the leader. Nothing if there is nobody to ping and nothing to ask."""
    if event.start is None:
        return (
            f"{leader_text(leader)} This event has no departure time yet. Please set "
            f"it on {WEBSITE}."
        )
    return leader_text(leader) if leader.discord_id else None


def claim_cancelled_text(
    event: Event,
    leader: EventLeader,
    role_ids: Iterable[int],
    removed_by_staff: bool,
    reason: Optional[str],
) -> str:
    action = (
        "was removed by staff from" if removed_by_staff else "no longer leads"
    )
    lines = [
        f"{mention_roles(role_ids)} ❌ {leader_text(leader)} {action} "
        f"**{event_name(event)}**.".strip()
    ]
    if reason:
        lines.append(f"Reason: {_plain(reason)}")
    lines.append(f"Departure: {departure_text(event)}")
    if event.leaders:
        lines.append(f"Still leading: {mention_leaders(event.leaders)}")
    else:
        lines.append(f"Nobody leads this event now. Claim it on {WEBSITE}.")
    return "\n".join(lines)


def extra_event_text(
    event: Event, leader: EventLeader, role_ids: Iterable[int], weekly_claims: int
) -> str:
    return (
        f"{mention_roles(role_ids)} ℹ️ {leader_text(leader)} now leads "
        f"**{weekly_claims} events** in the week of "
        f"{_week_text(week_start_of(event.week_id))}.\n"
        f"Newest: **{event_name(event)}**, {departure_text(event)}"
    ).strip()


def time_updated_text(event: Event) -> str:
    leaders = mention_leaders(event.leaders)
    if event.start is None:
        change = f"**{event_name(event)}** has no departure time anymore."
    else:
        change = f"**{event_name(event)}** now departs {departure_text(event)}."
    return f"{leaders} 🕐 {change}".strip()


# ==================== REMINDERS ====================


def unclaimed_text(event: Event, role_ids: Iterable[int]) -> str:
    return (
        f"{mention_roles(role_ids)} ⚠️ **Nobody leads this event yet!**\n"
        f"Event: **{event_name(event)}**\n"
        f"Route: {_route(event)}\n"
        f"Departure: {departure_text(event)}\n"
        f"Claim it on {WEBSITE}."
    ).strip()


def announce_reminder_text(event: Event) -> str:
    return (
        f"{mention_leaders(event.leaders)} 📢 **Announcement time!**\n"
        f"**{event_name(event)}** departs {departure_text(event)}, and no announcement "
        f"is scheduled. Please write one on {WEBSITE}."
    )


def departure_reminder_text(event: Event) -> str:
    return (
        f"{mention_leaders(event.leaders)} ⏰ **Your event departs soon!**\n"
        f"**{event_name(event)}** ({_route(event)}) departs {departure_text(event)}. "
        "Please start preparing."
    )


def build_thursday_embed(events: Sequence[Event]) -> discord.Embed:
    embed = discord.Embed(
        title="👋 There's Still an Event for You",
        description=(
            "Hey! You don't lead an event this week yet, and these are still free:\n\n"
            f"{_event_list(events)}\n\nClaim one on {WEBSITE}."
        ),
        color=COLOUR,
    )
    embed.set_footer(text="Just a reminder, you don't have to answer.")
    return embed


# ==================== WEEKLY REPORT ====================


def build_report_embed(
    payload: Dict[str, Any], idle_member_ids: Sequence[int]
) -> discord.Embed:
    """`idle_member_ids` are Event Coordinators who led nothing."""
    lines = [
        f"✅ {leader_text(leader_from_payload(row))} • "
        f"{row['events_led']} {'event' if row['events_led'] == 1 else 'events'}"
        for row in payload["coordinators"]
    ]
    lines += [f"❌ <@{member_id}> • no events" for member_id in idle_member_ids]
    text = "\n".join(lines) or "Nobody led an event."
    if len(text) > MAX_DESCRIPTION:
        text = text[: MAX_DESCRIPTION - 2].rpartition("\n")[0] + "\n…"
    embed = discord.Embed(
        title=f"📊 Weekly Event Report • {_week_text(week_start_of(payload['week_id']))}",
        description=text,
        color=COLOUR,
    )
    embed.add_field(name="Events", value=str(payload["total_events"]))
    embed.add_field(name="With a leader", value=str(payload["claimed_events"]))
    embed.add_field(name="Without a leader", value=str(payload["unclaimed_events"]))
    return embed


# ==================== ANNOUNCEMENT ====================


def build_announcement(
    text: str, mention_ids: Iterable[int], event_url: Optional[str]
) -> Tuple[List[str], bool]:
    """The messages to send, and whether the author pings everyone."""
    text = re.sub(r"@ ?(everyone|here)\b", r"@\1", text.strip())
    extra = " ".join(f"<@{member_id}>" for member_id in mention_ids)
    full = "\n\n".join(filter(None, (text, extra, event_url)))
    return split_message(full), bool(re.search(r"@(everyone|here)\b", text))


def split_message(text: str, limit: int = MAX_MESSAGE) -> List[str]:
    """Split a text that is too long for one message, at a line or word if possible."""
    parts = []
    while len(text) > limit:
        cut = max(text.rfind("\n", 1, limit + 1), 0) or max(
            text.rfind(" ", 1, limit + 1), 0
        )
        cut = cut or limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return [part for part in (*parts, text) if part]


# ==================== DISCORD EVENT ====================


def discord_event_details(event: Event) -> Dict[str, Any]:
    """What the card in the Discord Events tab shows. Needs a departure time."""
    lines = [f"**Route:** {_route(event)}"]
    if event.aircraft:
        lines.append(f"**Aircraft:** {_aircraft(event)}")
    if event.ifc_link:
        lines.append(f"**More information:** {event.ifc_link}")
    return {
        "name": " ".join(event.title.split())[:MAX_EVENT_NAME],
        "description": "\n".join(lines)[:MAX_EVENT_DESCRIPTION],
        "start_time": event.start,
        "end_time": event.end or event.start + DEFAULT_FLIGHT_TIME,
        "location": _route(event),
    }


# ==================== HELPERS ====================


def event_name(event: Event) -> str:
    return _plain(event.title)


def departure_text(event: Event) -> str:
    if event.start is None:
        return f"{event.event_date.strftime('%d %B %Y')}, time not set yet"
    return (
        f"{discord.utils.format_dt(event.start, 'F')} "
        f"({discord.utils.format_dt(event.start, 'R')})"
    )


def publish_deadline(week_id: str) -> datetime:
    """Sunday 16:00 UTC before the week, when the website publishes it."""
    monday = datetime.combine(
        week_start_of(week_id), datetime.min.time(), tzinfo=timezone.utc
    )
    return monday - timedelta(hours=8)


def _plain(text: str) -> str:
    """Text typed by staff on one line, without formatting."""
    return discord.utils.escape_markdown(" ".join(str(text).split()))


def _route(event: Event) -> str:
    return f"{event.dep_icao} → {event.arr_icao}"


def _aircraft(event: Event) -> str:
    text = ", ".join(
        _plain(name[:MAX_AIRCRAFT_NAME])
        for name in event.aircraft[:MAX_LISTED_AIRCRAFT]
    )
    more = len(event.aircraft) - MAX_LISTED_AIRCRAFT
    return f"{text} and {more} more" if more > 0 else text


def _event_list(events: Sequence[Event]) -> str:
    lines = [
        f"✈️ **{event_name(event)}** • {departure_text(event)}"
        for event in events[:MAX_LISTED_EVENTS]
    ]
    if len(events) > MAX_LISTED_EVENTS:
        lines.append(f"…and {len(events) - MAX_LISTED_EVENTS} more")
    return "\n".join(lines)


def _week_text(monday: date) -> str:
    sunday = monday + timedelta(days=6)
    first = "%d" if monday.month == sunday.month else "%d %b"
    return f"{monday.strftime(first)} – {sunday.strftime('%d %b %Y')}"
