"""The alliance roster policy: per-team merit spots, rotation tiers, sub lists, no-show penalties.

Each team is 12 merit (R4/R5 + top power + top last-week VS) + 18 rotation (three priority tiers from last
week's snapshot). The first rotation members join the 20-strong main roster; the rest of the rotation is the
sub list. A team with at most 20 sign-ups puts everyone on the main roster. Members who signed up for both
teams are placed first, to balance power between the teams.
"""

LEADER_RANKS = {"R4", "R5"}
MAIN_SPOTS = 20       # of the team's spots, the main roster (merit + the first rotation members)
MERIT_SPOTS = 12      # leaders + top power + top VS; exempt from rotation
ROTATION_SPOTS = 18   # everyone else; the rotation beyond the main roster is the sub list
POWER_MERIT = 6       # merit spots for the top power
VS_MERIT = 6          # merit spots for the top last-week VS
LOW_TRAFFIC = 20      # sign-ups at or below this -> everyone is on the main roster


def tier(m: dict, history: dict) -> tuple[int, int]:
    """(tier, previous VS) for the rotation pool: 1 = signed up last week but wasn't selected, 2 = didn't
    sign up, 3 = was on a team list last week (main or sub) or a no-show penalty. Tie-break: previous VS."""
    h = history.get(m["name"])
    vs = h["vs_score"] if h else 0
    on_list = (h or {}).get("played", "") in ("main", "sub") or (m.get("last_role") or "") in ("main", "sub")
    if not h:
        return (3, vs) if on_list else (2, 0)
    if h["mark"] == "no_show" or on_list:
        return 3, vs
    if h["choices"]:
        return 1, vs
    return 2, vs


def _key(m: dict, history: dict):
    """Order within a rotation pool: priority tier, then previous VS, then name."""
    t, vs = tier(m, history)
    return (t, -vs, m["name"].lower())


def _power_key(m: dict):
    return (-(m["power"] or 0), m["name"].lower())


def _vs_key(m: dict):
    return (-(m["vs_score"] or 0), m["name"].lower())


def _merit(pool: list[dict], history: dict) -> list[dict]:
    """The merit list (at most MERIT_SPOTS): leaders first, then the top power and top VS among the rest.

    VS spots pass down past the power picks; with leaders aboard the 6/6 split shrinks to fit the 12 total.
    A leader who no-showed last week loses the merit privilege and rotates with everyone else.
    """
    leaders = sorted((m for m in pool if m["rank"] in LEADER_RANKS
                      and history.get(m["name"], {}).get("mark") != "no_show"), key=_power_key)
    rest = sorted((m for m in pool if m["rank"] not in LEADER_RANKS), key=_power_key)
    power_picks = rest[:POWER_MERIT]
    chosen = {id(m) for m in power_picks}
    vs_picks = sorted((m for m in rest if id(m) not in chosen), key=_vs_key)[
        :max(0, MERIT_SPOTS - len(leaders) - len(power_picks))]
    return (leaders + power_picks + vs_picks)[:MERIT_SPOTS]


def assign(members: list[dict], slots: list[str], history: dict | None = None):
    """Allocate `members` into `slots` under the roster policy.

    Returns ({team: {"main": [...], "sub": [...]}}, unassigned). Main members carry "spot": 'merit'|'rotation';
    unassigned members carry "reason".
    """
    history = history or {}
    active, unassigned = [], []
    for m in members:
        h = history.get(m["name"])
        if h and h["mark"] == "no_show" and m["rank"] not in LEADER_RANKS:
            unassigned.append({**m, "reason": "suspended one week for a no-show"})
        elif not set(m["choices"]) & set(slots):
            unassigned.append({**m, "reason": "not signed up for a slot"})
        else:
            active.append(m)

    def valid_of(m: dict) -> list[str]:
        return [c for c in m["choices"] if c in slots]

    exclusive = {s: [m for m in active if valid_of(m) == [s]] for s in slots}
    both = [m for m in active if len(slots) > 1 and set(valid_of(m)) == set(slots)]
    teams = {s: {"main": [], "sub": []} for s in slots}

    def load(s: str) -> tuple[int, int]:
        """(anticipated sign-ups, anticipated power) of a team: what is known so far plus its own sign-ups."""
        pool = exclusive[s] + [b for b in both if any(x.get("name") == b["name"] for x in teams[s]["main"])]
        return len(pool), sum(m["power"] or 0 for m in pool)

    # Place the Both sign-ups first - one team each - to balance the load ("remaining spots fill with Both").
    for m in sorted(both, key=lambda x: (*_key(x, history), *(_power_key(x)))):
        placed = {x["name"] for t in teams.values() for x in t["main"]}
        merit_teams = []
        for s in slots:
            pool = exclusive[s] + [b for b in both if b["name"] not in placed and b["name"] != m["name"]]
            pool.append(m)
            if any(x["name"] == m["name"] for x in _merit(pool, history)):
                merit_teams.append(s)
        options = merit_teams or slots
        target = min(options, key=load)
        teams[target]["main"].append(m)
    both_team = {b["name"]: next(s for s in slots
                                 if any(x["name"] == b["name"] for x in teams[s]["main"]))
                 for b in both}

    for s in slots:
        pool = exclusive[s] + [b for b in both if both_team[b["name"]] == s]
        if len(pool) <= LOW_TRAFFIC:  # everyone who signed up is on the main roster
            merit_ids = {id(m) for m in _merit(pool, history)}
            teams[s]["main"] = sorted(
                [{**m, "spot": "merit" if id(m) in merit_ids else "rotation"} for m in pool],
                key=lambda m: (m["rank"] not in LEADER_RANKS, *_key(m, history)))
            teams[s]["sub"] = []
            continue
        merit = _merit(pool, history)
        merit_ids = {id(m) for m in merit}
        teams[s]["main"] = [{**m, "spot": "merit"} for m in merit]
        for m in sorted((m for m in pool if id(m) not in merit_ids), key=lambda m: _key(m, history)):
            if len(teams[s]["main"]) >= MAIN_SPOTS:
                break
            teams[s]["main"].append({**m, "spot": "rotation"})
        main_names = {m["name"] for m in teams[s]["main"]}
        # the subs are the rest of the rotation spots, in the same tier order
        sub_cap = max(0, ROTATION_SPOTS - (len(teams[s]["main"]) - len(merit)))
        teams[s]["sub"] = [{**m, "spot": "rotation"} for m in sorted(
            (m for m in pool if m["name"] not in main_names), key=lambda m: _key(m, history))][:sub_cap]

    chosen = {m["name"] for t in teams.values() for m in [*t["main"], *t["sub"]]}
    for m in active:
        if m["name"] not in chosen:
            unassigned.append({**m, "reason": "all chosen slots full"})
    return teams, unassigned
