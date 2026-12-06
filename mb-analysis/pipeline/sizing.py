"""Half-Kelly sizing on current equity.

p, average win and average loss come from the signal's settled ledger claims once it has
`min_settled` of them; before that, the priors in signals.yaml and a lower position cap apply.
"""
from statistics import mean


def signal_stats(settled: list[dict], signal: str, sig_cfg: dict, sizing: dict) -> dict:
    rows = [r for r in settled if r["signal"] == signal]
    n = len(rows)
    prior = {"p": sig_cfg["p_prior"], "win": sig_cfg["win_prior"], "loss": sig_cfg["loss_prior"]}
    if n < sizing["min_settled"]:
        return {**prior, "n": n, "proven": False}
    wins = [r["return"] for r in rows if r["return"] > 0]
    losses = [-r["return"] for r in rows if r["return"] < 0]
    return {"p": (len(wins) + 1) / (n + 2),            # Laplace-smoothed hit rate
            "win": mean(wins) if wins else prior["win"],
            "loss": mean(losses) if losses else prior["loss"],
            "n": n, "proven": True}


def trade_stats(stats: dict, candidate: dict) -> dict:
    """A candidate that carries its own odds (a reviewed Phase 3: p_success, upside to the success
    value, downside to the failure value) is sized on those instead of the signal's averages.
    The position cap still follows whether the signal is proven."""
    o = candidate.get("odds")
    if not o or o.get("loss", 0) <= 0:
        return stats
    return {**stats, "p": o["p"], "win": o["win"], "loss": o["loss"]}


def kelly(p: float, win: float, loss: float) -> float:
    b = win / loss
    return (p * b - (1 - p)) / b


def position_dollars(stats: dict, equity: float, multiplier: float, sizing: dict) -> float:
    f = kelly(stats["p"], stats["win"], stats["loss"])
    if f <= 0 or multiplier <= 0 or equity <= 0:
        return 0.0
    frac = sizing["kelly_fraction"] * f * multiplier
    cap = sizing["max_position_frac"] if stats["proven"] else sizing["max_frac_unproven"]
    return round(min(frac, cap) * equity, 2)


def edge(stats: dict) -> float:
    return stats["p"] * stats["win"] - (1 - stats["p"]) * stats["loss"]
