import sqlite3

QUERIES = {
    "name": "SELECT name, email FROM users WHERE name LIKE ? ESCAPE '!' ORDER BY name",
    "email": "SELECT name, email FROM users WHERE name LIKE ? ESCAPE '!' ORDER BY email",
}


class UserStore:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS users (name TEXT, email TEXT UNIQUE)")

    def add(self, name, email):
        self.db.execute("INSERT INTO users VALUES (?, ?)", (name, email))

    def search(self, text, sort="name"):
        if sort not in QUERIES:
            raise ValueError(f"cannot sort by {sort!r}")
        escaped = text.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        return self.db.execute(QUERIES[sort], (f"%{escaped}%",)).fetchall()

    def remove(self, email):
        self.db.execute("DELETE FROM users WHERE email = ?", (email,))
