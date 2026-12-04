from report import describe
from settings import load


def test_defaults():
    assert load()["server"]["port"] == 8080
    assert describe() == "localhost:8080 debug=False"
