import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.api.routes.ai_buyouts import _execute_sale, generate_ai_buyout_offers
from app.api.routes.players import list_player_for_transfer, remove_player_from_transfer_list
from app.api.routes.teams import add_player_to_team
from app.services.negotiation_service import NegotiationService
from app.services.match_engine import MatchEngine
from app.services.tournament_service import TournamentService
from app.services.transfer_service import (
    TransferService,
    ensure_transfers_unlocked,
    handle_ai_replacement,
    reconcile_ai_rosters,
    run_ai_transfer_window,
    transfer_lock_name,
)


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


def make_player(name, team_id, rating, role, overall_rating=1.0):
    return models.Player(
        player=name,
        team_id=team_id,
        Rating=rating,
        overall_rating=overall_rating,
        role=role,
    )


def test_ai_replacement_uses_free_agent_without_raiding_another_team(db):
    human_team = models.Team(name="Human", ranking=1, budget=1_000_000)
    ai_team = models.Team(name="AI Buyer", ranking=15, budget=500_000)
    seller = models.Team(name="AI Seller", ranking=30, budget=500_000)
    db.add_all([human_team, ai_team, seller])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=human_team.id, budget=1_000_000))

    lost_player = make_player("Lost Support", human_team.id, 85, "support igl")
    matching_player = make_player("Support Fit", seller.id, 70, "support")
    higher_rated_free_agent = make_player("Entry Free Agent", None, 85, "entry")
    incumbents = [
        make_player(f"AI Starter {index}", ai_team.id, 70 + index, "entry")
        for index in range(4)
    ]
    db.add_all([lost_player, matching_player, higher_rated_free_agent, *incumbents])
    db.commit()

    handle_ai_replacement(db, ai_team.id, lost_player.id)
    db.refresh(matching_player)
    db.refresh(higher_rated_free_agent)

    assert matching_player.team_id == seller.id
    assert higher_rated_free_agent.team_id == ai_team.id
    assert sum(player.team_id == ai_team.id for player in db.query(models.Player).all()) == 5


def test_ai_replacement_prefers_any_rifler_over_unrelated_awper(db):
    human_team = models.Team(name="Human", ranking=1, budget=1_000_000)
    ai_team = models.Team(name="AI Buyer", ranking=15, budget=500_000)
    db.add_all([human_team, ai_team])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=human_team.id, budget=1_000_000))

    lost_player = make_player("Lost Support", human_team.id, 70, "support")
    best_available = make_player("Best Available", None, 99, "awper")
    other_available = make_player("Other Available", None, 90, "entry")
    in_range_but_weaker = make_player("In Range", None, 65, "entry")
    db.add_all([lost_player, best_available, other_available, in_range_but_weaker])
    db.commit()

    handle_ai_replacement(db, ai_team.id, lost_player.id)
    db.refresh(other_available)

    assert other_available.team_id == ai_team.id
    assert best_available.team_id is None


def test_ai_buyout_replaces_lowest_player_in_incoming_role_and_caps_roster(db):
    human_team = models.Team(name="Human", ranking=1, budget=1_000_000)
    ai_team = models.Team(name="AI Buyer", ranking=15, budget=500_000)
    db.add_all([human_team, ai_team])
    db.flush()
    manager = models.Manager(name="Manager", team_id=human_team.id, budget=1_000_000)
    incoming_player = make_player("Incoming Support", human_team.id, 80, "support")
    ai_roster = [
        make_player("Weak Support", ai_team.id, 50, "support"),
        make_player("Strong Support", ai_team.id, 75, "support igl"),
        make_player("Entry", ai_team.id, 70, "entry"),
        make_player("AWPer", ai_team.id, 72, "awper"),
        make_player("Lurker", ai_team.id, 73, "lurker"),
    ]
    db.add_all([manager, incoming_player, *ai_roster])
    db.flush()
    offer = models.AIBuyoutOffer(
        player=incoming_player,
        ai_team=ai_team,
        current_offer=100_000,
        initial_offer=100_000,
        status="pending",
    )

    _execute_sale(db, offer, 100_000)
    db.flush()

    assert incoming_player.team_id == ai_team.id
    assert ai_roster[0].team_id is None
    assert sum(player.team_id == ai_team.id for player in db.query(models.Player).all()) == 5


def test_manager_can_list_and_withdraw_a_player_and_their_pending_offers(db):
    manager_team = models.Team(name="Manager Team", ranking=10)
    other_team = models.Team(name="Other Team", ranking=20)
    buyer = models.Team(name="Buyer", ranking=11)
    db.add_all([manager_team, other_team, buyer])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=manager_team.id, budget=1_000_000))
    listed_player = make_player("Listed Player", manager_team.id, 80, "support")
    other_player = make_player("Other Player", other_team.id, 80, "support")
    db.add_all([listed_player, other_player])
    db.commit()

    with pytest.raises(HTTPException) as exc_info:
        list_player_for_transfer(other_player.id, db)
    assert exc_info.value.status_code == 403

    list_player_for_transfer(listed_player.id, db)
    offer = models.AIBuyoutOffer(
        player=listed_player,
        ai_team=buyer,
        current_offer=listed_player.price,
        initial_offer=listed_player.price,
        status="pending",
    )
    db.add(offer)
    db.commit()

    remove_player_from_transfer_list(listed_player.id, db)

    assert listed_player.is_transfer_listed is False
    assert offer.status == "withdrawn"


def test_transfer_list_generates_role_and_rank_appropriate_competing_offers(db):
    manager_team = models.Team(name="Manager", ranking=20, budget=1_000_000)
    buyer_one = models.Team(name="Buyer One", ranking=12, budget=1_000_000)
    buyer_two = models.Team(name="Buyer Two", ranking=29, budget=1_000_000)
    outside_range = models.Team(name="Outside Range", ranking=31, budget=1_000_000)
    role_filled = models.Team(name="Role Filled", ranking=18, budget=1_000_000)
    db.add_all([manager_team, buyer_one, buyer_two, outside_range, role_filled])
    db.flush()

    listed_player = make_player("Listed Support", manager_team.id, 80, "support")
    listed_player.is_transfer_listed = True
    unlisted_player = make_player("Unlisted AWPer", manager_team.id, 99, "awper")
    buyer_one_roster = make_player("Buyer One Entry", buyer_one.id, 70, "entry")
    buyer_two_roster = make_player("Buyer Two Lurker", buyer_two.id, 70, "lurker")
    outside_roster = make_player("Outside Entry", outside_range.id, 70, "entry")
    covered_roster = make_player("Existing Support", role_filled.id, 70, "support")
    db.add_all([
        models.Manager(name="Manager", team_id=manager_team.id, budget=1_000_000),
        listed_player,
        unlisted_player,
        buyer_one_roster,
        buyer_two_roster,
        outside_roster,
        covered_roster,
        *[make_player(f"Covered Rifle {i}", role_filled.id, 75, "entry") for i in range(3)],
        make_player("Covered AWPer", role_filled.id, 80, "awper"),
    ])
    db.commit()

    result = generate_ai_buyout_offers(db)
    offers = db.query(models.AIBuyoutOffer).filter_by(status="pending").all()

    assert result["generated"] == 2
    assert {offer.player_id for offer in offers} == {listed_player.id}
    assert {offer.ai_team_id for offer in offers} == {buyer_one.id, buyer_two.id}
    assert all(offer.current_offer <= offer.ai_team.budget for offer in offers)
    assert generate_ai_buyout_offers(db)["generated"] == 0


@pytest.mark.parametrize("role", ["entry", "support", "lurker", "rifler", "support igl"])
def test_rifle_vacancy_accepts_any_rifle_position(db, role):
    human = models.Team(name="Human", ranking=8, budget=10_000_000)
    fut = models.Team(name="FUT", ranking=12, budget=10_000_000)
    db.add_all([human, fut])
    db.flush()
    target = make_player("Twistzz", human.id, 89, role)
    target.is_transfer_listed = True
    db.add_all([models.Manager(name="Manager", team_id=human.id), target,
                make_player("AWPer", fut.id, 86, "awper"),
                *[make_player(f"Rifler {i}", fut.id, 80 + i, "entry") for i in range(3)]])
    db.commit()
    assert generate_ai_buyout_offers(db)["generated"] == 1
    assert db.query(models.AIBuyoutOffer).one().player_id == target.id


def test_top15_teams_bid_for_star_upgrades_across_rank_gap_and_release_weakest_rifler(db):
    human = models.Team(name="Human", ranking=50, budget=20_000_000)
    falcons = models.Team(name="Falcons", ranking=3, budget=20_000_000)
    fut = models.Team(name="FUT", ranking=15, budget=20_000_000)
    outside = models.Team(name="Outside", ranking=16, budget=20_000_000)
    poorer = models.Team(name="Poor", ranking=5, budget=1)
    stronger = models.Team(name="Stronger", ranking=1, budget=20_000_000)
    db.add_all([human, falcons, fut, outside, poorer, stronger])
    db.flush()
    star = make_player("Twistzz", human.id, 92, "entry")
    star.is_transfer_listed = True
    karrigan = make_player("Karrigan", falcons.id, 77, "support igl")
    karrigan.is_igl = True
    karrigan.igl_score = 99
    star.igl_score = 80
    awper = make_player("Protected AWPer", falcons.id, 70, "awper")
    db.add_all([models.Manager(name="Manager", team_id=human.id, budget=100), star, karrigan, awper,
                *[make_player(f"Falcons Rifle {i}", falcons.id, 94 + i, "entry") for i in range(3)],
                *[make_player(f"Stronger Rifle {i}", stronger.id, 95, "support") for i in range(4)],
                make_player("Stronger AWP", stronger.id, 96, "awper")])
    db.commit()
    assert generate_ai_buyout_offers(db)["generated"] == 2
    offers = db.query(models.AIBuyoutOffer).all()
    assert {offer.ai_team_id for offer in offers} == {falcons.id, fut.id}
    assert generate_ai_buyout_offers(db)["generated"] == 0
    offer = next(offer for offer in offers if offer.ai_team_id == falcons.id)
    before_budget = falcons.budget
    _execute_sale(db, offer, offer.current_offer)
    db.commit()
    assert star.team_id == falcons.id
    assert karrigan.team_id is None
    assert awper.team_id == falcons.id
    assert len(db.query(models.Player).filter_by(team_id=falcons.id).all()) == 5
    assert any(player.is_igl for player in db.query(models.Player).filter_by(team_id=falcons.id))
    assert falcons.budget == before_budget - offer.current_offer
    assert next(other for other in offers if other.ai_team_id == fut.id).status == "collapsed"


def test_superstar_offers_respect_tournament_locks(db):
    human = models.Team(name="Human", ranking=50, budget=10_000_000)
    buyer = models.Team(name="Locked Top 15", ranking=2, budget=10_000_000)
    tournament = models.Tournament(name="Active", status="active")
    db.add_all([human, buyer, tournament])
    db.flush()
    star = make_player("Listed Star", human.id, 95, "support")
    star.is_transfer_listed = True
    db.add_all([models.Manager(name="Manager", team_id=human.id), star,
                models.TournamentParticipant(tournament_id=tournament.id, team_id=buyer.id, seed=1)])
    db.commit()
    assert generate_ai_buyout_offers(db)["generated"] == 0


def test_ranked_ai_team_replaces_transfer_loss_and_can_play_tournament(db):
    human_team = models.Team(name="Human", ranking=1, budget=1_000_000)
    stronger_team = models.Team(name="Stronger AI", ranking=2, budget=500_000)
    furia = models.Team(name="FURIA", ranking=6, budget=1_200_000)
    luminosity = models.Team(name="Luminosity", ranking=24, budget=879_595)
    db.add_all([human_team, stronger_team, furia, luminosity])
    db.flush()

    manager = models.Manager(name="Manager", team_id=human_team.id, budget=1_000_000)
    lost_player = make_player("AZUWU", furia.id, 82, "entry", overall_rating=1.02)
    protected_star = make_player("donk", luminosity.id, 94, "entry", overall_rating=1.38)
    replacement = make_player("Free Agent Entry", None, 85, "entry", overall_rating=1.0)
    remaining_roster = [
        make_player(f"FURIA Player {index}", furia.id, 80 - index, "entry", overall_rating=0.9)
        for index in range(4)
    ]
    for player in remaining_roster:
        player.is_active_roster = True
    lost_player.is_active_roster = True
    db.add_all([manager, lost_player, protected_star, replacement, *remaining_roster])
    db.commit()
    original_luminosity_budget = luminosity.budget

    TransferService(db).complete_transfer(
        lost_player,
        human_team.id,
        200_000,
        manager,
        furia,
    )
    db.commit()
    db.refresh(furia)

    furia_roster = db.query(models.Player).filter_by(team_id=furia.id).all()
    assert len(furia_roster) == 5
    assert replacement in furia_roster
    assert protected_star.team_id == luminosity.id
    assert luminosity.budget == original_luminosity_budget
    assert lost_player.team_id == human_team.id
    assert len(MatchEngine(db).get_active_roster(furia)) == 5


def test_elite_player_market_value_exceeds_weak_team_budget(db):
    luminosity = models.Team(name="Luminosity", ranking=24, budget=879_595)
    db.add(luminosity)
    db.flush()
    donk = models.Player(
        player="donk",
        team_id=luminosity.id,
        Rating=94,
        overall_rating=1.38,
        clutching=42,
        entrying=67,
        firepower=100,
        opening=96,
        sniping=0,
        trading=76,
        utility=32,
    )
    db.add(donk)
    db.flush()

    assert donk.price > 1_000_000
    assert donk.price > luminosity.budget


def test_roster_reconciliation_fills_existing_ai_vacancy_without_taking_manager_player(db):
    human_team = models.Team(name="Human", ranking=1, budget=1_000_000)
    furia = models.Team(name="FURIA", ranking=6, budget=300_000)
    db.add_all([human_team, furia])
    db.flush()

    manager = models.Manager(name="Manager", team_id=human_team.id, budget=1_000_000)
    manager_awper = make_player("Manager AWPer", human_team.id, 99, "awper")
    replacement_awper = make_player("Available AWPer", None, 85, "awper")
    furia_roster = [
        make_player("FURIA Entry", furia.id, 80, "entry"),
        make_player("FURIA Support", furia.id, 79, "support igl"),
        make_player("FURIA Lurker", furia.id, 78, "lurker"),
        make_player("FURIA Entry Two", furia.id, 77, "entry"),
    ]
    db.add_all([manager, manager_awper, replacement_awper, *furia_roster])
    db.commit()

    repaired = reconcile_ai_rosters(db)

    db.refresh(replacement_awper)
    assert repaired == 1
    assert replacement_awper.team_id == furia.id
    assert manager_awper.team_id == human_team.id
    assert len(db.query(models.Player).filter_by(team_id=furia.id).all()) == 5
    assert reconcile_ai_rosters(db) == 0


def test_reconciliation_prefers_free_agent_to_avoid_creating_another_vacancy(db):
    human_team = models.Team(name="Human", ranking=1, budget=1_000_000)
    ai_team = models.Team(name="AI Buyer", ranking=6, budget=1_000_000)
    other_ai_team = models.Team(name="Other AI", ranking=2, budget=1_000_000)
    db.add_all([human_team, ai_team, other_ai_team])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=human_team.id, budget=1_000_000))

    lost_player = make_player("Lost AWPer", human_team.id, 80, "awper")
    higher_rated_team_player = make_player("Team AWPer", other_ai_team.id, 99, "awper")
    free_agent = make_player("Free Agent", None, 70, "entry")
    incumbents = [
        make_player(f"AI Player {index}", ai_team.id, 70 + index, "entry")
        for index in range(4)
    ]
    other_team_roster = [
        higher_rated_team_player,
        *[
            make_player(f"Other AI Player {index}", other_ai_team.id, 70 + index, "entry")
            for index in range(4)
        ],
    ]
    db.add_all([lost_player, free_agent, *incumbents, *other_team_roster])
    db.commit()

    repaired = reconcile_ai_rosters(db)

    assert repaired == 1
    assert free_agent.team_id == ai_team.id
    assert higher_rated_team_player.team_id == other_ai_team.id


def test_midseason_window_signs_young_high_potential_prospect_to_lower_tier_team(db):
    manager_team = models.Team(name="Manager", ranking=1, budget=1_000_000)
    lower_tier = models.Team(name="Lower Tier", ranking=30, budget=2_000_000)
    db.add_all([manager_team, lower_tier])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=manager_team.id, budget=1_000_000))
    incumbents = [
        make_player(f"Lower Player {index}", lower_tier.id, 73 + index, "entry")
        for index in range(5)
    ]
    prospect = make_player("Young Prospect", None, 79, "entry")
    prospect.age = 18
    prospect.potential = 91
    prospect.is_active_roster = True
    db.add_all([*incumbents, prospect])
    db.commit()

    moved = run_ai_transfer_window(db, 2026)

    assert moved == 1
    assert prospect.team_id == lower_tier.id
    assert prospect.is_active_roster is False
    assert len(db.query(models.Player).filter_by(team_id=lower_tier.id).all()) == 5
    history = db.query(models.AITransferHistory).one()
    assert history.reason == "young prospect signing"


def test_elite_team_does_not_replace_star_with_low_rated_prospect_for_potential(db):
    manager_team = models.Team(name="Manager", ranking=20, budget=1_000_000)
    elite = models.Team(name="Elite", ranking=2, budget=5_000_000)
    db.add_all([manager_team, elite])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=manager_team.id, budget=1_000_000))
    elite_roster = [
        make_player(f"Elite Player {index}", elite.id, 75 if index == 0 else 88, "entry")
        for index in range(5)
    ]
    star = elite_roster[0]
    star.is_active_roster = True
    prospect = make_player("Low Rated Prospect", None, 78, "entry")
    prospect.age = 17
    prospect.potential = 99
    db.add_all([*elite_roster, prospect])
    db.commit()

    moved = run_ai_transfer_window(db, 2026)

    assert moved == 0
    assert prospect.team_id is None
    assert star.team_id == elite.id


def test_ai_trade_replaces_selling_team_player_with_role_matched_free_agent(db):
    manager_team = models.Team(name="Manager", ranking=1, budget=1_000_000)
    buyer = models.Team(name="Lower Tier Buyer", ranking=30, budget=5_000_000)
    seller = models.Team(name="AI Seller", ranking=20, budget=0)
    db.add_all([manager_team, buyer, seller])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=manager_team.id, budget=1_000_000))
    buyer_roster = [make_player(f"Buyer Player {index}", buyer.id, 70 + index, "entry") for index in range(5)]
    seller_roster = [make_player(f"Seller Player {index}", seller.id, 70 + index, "entry") for index in range(5)]
    incoming = make_player("Seller Star", seller.id, 92, "entry")
    seller_roster[0].team_id = None
    replacement = make_player("Seller Replacement", None, 82, "entry")
    db.add_all([*buyer_roster, *seller_roster, incoming, replacement])
    db.commit()

    moved = run_ai_transfer_window(db, 2026)

    assert moved == 1
    assert incoming.team_id == buyer.id
    assert replacement.team_id == seller.id
    assert len(db.query(models.Player).filter_by(team_id=buyer.id).all()) == 5
    assert len(db.query(models.Player).filter_by(team_id=seller.id).all()) == 5
    history = db.query(models.AITransferHistory).one()
    assert history.source_team_id == seller.id


def test_ai_teams_can_swap_role_matched_players_when_there_are_no_free_agents(db):
    manager_team = models.Team(name="Manager", ranking=1, budget=1_000_000)
    buyer = models.Team(name="Lower Tier Buyer", ranking=30, budget=1_000_000)
    seller = models.Team(name="AI Seller", ranking=20, budget=0)
    db.add_all([manager_team, buyer, seller])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=manager_team.id, budget=1_000_000))
    buyer_roster = [make_player(f"Buyer Player {index}", buyer.id, 77 + index, "entry") for index in range(5)]
    seller_roster = [make_player(f"Seller Player {index}", seller.id, 70 + index, "entry") for index in range(4)]
    incoming = make_player("Seller Star", seller.id, 87, "entry")
    db.add_all([*buyer_roster, *seller_roster, incoming])
    db.commit()

    moved = run_ai_transfer_window(db, 2026)

    assert moved == 1
    assert incoming.team_id == buyer.id
    assert len(db.query(models.Player).filter_by(team_id=buyer.id).all()) == 5
    assert len(db.query(models.Player).filter_by(team_id=seller.id).all()) == 5
    assert db.query(models.AITransferHistory).count() == 2


def test_midseason_window_is_idempotent_and_never_touches_manager_roster(db):
    manager_team = models.Team(name="Manager", ranking=20, budget=1_000_000)
    ai_team = models.Team(name="AI", ranking=30, budget=2_000_000)
    db.add_all([manager_team, ai_team])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=manager_team.id, budget=1_000_000))
    manager_roster = [make_player(f"Manager Player {index}", manager_team.id, 80, "entry") for index in range(5)]
    ai_roster = [make_player(f"AI Player {index}", ai_team.id, 73 + index, "entry") for index in range(5)]
    prospect = make_player("AI Prospect", None, 78, "entry")
    prospect.age = 19
    prospect.potential = 90
    db.add_all([*manager_roster, *ai_roster, prospect])
    db.commit()

    assert run_ai_transfer_window(db, 2026) == 1
    assert run_ai_transfer_window(db, 2026) == 0
    assert all(player.team_id == manager_team.id for player in manager_roster)
    assert db.query(models.AITransferHistory).count() == 1


def test_midseason_calendar_transition_runs_transfer_window_once(db, monkeypatch):
    team = models.Team(name="Calendar Team", ranking=1, budget=1_000_000)
    db.add(team)
    db.flush()
    manager = models.Manager(name="Manager", team_id=team.id, budget=1_000_000)
    event = models.Tournament(
        name="June Event", tier="S-Tier", prize_pool=100_000, year=2026, month=6,
        min_rank_required=1, format="Bo3", status="completed",
    )
    db.add_all([manager, event])
    db.flush()
    state = models.CalendarState(
        current_year=2026, current_month=6, manager_id=manager.id,
        active_tournament_id=event.id, tournament_start_pending=False,
    )
    db.add(state)
    db.commit()
    calls = []
    monkeypatch.setattr("app.services.tournament_service.run_ai_transfer_window", lambda session, year: calls.append(year) or 0)
    def complete_fixture_event(service, tournament_id):
        tournament = db.query(models.Tournament).filter_by(id=tournament_id).first()
        tournament.status = "completed"
        db.flush()
        return tournament
    monkeypatch.setattr(TournamentService, "initialize_tournament", complete_fixture_event)

    TournamentService(db).advance_calendar()

    assert calls == [2026]
    db.refresh(state)
    assert (state.current_year, state.current_month) == (2026, 7)


def test_playing_a_match_does_not_change_active_tournament_rosters(db):
    underfilled_team = models.Team(name="Underfilled", ranking=1, budget=500_000)
    full_team = models.Team(name="Full", ranking=2, budget=500_000)
    db.add_all([underfilled_team, full_team])
    db.flush()
    underfilled_players = [
        make_player(f"Underfilled Player {index}", underfilled_team.id, 70 + index, "entry")
        for index in range(4)
    ]
    full_players = [
        make_player(f"Full Player {index}", full_team.id, 70 + index, "entry")
        for index in range(5)
    ]
    free_agent = make_player("Emergency AWPer", None, 75, "awper")
    tournament = models.Tournament(name="Active Event", status="active")
    db.add(tournament)
    db.flush()
    db.add_all([
        models.TournamentParticipant(
            tournament_id=tournament.id,
            team_id=underfilled_team.id,
            seed=1,
        ),
        models.TournamentParticipant(
            tournament_id=tournament.id,
            team_id=full_team.id,
            seed=2,
        ),
    ])
    match = models.Match(
        tournament_id=tournament.id,
        team1_id=underfilled_team.id,
        team2_id=full_team.id,
        format="Bo1",
        status="scheduled",
    )
    db.add_all([*underfilled_players, *full_players, free_agent, match])
    db.commit()

    played_match = TournamentService(db).play_match(match.id)

    assert played_match.status == "completed"
    assert free_agent.team_id is None
    assert len([stat for stat in played_match.player_stats if stat.team_id == underfilled_team.id]) == 4


def test_tournament_participants_are_transfer_locked_until_event_completion(db):
    participant_team = models.Team(name="Tournament Team", ranking=1, budget=500_000)
    outside_team = models.Team(name="Outside Team", ranking=20, budget=500_000)
    tournament = models.Tournament(name="Active Event", status="active")
    db.add_all([participant_team, outside_team, tournament])
    db.flush()
    db.add(models.TournamentParticipant(
        tournament_id=tournament.id,
        team_id=participant_team.id,
        seed=1,
    ))
    db.commit()

    assert transfer_lock_name(db, participant_team.id) == tournament.name
    assert transfer_lock_name(db, outside_team.id) is None
    with pytest.raises(HTTPException, match="Transfers are locked") as exc_info:
        ensure_transfers_unlocked(db, participant_team.id, outside_team.id)
    assert exc_info.value.status_code == 409

    tournament.status = "completed"
    db.commit()
    assert transfer_lock_name(db, participant_team.id) is None


def test_negotiation_rejects_transfer_when_manager_team_is_in_active_event(db):
    manager_team = models.Team(name="Manager Team", ranking=1, budget=500_000)
    source_team = models.Team(name="Source Team", ranking=20, budget=500_000)
    tournament = models.Tournament(name="Active Event", status="active")
    db.add_all([manager_team, source_team, tournament])
    db.flush()
    manager = models.Manager(name="Manager", team_id=manager_team.id, budget=1_000_000)
    player = make_player("Target Player", source_team.id, 70, "entry")
    db.add_all([
        manager,
        player,
        models.TournamentParticipant(
            tournament_id=tournament.id,
            team_id=manager_team.id,
            seed=1,
        ),
    ])
    db.commit()

    with pytest.raises(HTTPException) as exc_info:
        NegotiationService(db).start_negotiation(
            models.Negotiation(
                player_id=player.id,
                offer_amount=100_000,
            ),
            manager,
        )
    assert exc_info.value.status_code == 409
    assert player.team_id == source_team.id


def test_direct_free_agent_signing_is_rejected_for_active_participant(db):
    manager_team = models.Team(name="Manager Team", ranking=1, budget=500_000)
    tournament = models.Tournament(name="Active Event", status="active")
    db.add_all([manager_team, tournament])
    db.flush()
    free_agent = make_player("Available Player", None, 80, "awper")
    db.add_all([
        free_agent,
        models.TournamentParticipant(
            tournament_id=tournament.id,
            team_id=manager_team.id,
            seed=1,
        ),
    ])
    db.commit()

    with pytest.raises(HTTPException) as exc_info:
        add_player_to_team(manager_team.id, free_agent.id, db)

    assert exc_info.value.status_code == 409
    assert free_agent.team_id is None


def test_ai_buyout_sale_is_rejected_when_either_team_is_locked(db):
    manager_team = models.Team(name="Manager Team", ranking=1, budget=500_000)
    ai_team = models.Team(name="AI Team", ranking=20, budget=500_000)
    tournament = models.Tournament(name="Active Event", status="active")
    db.add_all([manager_team, ai_team, tournament])
    db.flush()
    manager = models.Manager(name="Manager", team_id=manager_team.id, budget=100_000)
    player = make_player("Manager Player", manager_team.id, 70, "entry")
    offer = models.AIBuyoutOffer(
        player=player,
        ai_team=ai_team,
        current_offer=100_000,
        initial_offer=100_000,
        status="pending",
    )
    db.add_all([
        manager,
        player,
        offer,
        models.TournamentParticipant(
            tournament_id=tournament.id,
            team_id=ai_team.id,
            seed=1,
        ),
    ])
    db.commit()

    with pytest.raises(HTTPException) as exc_info:
        _execute_sale(db, offer, 100_000)
    assert exc_info.value.status_code == 409
    assert offer.status == "pending"
    assert player.team_id == manager_team.id


def test_roster_reconciliation_skips_active_tournament_participants(db):
    manager_team = models.Team(name="Manager Team", ranking=1, budget=500_000)
    tournament_team = models.Team(name="Tournament Team", ranking=2, budget=500_000)
    tournament = models.Tournament(name="Active Event", status="active")
    db.add_all([manager_team, tournament_team, tournament])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=manager_team.id, budget=500_000))
    roster = [
        make_player(f"Starter {index}", tournament_team.id, 70 + index, "entry")
        for index in range(4)
    ]
    free_agent = make_player("Available Player", None, 80, "awper")
    db.add_all([
        *roster,
        free_agent,
        models.TournamentParticipant(
            tournament_id=tournament.id,
            team_id=tournament_team.id,
            seed=1,
        ),
    ])
    db.commit()

    assert reconcile_ai_rosters(db) == 0
    assert free_agent.team_id is None
    assert len(db.query(models.Player).filter_by(team_id=tournament_team.id).all()) == 4


def test_ai_replacement_does_not_sign_from_an_active_tournament_team(db):
    manager_team = models.Team(name="Manager Team", ranking=1, budget=500_000)
    buying_team = models.Team(name="Buying Team", ranking=10, budget=500_000)
    tournament_team = models.Team(name="Tournament Team", ranking=2, budget=500_000)
    tournament = models.Tournament(name="Active Event", status="active")
    db.add_all([manager_team, buying_team, tournament_team, tournament])
    db.flush()
    db.add(models.Manager(name="Manager", team_id=manager_team.id, budget=500_000))
    lost_player = make_player("Lost Player", manager_team.id, 80, "support")
    protected_player = make_player("Protected Player", tournament_team.id, 85, "support")
    buying_roster = [
        make_player(f"Buyer Player {index}", buying_team.id, 70 + index, "entry")
        for index in range(4)
    ]
    db.add_all([
        lost_player,
        protected_player,
        *buying_roster,
        models.TournamentParticipant(
            tournament_id=tournament.id,
            team_id=tournament_team.id,
            seed=1,
        ),
    ])
    db.commit()

    handle_ai_replacement(db, buying_team.id, lost_player.id)

    assert protected_player.team_id == tournament_team.id
    assert len(db.query(models.Player).filter_by(team_id=buying_team.id).all()) == 4
