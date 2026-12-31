import subprocess, os, time, tempfile, json, httpx
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
W = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
p = subprocess.Popen([f"{W}/venv312/bin/uvicorn","main:app","--port","8766"], cwd=f"{W}/app/backend", env={**os.environ,"DB_PATH":tempfile.mkdtemp()+"/b.db"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
B="http://127.0.0.1:8766"; time.sleep(2)
c = httpx.Client(base_url=B, timeout=30)
tot=Counter()
for n in range(30):
    with ThreadPoolExecutor(20) as ex:
        tot.update(ex.map(lambda i: httpx.post(B+"/api/links",json={"url":"https://a.com","alias":f"race{n}"},timeout=30).status_code, range(20)))
print("same alias, 30 rounds x 20 concurrent:", dict(tot))
r=c.post("/api/links",json={"url":"https://a.com","alias":"abc\n"}); print("newline alias:", r.status_code, repr(r.json().get("code")))
r=c.post("/api/links",json={"url":"https://a.com","alias":"api\n"}); print("reserved+newline:", r.status_code)
c.post("/api/links",json={"url":"https://a.com","alias":"headme"}); print("HEAD:", c.head("/headme").status_code, "| clicks after:", c.get("/api/links/headme").json()["clicks"])
r=c.post("/api/links",json={"url":"https://a.com"},headers={"Host":"evil.example"}); print("spoofed Host short_url:", r.json()["short_url"])
r=c.post("/api/links",content=json.dumps({"url":"https://a.com","junk":"x"*20_000_000}),headers={"content-type":"application/json"}); print("20MB body:", r.status_code)
for u in ["http://:80","http://exa mple.com","https://a.com:99999999","http://[bad"]:
    r=c.post("/api/links",json={"url":u}); print("url",repr(u),r.status_code)
p.terminate(); p.wait()
