import os, sys, tempfile, threading
os.environ["DB_PATH"]=tempfile.mkdtemp()+"/r.db"
sys.path.insert(0, sys.argv[1])
import main, sqlite3
from fastapi.testclient import TestClient
# Hold both requests between the "is it taken?" check and the INSERT
bar = threading.Barrier(2)
class C(sqlite3.Connection):
    def execute(self, sql, *a):
        if sql.startswith("INSERT"): bar.wait(5)
        return super().execute(sql, *a)
real = sqlite3.connect
main.sqlite3.connect = lambda p: real(p, factory=C)
c = TestClient(main.app, raise_server_exceptions=False); out=[]
ts=[threading.Thread(target=lambda: out.append(c.post("/api/links",json={"url":"https://a.com","alias":"same"}).status_code)) for _ in range(2)]
[t.start() for t in ts]; [t.join() for t in ts]; print("forced interleaving statuses:", sorted(out))
