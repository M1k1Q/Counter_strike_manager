import math
from dataclasses import dataclass

import pandas as pd

from app.domain.player_roles import base_role
from app.classifier import (
    FEATURE_COLS,
    RAW_VALUE_FEATURES,
    ROLE_ARCHETYPES,
    ROLE_FEATURE_DIRECTIONS,
    _parse_numeric,
    _percentile_rank,
    role_distances,
    role_similarities,
)
from app.rating import ROLE_WEIGHTS, calculate_rating
from app.services.player_rating_service import build_rating_row, rating_for_role

STAT_LABELS = {
    "firepower": "Firepower",
    "entrying": "Entrying",
    "opening": "Opening",
    "clutching": "Clutching",
    "sniping": "Sniping",
    "trading": "Trading",
    "utility": "Utility",
    "impact": "Impact",
}


def _number(value, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(number) else number


@dataclass
class RoleGap:
    stat: str
    label: str
    current: float
    current_percentile: float
    target_percentile: float
    target_value: float
    gap: float
    clicks: int
    weight: float
    priority: float


class RolePlanner:
    """Builds per-role fit, projected ratings and training plans from one population frame."""

    def __init__(self, population):
        self.population = list(population)
        frame = pd.DataFrame([
            {feature: getattr(player, feature.lower()) for feature in FEATURE_COLS}
            for player in self.population
        ])
        self.parsed = _parse_numeric(frame)
        self.percentiles = _percentile_rank(self.parsed)
        self._index: dict[object, int] = {}
        for index, player in enumerate(self.population):
            self._index[id(player)] = index
            if getattr(player, "id", None) is not None:
                self._index[player.id] = index

    def _index_of(self, player) -> int:
        index = self._index.get(id(player))
        if index is None:
            index = self._index.get(getattr(player, "id", None))
        if index is None:
            raise ValueError("Player is not in the planning population")
        return index

    def _target_value(self, stat: str, target_pct: float) -> float:
        if stat in RAW_VALUE_FEATURES:
            return float(target_pct)
        column = self.parsed[stat].dropna()
        if column.empty:
            return float(target_pct)
        return float(column.quantile(target_pct / 100.0))

    @staticmethod
    def _rating_weights(role: str, is_igl: bool) -> dict[str, float]:
        """Only stats in this table can move the player's OVR for the role."""
        key = f"{role} igl" if is_igl else role
        return ROLE_WEIGHTS.get(key) or ROLE_WEIGHTS.get(role) or {}

    def options_for(self, player, team_rank, max_rank: int) -> dict:
        row_pct = self.percentiles.iloc[self._index_of(player)]
        distances = role_distances(row_pct)
        similarities = role_similarities(distances)
        current_rating = int(player.Rating or 70)
        # The persisted OVR belongs to the player's selected role, or their
        # natural role when no assignment exists. Compare role previews against
        # that same baseline so natural-role players do not show a false delta.
        current_role = (
            (
                base_role(player.selected_role) or base_role(player.role) or ""
            ).strip().lower()
        )
        baseline_rating = rating_for_role(player, current_role, team_rank, max_rank)
        baseline_rating = min(99, max(70, int(player.potential or 99)), baseline_rating)

        options = []
        for role, archetype in ROLE_ARCHETYPES.items():
            gaps: list[RoleGap] = []
            planned_stats: dict[str, float] = {}
            rating_stats = {
                stat.lower()
                for stat in self._rating_weights(role, bool(player.is_igl))
            }

            for stat, (target_pct, weight) in archetype.items():
                # Stats outside the role's rating weights cannot raise OVR, so
                # they do not belong in the training plan.
                if stat.lower() not in rating_stats:
                    continue
                current = _number(getattr(player, stat.lower()), 50.0)
                current_pct = _number(row_pct.get(stat), 0.0)
                direction = ROLE_FEATURE_DIRECTIONS.get(role, {}).get(stat)
                target_value = (
                    current if direction == "max"
                    else min(100.0, self._target_value(stat, target_pct))
                )
                deficit = max(0.0, target_value - current)
                planned_stats[stat.lower()] = max(current, target_value)

                gaps.append(RoleGap(
                    stat=stat.lower(),
                    label=STAT_LABELS[stat.lower()],
                    current=round(current, 1),
                    current_percentile=round(current_pct, 1),
                    target_percentile=target_pct,
                    target_value=round(target_value, 1),
                    gap=round(deficit, 1),
                    clicks=math.ceil(deficit - 1e-9),
                    weight=weight,
                    # How much of the missing archetype fit this stat represents.
                    priority=round(
                        weight * max(0.0, target_pct - current_pct)
                        if direction != "max" else 0.0,
                        2,
                    ),
                ))

            gaps.sort(key=lambda gap: gap.priority, reverse=True)
            raw_projected = rating_for_role(player, role, team_rank, max_rank)
            projected_ceiling = max(70, int(player.potential or 99))
            projected = min(99, projected_ceiling, raw_projected)
            raw_trained = calculate_rating(
                build_rating_row(player, role, planned_stats),
                team_rank,
                max_rank=max_rank,
            )
            # Training never lowers OVR and cannot exceed potential.
            trained_ceiling = max(current_rating, int(player.potential or current_rating))
            trained = min(99, trained_ceiling, max(current_rating, raw_trained))

            options.append({
                "role": role,
                "viable": math.isfinite(distances[role]),
                "fit": similarities[role],
                "projected_rating": projected,
                "rating_delta": projected - current_rating,
                "role_fit_delta": (
                    0 if role == current_role else projected - baseline_rating
                ),
                "trained_rating": trained,
                "capped_by_potential": projected < raw_projected,
                "total_clicks": sum(gap.clicks for gap in gaps),
                "gaps": [gap.__dict__ for gap in gaps],
            })

        viable = [option for option in options if option["viable"]]
        return {
            "player_id": player.id,
            "player": player.player,
            "natural_role": player.role or "",
            "selected_role": player.selected_role,
            "is_igl": bool(player.is_igl),
            "current_rating": current_rating,
            "potential": player.potential,
            "recommended_role": (
                max(viable, key=lambda option: option["fit"])["role"] if viable else None
            ),
            "best_rating_role": (
                max(viable, key=lambda option: option["projected_rating"])["role"]
                if viable else None
            ),
            "options": options,
        }
