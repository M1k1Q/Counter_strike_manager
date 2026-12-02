from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List, Dict, Any

from app import models
from app.api.schemas.player_schema import PlayerRoleOptionsResponse
from app.api.schemas.team_schema import CandidateSummaryResponse, RoleCountResponse, AutoIGLResponse, TeamRosterUpdate, PlayerResponse
from app.database import get_db
from app.services.player_rating_service import team_rank_context
from app.services.roster_service import RosterService
from app.services.role_plan_service import RolePlanner

router = APIRouter()


@router.get("/teams/{team_id}/roster/analyze", response_model=RoleCountResponse)
def analyze_team_roster(team_id: int, db: Session = Depends(get_db)):
    team = db.query(models.Team).filter(models.Team.id == team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")

    return RosterService(db).analyze(team)


@router.post("/teams/{team_id}/roster/auto_igl", response_model=AutoIGLResponse)
def auto_select_igl(team_id: int, db: Session = Depends(get_db)):
    team = db.query(models.Team).filter(models.Team.id == team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")

    best_igl = RosterService(db).select_igl(team)
    if not best_igl:
        raise HTTPException(status_code=400, detail="Team has no players to select as IGL")

    return {"message": f"Player {best_igl.player} selected as IGL", "player_id": best_igl.id, "igl_score": best_igl.igl_score}


@router.get("/teams/{team_id}/roster/candidates", response_model=List[CandidateSummaryResponse])
def get_igl_candidates(team_id: int, db: Session = Depends(get_db)):
    team = db.query(models.Team).filter(models.Team.id == team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")

    players = team.players
    if not players:
        return []

    max_score = float("-inf")
    best_igl = None
    for player in players:
        score = player.igl_score or 0.0
        if score > max_score:
            max_score = score
            best_igl = player

    candidates = []
    for player in players:
        candidates.append({
            "player_name": player.player,
            "role": player.role or "unknown",
            "igl_score": player.igl_score or 0.0,
            "confidence": player.confidence or 0.0,
            "is_best_igl": (player == best_igl),
        })

    candidates.sort(key=lambda item: item["igl_score"], reverse=True)
    return candidates


@router.put("/teams/{team_id}/roster", response_model=list[PlayerResponse])
def update_active_roster(team_id: int, roster_update: TeamRosterUpdate, db: Session = Depends(get_db)):
    team = db.query(models.Team).filter(models.Team.id == team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")

    active_ids = roster_update.active_player_ids
    if len(active_ids) != 5:
        raise HTTPException(status_code=400, detail=f"A formation must have exactly 5 active players. Got {len(active_ids)}.")

    team_player_ids = {player.id for player in team.players}
    invalid_ids = [player_id for player_id in active_ids if player_id not in team_player_ids]
    if invalid_ids:
        raise HTTPException(status_code=400, detail=f"Player IDs {invalid_ids} do not belong to this team.")

    for player in team.players:
        player.is_active_roster = player.id in set(active_ids)

    db.commit()
    db.refresh(team)
    return team.players


@router.get("/teams/{team_id}/role-options", response_model=list[PlayerRoleOptionsResponse])
def get_team_role_options(team_id: int, db: Session = Depends(get_db)):
    team = db.query(models.Team).filter(models.Team.id == team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")

    _, max_rank = team_rank_context(db)
    planner = RolePlanner(db.query(models.Player).all())
    return [
        planner.options_for(player, team.ranking, max_rank)
        for player in team.players
    ]
