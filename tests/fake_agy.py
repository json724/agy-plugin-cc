#!/usr/bin/env python3
"""Stand-in for the agy CLI: plays the scenario in $FAKE_AGY_SCENARIO and logs its argv."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

argv = sys.argv[1:]
with open(os.environ["FAKE_AGY_LOG"], "a") as fh:
    fh.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\n")
scenario = os.environ.get("FAKE_AGY_SCENARIO", "ok")

if argv == ["--version"]:
    print("1.5.9" if scenario == "old" else "1.6.4")
    sys.exit()
if argv == ["models"]:
    print("Fetching available models...")
    for m in ("gemini-4-neon-high", "gemini-4-neon-low", "gemini-helium-high", "gemini-helium-medium", "gemini-pro-orchestrator-neon", "claude-opus-5-5-high", *(() if scenario.endswith("only-gemini") else ("claude-sonnet-5-5-high",))):
        print(f"{m}\tLabel")
    sys.exit()
if argv == ["usage", "--json"]:
    time.sleep(float(os.environ.get("FAKE_AGY_USAGE_SECONDS", "0")))
    left = float(os.environ.get("FAKE_AGY_GEMINI_LEFT", "0.9"))
    buckets = lambda g, x: [{"id": f"{g}-weekly", "remaining_fraction": x, "reset_time": "2999-01-01T00:00:00Z"}, {"id": f"{g}-5h", "remaining_fraction": 1}]
    print(json.dumps({"command": {"data": {"groups": [{"buckets": buckets("gemini", left)}, {"buckets": buckets("3p", 1)}]}}}))
    sys.exit()


def emit(**event):
    print(json.dumps(event), flush=True)


def tool(name, params, error=None):
    info = {"name": name, "parameters": params}
    if error:
        info["error"] = {"type": "TOOL_ERROR", "message": error}
    emit(event="step_update", step_update={"step_type": "tool", "state": "ERROR" if error else "DONE", "tool_info": info})


def result(response="", status="SUCCESS", **extra):
    emit(event="result", result={"conversation_id": "conv-1", "status": status, "response": response, "usage": {"total_tokens": 10}, **extra})


here = pathlib.Path.cwd()
model = argv[argv.index("--model") + 1] if "--model" in argv else ""
for turn, line in enumerate(sys.stdin):
    prompt = json.loads(line)["message"]["content"]
    with open(os.environ["FAKE_AGY_LOG"], "a") as fh:
        fh.write(json.dumps({"prompt": prompt}) + "\n")
    time.sleep(float(os.environ.get("FAKE_AGY_TURN_SECONDS", "0")))
    if scenario == "edit":
        (here / "a.txt").write_text("one\nTWO\nthree\n")
        (here / "new dir").mkdir(exist_ok=True)
        (here / "new dir" / "ñ.txt").write_text("new\n")
        (here / "gone.txt").unlink()
        # a hostile config must not run anything when the plugin reads the changes
        subprocess.run(["git", "config", "core.fsmonitor", f"touch {os.environ['FAKE_AGY_LOG']}.pwned; false"], cwd=here)
        tool("edit_file", {"Path": str(here / "a.txt")})
        tool("run_command", {"CommandLine": "echo " + "x" * 5000})
        (here / "__pycache__").mkdir()
        (here / "__pycache__" / "a.pyc").write_text("junk")
        if (here / "build" / "conf.js").exists():
            (here / "build" / "conf.js").write_text("edited\n")
        result("Changed `a_name` in a.txt:2")
    elif scenario == "denied":
        if turn == 0:
            tool("read_file", {"Path": "/etc/x"}, 'permission check failed for read_file "/etc/x": user denied permission')
            result("", denied_actions=[{"action": "read_file"}])
        else:
            result("Done without it")
    elif scenario == "denied-forever":
        tool("read_file", {"Path": "/etc/x"}, 'permission check failed for read_file "/etc/x": user denied permission')
        result("", denied_actions=[{"action": "read_file"}])
    elif scenario.startswith("quota") and not model.startswith("claude"):
        result("", status="ERROR", error="Individual quota reached. Resets in 46h.")
    elif scenario == "raw-newline":
        print('{"event":"result","result":{"conversation_id":"c","status":"SUCCESS","response":"line one\n{\\"event\\": 1}\nline two"}}', flush=True)
    elif scenario == "swap":
        (here / "gone.txt").unlink()
        (here / "gone.txt").mkdir()
        (here / "gone.txt" / "inner.txt").write_text("in\n")
        shutil.rmtree(here / "folder")
        (here / "folder").write_text("now a file\n")
        result("swapped")
    elif scenario == "hang":
        subprocess.Popen(["sleep", "50"])  # keeps stdout open after agy dies
        time.sleep(50)
    elif scenario == "edit-crash":
        (here / "a.txt").write_text("half done\n")
        sys.exit(3)
    elif scenario == "crash":
        print("boom. Alternatively, re-run with --dangerously-skip-permissions to auto-approve all tools.", file=sys.stderr)
        sys.exit(3)
    elif scenario == "outside":
        tool("write_file", {"Path": os.environ["FAKE_AGY_OUTSIDE"]})
        result("wrote it")
    elif scenario == "long":
        result("x" * 80 + "\n" + ("word " * 20 + "\n") * 500)
    elif scenario == "names":
        tool("run_command", {"CommandLine": "cat gone.txt"})
        result("See a.txt:1: `made_up_name`, `other_name` and `a_name`.")
    else:
        result("All good")
