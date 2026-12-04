import copy

import settings
from report import describe
from settings import load

ORIGINAL = copy.deepcopy(settings.DEFAULTS)


def test_nested_keys_keep_their_siblings():
    assert load({"server": {"port": 9000}})["server"] == {"host": "localhost", "port": 9000}


def test_any_depth_and_many_layers():
    result = load({"a": {"b": {"c": 1, "d": 2}}}, {"a": {"b": {"c": 3}}}, {"a": {"e": 4}})
    assert result["a"] == {"b": {"c": 3, "d": 2}, "e": 4}


def test_lists_are_replaced():
    assert load({"features": ["chat"]})["features"] == ["chat"]


def test_none_removes_keys():
    result = load({"debug": None, "missing": None, "server": {"host": None}})
    assert "debug" not in result and "missing" not in result
    assert result["server"] == {"port": 8080}


def test_none_inside_a_new_dict_is_removed_too():
    assert load({"new": {"x": None, "y": 1}})["new"] == {"y": 1}


def test_type_changes():
    assert load({"server": "off"})["server"] == "off"
    assert load({"debug": {"level": 2}})["debug"] == {"level": 2}


def test_false_and_zero_are_values():
    assert load({"debug": True}, {"debug": False, "server": {"port": 0}})["server"]["port"] == 0


def test_layers_and_defaults_are_never_modified():
    layer = {"server": {"port": 1}, "features": ["a"], "extra": {"list": [1]}}
    before = copy.deepcopy(layer)
    result = load(layer)
    result["server"]["port"] = 2
    result["features"].append("b")
    result["extra"]["list"].append(2)
    load()["features"].append("c")
    assert layer == before
    assert settings.DEFAULTS == ORIGINAL


def test_report():
    assert describe({"server": {"host": "example.com"}}) == "example.com:8080 debug=False"
    assert describe() == "localhost:8080 debug=False"
