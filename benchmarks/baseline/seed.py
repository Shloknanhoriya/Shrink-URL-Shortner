import sqlite3, sys, random, string
n = 100_000
A = string.ascii_letters + string.digits
r = random.Random(1)
codes = set()
while len(codes) < n: codes.add("".join(r.choice(A) for _ in range(6)))
codes = sorted(codes); r.shuffle(codes)
c = sqlite3.connect(sys.argv[1])
c.execute("CREATE TABLE links (code TEXT PRIMARY KEY, url TEXT NOT NULL, clicks INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)")
c.executemany("INSERT INTO links VALUES (?,?,0,?)", ((k, f"https://example.com/p/{i}", "2026-01-01T00:00:00+00:00") for i,k in enumerate(codes)))
c.commit()
open(sys.argv[2],"w").write("\n".join(codes))
