from sqlalchemy.orm import Session

from app import models
from app.domain.player_roles import playing_role
from app.rating import calculate_rating
from app.services.player_development_service import (
    apply_yearly_progression,
    calculate_yearly_player_potential,
)

__all__ = [
    "build_rating_row",
    "migrate_player_ratings",
    "migrate_role_ratings",
    "rating_for_role",
    "team_rank_context",
    "calculate_yearly_player_potential",
    "apply_yearly_progression",
]

RANK_SCALED_RATING_MIGRATION = "rank_scaled_player_ratings_v2"
ROLE_SCALED_RATING_MIGRATION = "role_scaled_player_ratings_v1"


def build_rating_row(
    player,
    role: str | None = None,
    overrides: dict[str, float] | None = None,
) -> dict:
    """Build the row consumed by ``calculate_rating`` for a player or a hypothetical role."""
    row = {
        "role": playing_role(player) if role is None else role,
        "is_igl": bool(player.is_igl),
        "Overall Rating": player.overall_rating,
        "CT Rating": player.ct_rating,
        "T Rating": player.t_rating,
        "Clutching": player.clutching,
        "Entrying": player.entrying,
        "Firepower": player.firepower,
        "Impact": player.impact,
        "Opening": player.opening,
        "Sniping": player.sniping,
        "Trading": player.trading,
        "Utility": player.utility,
    }
    for stat, value in (overrides or {}).items():
        row[stat.capitalize()] = value
    return row


def rating_for_role(player, role: str | None, team_rank, max_rank: int) -> int:
    """Projected overall rating for a player under a specific playing role."""
    return calculate_rating(build_rating_row(player, role), team_rank, max_rank=max_rank)


def team_rank_context(db: Session) -> tuple[dict[int, models.Team], int]:
    teams = db.query(models.Team).all()
    teams_by_id = {team.id: team for team in teams}
    max_rank = max(
        (team.ranking for team in teams if team.ranking is not None),
        default=16,
    )
    return teams_by_id, int(max_rank)


def migrate_player_ratings(db: Session) -> int:
    """Recalculate persisted player ratings once using current team rankings."""
    migration = (
        db.query(models.DataMigration)
        .filter_by(migration_key=RANK_SCALED_RATING_MIGRATION)
        .first()
    )
    if migration:
        return 0

    teams_by_id, max_rank = team_rank_context(db)
    players = db.query(models.Player).all()

    for player in players:
        team = teams_by_id.get(player.team_id)
        player.Rating = calculate_rating(
            build_rating_row(player),
            team.ranking if team else None,
            max_rank=max_rank,
        )

    db.add(models.DataMigration(migration_key=RANK_SCALED_RATING_MIGRATION))
    db.commit()
    return len(players)


def migrate_role_ratings(db: Session) -> int:
    """Repair ratings for players whose manager-assigned role predates role-aware ratings."""
    migration = (
        db.query(models.DataMigration)
        .filter_by(migration_key=ROLE_SCALED_RATING_MIGRATION)
        .first()
    )
    if migration:
        return 0

    teams_by_id, max_rank = team_rank_context(db)
    players = db.query(models.Player).all()
    updated = 0

    for player in players:
        if not player.selected_role and not player.is_igl:
            continue
        team = teams_by_id.get(player.team_id)
        ceiling = max(70, int(player.potential or 99))
        player.Rating = min(
            99,
            ceiling,
            rating_for_role(
                player,
                playing_role(player),
                team.ranking if team else None,
                max_rank,
            ),
        )
        updated += 1

    db.add(models.DataMigration(migration_key=ROLE_SCALED_RATING_MIGRATION))
    db.commit()
    return updated
