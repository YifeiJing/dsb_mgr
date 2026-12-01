from dataclasses import dataclass, field

LEADER_RANKS = {"R4", "R5"}
ATTENDANCE_LABELS = {2: "attended/unassigned", 0: "no-show"}


def attendance_score(last_slot: str, points: int) -> int:
    """2 = scored last week, 2 = wasn't assigned (neutral), 0 = assigned but scored nothing."""
    if points > 0:
        return 2
    return 0 if last_slot else 2


@dataclass
class Member:
    name: str
    rank: str = "R1"
    power: int = 0
    attendance: int = 0
    choices: list[str] = field(default_factory=list)

    @property
    def is_leader(self) -> bool:
        return self.rank.upper() in LEADER_RANKS


def priority_key(m: Member, mode: str = "attendance"):
    """Sort key: leaders first, then attendance/power in the configured order."""
    lead = 0 if m.is_leader else 1
    if mode == "power":
        return (lead, -m.power, -m.attendance, m.name.lower())
    return (lead, -m.attendance, -m.power, m.name.lower())


def assign(members: list[Member], slots: list[str], capacity: int = 30, mode: str = "attendance"):
    """Greedy assignment in priority order; each member gets their first choice with room.

    Returns (slot -> [Member], [(Member, reason)]).
    """
    result: dict[str, list[Member]] = {s: [] for s in slots}
    unassigned: list[tuple[Member, str]] = []
    for m in sorted(members, key=lambda x: priority_key(x, mode)):
        valid = [c for c in m.choices if c in result]
        if not valid:
            unassigned.append((m, "no valid slot choice"))
            continue
        for c in valid:
            if len(result[c]) < capacity:
                result[c].append(m)
                break
        else:
            unassigned.append((m, "all chosen slots full"))
    return result, unassigned
