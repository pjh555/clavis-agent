"""Real llama.cpp inventory chains. Start on loopback, revise, checkpoint, kill and resume."""

import os, subprocess as sp, time, json, urllib.request, urllib.error, tempfile, sys, socket
from pathlib import Path

base = Path(__file__).resolve().parents[1]
daemon = os.getenv("CLAVIS_AGENTD", str(base / "target/debug/clavis-agentd"))
if not Path(daemon).is_file():
    raise SystemExit("Build clavis-agentd first")
if len(sys.argv) != 3 or int(sys.argv[2]) < 1 or not __debug__:
    raise SystemExit(
        "Usage: python3 long_graph_stress.py NEW_OUTPUT_PREFIX RUNS (assertions required)"
    )
for port in (18832, 18833):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
name = sys.argv[1]
Path(name + ".jsonl").touch(exist_ok=False)
env = dict(os.environ, NO_PROXY="*", no_proxy="*", TOKIO_WORKER_THREADS="3")
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
server = sp.Popen(
    [
        os.environ["LLAMA_SERVER"],
        "-m",
        os.environ["CLAVIS_GGUF"],
        "-t",
        "5",
        "-tb",
        "6",
        "-c",
        "12288",
        "-np",
        "4",
        "--port",
        "18832",
        "--host",
        "127.0.0.1",
        "-n",
        "96",
        "--temp",
        "0",
        "--jinja",
        "--alias",
        "clavis-local",
    ],
    stdout=open(name + ".llm", "w"),
    stderr=sp.STDOUT,
    env=env,
)
agent = None


def ready(url):
    for _ in range(300):
        try:
            http.open(url, timeout=1)
            return
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return
        except Exception:
            pass
        time.sleep(0.1)
    raise Exception("startup")


def start():
    global agent
    agent = sp.Popen(
        [daemon], env=env, stdout=open(name + ".agent", "a"), stderr=sp.STDOUT
    )
    ready("http://127.0.0.1:18833/v1/health")


def call(path, b=None):
    req = urllib.request.Request(
        "http://127.0.0.1:18833/v1/harness/" + path,
        data=None if b is None else json.dumps(b).encode(),
        headers={"Content-Type": "application/json", "X-Clavis-Token": token},
    )
    try:
        return json.load(http.open(req, timeout=30))
    except urllib.error.HTTPError as e:
        raise Exception(e.read()[:400])


def wait(path):
    for _ in range(2400):
        r = call(path)
        if r["status"] not in ("running", "pausing", "accepted"):
            return r
        time.sleep(0.11)
    raise Exception("timeout")


increment = (
    "上一轮仓库库存数量在下方的reply中。刚刚又运来了1个箱子，库存总数现在是多少？"
)


def run(k):
    st = time.monotonic()
    a = call(
        "teams",
        dict(
            goal="请只回答一个阿拉伯数字，禁止解释。",
            max_parallel=4,
            yield_after_waves=1,
            subagents=[
                dict(
                    id="n" + str(i),
                    task="仓库里现有"
                    + str(k * 10 + i + 10)
                    + "个箱子。现在共有几个箱子？",
                )
                for i in range(4)
            ]
            + [dict(id="finish", task="finish", depends_on=["n0"])],
        ),
    )
    path = "teams/" + a["team_id"]
    r = wait(path)
    assert r["status"] == "paused", str(r)[:550]
    print("initial", [(x["status"], x.get("reply")) for x in r["results"]], flush=True)
    pending = [
        dict(id="n" + str(i), task=increment, depends_on=["n" + str(i - 4)])
        for i in range(4, 24)
    ]
    r = call(
        path + "/revise",
        dict(generation=r["generation"], pending=pending, result_id="n23"),
    )
    assert len(r["results"]) == 24, str(r)[:400]
    for w in range(1, 6):
        if w == 3:
            agent.kill()
            agent.wait()
            start()
        call(path + "/resume", {})
        r = wait(path)
        print(
            k, w, r["status"], r["usage"], round(time.monotonic() - st, 2), flush=True
        )
        assert r["status"] == ("paused" if w < 5 else "succeeded"), str(r)[:540]
    results = r["results"]
    assert len(set(x["task_id"] for x in results)) == 24
    by_id = {x["id"]: x["reply"].strip() for x in results}
    values = [by_id[f"n{i}"] for i in range(24)]
    record = dict(
        run=k,
        seconds=round(time.monotonic() - st, 2),
        correct=sum(
            v == str(k * 10 + i % 4 + i // 4 + 10) for i, v in enumerate(values)
        ),
        values=values,
        usage=r["usage"],
    )
    print(record, flush=True)
    with open(name + ".jsonl", "a") as f:
        f.write(json.dumps(record) + "\n")


try:
    ready("http://127.0.0.1:18832/health")
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        settings = dict(
            model="clavis-local",
            base_url="http://127.0.0.1:18832/v1",
            stream=False,
            max_tokens=96,
        )
        cfg = dict(
            port=18833,
            unix_socket=False,
            models=dict(providers=[settings]),
            reviewer=settings,
            permissions=dict(files_read=True),
        )
        path = root / "test.json"
        path.write_text(json.dumps(cfg))
        path.chmod(0o600)
        env.update(
            CLAVIS_AGENT_CONFIG=str(path), CLAVIS_AGENT_STATE=str(root / "state")
        )
        start()
        token = (root / "state/api-token").read_text().strip()
        for k in range(int(sys.argv[2])):
            run(k)
finally:
    for proc in (agent, server):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except sp.TimeoutExpired:
                proc.kill()
                proc.wait()
