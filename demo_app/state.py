"""Puts the mock bank's in-memory data back to the seed values, so every demo run starts from the same place."""

from __future__ import annotations

import copy

import mock_app.data as mock_data

_STATE_NAMES = ("MEMBERS", "SUBACCOUNTS", "LOANS", "TRANSACTIONS")
_COUNTER_NAMES = ("_next_subaccount_seq", "_next_transfer_seq", "_next_loan_seq")

# Taken at import, before anything can change the data.
_SEED = {n: copy.deepcopy(getattr(mock_data, n)) for n in _STATE_NAMES}
_COUNTERS = {n: getattr(mock_data, n) for n in _COUNTER_NAMES}


def reset_to_seed() -> None:
    for name, seed in _SEED.items():
        live = getattr(mock_data, name)
        live.clear()
        live.update(copy.deepcopy(seed))
    for name, value in _COUNTERS.items():
        setattr(mock_data, name, value)
