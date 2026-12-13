import sqlite3, os
DB = os.path.join(os.path.dirname(__file__), "collections.db")

def total_collected(db=DB):
    c = sqlite3.connect(db)
    # planted bug: counts reversed/failed payments too
    return c.execute("SELECT COALESCE(SUM(amount),0) FROM payments").fetchone()[0]
