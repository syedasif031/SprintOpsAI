"""Create the first administrator account.

Credentials are typed at the prompt, so nothing is hardcoded in the source code.
Usage:  python create_admin.py
"""
import getpass
import sqlite3
import sys

import server


def main() -> None:
    server.init_db()
    username = input("Admin username: ").strip()
    email = input("Admin email: ").strip().lower()
    password = getpass.getpass("Password (min 8, letter + number): ")
    try:
        # reuse the same validation rules as the registration form
        data = server.RegisterIn(username=username, email=email, password=password, role="developer")
    except Exception as exc:
        sys.exit(f"Invalid input: {exc}")

    conn = sqlite3.connect(server.db_path())
    try:
        conn.execute(
            "INSERT INTO users (username, email, password_hash, role, avatar_initials, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (data.username, data.email, server.hash_password(data.password), "admin",
             data.username[:2].upper(), server.now_iso()),
        )
        conn.commit()
        print("Admin account created.")
    except sqlite3.IntegrityError:
        sys.exit("That username or email already exists.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
