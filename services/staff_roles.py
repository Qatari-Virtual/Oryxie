"""Staff access based on the role order in `assets/rank.json`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import FrozenSet

RANK_PATH = Path(__file__).resolve().parent.parent / "assets" / "rank.json"


def roles_at_or_above(minimum_role: str, path: Path = RANK_PATH) -> FrozenSet[str]:
    """Return casefolded names of a role and every role ranked above it.

    Raises ValueError if the role is not in the file, so a typo in the settings
    never gives access to the wrong people.
    """
    with path.open("r", encoding="utf-8") as rank_file:
        ranks = [name.casefold() for name in json.load(rank_file)["priority"]]
    return frozenset(ranks[: ranks.index(minimum_role.casefold()) + 1])
