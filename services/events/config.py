import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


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


def _configured_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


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
    owner_user_id: int
    marketing_manager_user_id: int
    column_map: dict[str, int]
    embed_colour: int
    activity_check_channel_id: int = 0
    activity_check_role_one_id: int = 0
    activity_check_role_two_id: int = 0
    activity_check_guild_id: int = 0
    activity_check_test_mode: bool = False
    activity_check_test_coordinator_id: int = 0
    activity_check_test_reset_token: str = ""
    activity_check_test_clock_offset_seconds: int = 0
    claim_notification_user_one_id: int = 0
    claim_notification_user_two_id: int = 0

    @classmethod
    def from_env(cls) -> "EventsConfig":
        test_clock_offset = int(
            os.getenv("EVENT_ACTIVITY_CHECK_TEST_CLOCK_OFFSET_SECONDS", "0")
        )
        if test_clock_offset < 0:
            raise ValueError(
                "EVENT_ACTIVITY_CHECK_TEST_CLOCK_OFFSET_SECONDS cannot be negative."
            )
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
            owner_user_id=_configured_id("EVENT_OWNER_USER_ID"),
            marketing_manager_user_id=_configured_id(
                "EVENT_MARKETING_MANAGER_USER_ID"
            ),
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
                "EVENT_ACTIVITY_CHECK_CHANNEL_ID"
            ),
            activity_check_role_one_id=_configured_id(
                "EVENT_ACTIVITY_CHECK_NOTIFY_ROLE_ONE_ID"
            ),
            activity_check_role_two_id=_configured_id(
                "EVENT_ACTIVITY_CHECK_NOTIFY_ROLE_TWO_ID"
            ),
            activity_check_guild_id=_configured_id(
                "EVENT_ACTIVITY_CHECK_GUILD_ID",
                _configured_id("GUILD_ID"),
            ),
            activity_check_test_mode=_configured_bool(
                "EVENT_ACTIVITY_CHECK_TEST_MODE"
            ),
            activity_check_test_coordinator_id=_configured_id(
                "EVENT_ACTIVITY_CHECK_TEST_COORDINATOR_ID"
            ),
            activity_check_test_reset_token=os.getenv(
                "EVENT_ACTIVITY_CHECK_TEST_RESET_TOKEN", ""
            ).strip(),
            activity_check_test_clock_offset_seconds=test_clock_offset,
            claim_notification_user_one_id=_configured_id(
                "EVENT_CLAIM_NOTIFICATION_USER_ONE_ID"
            ),
            claim_notification_user_two_id=_configured_id(
                "EVENT_CLAIM_NOTIFICATION_USER_TWO_ID"
            ),
        )
