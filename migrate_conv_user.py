"""Safe migration: add user_id column to conversations table (SQLite).

- Checks if the column already exists before adding
- Does NOT delete or modify any existing rows
- Legacy conversations keep user_id NULL (visible to all authenticated users,
  preserving current behaviour); new conversations are per-user.
"""
import sqlite3

DB = r"c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\CodePilot-Agent\backend\codepilot.db"

conn = sqlite3.connect(DB)
cur = conn.cursor()

# Existing columns
cols = [r[1] for r in cur.execute("PRAGMA table_info(conversations)").fetchall()]
print("Columns before:", cols)

if "user_id" in cols:
    print("user_id column already exists — nothing to do.")
else:
    cur.execute("ALTER TABLE conversations ADD COLUMN user_id VARCHAR(64)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_conversations_user_id ON conversations (user_id)")
    conn.commit()
    print("Added user_id column + index.")

cols = [r[1] for r in cur.execute("PRAGMA table_info(conversations)").fetchall()]
print("Columns after:", cols)

# Report
total = cur.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
legacy = cur.execute("SELECT COUNT(*) FROM conversations WHERE user_id IS NULL").fetchone()[0]
print(f"Conversations: {total} total, {legacy} legacy (NULL owner)")
conn.close()
print("Migration complete.")
