from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import models
from app.api.routes.players import get_player_role_options, train_owned_player, update_player_role
from app.api.schemas.player_schema import PlayerTrainingRequest
from app.api.schemas.team_schema import PlayerRoleUpdate
from app.database import Base
from app.services.player_rating_service import migrate_role_ratings, rating_for_role
from app.services.role_plan_service import RolePlanner


@pytest.fixture
def role_db() -> Iterator[Session]:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    db = session_factory()
    yield db
    db.close()
    engine.dispose()


def make_player(**overrides) -> models.Player:
    values = {
        "player": "Role Player",
        "age": 23,
        "Rating": 88,
        "potential": 92,
        "role": "entry",
        "overall_rating": 1.20,
        "entrying": 95.0,
        "opening": 90.0,
        "firepower": 85.0,
        "impact": 1.35,
        "clutching": 25.0,
        "sniping": 5.0,
        "trading": 20.0,
        "utility": 20.0,
    }
    values.update(overrides)
    return models.Player(**values)


def make_population() -> list[models.Player]:
    return [
        make_player(
            player=f"Peer {index}",
            role="support",
            entrying=45.0 + index,
            opening=40.0 + index,
            firepower=50.0 + index,
            impact=1.0 + index * 0.02,
            clutching=45.0 + index,
            sniping=5.0 + index,
            trading=55.0 + index,
            utility=65.0 + index,
        )
        for index in range(10)
    ]


def test_role_options_expose_fit_rating_and_training_gaps():
    entry = make_player()
    population = [entry, *make_population()]

    result = RolePlanner(population).options_for(entry, team_rank=5, max_rank=16)

    assert result["current_rating"] == 88
    assert {option["role"] for option in result["options"]} == {"awper", "support", "entry", "lurker"}
    assert result["recommended_role"] is not None

    entry_option = next(option for option in result["options"] if option["role"] == "entry")
    expected_entry = min(
        99,
        max(70, int(entry.potential or 99)),
        rating_for_role(entry, "entry", 5, 16),
    )
    assert entry_option["projected_rating"] == expected_entry
    assert entry_option["gaps"] == sorted(
        entry_option["gaps"], key=lambda gap: gap["priority"], reverse=True
    )
    assert all(gap["clicks"] >= 0 for gap in entry_option["gaps"])

    awper_option = next(option for option in result["options"] if option["role"] == "awper")
    assert awper_option["viable"] is False
    assert awper_option["fit"] == 0.0


def test_role_option_delta_uses_players_current_role_rating_as_baseline():
    entry = make_player(Rating=85)
    population = [entry, *make_population()]

    result = RolePlanner(population).options_for(entry, team_rank=5, max_rank=16)
    entry_option = next(option for option in result["options"] if option["role"] == "entry")

    assert entry_option["role_fit_delta"] == 0
    assert entry_option["rating_delta"] == entry_option["projected_rating"] - 85


def test_role_option_delta_uses_selected_role_rating_as_baseline():
    player = make_player(selected_role="Support", Rating=85)
    population = [player, *make_population()]

    result = RolePlanner(population).options_for(player, team_rank=5, max_rank=16)
    support_option = next(option for option in result["options"] if option["role"] == "support")

    assert support_option["role_fit_delta"] == 0
    assert support_option["rating_delta"] == support_option["projected_rating"] - 85


def test_entry_plan_only_targets_stats_that_affect_entry_ovr():
    entry = make_player()

    result = RolePlanner([entry, *make_population()]).options_for(entry, team_rank=5, max_rank=16)
    entry_option = next(option for option in result["options"] if option["role"] == "entry")

    assert {gap["stat"] for gap in entry_option["gaps"]} == {
        "entrying",
        "opening",
        "firepower",
        "impact",
    }


def test_entry_igl_plan_includes_utility_because_igl_weights_use_it():
    entry = make_player(is_igl=True)

    result = RolePlanner([entry, *make_population()]).options_for(entry, team_rank=5, max_rank=16)
    entry_option = next(option for option in result["options"] if option["role"] == "entry")

    assert {gap["stat"] for gap in entry_option["gaps"]} == {
        "entrying",
        "opening",
        "firepower",
        "impact",
        "utility",
    }


def test_role_projection_respects_potential():
    player = make_player(potential=80, Rating=75)

    result = RolePlanner([player, *make_population()]).options_for(player, team_rank=5, max_rank=16)
    entry_option = next(option for option in result["options"] if option["role"] == "entry")

    assert entry_option["capped_by_potential"] is True
    assert entry_option["projected_rating"] == 80
    assert entry_option["rating_delta"] == 5
    assert entry_option["trained_rating"] <= 80


def test_role_switch_can_lower_and_restore_rating(role_db: Session):
    team = models.Team(name="Role Team", ranking=5)
    role_db.add(team)
    role_db.flush()

    entry = make_player(team_id=team.id)
    role_db.add(entry)
    role_db.commit()

    entry_rating = rating_for_role(entry, "entry", 5, 16)
    entry.Rating = entry_rating
    role_db.commit()

    switched = update_player_role(entry.id, PlayerRoleUpdate(role="Support"), role_db)
    support_rating = rating_for_role(entry, "support", 5, 16)
    assert switched.selected_role == "Support"
    assert switched.Rating == support_rating
    assert switched.previous_rating == entry_rating
    assert switched.rating_delta == support_rating - entry_rating
    assert switched.rating_delta < 0

    restored = update_player_role(entry.id, PlayerRoleUpdate(role="Entry"), role_db)
    assert restored.Rating == entry_rating
    assert restored.rating_delta > 0


def test_role_switch_never_exceeds_potential(role_db: Session):
    team = models.Team(name="Capped Team", ranking=1)
    role_db.add(team)
    role_db.flush()

    player = make_player(team_id=team.id, Rating=90, potential=90)
    role_db.add(player)
    role_db.commit()

    result = update_player_role(player.id, PlayerRoleUpdate(role="Entry"), role_db)
    assert result.Rating <= 90


def test_role_switch_rejects_unknown_roles(role_db: Session):
    player = make_player()
    role_db.add(player)
    role_db.commit()

    with pytest.raises(Exception) as error:
        update_player_role(player.id, PlayerRoleUpdate(role="janitor"), role_db)
    assert getattr(error.value, "status_code", None) == 400


def test_training_response_reports_rating_and_role_delta(role_db: Session):
    team = models.Team(name="Training Team", ranking=5)
    role_db.add(team)
    role_db.flush()

    player = make_player(team_id=team.id, Rating=80, potential=99)
    manager = models.Manager(name="Manager", team_id=team.id)
    role_db.add_all([player, manager])
    role_db.flush()
    role_db.add(models.CalendarState(current_year=2026, current_month=4, manager_id=manager.id))
    role_db.commit()

    result = train_owned_player(player.id, PlayerTrainingRequest(stat="utility"), role_db)

    assert result.previous_rating == 80
    assert result.rating_delta == result.Rating - 80
    assert result.entrying == player.entrying
    assert result.utility > 20.0
    assert result.previous_role == "entry"


def test_role_options_route_returns_player_projection(role_db: Session):
    team = models.Team(name="Preview Team", ranking=7)
    role_db.add(team)
    role_db.flush()

    player = make_player(team_id=team.id)
    role_db.add(player)
    role_db.add_all(make_population())
    role_db.commit()

    result = get_player_role_options(player.id, role_db)
    assert result["player_id"] == player.id
    assert result["current_rating"] == 88
    assert len(result["options"]) == 4


def test_role_rating_migration_repairs_assigned_players_once(role_db: Session):
    team = models.Team(name="Legacy Team", ranking=5)
    role_db.add(team)
    role_db.flush()

    assigned = make_player(team_id=team.id, selected_role="Support", Rating=40)
    captain = make_player(team_id=team.id, selected_role=None, is_igl=True, Rating=40)
    untouched = make_player(team_id=team.id, selected_role=None, is_igl=False, Rating=40)
    role_db.add_all([assigned, captain, untouched])
    role_db.commit()

    assert migrate_role_ratings(role_db) == 2
    assert assigned.Rating == rating_for_role(assigned, "support", 5, 16)
    assert captain.Rating == rating_for_role(captain, "entry", 5, 16)
    assert untouched.Rating == 40

    assert migrate_role_ratings(role_db) == 0
