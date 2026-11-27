r"""배치 계획 — 큰 실행 1건을 **10개씩 순차 배치**로 쪼개 관리한다.

    25건  →  [10, 10, 5]      배치 하나가 끝나야 다음 배치를 시작한다(동시 실행 없음)
    배치와 배치 사이에는 **사람이 직접 네이버 로그인**을 한 번 더 한다
      → 한 브라우저 세션을 몇 시간씩 쓰지 않게 되어 훨씬 안정적이다.

★기존 구조는 그대로다. 이 모듈은 **큐 위에 얹은 얇은 진행표**일 뿐이다.
  · 실행은 예전처럼 `v2.run` / `v2.run_production` 이 큐를 통해 돈다.
  · 로그인도 예전처럼 `v2.session --login` 작업이다.
  · 여기서는 "다음에 무엇을 큐에 넣을지"만 기록한다(계획 파일 `queue/plans/<id>.json`).

상태(batch.status)
    pending    아직 시작 안 함
    login_wait 다음 배치 로그인 대기 — 사용자가 [로그인하고 이어서 실행] 을 눌러야 한다
    logging_in 로그인 작업이 큐에서 도는 중(로그인 창이 떠 있다)
    running    이 배치의 랜딩 작업이 도는 중
    done       이 배치 완료
    failed     이 배치 실패(계획 전체가 멈춘다)
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path

from .appdir import ROOT      # 개발 PC=프로젝트 폴더 / 설치본=%APPDATA%\BlogLandingAgent
PLANS_DIR = ROOT / "queue" / "plans"

# ★한 배치의 최대 건수. 화면에 노출하지 않는다(사용자는 총 건수만 입력한다).
BATCH_SIZE = 10

PENDING, LOGIN_WAIT, LOGGING_IN, RUNNING, DONE, FAILED, CANCELED = (
    "pending", "login_wait", "logging_in", "running", "done", "failed", "canceled")
# ★공통 오류(로그인 만료 · 브라우저 종료 · 시트 접근 불가)로 배치가 멈춘 상태.
#   행 단위 실패와 달리 **사람이 복구(재로그인)해야** 이어진다.
RECOVER_WAIT = "recover_wait"
OPEN_STATES = (PENDING, LOGIN_WAIT, LOGGING_IN, RUNNING, RECOVER_WAIT)

# `v2.run_production` 종료 코드
EXIT_OK = 0          # 전부 성공
EXIT_PARTIAL = 3     # ★행 단위 실패가 있었지만 나머지는 끝냈다 → 다음 배치로 계속
EXIT_STOPPED = 130   # 사용자가 중단


def split(total: int, size: int = BATCH_SIZE) -> list[int]:
    """25 → [10, 10, 5] · 23 → [10, 10, 3] · 8 → [8]."""
    total, size = max(0, int(total)), max(1, int(size))
    full, rest = divmod(total, size)
    return [size] * full + ([rest] if rest else [])


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_plan_id() -> str:
    return f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:4]}"


def _atomic_write(path: Path, text: str, tries: int = 5) -> None:
    """반쯤 쓰인 JSON 을 읽는 일이 없게 임시 파일에 쓰고 바꿔치기한다.

    ★윈도우에서는 파일 감시(에디터·백신·Streamlit watcher)가 잠깐 물고 있으면
      `os.replace` 가 WinError 5 로 실패한다. 몇 번 다시 시도하고, 그래도 안 되면
      그냥 덮어쓴다(계획 파일은 UI 진행표라 잠깐의 원자성보다 안 끊기는 게 중요하다).
    """
    import time

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    for i in range(max(1, tries)):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05 * (i + 1))
    try:
        path.write_text(text, encoding="utf-8")
    finally:
        try:
            tmp.unlink()
        except Exception:                                      # noqa: BLE001
            pass


def path_of(plan_id: str) -> Path:
    return PLANS_DIR / f"{plan_id}.json"


def create(job_dict: dict, total: int, *, title: str = "", brand: str = "",
           account: str = "", flow: str = "review", mode: str = "convert",
           size: int = BATCH_SIZE, device: str = "", auto: bool = False,
           rows=None) -> dict:
    """총 건수를 배치로 쪼갠 계획을 만든다(아직 아무것도 큐에 넣지 않는다).

    · `start` 는 **convert(기존 글 수정)** 에서만 이어서 센다. create/검수용은
      이미 처리한 행이 조회에서 빠지므로 항상 1 이다(기존 CLI 동작 그대로).
    · `auto=True` 면 배치가 끝날 때 **세션 확인을 거쳐 다음 배치로 이어서** 간다.
      기본은 `False` = 지금까지와 똑같은 수동 진행이다.
    · `rows` (실패 건 재실행) — 행 번호 목록을 주면 **10개 단위 배치를 유지한 채
      배치마다 자기 행만** 받는다. 예전에는 같은 목록이 모든 배치에 복사돼
      11건 이상이면 같은 행을 두 번 처리했다.
      ★오름차순으로 정렬해 둔다 — `v2.run_production` 은 지정 행을 **시트 순서**로
        처리하므로, 목록 순서와 처리 순서를 맞춰야 복구 계산이 어긋나지 않는다.
    """
    row_list = sorted({int(r) for r in (rows or [])
                       if str(r).strip().lstrip("-").isdigit()})
    if row_list:
        total = len(row_list)              # 행 목록이 있으면 그게 곧 총 건수다
    sizes = split(total, size)
    batches, done = [], 0
    for n, sz in enumerate(sizes, start=1):
        batches.append({
            "no": n, "size": sz,
            "start": (1 + done) if (flow == "production" and mode == "convert"
                                    and not row_list) else 1,
            "rows": row_list[done:done + sz],   # 빈 목록 = 예전처럼 건수로만 돈다
            "login_job": "", "run_job": "",
            "status": PENDING if n == 1 else LOGIN_WAIT,
            "published": 0, "published_rows": [], "error": "",
            "attempt": 0,            # 제출 시도 번호(멱등성 키에 들어간다)
            "auto_tried": False,     # ★이 배치에 자동 세션확인을 이미 걸었나
        })
        done += sz
    plan = {
        "id": new_plan_id(), "created_at": now_iso(), "title": title,
        "brand": brand, "account": account, "flow": flow, "mode": mode,
        "device": device,          # 이 계획을 실행할 PC(Agent)
        "auto": bool(auto),        # 자동 연속 실행인가(없으면 수동 = 기존 동작)
        "rev": 0,                  # 저장할 때마다 1 올라간다(탭 2개 충돌 판정)
        "total": int(total), "size": int(size), "sizes": sizes,
        "job": dict(job_dict or {}), "batches": batches, "index": 0,
        "status": RUNNING if batches else DONE,
    }
    save(plan)
    return plan


class PlanConflict(RuntimeError):
    """다른 화면(탭)이 이 계획을 먼저 진행시켰다 — 덮어쓰지 않는다."""


def save(plan: dict) -> dict:
    """계획을 저장한다. `rev` 를 1 올린다(어느 쪽이 더 최신인지 가리는 기준)."""
    plan["rev"] = int(plan.get("rev") or 0) + 1
    plan["updated_at"] = now_iso()
    _atomic_write(path_of(plan["id"]),
                  json.dumps(plan, ensure_ascii=False, indent=1))
    return plan


def save_checked(plan: dict, *, expect_rev=None) -> dict:
    """★디스크의 `rev` 가 내가 읽은 값과 같을 때만 저장한다(탭 2개 보호).

    같지 않으면 **쓰지 않고** `PlanConflict` 를 던진다 — 다른 탭이 이미 진행시킨
    상태를 내 판단으로 덮어쓰면 배치가 되돌아가거나 두 번 올라갈 수 있다.
    ★제출은 **결정적 멱등성 키**로 막으므로 여기서 멈춰도 작업이 새로 생기거나
      사라지지 않는다(같은 배치·같은 시도 = 같은 키 = 같은 작업).
    """
    want = int((plan.get("rev") if expect_rev is None else expect_rev) or 0)
    disk = get(plan.get("id") or "")
    if disk is not None and int(disk.get("rev") or 0) != want:
        raise PlanConflict(
            f"다른 화면이 이 계획을 먼저 진행시켰습니다 "
            f"(내가 본 rev={want} / 지금 rev={int(disk.get('rev') or 0)})")
    return save(plan)


def get(plan_id: str) -> dict | None:
    p = path_of(plan_id or "")
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:                                          # noqa: BLE001
        return None


def list_plans(limit: int = 10) -> list[dict]:
    PLANS_DIR.mkdir(parents=True, exist_ok=True)
    rows = []
    for p in PLANS_DIR.glob("*.json"):
        try:
            rows.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:                                      # noqa: BLE001
            continue
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:limit]


def current(plan: dict) -> dict | None:
    """지금 처리 중인 배치."""
    i = int(plan.get("index") or 0)
    batches = plan.get("batches") or []
    return batches[i] if 0 <= i < len(batches) else None


def done_count(plan: dict) -> int:
    return sum(int(b.get("size") or 0) for b in (plan.get("batches") or [])
               if b.get("status") == DONE)


def is_open(plan: dict | None) -> bool:
    return bool(plan) and plan.get("status") in OPEN_STATES


def summary(plan: dict) -> str:
    sizes = plan.get("sizes") or []
    i = int(plan.get("index") or 0)
    return (f"{plan.get('total')}건 = " + " + ".join(str(s) for s in sizes)
            + f"  (배치 {min(i + 1, len(sizes))}/{len(sizes)})")


def cancel(plan: dict) -> dict:
    plan["status"] = CANCELED
    for b in plan.get("batches") or []:
        if b.get("status") in OPEN_STATES:
            b["status"] = CANCELED
    return save(plan)


def job_for(plan: dict, batch: dict) -> dict:
    """이 배치에서 큐에 넣을 Job dict — 건수/시작번호/대상 행만 갈아끼운다.

    ★행 목록이 있는 배치는 `--rows` 로 **그 배치의 행만** 넘긴다
      (`v2.run_production` 은 `--rows` 가 있으면 count·start 를 무시한다).
      목록이 없으면 예전과 똑같다.
    """
    job = dict(plan.get("job") or {})
    job["count"] = int(batch.get("size") or 0)
    rows = [int(r) for r in (batch.get("rows") or [])]
    if rows:
        job["rows"] = ",".join(str(r) for r in rows)
        job["count"] = len(rows)
        if plan.get("flow") == "production":
            job["start"] = 1
    elif plan.get("flow") == "production":
        job["start"] = int(batch.get("start") or 1)
    return job

# ── 상태 전이 ────────────────────────────────────────────────────
#   큐를 직접 알지 못한다. 두 함수를 받아서 판단만 한다(테스트가 쉬워진다).
#     job_status(job_id) -> (status, record)      큐에서 작업 상태를 읽는다
#     submit_run(batch)  -> job_id                그 배치 실행을 큐에 넣는다
JOB_DONE = "done"
JOB_BAD = ("failed", "canceled")


def advance(plan: dict, *, job_status, submit_run, submit_check=None,
            done_rows=None) -> tuple[dict, bool]:
    """계획을 한 칸 진행시킨다. `(plan, 바뀌었나)`.

    · 첫 배치           → 바로 실행([실행 준비]에서 방금 로그인했으므로)
    · 로그인 끝남       → **그 배치 실행을 이어서** 큐에 넣는다
    · 배치 실행 끝남    → 다음 배치는 `login_wait` 로 둔다
    ★언제나 **한 배치만** 큐에 올라간다 — 동시에 도는 일이 없다.

    자동 연속 실행(`plan["auto"]`) — 2026-11-27
      `login_wait` 에서 `submit_check(batch)` 로 **세션 확인 작업**을 한 번 걸고
      `logging_in` 으로 넘긴다. 그 뒤는 **기존 분기 그대로**다
      (끝나면 실행 / 실패·취소면 `login_wait` 로 되돌아가 사람이 누른다).
      ★자동 요청은 **배치당 한 번**(`auto_tried`)이고, `error` 가 남아 있는
        배치에는 걸지 않는다 — 실패·취소·등록실패 뒤 같은 요청이 반복되는 것을
        막는다. 수동 버튼(`mark_logging_in`)이 `error` 를 지우면 그 배치부터
        다시 이어진다.
      ★`submit_check` 가 없거나 `auto` 가 아니면 **예전과 100% 같다.**

    `done_rows(job_id) -> [행번호]` — 그 배치가 **실제로 발행을 끝낸 시트 행**.
      복구(`prepare_retry`)가 개수로 자르지 않고 이 목록으로 대상을 고른다.
    """
    if not is_open(plan):
        return plan, False
    batch = current(plan)
    if batch is None:
        plan["status"] = DONE
        return plan, True

    if batch["status"] == PENDING:
        batch["run_job"] = submit_run(batch)
        batch["status"] = RUNNING
        return plan, True

    if batch["status"] == LOGIN_WAIT:
        #  ★수동 모드 · 자동 1회 소진 · 직전 오류 → **아무것도 하지 않는다**(사람 대기).
        if (not plan.get("auto")) or submit_check is None \
                or batch.get("auto_tried") or batch.get("error"):
            return plan, False
        #  ★먼저 세워 둔다 — 등록이 실패해도 같은 요청을 반복하지 않는다.
        batch["auto_tried"] = True
        try:
            jid = submit_check(batch)
        except Exception as exc:                               # noqa: BLE001
            batch["error"] = f"세션 확인 작업을 등록하지 못했습니다 — {exc}"[:300]
            return plan, True          # 상태를 저장해 자동 요청을 끝낸다
        batch["login_job"] = jid
        batch["status"] = LOGGING_IN
        return plan, True

    if batch["status"] == LOGGING_IN:
        state, rec = job_status(batch.get("login_job") or "")
        if state == JOB_DONE:
            batch["run_job"] = submit_run(batch)
            batch["status"] = RUNNING
            return plan, True
        if state in JOB_BAD:
            batch["status"] = LOGIN_WAIT          # 다시 누를 수 있게 되돌린다
            batch["error"] = str(rec.get("error")
                                 or "로그인이 끝나지 않았습니다")[:200]
            return plan, True
        return plan, False

    if batch["status"] == RUNNING:
        state, rec = job_status(batch.get("run_job") or "")
        if state not in (JOB_DONE,) + JOB_BAD:
            return plan, False
        code = rec.get("exit_code")
        batch["published"] = len(rec.get("published") or [])
        #  ★**실제로 발행을 끝낸 시트 행 번호**를 남긴다 — 복구 때 개수로 자르지
        #    않고 이 목록으로 대상을 고른다(행이 한 칸씩 밀리는 사고를 막는다).
        if done_rows is not None:
            try:
                got = [int(r) for r in (done_rows(batch.get("run_job") or "") or [])]
            except Exception:                                  # noqa: BLE001
                got = []
            if got:
                batch["published_rows"] = got

        # ① 전부 성공 · ② 행 단위 실패만 있었다(exit 3) → **배치는 끝난 것**으로 보고
        #    다음 배치로 넘어간다. 행 실패가 배치·계획을 막지 않는다.
        if state == JOB_DONE or code == EXIT_PARTIAL:
            batch["status"] = DONE
            if code == EXIT_PARTIAL:
                batch["error"] = "일부 건 실패(나머지는 완료)"
            plan["index"] = int(plan.get("index") or 0) + 1
            if plan["index"] >= len(plan.get("batches") or []):
                plan["status"] = DONE
            return plan, True

        # ③ 사용자가 중단
        if code == EXIT_STOPPED or state == "canceled":
            batch["status"] = CANCELED
            plan["status"] = CANCELED
            return plan, True

        # ④ 공통 오류 → 계획을 실패로 끝내지 않고 **복구 대기**로 멈춘다.
        batch["status"] = RECOVER_WAIT
        batch["error"] = str(rec.get("error") or "실행이 중간에 멈췄습니다")[:300]
        return plan, True
    return plan, False


def prepare_retry(plan: dict, *, done_rows=None) -> dict:
    """복구 대기 중인 배치를 **이미 발행된 것은 건너뛰고** 다시 시작하게 만든다.

    대상을 고르는 기준 (2026-11-27)
      · 행 목록이 있는 배치 → **실제로 발행을 끝낸 행 번호를 빼고** 남은 행만.
        개수로 자르지 않으므로 행이 밀리지 않는다.
      · 행 목록이 없으면    → 완료 행 번호의 **개수**(없으면 발행 URL 수)만큼
        줄인다(검수용은 행 번호가 이벤트에 없다).
      · convert 는 그만큼 `start` 를 민다(기존 동작).

    ★잔여가 **0 이면 추가 발행을 하지 않는다** — 그 배치를 완료로 보고 다음으로
      넘어간다. 예전에는 `max(1, …)` 때문에 10건을 다 발행한 뒤 복구하면
      **의도치 않은 1건이 더 발행**됐다.
    ★여기서 보는 '완료' 는 **발행 완료**다. 시트 기록 성공과는 다른 사실이며,
      시트 기록 실패는 화면에 따로 표시한다(재발행하지 않는다).
    """
    batch = current(plan)
    if batch is None:
        return plan
    rows_all = [int(r) for r in (batch.get("rows") or [])]
    src_rows = (batch.get("published_rows") or []) if done_rows is None else done_rows
    done = sorted({int(r) for r in (src_rows or [])})
    #  ★이 배치의 제출 시도 번호를 올린다 — 멱등성 키가 달라져 **다시 실행된다**.
    batch["attempt"] = int(batch.get("attempt") or 0) + 1
    if rows_all:
        remain_rows = [r for r in rows_all if r not in set(done)]
        remain = len(remain_rows)
    else:
        remain_rows = []
        done_n = len(done) or int(batch.get("published") or 0)
        remain = max(0, int(batch.get("size") or 0) - done_n)

    if remain == 0:
        #  ★발행은 다 끝났다 → 추가 발행 없이 이 배치를 완료로 둔다.
        #    `size`·`published` 는 **그대로 둔다**(진행률이 줄어들면 안 된다).
        batch["status"] = DONE
        batch["run_job"] = ""
        batch["error"] = "발행은 모두 끝났습니다(시트 기록은 따로 확인하세요)"
        plan["index"] = int(plan.get("index") or 0) + 1
        if plan["index"] >= len(plan.get("batches") or []):
            plan["status"] = DONE
        return save(plan)

    if rows_all:
        batch["rows"] = remain_rows
    elif plan.get("flow") == "production" and plan.get("mode") == "convert":
        batch["start"] = (int(batch.get("start") or 1)
                          + (int(batch.get("size") or 0) - remain))
    batch["size"] = remain
    batch["published"] = 0
    batch["published_rows"] = []
    batch["run_job"] = ""
    batch["error"] = ""                   # 수동 복구를 눌렀다 → 자동 게이트 해제
    batch["auto_tried"] = False
    batch["status"] = LOGIN_WAIT          # 재로그인 후 이어서 실행
    return save(plan)


def mark_logging_in(plan: dict, login_job_id: str) -> dict:
    """이 배치의 로그인 작업을 걸어 둔다(사용자가 버튼을 눌렀을 때)."""
    batch = current(plan)
    if batch is not None:
        batch["login_job"] = login_job_id
        batch["status"] = LOGGING_IN
        batch["error"] = ""
    return save(plan)

