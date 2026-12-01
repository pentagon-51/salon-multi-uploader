#!/usr/bin/env python3
"""
미용실 멀티업로더 — Windows / macOS 공용 스플래시 런처 (launcher.py)
- 검은 CMD 창 대신 파이썬 내장 tkinter/ttk 카드형 미니 로딩창을 표시합니다.
- 1) 배포판 자동 업데이트 확인·적용(스플래시 창 내부 진행률 표시)
  2) 기존 8765 포트 실행 세션 안전 정리
  3) app_server.py 백그라운드 실행 (Windows pythonw.exe + CREATE_NO_WINDOW)
  4) 대시보드 브라우저 자동 오픈 후 스플래시 창 종료
- tkinter를 사용할 수 없는 환경에서는 콘솔 폴백으로 동일 로직을 안전 실행합니다.
"""

import os
import re
import sys
import json
import time
import queue
import threading
import subprocess
import webbrowser
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
APP_URL = "http://127.0.0.1:8765"
STATUS_URL = f"{APP_URL}/api/status"
APP_SERVER_PATH = os.path.join(BASE_DIR, "app_server.py")
APP_LOG_PATH = os.path.join(BASE_DIR, "app.log")


def _read_local_version():
    vpath = os.path.join(BASE_DIR, "version.json")
    try:
        with open(vpath, "r", encoding="utf-8") as f:
            v = str(json.load(f).get("version") or "").strip().lstrip("vV")
            if v:
                return v
    except Exception:
        pass
    return ""


def _win_no_window_kwargs():
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _resolve_server_python():
    """Windows에서는 pythonw.exe 우선 선택, 그 외에는 현재 sys.executable 사용."""
    py_exe = sys.executable or "python3"
    if sys.platform == "win32":
        base_name = os.path.basename(py_exe).lower()
        if base_name == "python.exe":
            cand = os.path.join(os.path.dirname(py_exe), "pythonw.exe")
            if os.path.isfile(cand):
                return cand
    return py_exe


def _cleanup_port_8765():
    """기존에 127.0.0.1:8765 포트를 사용 중인 이전 app_server.py 프로세스 안전 정리."""
    my_pid = os.getpid()
    killed = False
    try:
        if sys.platform == "win32":
            proc = subprocess.run(
                ["netstat", "-ano"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=6,
                **_win_no_window_kwargs(),
            )
            pids = set()
            for line in (proc.stdout or "").splitlines():
                if ":8765 " in line and "LISTENING" in line.upper():
                    parts = line.split()
                    if parts and parts[-1].isdigit():
                        pid = int(parts[-1])
                        if pid not in (0, my_pid):
                            pids.add(pid)
            for pid in pids:
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    **_win_no_window_kwargs(),
                )
                killed = True
        else:
            proc = subprocess.run(
                ["lsof", "-ti", ":8765"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            )
            for tok in re.split(r"\s+", (proc.stdout or "").strip()):
                if tok.isdigit():
                    pid = int(tok)
                    if pid != my_pid:
                        try:
                            os.kill(pid, 15)
                            killed = True
                        except Exception:
                            pass
    except Exception:
        pass
    if killed:
        time.sleep(0.7)


def _start_app_server():
    """app_server.py를 백그라운드 프로세스로 실행하고 app.log에 출력 기록."""
    py_exe = _resolve_server_python()
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    log_f = open(APP_LOG_PATH, "wb")
    popen_kwargs = {
        "cwd": BASE_DIR,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": log_f,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen([py_exe, APP_SERVER_PATH], **popen_kwargs)
    finally:
        try:
            log_f.close()
        except Exception:
            pass
    return proc


def _wait_server_ready(proc, max_wait_sec=12.0):
    """http://127.0.0.1:8765/api/status 응답이 올 때까지 최대 max_wait_sec 동안 0.3초 간격 대기."""
    deadline = time.time() + max(3.0, float(max_wait_sec))
    while time.time() < deadline:
        try:
            req = urllib.request.Request(STATUS_URL, headers={"Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=1.2) as resp:
                if 200 <= getattr(resp, "status", 200) < 300:
                    return True
        except Exception:
            pass
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.3)
    return False


def _read_tail_log(lines=15):
    try:
        with open(APP_LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.read().splitlines()
        tail = all_lines[-lines:]
        return "\n".join(tail).strip() or "(app.log 내용이 비어 있습니다)"
    except Exception as e:
        return f"(app.log 읽기 실패: {e})"


def _run_launch_sequence(report_fn):
    """4단계 런처 시퀀스 실행. 성공 시 (True, ''), 실패 시 (False, error_detail) 반환."""
    # 1단계: 최신 버전 업데이트 확인 및 적용 (배포판 전용 · .git 존재 마스터 PC 보호)
    report_fn(15, "🔍 최신 버전 업데이트 확인 중...")
    if not os.path.exists(os.path.join(BASE_DIR, ".git")):
        try:
            import auto_updater

            res = auto_updater.check_public_update(timeout=5)
            if res.get("ok") and res.get("has_update"):
                rv = res.get("remote_version") or ""
                report_fn(20, f"🔄 새 버전(v{rv}) 자동 업데이트 중...")

                def _upd_report(pct, msg):
                    mapped = 20 + int(max(0, min(100, int(pct))) * 0.45)
                    report_fn(mapped, f"🔄 v{rv} 업데이트: {msg}")

                auto_updater.apply_public_update(report=_upd_report)
        except Exception:
            pass

    # 2단계: 기존 실행 세션 정리
    report_fn(70, "🧹 기존 실행 세션 정리 중...")
    _cleanup_port_8765()

    # 3단계: app_server.py 백그라운드 시작 & 준비 대기
    report_fn(85, "🚀 미용실 멀티업로더 서버 시작 중...")
    if not os.path.isfile(APP_SERVER_PATH):
        return False, f"app_server.py 파일을 찾을 수 없습니다.\n경로: {APP_SERVER_PATH}"

    try:
        proc = _start_app_server()
    except Exception as e:
        return False, f"서버 프로세스 실행 실패: {e}\n\n{_read_tail_log(15)}"

    if not _wait_server_ready(proc, max_wait_sec=12.0):
        return False, f"서버 시작에 실패했습니다. 아래 최근 로그를 확인해 주세요:\n\n{_read_tail_log(15)}"

    # 4단계: 브라우저 열기
    report_fn(100, "✅ 준비 완료! 브라우저를 여는 중...")
    try:
        webbrowser.open(APP_URL)
    except Exception:
        pass
    time.sleep(0.5)
    return True, ""


def _run_with_splash_gui():
    import tkinter as tk
    from tkinter import ttk, messagebox

    root = tk.Tk()
    root.title("미용실 멀티업로더")
    root.resizable(False, False)
    root.configure(bg="#ffffff")

    # 창 아이콘 적용 (assets/salon_uploader.ico 또는 assets/favicon.png)
    ico_path = os.path.join(BASE_DIR, "assets", "salon_uploader.ico")
    png_path = os.path.join(BASE_DIR, "assets", "favicon.png")
    icon_photo_ref = [None]
    try:
        if sys.platform == "win32" and os.path.isfile(ico_path):
            root.iconbitmap(ico_path)
        elif os.path.isfile(png_path):
            icon_photo_ref[0] = tk.PhotoImage(file=png_path)
            root.iconphoto(True, icon_photo_ref[0])
    except Exception:
        pass

    win_w, win_h = 420, 170
    screen_w = root.winfo_screenwidth()
    screen_h = root.winfo_screenheight()
    pos_x = max(0, (screen_w - win_w) // 2)
    pos_y = max(0, (screen_h - win_h) // 2)
    root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
    root.attributes("-topmost", True)

    font_family = "Malgun Gothic" if sys.platform == "win32" else "Apple SD Gothic Neo"

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure(
        "Modern.Horizontal.TProgressbar",
        troughcolor="#e2e8f0",
        background="#2563eb",
        bordercolor="#e2e8f0",
        lightcolor="#2563eb",
        darkcolor="#2563eb",
        thickness=10,
    )

    card = tk.Frame(root, bg="#ffffff", padx=24, pady=20)
    card.pack(fill="both", expand=True)

    ver = _read_local_version()
    title_row = tk.Frame(card, bg="#ffffff")
    title_row.pack(fill="x", pady=(0, 6))
    tk.Label(
        title_row,
        text="미용실 멀티업로더",
        font=(font_family, 13, "bold"),
        fg="#0f172a",
        bg="#ffffff",
    ).pack(side="left")
    if ver:
        tk.Label(
            title_row,
            text=f"v{ver}",
            font=(font_family, 9, "bold"),
            fg="#2563eb",
            bg="#eff6ff",
            padx=7,
            pady=2,
        ).pack(side="right")

    status_var = tk.StringVar(value="🔍 최신 버전 업데이트 확인 중...")
    tk.Label(
        card,
        textvariable=status_var,
        font=(font_family, 10),
        fg="#334155",
        bg="#ffffff",
        anchor="w",
        justify="left",
        wraplength=370,
    ).pack(fill="x", pady=(4, 14))

    bar = ttk.Progressbar(
        card,
        orient="horizontal",
        length=372,
        mode="determinate",
        maximum=100,
        style="Modern.Horizontal.TProgressbar",
    )
    bar.pack(fill="x", pady=(0, 6))
    bar["value"] = 10

    pct_var = tk.StringVar(value="10%")
    tk.Label(
        card,
        textvariable=pct_var,
        font=(font_family, 9, "bold"),
        fg="#64748b",
        bg="#ffffff",
        anchor="e",
    ).pack(fill="x")

    msg_queue = queue.Queue()

    def report_fn(pct, text):
        msg_queue.put(("progress", int(pct), str(text)))

    def worker():
        ok, err_detail = _run_launch_sequence(report_fn)
        msg_queue.put(("done", ok, err_detail))

    def poll():
        try:
            while True:
                kind, a, b = msg_queue.get_nowait()
                if kind == "progress":
                    bar["value"] = a
                    pct_var.set(f"{a}%")
                    status_var.set(b)
                elif kind == "done":
                    ok, err_detail = a, b
                    if not ok:
                        root.attributes("-topmost", False)
                        messagebox.showerror("미용실 멀티업로더 실행 오류", err_detail, parent=root)
                    root.destroy()
                    return
        except queue.Empty:
            pass
        root.after(50, poll)

    threading.Thread(target=worker, daemon=True).start()
    root.after(50, poll)
    root.mainloop()


def _run_console_fallback():
    def report_fn(pct, text):
        print(f"[{pct:3d}%] {text}", flush=True)

    ok, err_detail = _run_launch_sequence(report_fn)
    if not ok:
        print(f"\n❌ 실행 오류:\n{err_detail}", flush=True)
        sys.exit(1)


def main():
    os.chdir(BASE_DIR)
    try:
        _run_with_splash_gui()
    except Exception:
        _run_console_fallback()


if __name__ == "__main__":
    main()
