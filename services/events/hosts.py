from dataclasses import dataclass
from typing import Dict, Tuple

from services.events.parser import join_leads


@dataclass(frozen=True)
class EventHosts:
    """The active claims of one event, and how many hosts it can have."""

    claims: Tuple[Dict, ...] = ()
    limit: int = 1

    @property
    def member_ids(self) -> Tuple[int, ...]:
        return tuple(int(claim["claimed_by"]) for claim in self.claims)

    @property
    def mentions(self) -> str:
        return join_leads(f"<@{member_id}>" for member_id in self.member_ids)

    @property
    def open_spots(self) -> int:
        return max(0, self.limit - len(self.claims))

    @property
    def spots_text(self) -> str:
        noun = "host" if self.limit == 1 else "hosts"
        return f"{len(self.claims)} of {self.limit} {noun}"
