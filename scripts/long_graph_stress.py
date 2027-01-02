"""Real llama.cpp inventory chains. Start on loopback, revise, checkpoint, kill and resume."""

import os, subprocess as sp, time, json, urllib.request, urllib.error, tempfile, sys, socket
from pathlib import Path

base = Path(__file__).resolve().parents[1]
daemon = os.getenv("CLAVIS_AGENTD", str(base / "target/debug/clavis-agentd"))
if not Path(daemon).is_file():
    raise SystemExit("Build clavis-agentd first")
code_mode = sys.argv[2:] == ["1", "--code"]
compare = sys.argv[3:] == ["--compare"]
scale_mode = sys.argv[3:] == ["--scale"]
if (
    (len(sys.argv) != 3 and not (scale_mode or code_mode or compare))
    or int(sys.argv[2]) < 1
    or not __debug__
):
    raise SystemExit(
        "Usage: python3 long_graph_stress.py NEW_OUTPUT_PREFIX RUNS [--scale | --code | --compare] (assertions required)"
    )
for port in range(18832, 18835 if code_mode else 18834):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
name = sys.argv[1]
Path(name + ".jsonl").touch(exist_ok=False)
env = dict(os.environ, NO_PROXY="*", no_proxy="*", TOKIO_WORKER_THREADS="3")
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def inference_server(reviewer=False):
    alias, model, threads, slots, port, suffix = (
        ("clavis-judge", "REVIEW_GGUF", 3, 2, 18834, ".reviewer")
        if reviewer
        else ("clavis-local", "CLAVIS_GGUF", 5, 16 if scale_mode else 4, 18832, ".llm")
    )
    args = [
        os.environ["LLAMA_SERVER"],
        "-m",
        os.environ[model],
        "-t",
        str(threads),
        "-tb",
        "3" if reviewer else "6",
        "-c",
        "4096" if reviewer else "12288",
        "-np",
        str(slots),
        "--port",
        str(port),
        "--host",
        "127.0.0.1",
        "-n",
        "192" if code_mode else "96",
        "--temp",
        "0",
        "--jinja",
        "--poll",
        "0",
        "--alias",
        alias,
    ]
    with open(name + suffix, "w") as log:
        return sp.Popen(args, stdout=log, stderr=sp.STDOUT, env=env)


server = inference_server()
agent = judge = None


def ready(url):
    for _ in range(900):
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


def call(path, b=None, api="harness/"):
    req = urllib.request.Request(
        "http://127.0.0.1:18833/v1/" + api + path,
        data=None if b is None else json.dumps(b).encode(),
        headers={"Content-Type": "application/json", "X-Clavis-Token": token},
    )
    try:
        return json.load(http.open(req, timeout=180))
    except urllib.error.HTTPError as e:
        raise Exception(e.read()[:400])


def wait(path):
    for _ in range(2400):
        r = call(path)
        if r["status"] not in ("running", "pausing", "accepted"):
            return r
        time.sleep(0.11)
    raise Exception("timeout")


def code_check():
    # Only rust_check_mcp is exposed in this private daemon.
    task = dict(
        message="Implement (x+1) squared for Rust i32. Call mcp__rust__check exactly once, argument expression is a Rust expression using only x, parentheses, digits, + and *. No pow, no function definition. Report the test result.",
        force_model=True,
        allowed_tools=["mcp__rust__check"],
    )
    r = call("chat", task, api="")
    if r["status"] == "waiting_approval":
        assert r["preview"]["tool"] == "mcp__rust__check"
        r = call(
            "aif/approvals/" + r["approval_id"] + "/approve",
            dict(task_id=r["task_id"]),
            api="",
        )
    evidence = json.loads(Path(name + ".calls").read_text())
    print(evidence, r.get("reply"), flush=True)
    assert evidence["passed"] and r["usage"]["tool_attempts"] == 1
    agents = [
        dict(
            id="rust",
            task="Output only the Rust expression for the square of x plus one, i.e. (x+1) squared. Use * and parentheses.",
            review=dict(
                criteria="Accept only an expression equivalent to (x+1)*(x+1).",
                alternate=dict(task="Use multiplication instead of exponentiation."),
            ),
        ),
        dict(
            id="wrong",
            task="Return exactly x*x",
            review=dict(
                criteria="Reject unless the expression equals x*x+1. For x*x return retry."
            ),
        ),
    ]
    a = call("teams", dict(goal="No explanation.", subagents=agents))
    report = wait("teams/" + a["team_id"])
    Path(name + ".jsonl").write_text(json.dumps(report) + "\n")
    print([(x["id"], x["status"]) for x in report["results"]])
    positive, negative = report["results"]
    assert positive["status"] == "succeeded"
    assert negative["status"] == "needs_verification"
    assert all(
        x["attempts"][-1]["review"]["backend"] == "dedicated"
        for x in (positive, negative)
    )
    assert negative["attempts"][-1]["review"]["decision"] == "retry"


def scale(groups):
    """Two waves per graph, with four independent chains. Keep a cross-team window."""
    started = time.monotonic()
    seen = set()
    passed = rounds = 0
    for batch in range(0, groups, 6):
        jobs = []
        for k in range(batch, min(groups, batch + 6)):
            agents = []
            for i in range(8):
                value = (k + i % 4) % 9
                agents.append(
                    dict(
                        id=f"n{i}",
                        task=(
                            f"Return the integer {value}."
                            if i < 4
                            else "Copy the integer in reply unchanged."
                        ),
                        depends_on=[] if i < 4 else [f"n{i-4}"],
                        review=dict(
                            criteria="One JSON integer",
                            contract_only=True,
                            expected_json=value,
                        ),
                    )
                )
            ack = call("teams", dict(goal="Output one digit only.", subagents=agents))
            jobs.append((k, ack["team_id"]))
        for k, tid in jobs:
            report = wait("teams/" + tid)
            assert len(report["results"]) == 8
            for row in report["results"]:
                idx = int(row["id"][1:])
                ok = row["status"] == "succeeded"
                if ok:
                    assert json.loads(row["reply"]) == (k + idx % 4) % 9
                    assert row["task_id"] not in seen
                    seen.add(row["task_id"])
                    passed += 1
            rounds += report["usage"]["model_rounds"]
            with open(name + ".jsonl", "a") as f:
                f.write(json.dumps(report) + "\n")
        print(k + 1, passed, rounds, round(time.monotonic() - started, 2), flush=True)


increment = (
    "上一轮仓库库存数量在下方的reply中。刚刚又运来了1个箱子，库存总数现在是多少？"
)


def run(k, guard=False):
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
    if guard:
        for i, node in enumerate(pending, 4):
            node["review"] = dict(
                criteria="Correct inventory total",
                contract_only=True,
                expected_json=k * 10 + i % 4 + i // 4 + 10,
            )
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
        if guard and r["status"] == "incomplete":
            break
        assert r["status"] == ("paused" if w < 5 else "succeeded"), str(r)[:540]
    results = r["results"]
    ids = [x["task_id"] for x in results if x.get("task_id")]
    assert len(ids) == len(set(ids)) and (guard or len(ids) == 24)
    by_id = {x["id"]: (x.get("reply") or "").strip() for x in results}
    values = [by_id[f"n{i}"] for i in range(24)]
    record = dict(
        run=k,
        guard=guard,
        status=r["status"],
        skipped=sum(x["status"] == "skipped" for x in results),
        rejected=sum(x["status"] == "needs_verification" for x in results),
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
            max_tokens=160 if code_mode else 96,
        )
        cfg = dict(
            port=18833,
            team_workers=16 if scale_mode else 8,
            unix_socket=False,
            models=dict(providers=[settings]),
            reviewer=settings,
            permissions=dict(files_read=True),
        )
        if code_mode:
            Path(name + ".calls").touch(exist_ok=False)
            judge = inference_server(True)
            ready("http://127.0.0.1:18834/health")
            cfg["reviewer"] = dict(
                model="clavis-judge",
                base_url="http://127.0.0.1:18834/v1",
                stream=False,
                max_tokens=192,
                format="json",
                require_distinct=True,
            )
            rustc = sp.check_output(["rustup", "which", "rustc"], text=True).strip()
            schema = dict(
                type="object",
                properties=dict(
                    expression=dict(
                        type="string",
                        description="Rust i32 expression using x with + - * and parentheses only",
                    )
                ),
                required=["expression"],
                additionalProperties=False,
            )
            cfg["mcp"] = dict(
                enabled=True,
                servers=dict(
                    rust=dict(
                        enabled=True,
                        command=sys.executable,
                        args=[
                            str(base / "scripts/rust_check_mcp.py"),
                            rustc,
                            str(Path(name + ".calls").resolve()),
                        ],
                        tools=["check"],
                        inputSchemas=dict(check=schema),
                    )
                ),
            )
            cfg["workspace"] = str(root / "work")
            (root / "work").mkdir()
        path = root / "test.json"
        path.write_text(json.dumps(cfg))
        path.chmod(0o600)
        env.update(
            CLAVIS_AGENT_CONFIG=str(path), CLAVIS_AGENT_STATE=str(root / "state")
        )
        start()
        token = (root / "state/api-token").read_text().strip()
        if code_mode:
            code_check()
        elif scale_mode:
            scale(int(sys.argv[2]))
        else:
            for k in range(int(sys.argv[2])):
                run(k)
                if compare:
                    run(k, True)
finally:
    for proc in (agent, judge, server):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except sp.TimeoutExpired:
                proc.kill()
                proc.wait()
