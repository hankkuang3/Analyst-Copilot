import math
from collections.abc import Callable

import pandas as pd
import pytest

from analyst_copilot.tools.risk_metrics import (
    calculate_ks,
    calculate_m1_bad_rate,
    calculate_psi,
    calculate_score_migration_matrix,
    calculate_simulated_recovery_rate,
)


def test_calculate_ks_uses_latest_period_and_returns_expected_separation() -> None:
    sample = pd.DataFrame(
        {
            "period": ["2026-09"] * 4 + ["2026-10"] * 4,
            "score": [1, 2, 8, 9, 8, 9, 1, 2],
            "m1_bad": [0, 0, 1, 1, 0, 0, 1, 1],
        }
    )

    # In the latest sample, all non-M1 scores are below all M1 scores.
    assert calculate_ks(sample) == pytest.approx(1.0, abs=1e-12)


def test_calculate_psi_matches_hand_calculated_shifted_distribution() -> None:
    sample = pd.DataFrame(
        {
            "period": ["2026-09"] * 10 + ["2026-10"] * 10,
            "score": list(range(10)) + list(range(1, 11)),
        }
    )

    # Baseline quantiles put one observation in each bin. The shifted sample
    # has one empty bin, eight unchanged bins, and two observations in the last.
    # PSI = (0.1-eps) * ln(0.1/eps) + 0.1 * ln(0.2/0.1).
    epsilon = 1e-6
    expected_psi = (0.1 - epsilon) * math.log(0.1 / epsilon) + 0.1 * math.log(2)
    assert calculate_psi(sample) == pytest.approx(expected_psi, rel=1e-12)


def test_calculate_score_migration_matrix_counts_matched_accounts_only() -> None:
    sample = pd.DataFrame(
        [
            ("SIM-01", "2026-09", "low"),
            ("SIM-02", "2026-09", "mid"),
            ("SIM-03", "2026-09", "high"),
            ("SIM-01", "2026-10", "mid"),
            ("SIM-02", "2026-10", "high"),
            ("SIM-03", "2026-10", "high"),
            ("SIM-04", "2026-10", "low"),
        ],
        columns=["account_id", "period", "score_band"],
    )

    assert calculate_score_migration_matrix(sample) == {
        "high": {"high": 1, "low": 0, "mid": 0},
        "low": {"high": 0, "low": 0, "mid": 1},
        "mid": {"high": 1, "low": 0, "mid": 0},
    }


def test_calculate_m1_bad_rate_returns_expected_monthly_rates() -> None:
    sample = pd.DataFrame(
        {
            "period": ["2026-09", "2026-10", "2026-11"],
            "account_count": [10, 8, 20],
            "m1_bad_accounts": [2, 2, 3],
        }
    )

    result = calculate_m1_bad_rate(sample)

    assert [row["m1_bad_rate"] for row in result] == pytest.approx(
        [0.2, 0.25, 0.15], abs=1e-12
    )


def test_calculate_simulated_recovery_rate_returns_expected_ratio() -> None:
    sample = pd.DataFrame(
        {"recovered_amount": [30.0], "bad_debt_amount": [120.0]}
    )

    assert calculate_simulated_recovery_rate(sample) == pytest.approx(
        0.25, abs=1e-12
    )


@pytest.mark.parametrize(
    ("calculator", "sample"),
    [
        (
            calculate_m1_bad_rate,
            pd.DataFrame(
                {"period": ["2026-09"], "account_count": [0], "m1_bad_accounts": [0]}
            ),
        ),
        (
            calculate_psi,
            pd.DataFrame({"period": ["2026-09"], "score": [600]}),
        ),
        (
            calculate_ks,
            pd.DataFrame(
                {"period": ["2026-10"], "score": [600], "m1_bad": [0]}
            ),
        ),
        (
            calculate_score_migration_matrix,
            pd.DataFrame(
                {
                    "account_id": ["SIM-01"],
                    "period": ["2026-09"],
                    "score_band": ["low"],
                }
            ),
        ),
        (
            calculate_simulated_recovery_rate,
            pd.DataFrame({"recovered_amount": [0], "bad_debt_amount": [0]}),
        ),
    ],
)
def test_metric_functions_reject_invalid_or_insufficient_samples(
    calculator: Callable[[pd.DataFrame], object], sample: pd.DataFrame
) -> None:
    with pytest.raises(ValueError):
        calculator(sample)
