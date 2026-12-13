import sys, os, sqlite3
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import dashboard, dialer

def test_total_excludes_reversed(tmp_path):
    p = str(tmp_path / "t.db"); c = sqlite3.connect(p)
    c.execute("CREATE TABLE payments(id, amount, status)")
    c.executemany("INSERT INTO payments VALUES(?,?,?)", [(1,100,'success'),(2,50,'reversed'),(3,25,'success')])
    c.commit()
    assert dashboard.total_collected(p) == 125

def test_calling_hours():
    assert dialer.can_call(10) and not dialer.can_call(19) and not dialer.can_call(7)
