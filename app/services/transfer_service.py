from datetime import datetime
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import models
from app.domain.player_roles import playing_role

MAX_AI_ROSTER_SIZE = 5
ACTIVE_TOURNAMENT_STATUS = "active"
MAX_WINDOW_MOVES = 6
PROSPECT_MAX_AGE = 21
LOWER_TIER_RANK = 17
ELITE_TEAM_RANK = 10


@dataclass(frozen=True)
class PlannedAITransfer:
    player_id: int
    source_team_id: int | None
    target_team_id: int
    reason: str
    score: float
    replacement_player_id: int | None = None
    swap_player_id: int | None = None


def _effective_rating(player: models.Player) -> int:
    return int(player.Rating or round((player.overall_rating or 1.0) * 70))


def _prospect_score(player: models.Player) -> float:
    age = player.age if player.age is not None else 20
    potential = max(_effective_rating(player), int(player.potential or _effective_rating(player)))
    return (potential - _effective_rating(player)) * 0.45 + max(0, PROSPECT_MAX_AGE - age) * 1.5


def _candidate_role_fits(roster: list[models.Player], candidate: models.Player) -> bool:
    group = transfer_role_group(candidate)
    if group is None:
        return False
    return any(transfer_role_group(player) == group for player in roster)


def _choose_release_target(roster: list[models.Player], candidate: models.Player) -> models.Player | None:
    compatible = [player for player in roster if transfer_role_group(player) == transfer_role_group(candidate)]
    if not compatible:
        return None
    weakest = min(compatible, key=lambda player: (_effective_rating(player), player.id))
    # A prospect may fill a spare roster slot, but cannot displace a materially
    # stronger player merely because of age or potential.
    if _effective_rating(candidate) < _effective_rating(weakest) - 5:
        return None
    return weakest


def _score_ai_candidate(team: models.Team, candidate: models.Player, roster: list[models.Player]) -> tuple[float, str] | None:
    if not _candidate_role_fits(roster, candidate):
        return None
    release_target = _choose_release_target(roster, candidate)
    if len(roster) >= MAX_AI_ROSTER_SIZE and release_target is None:
        return None
    candidate_rating = _effective_rating(candidate)
    incumbent_rating = _effective_rating(release_target) if release_target else 0
    rating_delta = candidate_rating - incumbent_rating
    rank = team.ranking or 99
    prospect_bonus = _prospect_score(candidate) if rank > LOWER_TIER_RANK else _prospect_score(candidate) * 0.15

    # Elite teams need an immediate upgrade; youth alone cannot justify a
    # downgrade of an established starter.
    if rank <= ELITE_TEAM_RANK and release_target and rating_delta < 3:
        return None
    if release_target and rating_delta < 0 and rank <= LOWER_TIER_RANK:
        return None

    score = rating_delta * (1.4 if rank <= ELITE_TEAM_RANK else 1.0) + prospect_bonus
    if release_target is None:
        score += 8.0  # spare fifth slot / development signing
    reason = "young prospect signing" if candidate.age is not None and candidate.age <= PROSPECT_MAX_AGE and prospect_bonus >= 2 else "role upgrade"
    return score, reason


def _plan_ai_moves(db: Session, year: int, manager_team_id: int | None) -> list[PlannedAITransfer]:
    locked_team_ids = active_tournament_team_ids(db)
    teams = db.query(models.Team).filter(
        models.Team.id != manager_team_id if manager_team_id is not None else True
    ).order_by(models.Team.ranking.desc()).all()
    rosters = {
        team.id: db.query(models.Player).filter(models.Player.team_id == team.id).all()
        for team in teams
    }
    free_agents = db.query(models.Player).filter(models.Player.team_id.is_(None)).all()
    teams_by_id = {team.id: team for team in teams}
    rostered_candidates = [
        player
        for team in teams
        if team.id not in locked_team_ids
        for player in rosters[team.id]
    ]
    plans: list[PlannedAITransfer] = []
    used_player_ids: set[int] = set()
    used_team_ids: set[int] = set()

    # Lower-ranked teams get first access to prospects, and make fewer moves
    # when their finances are limited.
    teams.sort(key=lambda team: (-(team.ranking or 99), team.id))
    for team in teams:
        if team.id in locked_team_ids or team.id in used_team_ids:
            continue
        roster = rosters[team.id]
        if not roster:
            continue
        candidates = [
            player for player in [*free_agents, *rostered_candidates]
            if player.id not in used_player_ids
            and player.team_id != team.id
            and player.team_id != manager_team_id
            and (player.team_id is None or player.team_id not in used_team_ids)
        ]
        candidates.sort(
            key=lambda player: (
                _effective_rating(player) + (_prospect_score(player) if (team.ranking or 99) > LOWER_TIER_RANK else 0),
                -player.id,
            ),
            reverse=True,
        )
        options = []
        for candidate in candidates:
            scored = _score_ai_candidate(team, candidate, roster)
            if scored is not None:
                score, reason = scored
                replacement = None
                swap_player = None
                source_team = teams_by_id.get(candidate.team_id) if candidate.team_id is not None else None
                buying_outgoing = _choose_release_target(roster, candidate) if len(roster) >= MAX_AI_ROSTER_SIZE else None
                transfer_fee = (
                    max(0, candidate.price - buying_outgoing.price)
                    if source_team and buying_outgoing
                    else candidate.price
                )
                if transfer_fee > (team.budget or 0):
                    continue
                if source_team:
                    if source_team.id in locked_team_ids or source_team.id in used_team_ids:
                        continue
                    sale_fee = candidate.price
                    replacement_options = [
                        player for player in free_agents
                        if player.id not in used_player_ids
                        and player.id != candidate.id
                        and transfer_role_group(player) == transfer_role_group(candidate)
                        and _effective_rating(player) >= _effective_rating(candidate) - 10
                        and player.price <= (source_team.budget or 0) + sale_fee
                    ]
                    if replacement_options:
                        replacement = max(
                            replacement_options,
                            key=lambda player: (_effective_rating(player), _prospect_score(player), -player.id),
                        )
                    else:
                        # With no free agents, a one-for-one role-matched swap
                        # lets both AI teams keep a full five-player roster.
                        possible_swap = _choose_release_target(roster, candidate)
                        if (
                            possible_swap is None
                            or transfer_role_group(possible_swap) != transfer_role_group(candidate)
                            or _effective_rating(possible_swap) < _effective_rating(candidate) - 10
                        ):
                            continue
                        swap_player = possible_swap
                    reason = "AI team upgrade"
                options.append((score, candidate, reason, replacement, swap_player))
        if not options:
            continue
        score, candidate, reason, replacement, swap_player = max(
            options,
            key=lambda option: (option[0], _effective_rating(option[1]), -option[1].id),
        )
        if score < 8:
            continue
        plans.append(PlannedAITransfer(
            candidate.id, candidate.team_id, team.id, reason, score,
            replacement.id if replacement else None,
            swap_player.id if swap_player else None,
        ))
        used_player_ids.add(candidate.id)
        used_team_ids.add(team.id)
        if candidate.team_id is not None:
            used_team_ids.add(candidate.team_id)
            if replacement:
                used_player_ids.add(replacement.id)
            if swap_player:
                used_player_ids.add(swap_player.id)
        if len(plans) >= MAX_WINDOW_MOVES:
            break
    return plans


def _apply_ai_move(db: Session, plan: PlannedAITransfer, year: int) -> bool:
    player = db.query(models.Player).filter(models.Player.id == plan.player_id).first()
    team = db.query(models.Team).filter(models.Team.id == plan.target_team_id).first()
    if not player or not team or player.team_id != plan.source_team_id:
        return False
    source_team = db.query(models.Team).filter(models.Team.id == plan.source_team_id).first() if plan.source_team_id else None
    if transfer_lock_name(db, team.id, source_team.id if source_team else None):
        return False
    roster = db.query(models.Player).filter(models.Player.team_id == team.id).all()
    release_target = _choose_release_target(roster, player) if len(roster) >= MAX_AI_ROSTER_SIZE else None
    if len(roster) >= MAX_AI_ROSTER_SIZE and release_target is None:
        return False
    swap_player = None
    transfer_fee = player.price
    if release_target:
        transfer_fee = max(0, player.price - release_target.price) if source_team else player.price
    if transfer_fee > (team.budget or 0):
        return False
    replacement = None
    if source_team:
        source_roster = db.query(models.Player).filter(models.Player.team_id == source_team.id).all()
        if len(source_roster) < MAX_AI_ROSTER_SIZE:
            return False
        if plan.replacement_player_id:
            replacement = db.query(models.Player).filter(models.Player.id == plan.replacement_player_id).first()
            if (
                replacement is None
                or replacement.team_id is not None
                or transfer_role_group(replacement) != transfer_role_group(player)
                or _effective_rating(replacement) < _effective_rating(player) - 10
                or replacement.price > (source_team.budget or 0) + player.price
            ):
                return False
        else:
            swap_player = db.query(models.Player).filter(models.Player.id == plan.swap_player_id).first()
            if (
                swap_player is None
                or swap_player.team_id != team.id
                or release_target is None
                or release_target.id != swap_player.id
                or transfer_role_group(swap_player) != transfer_role_group(player)
                or _effective_rating(swap_player) < _effective_rating(player) - 10
            ):
                return False
    if release_target:
        was_igl = release_target.is_igl
        release_target.team_id = None
        release_target.is_active_roster = False
        release_target.is_igl = False
        if was_igl and not any(member.is_igl for member in roster if member.id != release_target.id) and not player.is_igl:
            captain = max([member for member in roster if member.id != release_target.id] + [player], key=lambda member: (member.igl_score or 0, _effective_rating(member)))
            captain.is_igl = True
    team.budget -= transfer_fee
    if source_team and replacement:
        source_team.budget += player.price - replacement.price
        replacement.team_id = source_team.id
        replacement.is_active_roster = False
        replacement.is_transfer_listed = False
        if player.is_igl and not any(member.is_igl for member in source_roster if member.id != player.id):
            replacement.is_igl = True
    elif source_team and swap_player:
        swap_player.team_id = source_team.id
        swap_player.is_active_roster = False
        swap_player.is_transfer_listed = False
        source_team.budget += transfer_fee
        if player.is_igl and not any(member.is_igl for member in source_roster if member.id != player.id):
            swap_player.is_igl = True
    player.team_id = team.id
    player.is_active_roster = False
    player.is_transfer_listed = False
    db.add(models.AITransferHistory(
        year=year,
        player_id=player.id,
        source_team_id=source_team.id if source_team else None,
        target_team_id=team.id,
        reason=plan.reason,
    ))
    if swap_player:
        db.add(models.AITransferHistory(
            year=year,
            player_id=swap_player.id,
            source_team_id=team.id,
            target_team_id=source_team.id,
            reason="AI squad swap",
        ))
    return True


def run_ai_transfer_window(db: Session, year: int) -> int:
    """Run one bounded AI prospect/upgrades market for a season."""
    if db.query(models.AITransferWindow).filter_by(year=year).first():
        return 0
    manager = db.query(models.Manager).first()
    plans = _plan_ai_moves(db, year, manager.team_id if manager else None)
    moved = sum(1 for plan in plans if _apply_ai_move(db, plan, year))
    db.add(models.AITransferWindow(year=year))
    db.commit()
    return moved


def active_tournament_team_ids(db: Session) -> set[int]:
    return {
        team_id
        for (team_id,) in (
            db.query(models.TournamentParticipant.team_id)
            .join(
                models.Tournament,
                models.Tournament.id == models.TournamentParticipant.tournament_id,
            )
            .filter(models.Tournament.status == ACTIVE_TOURNAMENT_STATUS)
            .distinct()
            .all()
        )
    }


def transfer_lock_name(db: Session, *team_ids: int | None) -> str | None:
    relevant_team_ids = {team_id for team_id in team_ids if team_id is not None}
    if not relevant_team_ids:
        return None

    locked_tournament = (
        db.query(models.Tournament.name)
        .join(
            models.TournamentParticipant,
            models.TournamentParticipant.tournament_id == models.Tournament.id,
        )
        .filter(
            models.Tournament.status == ACTIVE_TOURNAMENT_STATUS,
            models.TournamentParticipant.team_id.in_(relevant_team_ids),
        )
        .order_by(models.Tournament.year.desc(), models.Tournament.month.desc())
        .first()
    )
    return locked_tournament[0] if locked_tournament else None


def ensure_transfers_unlocked(db: Session, *team_ids: int | None) -> None:
    event_name = transfer_lock_name(db, *team_ids)
    if event_name:
        raise HTTPException(
            status_code=409,
            detail=f"Transfers are locked for teams participating in {event_name}.",
        )


def withdraw_pending_buyout_offers(db: Session, player_id: int) -> None:
    pending_offers = db.query(models.AIBuyoutOffer).filter(
        models.AIBuyoutOffer.player_id == player_id,
        models.AIBuyoutOffer.status == "pending",
    ).all()
    for offer in pending_offers:
        offer.status = "withdrawn"
        offer.updated_at = datetime.utcnow()


def _normalize_role(role: str | None) -> str | None:
    if not role:
        return None
    lowered = role.lower()
    for position in ("awper", "entry", "support", "lurker"):
        if position in lowered:
            return position
    return None


def _player_role(player: models.Player) -> str | None:
    role = playing_role(player)
    return _normalize_role(role) or ("rifler" if "rifl" in role or player.is_igl or "igl" in (player.role or "").lower() else None)


def transfer_role_group(player: models.Player) -> str | None:
    """Rifle positions are interchangeable in the transfer market; AWP is separate."""
    role = _player_role(player)
    if role == "awper":
        return "awper"
    return "rifler" if role in ("entry", "support", "lurker", "rifler") else None


def ai_upgrade_target(roster: list[models.Player], incoming: models.Player) -> models.Player | None:
    group = transfer_role_group(incoming)
    compatible = [player for player in roster if group and transfer_role_group(player) == group]
    return min(compatible, key=lambda player: (player.Rating or 0, player.id)) if compatible else None


def _release_ai_roster_slot(db: Session, team: models.Team, incoming_player: models.Player) -> None:
    roster = db.query(models.Player).filter(models.Player.team_id == team.id).all()
    while len(roster) >= MAX_AI_ROSTER_SIZE:
        released = ai_upgrade_target(roster, incoming_player) or min(roster, key=lambda player: (player.Rating or 0, player.id))
        was_igl = released.is_igl
        released.team_id = None
        released.is_active_roster = False
        released.is_igl = False
        roster.remove(released)
        if was_igl and not any(player.is_igl for player in roster) and not incoming_player.is_igl:
            captain = max([*roster, incoming_player], key=lambda player: (player.igl_score or 0, player.Rating or 0))
            captain.is_igl = True


def add_player_to_ai_roster(db: Session, team: models.Team, player: models.Player) -> None:
    _release_ai_roster_slot(db, team, player)
    player.team_id = team.id
    player.is_active_roster = False
    player.is_transfer_listed = False
    db.flush()


def reconcile_ai_rosters(db: Session) -> int:
    """Fill under-strength AI rosters when the career loads."""
    manager = db.query(models.Manager).first()
    manager_team_id = manager.team_id if manager else None
    teams_query = db.query(models.Team)
    if manager_team_id is not None:
        teams_query = teams_query.filter(models.Team.id != manager_team_id)
    teams = teams_query.order_by(models.Team.ranking.asc()).all()
    repaired = 0

    for team in teams:
        if transfer_lock_name(db, team.id):
            continue

        while True:
            roster = db.query(models.Player).filter(models.Player.team_id == team.id).all()
            if len(roster) >= MAX_AI_ROSTER_SIZE:
                break

            occupied_roles = {_player_role(player) for player in roster}
            preferred_role = next(
                (role for role in ("awper", "entry", "support", "lurker") if role not in occupied_roles),
                None,
            )
            candidate = _find_candidate(
                db,
                team,
                None,
                manager_team_id,
                preferred_role=preferred_role,
                prefer_free_agents=True,
            )
            if candidate is None:
                break

            transfer_fee = candidate.price
            add_player_to_ai_roster(db, team, candidate)
            team.budget -= transfer_fee
            repaired += 1

    db.commit()
    return repaired


class TransferService:
    def __init__(self, db: Session):
        self.db = db

    def complete_transfer(
        self,
        player: models.Player,
        target_team_id: int,
        offer_amount: int,
        manager: models.Manager,
        source_team: models.Team,
    ) -> None:
        ensure_transfers_unlocked(self.db, source_team.id, target_team_id)
        player.team_id = target_team_id
        player.is_active_roster = False
        player.is_transfer_listed = False
        withdraw_pending_buyout_offers(self.db, player.id)
        source_team.budget += offer_amount
        manager.budget -= offer_amount
        self.db.flush()
        handle_ai_replacement(self.db, source_team.id, player.id)


def handle_ai_replacement(
    db: Session,
    team_id: int,
    lost_player_id: int,
) -> None:
    """Replace a lost AI player with a role-compatible free agent, without poaching."""
    team = db.query(models.Team).filter(models.Team.id == team_id).first()
    lost_player = db.query(models.Player).filter(models.Player.id == lost_player_id).first()
    if not team or not lost_player:
        return
    if transfer_lock_name(db, team.id):
        return

    manager = db.query(models.Manager).first()
    manager_team_id = manager.team_id if manager else None
    candidate = _find_candidate(
        db,
        team,
        lost_player,
        manager_team_id,
        preferred_role=_player_role(lost_player),
        prefer_free_agents=True,
    )
    if candidate is None:
        return

    transfer_fee = candidate.price
    add_player_to_ai_roster(db, team, candidate)
    team.budget -= transfer_fee
    

def _find_candidate(
    db: Session,
    buying_team: models.Team,
    lost_player: models.Player | None,
    manager_team_id: int | None,
    excluded_team_ids: frozenset[int] = frozenset(),
    preferred_role: str | None = None,
    prefer_free_agents: bool = False,
) -> models.Player | None:
    locked_team_ids = active_tournament_team_ids(db)
    available_query = db.query(models.Player).filter(
        (models.Player.team_id.is_(None)) | (models.Player.team_id != buying_team.id),
    )
    if locked_team_ids:
        available_query = available_query.filter(
            (models.Player.team_id.is_(None))
            | (~models.Player.team_id.in_(locked_team_ids))
        )
    if lost_player is not None:
        available_query = available_query.filter(models.Player.id != lost_player.id)
    if manager_team_id is not None:
        available_query = available_query.filter(
            (models.Player.team_id.is_(None)) | (models.Player.team_id != manager_team_id)
        )
    candidates = [
        player for player in available_query.all()
        if player.team_id is None or player.team_id not in excluded_team_ids
    ]

    affordable = [
        player for player in candidates
        if player.price <= (buying_team.budget or 0)
    ]
    if not affordable:
        return None
    if prefer_free_agents:
        free_agents = [player for player in affordable if player.team_id is None]
        if not free_agents:
            return None
        affordable = free_agents

    lost_role = preferred_role
    if lost_role is None and lost_player is not None:
        lost_role = _player_role(lost_player)
    role_fits = [
        player for player in affordable
        if lost_role and (
            _player_role(player) == lost_role
            or (lost_role in ("entry", "support", "lurker", "rifler") and transfer_role_group(player) == "rifler")
        )
    ]
    if role_fits:
        return max(role_fits, key=lambda player: (player.team_id is None, player.Rating or 0))

    return max(
        affordable,
        key=lambda player: (
            player.team_id is None,
            player.Rating or 0,
        ),
    )
