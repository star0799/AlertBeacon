"""Local incident tracking. No model calls during normal monitoring."""
import json
import os
from pathlib import Path
import subprocess
import time
from uuid import UUID

from filelock import FileLock


ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "state" / "codex_recovery.json"
STATE = ROOT / "state" / "codex_incident.json"
DELAY = 30 * 60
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
    active = [m for m in monitors if m.get("enabled") and m.get("date", "") >= today]
    if not enabled or not active or heartbeat.get("status") == "paused":
        return {"disabled_at": now} if "disabled_at" not in previous else previous
    successes = [m.get("last_check_at") or "" for m in active if m.get("last_http") == 200]
    latest = max(successes, default="")
    stamp = time.mktime(time.strptime(latest, "%Y-%m-%d %H:%M:%S")) if latest else 0
    online = bot_ok and now - float(heartbeat.get("ts", 0)) < 180
    if online and now - stamp < 180 and stamp > cleared:
        return {}
    start = cleared if stamp <= cleared and cleared > previous.get("disabled_at", 0) else now
    if previous.get("since") and stamp <= previous["since"]:
        return previous
    return {"since": min(now, start)}


def dispatch(config):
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
    result = subprocess.run(
        [str(executable), "queue", "--thread", thread, "--message", MESSAGE, "--resume"],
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


def check(features, bot_ok):
    if not CONFIG.exists():
        return
    config = read(CONFIG)
    if not config.get("enabled"):
        return
    with FileLock(str(STATE) + ".lock", timeout=1):
        now = time.time()
        old = read(STATE) if STATE.exists() else {}
        hb = ROOT / "state" / "heartbeat_cruise_daemon.json"
        state = observe(now, old, read(ROOT / "monitors_cruise.json"),
                        features.get("cruise_daemon") and features.get("bot_server"),
                        bot_ok, read(hb) if hb.exists() else {},
                        cleared_at(ROOT / "state" / "token_events.jsonl"))
        if state != old:
            save(state)
        if "since" not in state or now - state["since"] < DELAY or state.get("attempted"):
            return
        # Claim before queueing. A CLI timeout may still have queued the message.
        state.update(attempted=now, result="unknown")
        save(state)
        try:
            state["result"] = dispatch(config)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            state["result"] = type(error).__name__
        save(state)
        print("[WATCHDOG] Codex recovery:", state["result"], flush=True)
