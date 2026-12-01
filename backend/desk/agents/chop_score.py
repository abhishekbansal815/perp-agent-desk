"""The trader's hunch, turned into code.

  "We keep getting chopped up when funding is extreme and open interest is still climbing."

Translation: when everyone is crowded on one side (extreme funding) AND new money keeps
piling in (OI rising), price tends to whipsaw (stop hunts, squeezes) instead of trending.
Our stops get hit both ways = "chopped up".

Score (0..100, higher = more chop risk), computed in code, never by the LLM:

  funding_extremity  = percentile of |current funding| within the last 30 days        (0..1)
  oi_build           = clamp(OI change over the window / 5%, 0, 1)   (only RISING OI counts)
  choppiness         = 1 - efficiency_ratio(last 24 closes)                            (0..1)
                       efficiency_ratio = |net move| / sum(|hourly moves|)
                       (1 = clean trend, 0 = pure back-and-forth)

  chop_score = 100 * funding_extremity * (0.5 + 0.5 * oi_build) * (0.5 + 0.5 * choppiness)

Why multiply? The hunch is a conjunction: extreme funding with falling OI is a deleveraging,
not a crowding. Funding is the primary trigger; OI and realised choppiness scale it.
Missing OI history (Lighter has no OI history endpoint) is treated as neutral (0.5) and flagged.

Bands: < 35 low, 35..60 elevated, > 60 high. The PM and Research Manager see the score and
its components; the risk gate does NOT use it (the gate is limits only).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass
class ChopScore:
    score: float
    band: str
    funding_extremity: float | None
    oi_build: float | None
    choppiness: float | None
    oi_available: bool
    inputs: dict

    def as_dict(self) -> dict:
        return asdict(self)


def efficiency_ratio(closes: list[float]) -> float | None:
    if len(closes) < 3:
        return None
    path = sum(abs(b - a) for a, b in zip(closes[:-1], closes[1:]))
    if path == 0:
        return 1.0
    return abs(closes[-1] - closes[0]) / path


def compute(funding_abs_percentile: float | None, oi_change_pct: float | None, closes_24h: list[float]) -> ChopScore:
    fe = funding_abs_percentile
    oi_available = oi_change_pct is not None
    oi_build = max(0.0, min(1.0, oi_change_pct / 5.0)) if oi_available else 0.5
    er = efficiency_ratio(closes_24h[-25:])
    chop = (1 - er) if er is not None else 0.5
    if fe is None:
        score = 0.0
    else:
        score = 100 * fe * (0.5 + 0.5 * oi_build) * (0.5 + 0.5 * chop)
    band = "high" if score > 60 else "elevated" if score >= 35 else "low"
    return ChopScore(score=round(score, 2), band=band, funding_extremity=fe, oi_build=round(oi_build, 4),
                     choppiness=round(chop, 4), oi_available=oi_available,
                     inputs={"funding_abs_percentile": fe, "oi_change_pct": oi_change_pct,
                             "efficiency_ratio": er, "n_closes": len(closes_24h)})
