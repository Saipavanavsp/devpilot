`UserStore.search` in `users.py` is vulnerable to SQL injection: it builds its query from the search text. Fix it.

- Use bound parameters for every value that comes from a caller, in every method that needs it.
- `search(text)` must still find users whose name **contains** the text, ignoring case, ordered by name.
- `%` and `_` in the search text must match those characters literally, not act as wildcards.
- `search(text, sort="email")` sorts by that column. Only `name` and `email` are allowed; anything else raises `ValueError`.
- `add` and the returned format (a list of `(name, email)` tuples) must not change.

Add tests.
