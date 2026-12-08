import pytest

from app.stock import split_online_capacity


def test_online_capacity_is_evenly_distributed_across_shards():
    assert split_online_capacity(10, 2, shard_count=4) == [2, 2, 2, 2]
    assert split_online_capacity(5, 2, shard_count=4) == [1, 1, 1, 0]


def test_shard_distribution_rejects_invalid_capacity():
    with pytest.raises(ValueError, match="safety_stock"):
        split_online_capacity(1, 2, shard_count=4)


def test_shard_count_must_be_positive():
    with pytest.raises(ValueError, match="shard_count"):
        split_online_capacity(10, 0, shard_count=0)
