import pytest
from users import UserStore


@pytest.fixture
def store():
    store = UserStore()
    store.add("Zoe O'Neil", "a@example.com")
    store.add("ada", "z@example.com")
    store.add("100% Bob", "bob@example.com")
    store.add("snake_case", "snake@example.com")
    return store


def test_contains_and_ignores_case(store):
    assert store.search("ADA") == [("ada", "z@example.com")]


def test_empty_text_finds_everyone(store):
    assert len(store.search("")) == 4


def test_quotes_are_data(store):
    assert store.search("O'Neil") == [("Zoe O'Neil", "a@example.com")]
    assert store.search("x' OR '1'='1") == []


def test_wildcards_are_literal(store):
    assert store.search("%") == [("100% Bob", "bob@example.com")]
    assert store.search("_") == [("snake_case", "snake@example.com")]


def test_remove_is_safe(store):
    store.remove("x' OR '1'='1")
    assert len(store.search("")) == 4
    store.remove("a@example.com")
    assert len(store.search("")) == 3


def test_sort_by_email(store):
    emails = [email for _, email in store.search("", sort="email")]
    assert emails == sorted(emails)


def test_sort_column_is_checked(store):
    for column in ("name; DROP TABLE users", "rowid", "1", ""):
        with pytest.raises(ValueError):
            store.search("", sort=column)
