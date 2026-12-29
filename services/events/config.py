import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

CMO_ROLE_ID = 1576380018970337310
MARKETING_MANAGER_ROLE_ID = 1502335189194506291
# In the staff server and in the main server
EXECUTIVE_ROLE_IDS = (1124056294920298559, 1090751678564810913)
ACTIVITY_CHECK_CHANNEL_ID = 1576379580313378906
ACTIVITY_CHECK_GUILD_ID = 1124054603739185333


def _configured_id(name: str, default: int = 0) -> int:
    value = os.getenv(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a Discord snowflake ID.") from exc


def _column_index(name: str) -> int:
    value = os.getenv(f"EVENTS_COLUMN_{name.upper()}", "").strip().upper()
    if not value:
        return -1
    if not value.isalpha():
        raise ValueError(f"EVENTS_COLUMN_{name.upper()} must be a column letter.")
    index = 0
    for character in value:
        index = index * 26 + ord(character) - ord("A") + 1
    return index - 1


def _embed_colour() -> int:
    value = os.getenv("EVENTS_EMBED_COLOUR", "6A0C2C").strip().lstrip("#")
    try:
        colour = int(value, 16)
    except ValueError as exc:
        raise ValueError("EVENTS_EMBED_COLOUR must be a six-digit hex colour.") from exc
    if colour < 0 or colour > 0xFFFFFF:
        raise ValueError("EVENTS_EMBED_COLOUR must be a six-digit hex colour.")
    return colour


@dataclass(frozen=True)
class EventsConfig:
    sheet_id: str
    service_account_file: str
    announcement_channel_id: int
    coordinator_role_id: int
    leader_role_id: int
    staff_role_id: int
    executive_role_id: int
    manager_role_id: int
    column_map: dict[str, int]
    embed_colour: int
    activity_check_channel_id: int = 0
    activity_check_guild_id: int = 0
    cmo_role_id: int = CMO_ROLE_ID
    marketing_manager_role_id: int = MARKETING_MANAGER_ROLE_ID

    @property
    def manager_role_ids(self) -> frozenset[int]:
        """Roles that can manage events: Manager and Executive, in either server."""
        return frozenset(
            {self.manager_role_id, self.executive_role_id, *EXECUTIVE_ROLE_IDS} - {0}
        )

    @property
    def cancel_any_claim_role_ids(self) -> frozenset[int]:
        """Roles that can cancel someone else's claim."""
        return self.manager_role_ids | ({self.cmo_role_id} - {0})

    @property
    def extra_event_role_ids(self) -> frozenset[int]:
        """Roles that can ask the CMO to lead more events in a week than the limit."""
        return frozenset({self.coordinator_role_id, self.leader_role_id} - {0})

    def validate(self) -> None:
        missing = [
            name
            for name, value in (
                ("EVENTS_GOOGLE_SHEET_ID", self.sheet_id),
                (
                    "EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE",
                    self.service_account_file,
                ),
                (
                    "EVENT_ANNOUNCEMENT_CHANNEL_ID",
                    self.announcement_channel_id,
                ),
                ("EVENT_COORDINATOR_ROLE_ID", self.coordinator_role_id),
                ("EVENT_STAFF_ROLE_ID", self.staff_role_id),
                (
                    "EVENT_ACTIVITY_CHECK_CHANNEL_ID",
                    self.activity_check_channel_id,
                ),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                "Missing required Events configuration setting(s): "
                + ", ".join(missing)
            )

    @classmethod
    def from_env(cls) -> "EventsConfig":
        return cls(
            sheet_id=os.getenv(
                "EVENTS_GOOGLE_SHEET_ID",
                "",
            ).strip(),
            service_account_file=os.getenv(
                "EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE", ""
            ).strip(),
            announcement_channel_id=_configured_id("EVENT_ANNOUNCEMENT_CHANNEL_ID"),
            coordinator_role_id=_configured_id("EVENT_COORDINATOR_ROLE_ID"),
            leader_role_id=_configured_id("EVENT_LEADER_ROLE_ID"),
            staff_role_id=_configured_id("EVENT_STAFF_ROLE_ID"),
            executive_role_id=_configured_id("EVENT_EXECUTIVE_ROLE_ID"),
            manager_role_id=_configured_id("EVENT_MANAGER_ROLE_ID"),
            column_map={
                field: _column_index(field)
                for field in (
                    "date",
                    "name",
                    "route",
                    "aircraft",
                    "lead",
                    "time",
                    "description",
                )
            },
            embed_colour=_embed_colour(),
            activity_check_channel_id=_configured_id(
                "EVENT_ACTIVITY_CHECK_CHANNEL_ID",
                ACTIVITY_CHECK_CHANNEL_ID,
            ),
            activity_check_guild_id=_configured_id(
                "EVENT_ACTIVITY_CHECK_GUILD_ID",
                ACTIVITY_CHECK_GUILD_ID,
            ),
            cmo_role_id=CMO_ROLE_ID,
            marketing_manager_role_id=MARKETING_MANAGER_ROLE_ID,
        )
