"""The messages of the Event Coordinator activity checks."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence

import discord

from services.events.parser import event_departure_datetime

GOLD = 0xD4AF37
MAX_LISTED_EVENTS = 8
MAX_DESCRIPTION = 4000  # Discord allows 4,096 characters.

REPLY_RECEIVED = "✅ Thanks! Your reason was passed on to the Events team."
REPLY_TOO_LATE = (
    "Your reason is saved, but the 7 days to answer are over. Please contact the CMO "
    "directly."
)


@dataclass(frozen=True)
class CoordinatorWeek:
    """What a Coordinator did in the week of a report."""

    member_id: int
    hosted: int
    had_opportunity: bool
    # How many weeks in a row, this one included, went the same way
    streak: int


def week_text(week_start: date) -> str:
    week_end = week_start + timedelta(days=6)
    first = "%d" if week_start.month == week_end.month else "%d %b"
    return f"{week_start.strftime(first)} – {week_end.strftime('%d %b %Y')}"


def count_streak(hosted: int, earlier_weeks: Iterable[Dict]) -> int:
    """Weeks in a row with an event, or without one. `earlier_weeks` is newest first.

    Weeks in which they couldn't claim anything don't count and don't end a streak.
    """
    streak = 1
    for week in earlier_weeks:
        if not week["active_claim_count"] and not week["had_opportunity"]:
            continue
        if bool(week["active_claim_count"]) != bool(hosted):
            break
        streak += 1
    return streak


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _event_date(event: Dict) -> date:
    value = event["event_date"]
    return value.date() if isinstance(value, datetime) else value


def _event_list(events: Sequence[Dict]) -> str:
    lines = []
    for event in events[:MAX_LISTED_EVENTS]:
        event_date = _event_date(event)
        departure = event_departure_datetime(event_date, event["event_time"] or "")
        when = (
            discord.utils.format_dt(departure, "f")
            if departure
            else event_date.strftime("%a %d %b")
        )
        lines.append(f"✈️ **{event['event_name'][:80]}** • {when}")
    if len(events) > MAX_LISTED_EVENTS:
        lines.append(f"…and {len(events) - MAX_LISTED_EVENTS} more")
    return "\n".join(lines)


def build_check_embed(
    name: Optional[str], week_start: date, open_events: Sequence[Dict]
) -> discord.Embed:
    """Monday's message for a Coordinator who didn't host an event."""
    embed = discord.Embed(
        title="📋 Your Weekly Event Check",
        description=(
            f"Hey{f' {name}' if name else ''}! You didn't host an event last week "
            f"(**{week_text(week_start)}**).\n\n"
            "Event Coordinators host at least **1 event per week**. You can claim up "
            "to **2** by yourself, or more if the CMO approves it."
        ),
        color=GOLD,
    )
    embed.add_field(
        name="💬 Was there a reason?",
        value=(
            "Press **Send My Reason**, or just answer here. You have **7 days**."
        ),
        inline=False,
    )
    if open_events:
        embed.add_field(
            name="🎯 Still free this week",
            value=f"{_event_list(open_events)}\nTake one with `/claim_event`.",
            inline=False,
        )
    embed.set_footer(text="Qatari Virtual Events Team")
    return embed


def build_reminder_embed(
    name: Optional[str], open_events: Sequence[Dict]
) -> discord.Embed:
    """Thursday's friendly reminder."""
    embed = discord.Embed(
        title="👋 There's Still an Event for You",
        description=(
            f"Hey{f' {name}' if name else ''}! You don't have an event yet this week, "
            "and these are still free:\n\n"
            f"{_event_list(open_events)}\n\n"
            "Take one with `/claim_event`."
        ),
        color=GOLD,
    )
    embed.set_footer(text="Just a reminder, you don't have to answer.")
    return embed


def report_marker(week_id: str) -> str:
    return f"Weekly report {week_id}"


def build_report_embed(
    week_id: str,
    week_start: date,
    coordinators: Iterable[CoordinatorWeek],
    event_count: int,
    events_without_host: Sequence[Dict],
) -> discord.Embed:
    """Monday's overview for staff."""
    rows = sorted(coordinators, key=lambda row: (-row.hosted, -row.streak))
    active_count = sum(row.hosted > 0 for row in rows)
    text = "\n".join(_report_line(row) for row in rows)
    if len(text) > MAX_DESCRIPTION:
        text = text[:MAX_DESCRIPTION].rpartition("\n")[0] + "\n…"
    everyone_active = active_count == len(rows)
    embed = discord.Embed(
        title=f"📊 Event Coordinator Report • {week_text(week_start)}",
        description=text,
        color=discord.Color.green() if everyone_active else GOLD,
    )
    embed.add_field(
        name="Coordinators",
        value=f"{active_count} of {len(rows)} hosted an event"
        + (" 🎉" if everyone_active else ""),
    )
    embed.add_field(name="Events", value=_count(event_count, "event"))
    if events_without_host:
        names: List[str] = [
            event["event_name"][:80]
            for event in events_without_host[:MAX_LISTED_EVENTS]
        ]
        if len(events_without_host) > MAX_LISTED_EVENTS:
            names.append(f"and {len(events_without_host) - MAX_LISTED_EVENTS} more")
        embed.add_field(name="Without a host", value="\n".join(names), inline=False)
    embed.set_footer(text=report_marker(week_id))
    return embed


def _report_line(row: CoordinatorWeek) -> str:
    member = f"<@{row.member_id}>"
    if row.hosted:
        line = f"✅ {member} hosted **{_count(row.hosted, 'event')}**"
        return f"{line} • 🔥 {row.streak} weeks in a row" if row.streak > 1 else line
    if not row.had_opportunity:
        return f"➖ {member} had no free event to claim"
    line = f"⚠️ {member} hosted no event"
    return f"{line} • {row.streak} weeks in a row" if row.streak > 1 else line
