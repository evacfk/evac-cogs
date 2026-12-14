"""reacttowin and boss were retired in 2026-12: their saved settings are dropped and they no longer exist as games."""
import importlib

import pytest

from minigamehub import constants, migrations
from minigamehub.config_schema import DEFAULT_GUILD, DEFAULT_MEMBER


def test_retired_games_are_gone_from_config():
    assert "reacttowin" not in constants.GAME_KEYS and "boss" not in constants.GAME_KEYS
    assert set(DEFAULT_GUILD["games"]) == set(constants.GAME_KEYS)
    assert "boss_damage" not in DEFAULT_MEMBER


def test_game_registry_matches_game_keys():
    try:
        games = importlib.import_module("minigamehub.games")
    except ImportError:
        pytest.skip("Red isn't installed here")
    assert set(games.GAME_REGISTRY) == set(constants.GAME_KEYS)


def test_retire_games_drops_only_the_retired_keys():
    games = {"pet": {"enabled": True}, "reacttowin": {"enabled": True}, "boss": {"scenarios": [1]}}
    assert migrations.retire_games(games) is True
    assert games == {"pet": {"enabled": True}}
    assert migrations.retire_games(games) is False
