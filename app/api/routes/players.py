from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List

from app import models
from app.api.schemas.player_schema import (
    PlayerCreate,
    PlayerResponse,
    PlayerRoleOptionsResponse,
    PlayerRoleUpdateResponse,
    PlayerTrainingRequest,
    PlayerTrainingResponse,
    UserTeamYearlyPlayerRatingResponse,
)
from app.api.schemas.team_schema import PlayerRoleUpdate
from app.database import get_db
from app.domain.player_roles import base_role, playing_role
from app.services.player_development_service import train_player, train_player_form
from app.services.player_rating_service import rating_for_role, team_rank_context
from app.services.role_plan_service import RolePlanner
from app.services.transfer_service import (
    ensure_transfers_unlocked,
    withdraw_pending_buyout_offers,
)

router = APIRouter()

SUPPORTED_ROLES = {"entry", "support", "awper", "lurker"}


def _get_player(player_id: int, db: Session) -> models.Player:
    player = db.query(models.Player).filter(models.Player.id == player_id).first()
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")
    return player


def _team_for_player(player: models.Player, teams_by_id: dict[int, models.Team]):
    return teams_by_id.get(player.team_id)


def _player_payload(player: models.Player, response_type, **values):
    payload = PlayerResponse.model_validate(player).model_dump()
    payload.update(values)
    return response_type(**payload)


@router.post("/players", response_model=PlayerResponse)
def create_player(player: PlayerCreate, db: Session = Depends(get_db)):
    payload = player.model_dump()
    overall_rating = payload.get("overall_rating")
    if overall_rating is None:
        overall_rating = 0.0

    payload.pop("overall_rating", None)
    payload.pop("team_id", None)
    payload["potential"] = max(payload["Rating"], payload.get("potential") or payload["Rating"])

    db_player = models.Player(**payload, overall_rating=overall_rating)
    db.add(db_player)
    db.commit()
    db.refresh(db_player)
    return db_player


@router.get("/players", response_model=List[PlayerResponse])
def get_players(db: Session = Depends(get_db)):
    return db.query(models.Player).all()


@router.get("/players/{player_id}/role-options", response_model=PlayerRoleOptionsResponse)
def get_player_role_options(player_id: int, db: Session = Depends(get_db)):
    player = _get_player(player_id, db)
    teams_by_id, max_rank = team_rank_context(db)
    team = _team_for_player(player, teams_by_id)
    planner = RolePlanner(db.query(models.Player).all())
    return planner.options_for(player, team.ranking if team else None, max_rank)


@router.patch("/players/{player_id}/role", response_model=PlayerRoleUpdateResponse)
def update_player_role(player_id: int, role_update: PlayerRoleUpdate, db: Session = Depends(get_db)):
    player = _get_player(player_id, db)
    fields = role_update.model_fields_set
    previous_role = playing_role(player) or None
    previous_rating = int(player.Rating or 70)

    new_role = role_update.role
    legacy_igl = "role" in fields and (new_role or "").lower() == "igl"

    if "role" in fields and not legacy_igl:
        normalized = (new_role or "").strip()
        if normalized and normalized.lower() not in SUPPORTED_ROLES:
            raise HTTPException(status_code=400, detail="Unsupported playing role")
        player.selected_role = normalized or None

    # A captain appointment never consumes the player's playing-role slot.
    affected_players = [player]
    appointment = role_update.is_igl if "is_igl" in fields else True if legacy_igl else None
    if appointment is not None:
        player.is_igl = appointment
        if appointment and player.team_id:
            for teammate in db.query(models.Player).filter(
                models.Player.team_id == player.team_id,
                models.Player.id != player.id,
            ).all():
                teammate.is_igl = False
                teammate.role = base_role(teammate.role)
                teammate.selected_role = base_role(teammate.selected_role)
                affected_players.append(teammate)

    player.role = base_role(player.role)
    player.selected_role = base_role(player.selected_role)

    # Role changes are allowed to lower OVR: the role weights now define the rating.
    if "role" in fields or "is_igl" in fields:
        teams_by_id, max_rank = team_rank_context(db)
        team = _team_for_player(player, teams_by_id)
        for affected in affected_players:
            ceiling = max(70, int(affected.potential or 99))
            affected.Rating = min(
                99,
                ceiling,
                rating_for_role(
                    affected,
                    playing_role(affected),
                    team.ranking if team else None,
                    max_rank,
                ),
            )

    db.commit()
    db.refresh(player)

    return _player_payload(
        player,
        PlayerRoleUpdateResponse,
        previous_role=previous_role,
        previous_rating=previous_rating,
        rating_delta=int(player.Rating or 70) - previous_rating,
    )


@router.get(
    "/players/development/yearly-ratings",
    response_model=List[UserTeamYearlyPlayerRatingResponse],
)
def get_user_team_yearly_ratings(db: Session = Depends(get_db)):
    manager = db.query(models.Manager).first()
    if not manager or not manager.team_id:
        raise HTTPException(status_code=409, detail="Start a career and select a team to view yearly ratings")

    return (
        db.query(models.UserTeamYearlyPlayerRating)
        .order_by(
            models.UserTeamYearlyPlayerRating.year.desc(),
            models.UserTeamYearlyPlayerRating.rating.desc(),
            models.UserTeamYearlyPlayerRating.player_name.asc(),
        )
        .all()
    )


@router.post("/players/{player_id}/transfer-list", response_model=PlayerResponse)
def list_player_for_transfer(player_id: int, db: Session = Depends(get_db)):
    player = db.query(models.Player).filter(models.Player.id == player_id).first()
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")

    manager = db.query(models.Manager).first()
    if not manager or not manager.team_id:
        raise HTTPException(status_code=409, detail="Start a career and select a team before listing players")
    if player.team_id != manager.team_id:
        raise HTTPException(status_code=403, detail="You can only list players on your team")

    ensure_transfers_unlocked(db, manager.team_id)
    player.is_transfer_listed = True
    db.commit()
    db.refresh(player)
    return player


@router.delete("/players/{player_id}/transfer-list", response_model=PlayerResponse)
def remove_player_from_transfer_list(player_id: int, db: Session = Depends(get_db)):
    player = db.query(models.Player).filter(models.Player.id == player_id).first()
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")

    manager = db.query(models.Manager).first()
    if not manager or not manager.team_id:
        raise HTTPException(status_code=409, detail="Start a career and select a team before managing transfer listings")
    if player.team_id != manager.team_id:
        raise HTTPException(status_code=403, detail="You can only manage listings for players on your team")

    player.is_transfer_listed = False
    withdraw_pending_buyout_offers(db, player.id)

    db.commit()
    db.refresh(player)
    return player


@router.post("/players/{player_id}/train", response_model=PlayerTrainingResponse)
def train_owned_player(
    player_id: int,
    request: PlayerTrainingRequest,
    db: Session = Depends(get_db),
):
    player = _get_player(player_id, db)

    manager = db.query(models.Manager).first()
    if not manager or not manager.team_id:
        raise HTTPException(status_code=409, detail="Start a career and select a team before training players")
    if player.team_id != manager.team_id:
        raise HTTPException(status_code=403, detail="You can only train players on your team")

    previous_role = playing_role(player) or None
    previous_rating = int(player.Rating or 70)

    teams_by_id, max_rank = team_rank_context(db)
    team = _team_for_player(player, teams_by_id)
    team_rank = int(team.ranking) if team and team.ranking is not None else None
    calendar_state = db.query(models.CalendarState).first()
    if not calendar_state:
        calendar_state = models.CalendarState(
            current_year=2026,
            current_month=1,
            manager_id=manager.id,
        )
        db.add(calendar_state)
        db.flush()
    try:
        train_player(
            player=player,
            stat=request.stat,
            team_rank=team_rank,
            max_rank=max_rank,
            year=calendar_state.current_year,
            month=calendar_state.current_month,
            role_population=db.query(models.Player).all(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    db.commit()
    db.refresh(player)

    new_role = playing_role(player) or None
    return _player_payload(
        player,
        PlayerTrainingResponse,
        previous_role=previous_role,
        new_role=new_role,
        role_changed=new_role != previous_role,
        previous_rating=previous_rating,
        rating_delta=int(player.Rating or 70) - previous_rating,
    )


@router.post("/players/form-train-squad", response_model=List[PlayerResponse])
def train_squad_form(db: Session = Depends(get_db)):
    manager = db.query(models.Manager).first()
    if not manager or not manager.team_id:
        raise HTTPException(status_code=409, detail="Start a career and select a team before training players")

    players = db.query(models.Player).filter(models.Player.team_id == manager.team_id).all()
    for player in players:
        train_player_form(player)
    db.commit()
    return players


@router.post("/players/{player_id}/form-train", response_model=PlayerResponse)
def train_owned_player_form(player_id: int, db: Session = Depends(get_db)):
    player = db.query(models.Player).filter(models.Player.id == player_id).first()
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")

    manager = db.query(models.Manager).first()
    if not manager or not manager.team_id:
        raise HTTPException(status_code=409, detail="Start a career and select a team before training players")
    if player.team_id != manager.team_id:
        raise HTTPException(status_code=403, detail="You can only train players on your team")

    try:
        train_player_form(player)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    db.commit()
    db.refresh(player)
    return player
