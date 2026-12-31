"""Local incident tracking. No model calls during normal monitoring."""
import json
import os
from pathlib import Path
import subprocess
import time
from uuid import UUID, uuid4

from filelock import FileLock


ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "state" / "codex_recovery.json"
STATE = ROOT / "state" / "codex_incident.json"
DELAY = 30 * 60
RETRY_DELAY = 5 * 60
MAX_ATTEMPTS = 2
MESSAGE = (
    "AlertBeacon 本機監控偵測星夢查房持續異常滿 30 分鐘。請先核對最新心跳、"
    "token_events 與查房時間，已恢復、暫停、沒有有效航程或同次已處理就停止。"
    "未恢復請依本聊天室原有授權處理一次：服務停止才重啟，登入失效才用原分頁"
    "重登星夢原會員並處理登入 CAPTCHA，只有 406 不要盲目重登。"
    "確認新查房 HTTP 200 再回報。不要訂房、付款、扣點、傳送外部訊息或輸出機密。"
)


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def cleared_at(path):
    if not path.exists():
        return 0
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 262144))
        for line in reversed(stream.readlines()):
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if event.get("event") == "token_update_accepted":
                break
            if event.get("event") == "tokens_cleared":
                return float(event["ts"])
    return 0


def observe(now, previous, monitors, enabled, bot_ok, heartbeat, cleared):
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    active = [m for m in monitors if m.get("enabled") and
              (m.get("departure_date") or m.get("date") or "") >= today]
    fresh = 0 <= now - float(heartbeat.get("ts") or 0) < 180
    if not enabled or not active or (fresh and heartbeat.get("status") == "paused"):
        return {"paused": True}
    # A fresh login loss must not inherit a previous partial outage's claim.
    if cleared and cleared > previous.get("cleared", 0) and not previous.get("paused"):
        previous = {}
    prior = previous.get("issues", {})
    issues = {}
    if not bot_ok:
        issues["bot"] = prior.get("bot", now)
    if not fresh:
        issues["heartbeat"] = prior.get("heartbeat", now)
    for m in active:
        key = json.dumps([m.get("departure_date") or m.get("date"), m.get("itinerary_name"),
                          m.get("departure_port"), m.get("lang"), m.get("max_pax")])
        try:
            stamp = time.mktime(time.strptime(m.get("last_check_at"), "%Y-%m-%d %H:%M:%S"))
        except (TypeError, ValueError):
            stamp = 0
        if m.get("last_http") == 200 and 0 <= now - stamp < 180 and stamp > cleared:
            continue
        start = now
        if not previous.get("paused") and stamp <= cleared <= now and cleared > 0:
            start = cleared
        issues[key] = prior.get(key, start)
    if not issues:
        return {}
    # Continue an incident only while an original failing check remains down.
    remaining = [k for k in previous.get("affected", []) if k in issues]
    state = dict(previous) if remaining else {}
    if remaining:
        state["affected"] = remaining
    state.update(issues=issues, since=min(issues.values()), cleared=cleared)
    return state


def dispatch(config, incident):
    executable = Path(config["executable"])
    if not executable.is_file():
        # Desktop updates install the CLI in a new version directory.
        directory = Path(os.environ["LOCALAPPDATA"]) / "OpenAI" / "Codex" / "bin"
        executable = max(directory.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime)
    if not executable.is_file() or executable.name.lower() != "codex.exe":
        raise FileNotFoundError("Codex CLI unavailable")
    thread = str(UUID(config["thread"]))
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # Use only the local control socket, never a network listener.
    probe = subprocess.run([str(executable), "app-server", "daemon", "version"],
                           capture_output=True, timeout=8, creationflags=flags)
    if probe.returncode:
        subprocess.Popen([str(executable), "app-server", "--listen", "unix://"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags)
        time.sleep(2)
    message = (f"先在 AlertBeacon 執行 .\\.venv\\Scripts\\python.exe cruise_recovery.py claim {incident}。"
               "只有輸出 CLAIMED 才繼續，否則停止，不重複處理。" + MESSAGE)
    result = subprocess.run(
        [str(executable), "queue", "--thread", thread, "--message", message, "--resume"],
        cwd=ROOT, capture_output=True, timeout=25, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        return "failed"
    if b"could not resume" in (result.stderr + result.stdout).lower():
        return "queued_only"
    return "resume_requested"


def save(data):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, STATE)


def claim(incident):
    with FileLock(str(STATE) + ".lock", timeout=5):
        state = read(STATE) if STATE.exists() else {}
        if (not incident or state.get("incident") != incident or state.get("claimed_at")
                or not CONFIG.exists() or not read(CONFIG).get("enabled")):
            return False
        state["claimed_at"] = time.time()
        save(state)
        return True


def check(features, bot_ok):
    if not CONFIG.exists():
        return
    config = read(CONFIG)
    with FileLock(str(STATE) + ".lock", timeout=1):
        now = time.time()
        old = read(STATE) if STATE.exists() else {}
        hb = ROOT / "state" / "heartbeat_cruise_daemon.json"
        state = observe(now, old, read(ROOT / "monitors_cruise.json"),
                        config.get("enabled") and features.get("cruise_daemon") and features.get("bot_server"),
                        bot_ok, read(hb) if hb.exists() else {},
                        cleared_at(ROOT / "state" / "token_events.jsonl"))
        if state != old:
            save(state)
        if ("since" not in state or now - state["since"] < DELAY or state.get("claimed_at")
                or state.get("attempts", 0) >= MAX_ATTEMPTS
                or now - state.get("attempted", 0) < RETRY_DELAY):
            return
        if "incident" not in state:
            state["incident"] = uuid4().hex
            state["affected"] = [k for k, start in state["issues"].items() if now - start >= DELAY]
        incident = state["incident"]
        state.update(attempted=now, attempts=state.get("attempts", 0) + 1, result="unknown")
        save(state)
    # The receiver can acknowledge while the CLI is still waiting for resume.
    try:
        result = dispatch(config, incident)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result = type(error).__name__
    with FileLock(str(STATE) + ".lock", timeout=5):
        current = read(STATE)
        if current.get("incident") == incident and current.get("attempted") == now:
            current["result"] = result
            save(current)
    print("[WATCHDOG] Codex recovery:", result, flush=True)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["claim"])
    parser.add_argument("incident")
    print("CLAIMED" if claim(parser.parse_args().incident) else "SKIP")
