#!/bin/bash
cd "$(dirname "$0")" || exit 1

echo ""
echo "================================================================"
echo "  [미용실 멀티업로더] 실행 중..."
echo "================================================================"
echo ""

find_python() {
  for cand in /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 python3 /usr/bin/python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >/dev/null 2>&1; then
        command -v "$cand"
        return 0
      fi
    fi
  done
  return 1
}

PYTHON_BIN="$(find_python)"
if [ -z "$PYTHON_BIN" ]; then
  echo "❌ 파이썬이 설치되어 있지 않습니다. 먼저 [2-1. 맥북 최초설치.command]를 실행해 주세요."
  read -r -p "내용을 확인한 뒤 엔터를 누르면 창이 닫힙니다..."
  exit 1
fi

# 전용 스플래시 런처(업데이트 확인 -> 기존 세션 정리 -> 서버 시작 -> 브라우저 자동 열기) 실행
"$PYTHON_BIN" "launcher.py"
LAUNCH_EXIT=$?
if [ "$LAUNCH_EXIT" -ne 0 ]; then
  echo "❌ 프로그램 실행 중 오류가 발생했습니다. 아래 최근 로그를 확인해 주세요:"
  echo "----------------------------------------------------------------"
  tail -n 15 "app.log" 2>/dev/null || true
  echo "----------------------------------------------------------------"
  read -r -p "내용을 확인한 뒤 엔터를 누르면 창이 닫힙니다..."
  exit 1
fi

nohup sh -c 'sleep 0.4; osascript -e "tell application \"Terminal\" to close front window"' >/dev/null 2>&1 &
exit 0
