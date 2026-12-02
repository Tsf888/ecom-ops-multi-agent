#!/usr/bin/env python3
import http.client
import json
import os
import socket
import threading
import time
import webbrowser

import uvicorn

HOST, PORT = "127.0.0.1", 8000
URL = f"http://{HOST}:{PORT}/"


def ready():
    conn = http.client.HTTPConnection(HOST, PORT, timeout=0.5)
    try:
        conn.request("GET", "/api/health")
        result = conn.getresponse()
        return result.status == 200 and json.load(result).get("application") == "ecom-ops"
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def open_when_ready():
    for _ in range(150):
        if ready():
            if os.getenv("ECOM_OPEN_BROWSER", "1") == "1":
                webbrowser.open(URL)
            return
        time.sleep(0.1)


if __name__ == "__main__":
    with socket.socket() as probe:
        in_use = probe.connect_ex((HOST, PORT)) == 0
    if in_use:
        if not ready():
            raise SystemExit("8000 端口已由其他服务占用。")
        open_when_ready()
    else:
        print(f"离线演练台 {URL}   在此窗口按 Ctrl+C 停止。", flush=True)
        threading.Thread(target=open_when_ready, daemon=True).start()
        uvicorn.run("ecom_ops.api:app", host=HOST, port=PORT)
