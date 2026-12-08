import uuid

from app.payments import _simulated_result


def test_mock_payment_simulates_decline_and_timeout_rates_deterministically():
    sample_size = 20_000
    outcomes = [_simulated_result(uuid.UUID(int=index)) for index in range(sample_size)]
    timeout_count = sum(timed_out for _, timed_out in outcomes)
    decline_count = sum(
        outcome == "DECLINED" and not timed_out
        for outcome, timed_out in outcomes
    )

    assert 0.04 <= timeout_count / sample_size <= 0.06
    assert 0.14 <= decline_count / sample_size <= 0.16
    assert outcomes[:100] == [
        _simulated_result(uuid.UUID(int=index)) for index in range(100)
    ]
