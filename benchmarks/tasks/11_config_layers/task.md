`settings.load(*layers)` in `settings.py` merges configuration layers, later ones winning. It merges only the top level, so a layer that sets one nested key drops its siblings. Fix it.

- Nested dicts are merged recursively, to any depth.
- Every other value, including lists, replaces the earlier value completely.
- A value of `None` in a later layer removes the key. Removing a key that doesn't exist is fine.
- If one layer has a dict and the other has something else at the same key, the later value wins.
- The layers passed in must never be modified, and changing the result must not change them.
- `report.describe(config)` relies on `load`'s result and must keep working unchanged.

Add tests.
