"""Isolated stdio test fixture for the local code benchmark. No arbitrary shell commands."""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ["PATH"] = "/usr/bin:/bin"


def check(expression):
    # Accept a short integer expression, never a function body or a macro.
    if len(expression) > 64 or not re.fullmatch(
        r"[x0-9 +*()-]+", expression.replace(".pow(2)", "")
    ):
        return False
    with tempfile.TemporaryDirectory() as d:
        path = Path(d)
        source = "pub fn f(x:i32)->i32{" + expression + "}\n" + """
#[test]
fn values() {
    for x in -25..=25 { assert_eq!(f(x), x*x+2*x+1); }
}
"""
        (path / "lab.rs").write_text(source)
        for cmd in ([sys.argv[1], "--test", "lab.rs", "-o", "lab"], ["./lab"]):
            if subprocess.run(cmd, cwd=d, timeout=15, capture_output=True).returncode:
                return False
        return True


for line in sys.stdin:
    req = json.loads(line)
    method = req["method"]
    if method == "notifications/initialized":
        continue
    if method == "initialize":
        result = dict(
            protocolVersion="2025-06-18",
            capabilities=dict(tools={}),
            serverInfo=dict(name="rust", version="1"),
        )
    elif method == "tools/call" and req["params"]["name"] == "check":
        expression = req["params"]["arguments"]["expression"].strip()
        ok = check(expression)
        with open(sys.argv[2], "a") as f:
            f.write(json.dumps(dict(expression=expression, passed=ok)) + "\n")
        result = dict(
            content=[
                dict(
                    type="text", text="51 test inputs passed" if ok else "check failed"
                )
            ],
            isError=not ok,
        )
    else:
        raise ValueError(method)
    print(json.dumps(dict(jsonrpc="2.0", id=req["id"], result=result)), flush=True)
