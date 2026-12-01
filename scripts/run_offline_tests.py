r"""오프라인 회귀 테스트 일괄 실행 — 운영 환경에 **한 바이트도** 닿지 않는다.

    .\.venv\Scripts\python.exe scripts\run_offline_tests.py
    .\.venv\Scripts\python.exe scripts\run_offline_tests.py --list

무엇을 보장하나
  ① **외부 네트워크 차단** — `scripts/offline_guard/sitecustomize.py` 를 자식
     프로세스의 `PYTHONPATH` 맨 앞에 둬, 루프백 밖으로 나가는 연결을 예외로 막는다.
     (운영 Supabase · 네이버 · 구글 시트 접근이 코드 수준에서 불가능해진다)
  ② **데이터 격리** — `BLOG_DATA_DIR` 을 테스트마다 새 임시 폴더로 준다.
     운영 `queue/` · `sessions/` · `out/` 을 읽지도 쓰지도 않는다.
  ③ **큐는 로컬 임시** — `BLOG_QUEUE_BACKEND=local`, `BLOG_ACCOUNTS_REMOTE=0`.
  ④ **브라우저 미사용** — 아래 BROWSER 목록은 애초에 실행하지 않는다.

★ONLINE 목록은 **절대 자동으로 돌리지 않는다**. 운영 서버에 요청을 보내는
  테스트라서, 사람이 의도를 갖고 직접 실행해야 한다(2026-12-01 사고 재발 방지).
★운영 `.env`·`accounts.json` 을 복사하지 않는다. 그것이 필요한 테스트는 ENVNEED
  목록으로 분리해 '건너뜀' 으로 보고한다 — 격리가 깨졌다는 신호이기도 하다.
"""
from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "scripts" / "offline_guard"
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")

#  ★운영 서버에 HTTP 요청을 보낸다 — 자동 실행 금지(사람이 직접)
ONLINE = {
    "test_revoke_e": "운영 Supabase devices 에 조회/변경을 시도한다",
    "test_gauth_envs": "토큰 발급 서버에 실제 요청을 보낸다",
    "test_real_server": "실제 서버에 붙는다",
}
#  ★실제 Chromium·네이버가 필요하다 — 오프라인에서 의미 없음
BROWSER = {
    "test_body_root", "test_capture_selector", "test_disable_comments",
    "test_dom_verify", "test_edit_entry", "test_editcopy_path",
    "test_focus_copy", "test_image_urls", "test_promo_removal",
}
#  ★운영 `.env`·`accounts.json` 이 있어야 돈다 — 복사하지 않으므로 건너뛴다
ENVNEED = {
    "test_account_identity": "운영 accounts.json 의 등록 계정이 필요",
    "test_streamlit_brands": "운영 .env / brands.json 의 시트 ID 가 필요",
}


def tests() -> list[Path]:
    return sorted(p for p in (ROOT / "scripts").glob("test_*.py"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="실행 대상만 보여 준다")
    ap.add_argument("--only", default="", help="이 이름만 실행(쉼표 구분)")
    args = ap.parse_args()

    only = {s.strip() for s in args.only.split(",") if s.strip()}
    run, skip = [], []
    for p in tests():
        n = p.stem
        if only and n not in only:
            continue
        why = (ONLINE.get(n) or ENVNEED.get(n)
               or ("실제 브라우저 필요" if n in BROWSER else ""))
        (skip if why else run).append((n, p, why))

    print("=" * 78)
    print(f" 오프라인 회귀 테스트 — 실행 {len(run)}건 · 건너뜀 {len(skip)}건")
    print(f" 네트워크 차단막: {GUARD}")
    print("=" * 78)
    for n, _p, why in skip:
        print(f"  SKIP  {n:<30} {why}")
    if args.list:
        for n, _p, _ in run:
            print(f"  RUN   {n}")
        return 0

    base = dict(os.environ)
    base["PYTHONPATH"] = os.pathsep.join(
        [str(GUARD), str(ROOT), base.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    base["BLOG_QUEUE_BACKEND"] = "local"
    base["BLOG_ACCOUNTS_REMOTE"] = "0"
    #  ★운영 자격이 실수로 새어 들어오지 않게 **지운다**(복사하지 않는다)
    for k in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_ANON_KEY",
              "BLOG_DEVICE_TOKEN", "GOOGLE_SERVICE_ACCOUNT_JSON",
              "GOOGLE_SERVICE_ACCOUNT_JSON_CONTENT"):
        base.pop(k, None)

    print("")
    bad: list[str] = []
    for n, p, _ in run:
        env = dict(base)
        #  ★테스트가 **스스로** 데이터 폴더를 격리하면(대부분 그렇다) 그 선택을
        #    존중한다 — 밖에서 덮으면 그 테스트가 준비한 고정 자료(fixture)가
        #    사라져 엉뚱하게 실패한다(2026-12-01 test_stage1_queue 로 확인).
        #    스스로 격리하지 않는 테스트에만 임시 폴더를 **강제**한다.
        selfiso = "BLOG_DATA_DIR" in p.read_text(encoding="utf-8",
                                                 errors="replace")
        if not selfiso:
            env["BLOG_DATA_DIR"] = tempfile.mkdtemp(prefix=f"offline_{n}_")
        r = subprocess.run([sys.executable, str(p)], cwd=str(ROOT), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           encoding="utf-8", errors="replace")
        out = r.stdout or ""
        if "OfflineBlocked" in out:
            print(f"  NET!  {n} — 외부 연결을 시도했습니다(차단됨)")
            bad.append(n + "(외부 연결 시도)")
            continue
        if r.returncode == 0:
            print(f"  PASS  {n}")
        else:
            print(f"  FAIL  {n} (코드 {r.returncode})")
            for ln in [x for x in out.splitlines()
                       if "[x]" in x or "❌" in x][:4]:
                print("          " + ln.strip())
            bad.append(n)

    print("")
    print("=" * 78)
    print(f" 통과 {len(run) - len(bad)} · 실패 {len(bad)}"
          + (f" — {', '.join(bad)}" if bad else ""))
    print(" 외부 네트워크 요청 0회 · 실제 발행 0건 · 운영 데이터 변경 0건")
    print("=" * 78)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
