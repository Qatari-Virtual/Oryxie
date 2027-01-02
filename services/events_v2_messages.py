"""The Discord messages of Events v2. `cogs/events_messenger.py` sends them."""

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Optional, Sequence

import discord

from database.events_v2_model import Event, EventLeader, ExtraRequest
from services.events.parser import HOSTING_NOTE
from services.events_v2_rules import Answer

COLOUR = 0x6A0C2C
WEBSITE = "Oryxspace"
MAX_LISTED_EVENTS = 8
MAX_LISTED_AIRCRAFT = 3
MAX_AIRCRAFT_NAME = 80
MAX_REQUEST = 1700  # leaves room for a role mention and the outcome
# Limits set by Discord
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
        pilot_id=payload["pilot_id"],
    )


# ==================== WEEKLY SCHEDULE ====================


def build_week_embed(
    week_id: str, events: Sequence[Event], thread_id: Optional[int]
) -> discord.Embed:
    monday = week_start_of(week_id)
    footer = "\n\nClaim an event on " + WEBSITE
    footer += f", and talk about it in <#{thread_id}>." if thread_id else "."
    footer += f"\n\n{HOSTING_NOTE}"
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


def leader_limit_text(event: Event) -> str:
    spots = (
        "1 spot is open"
        if event.open_spots == 1
        else f"{event.open_spots} spots are open"
    )
    return (
        f"**{event_name(event)}** can have {event.max_leaders} leaders now, and {spots}. "
        f"Claim it on {WEBSITE}."
    )


# ==================== EXTRA EVENTS ====================


def extra_request_text(request: ExtraRequest, event: Event) -> str:
    """What the CMO gets, with the buttons below it."""
    leader = leader_from_payload(request.payload["leader"])
    led_events = ", ".join(
        _plain(title[:MAX_EVENT_NAME])
        for title in request.payload["led_events"][:MAX_LISTED_EVENTS]
    )
    lines = [
        f"{leader_text(leader)} asks to lead one more event this week: "
        f"**{event_name(event)}** ({_route(event)}), {departure_text(event)}.",
        f"They already lead: {led_events}.",
    ]
    if request.payload["reason"]:
        lines.append(f"Reason: {_plain(request.payload['reason'])}")
    return "\n".join(lines)[:MAX_REQUEST]


def extra_outcome_text(answer: Dict[str, Any]) -> str:
    """How a request ended, for below the request."""
    kind = Answer(answer["answer"])
    if kind in (Answer.APPROVED, Answer.DENIED, Answer.WITHDRAWN):
        label = {
            Answer.APPROVED: "Approved",
            Answer.DENIED: "Declined",
            Answer.WITHDRAWN: "Request cancelled",
        }[kind]
        by = f" by <@{answer['answered_by']}>" if answer["answered_by"] else ""
        when = discord.utils.format_dt(datetime.fromisoformat(answer["answered_at"]), "F")
        return f"**{label}**{by} on {when}"
    return {
        Answer.FULL: "**Closed:** someone else took the last spot.",
        Answer.DEPARTED: "**Closed:** the event has departed.",
        Answer.REMOVED: "**Closed:** the event was removed from the schedule.",
        Answer.CLAIMED: "**Closed:** they claimed the event without needing approval.",
    }[kind]


def extra_answer_text(answer: Dict[str, Any], event: Event) -> Optional[str]:
    """The answer for the person who asked, or None if they don't need it."""
    name = f"**{event_name(event)}**"
    return {
        Answer.APPROVED: f"✅ Your request was approved. You now lead {name}.",
        Answer.DENIED: f"❌ Your request to lead {name} was declined.",
        Answer.FULL: (
            f"Someone else took the last spot of {name}, so your request is closed."
        ),
        Answer.REMOVED: (
            f"{name} was removed from the schedule, so your request is closed."
        ),
    }.get(Answer(answer["answer"]))


def time_updated_text(event: Event, event_url: Optional[str]) -> str:
    leaders = mention_leaders(event.leaders)
    if event.start is None:
        change = f"**{event_name(event)}** has no departure time anymore."
    else:
        change = f"**{event_name(event)}** now departs {departure_text(event)}."
    if event_url:
        change += (
            " I'm updating the Discord event. If you already announced it, please tell "
            f"everyone about the new time.\n{event_url}"
        )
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
        f"**{event_name(event)}** departs {departure_text(event)}. Please announce it now. "
        f"The text to copy is on {WEBSITE}: open the event and choose Announcement."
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


# ==================== DISCORD EVENT ====================


def discord_event_details(event: Event, flight_time: timedelta) -> Dict[str, Any]:
    """What the card in the Discord Events tab shows. Needs a departure time."""
    details = event.card_details
    lines = [
        f"**{label}:** {' '.join(value.split())}"
        for label, value in (
            ("Route", _route(event)),
            ("Aircraft", details.aircraft or ", ".join(event.aircraft)),
            ("Server", details.server),
        )
        if value.strip()
    ]
    return {
        "name": " ".join(event.title.split())[:MAX_EVENT_NAME],
        "description": "\n\n".join(filter(None, ("\n".join(lines), details.notes)))[
            :MAX_EVENT_DESCRIPTION
        ].strip(),
        "start_time": event.start,
        "end_time": event.end or event.start + flight_time,
        "location": _route(event),
    }


def event_link_text(event: Event, event_url: str) -> str:
    return (
        f"📅 The Discord event for **{event_name(event)}** is ready:\n{event_url}\n\n"
        "**Please announce your event.** I don't post the announcement for you. The text "
        f"to copy is on {WEBSITE} and has this link in it: open the event and choose "
        f"Announcement.\nDeparture: {departure_text(event)}\n\n"
        "You can also add or change details there, like the aircraft. They're shown in "
        "the description of the Discord event."
    )


def discord_event_cancelled_text(event: Event) -> str:
    return (
        f"I cancelled the Discord event of **{event_name(event)}**, because nobody leads "
        "it anymore. If someone claims it again, I'll create a new one."
    )


def discord_event_problem_text(
    event: Event, role_ids: Iterable[int], problem: str
) -> str:
    return (
        f"{mention_leaders(event.leaders)} {mention_roles(role_ids)} I can't make the "
        f"Discord event of **{event_name(event)}** yet. {problem}\n"
        "I'll try again every 15 minutes until departure."
    ).strip()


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
