import sqlite3

db_path = r"c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\CodePilot-Agent\backend\codepilot.db"
conn = sqlite3.connect(db_path)

updates = [
    ("gemini_model", "gemini-3.5-flash-lite"),
    ("groq_model", "openai/gpt-oss-20b"),
    ("active_provider", "groq"),
    ("provider", "groq"),
    ("model", "openai/gpt-oss-20b"),
]

for key, value in updates:
    conn.execute("UPDATE settings SET value=? WHERE key=?", (value, key))
    print(f"Updated: {key} = {value}")

conn.commit()
print("\nFinal DB settings:")
for k, v in conn.execute("SELECT key, value FROM settings").fetchall():
    print(f"  {k} = {v}")
conn.close()
print("Done.")
