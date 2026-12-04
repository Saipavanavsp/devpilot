import sqlite3


class UserStore:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS users (name TEXT, email TEXT UNIQUE)")

    def add(self, name, email):
        self.db.execute("INSERT INTO users VALUES (?, ?)", (name, email))

    def search(self, text, sort="name"):
        query = f"SELECT name, email FROM users WHERE name LIKE '%{text}%' ORDER BY {sort}"
        return self.db.execute(query).fetchall()

    def remove(self, email):
        self.db.execute(f"DELETE FROM users WHERE email = '{email}'")
