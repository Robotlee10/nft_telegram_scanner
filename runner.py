import os
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SERVICES = ("nft_telegram_scanner.py", "execution_worker.py")


def run_service(script_name):
    print(f"[Runner] Starting {script_name}...", flush=True)
    return subprocess.Popen(
        [sys.executable, "-u", os.path.join(BASE_DIR, script_name)],
        cwd=BASE_DIR,
    )


if __name__ == "__main__":
    print("==================================================")
    print(" Starting NFT Telegram Scanner Supervisor")
    print("==================================================")

    processes = {name: run_service(name) for name in SERVICES}
    restart_delay = {name: 5 for name in SERVICES}
    started_at = {name: time.monotonic() for name in SERVICES}
    restart_at = {}

    try:
        while True:
            now = time.monotonic()
            for name in SERVICES:
                process = processes[name]
                if process is not None and process.poll() is not None:
                    # Back off when a service crash-loops (e.g. bad .env)
                    # instead of restarting it every 5 seconds forever.
                    if now - started_at[name] > 300:
                        restart_delay[name] = 5
                    print(
                        f"[Runner] {name} exited with code "
                        f"{process.returncode}. Restarting in "
                        f"{restart_delay[name]}s...",
                        flush=True,
                    )
                    restart_at[name] = now + restart_delay[name]
                    restart_delay[name] = min(restart_delay[name] * 2, 120)
                    processes[name] = None
                elif process is None and now >= restart_at.get(name, 0):
                    processes[name] = run_service(name)
                    started_at[name] = now
            time.sleep(2)
    except KeyboardInterrupt:
        for process in processes.values():
            if process is not None:
                process.terminate()
        sys.exit(0)
