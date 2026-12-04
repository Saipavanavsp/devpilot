from users import UserStore


def test_search_and_remove():
    store = UserStore()
    store.add("Ada Lovelace", "ada@example.com")
    store.add("Alan Turing", "alan@example.com")
    assert store.search("love") == [("Ada Lovelace", "ada@example.com")]
    store.remove("ada@example.com")
    assert store.search("a") == [("Alan Turing", "alan@example.com")]
