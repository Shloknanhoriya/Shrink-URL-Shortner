import subprocess, os, sys, time, json, shutil, sqlite3, urllib.request
W = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
O = f"{W}/out"
if not os.path.exists(f"{O}/seed.db"):
    subprocess.run([sys.executable, f"{W}/bench/seed.py", f"{O}/seed.db", f"{O}/codes.txt"], check=True)
TCK = os.sysconf("SC_CLK_TCK")
def stat(pid):
    f = open(f"/proc/{pid}/stat").read().rsplit(")",1)[1].split()
    cpu = (int(f[11])+int(f[12]))/TCK
    rss = int([l for l in open(f"/proc/{pid}/status") if l.startswith("VmRSS")][0].split()[1])/1024
    return cpu, rss
for rate, dur in [(int(a.split(":")[0]), a.split(":")[1]) for a in sys.argv[1:]]:
    db = "/dev/shm/run.db"; shutil.copy(f"{O}/seed.db", db); os.sync(); time.sleep(3)
    log = open(f"{O}/server_{rate}.log","w")
    srv = subprocess.Popen(["taskset","-c","0",f"{W}/venv312/bin/uvicorn","main:app","--host","127.0.0.1","--port","8765"], cwd=f"{W}/app/backend", env={**os.environ,"DB_PATH":db}, stdout=log, stderr=log)
    for _ in range(100):
        try: urllib.request.urlopen("http://127.0.0.1:8765/health"); break
        except Exception: time.sleep(.1)
    c0,_ = stat(srv.pid); t0 = time.time()
    k = subprocess.Popen(["taskset","-c","1",f"{W}/k6","run","--quiet","-e",f"RATE={rate}","-e",f"DUR={dur}","-e",f"CODES={O}/codes.txt","-e",f"OUT={O}/sum_{rate}.json",f"{W}/bench/baseline.js"], stdout=subprocess.DEVNULL, stderr=open(f"{O}/k6_{rate}.log","w"))
    rss = 0; kcpu = 0
    while k.poll() is None:
        rss = max(rss, stat(srv.pid)[1])
        try: kcpu = stat(k.pid)[0]
        except Exception: pass
        time.sleep(.5)
    wall = time.time()-t0; c1,_ = stat(srv.pid)
    srv.terminate(); srv.wait(30)
    m = json.load(open(f"{O}/sum_{rate}.json"))["metrics"]
    g = lambda n,k,d=0: m.get(n,{}).get("values",{}).get(k,d)
    secs = int(dur[:-1])
    con = sqlite3.connect(db)
    rows = con.execute("select count(*) from links").fetchone()[0]-100000
    clicks = con.execute("select sum(clicks) from links").fetchone()[0]
    locked = open(f"{O}/server_{rate}.log").read().count("sqlite3.OperationalError: database is locked")
    iters = g("iterations","count")
    print(json.dumps(dict(target=rate, secs=secs, completed=iters, successful=g("success","passes"),
      ok_rps=round(g("success","passes")/secs,1), error_pct=round(100*(1-g("success","rate")),3),
      dropped=g("dropped_iterations","count"), s5xx=g("status_5xx","count"), net=g("net_error","count"), locked=locked,
      rd={k:round(g("redirect_ms",k),1) for k in ["avg","med","p(95)","p(99)","max"]},
      cr={k:round(g("create_ms",k),1) for k in ["avg","med","p(95)","p(99)","max"]},
      all={k:round(g("http_req_duration",k),1) for k in ["avg","p(95)","p(99)"]},
      created_ok=g("created","count"), rows_added=rows, clicks=clicks,
      srv_cpu_pct=round(100*(c1-c0)/wall,1), srv_rss_mb=round(rss,1), k6_cpu_pct=round(100*kcpu/wall,1))), flush=True)
