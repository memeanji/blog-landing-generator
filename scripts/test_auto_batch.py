r"""자동 연속 실행 검증 — 상태 전이 · 중복 등록 · 복구 (2026-11-27)

    .\.venv\Scripts\python.exe scripts\test_auto_batch.py

★격리 — 브라우저·네이버·구글 시트·운영 큐·운영 Supabase·운영 세션을 **전혀**
  건드리지 않는다. `BLOG_DATA_DIR` 을 임시 폴더로 돌려 계획 파일도 그 안에만
  만든다(운영 `queue/plans` 를 읽지도 쓰지도 않는다).
★화면 코드는 **실행하지 않고** `streamlit_app.py` 에서 함수만 꺼내 쓴다
  (`scripts/test_stage9_b1_budget.py` 와 같은 방식).

검증 항목 (사용자 요청 ①~⑫)
  ① 자동 체인 — 50건이 10×5 로 **사람 조작 없이** 이어진다
  ② 수동 모드는 `login_wait` 에서 멈춘다(회귀)
  ③ 세션 확인 실패 → `login_wait` 복귀 + **자동 재요청 0회**
  ④ 세션 확인 취소 → 같은 처리
  ⑤ 세션 확인 **등록 실패** → 오류만 남기고 재요청 0회
  ⑥ 자동 요청은 배치당 1회(`auto_tried`)
  ⑦ `session_ready`·`blog_verified` 가 없으면 통과하지 않는다(옛 Agent 포함)
  ⑧ `prepare_retry` 잔여 0 → **추가 발행 0** · 진행률 유지
  ⑨ `prepare_retry` — 실제 완료 **행 번호** 기준으로 남은 행만
  ⑩ convert(행 목록 없음) — 완료 수만큼 `start` 이동
  ⑪ 실패 15건 재실행 → 배치 [10,5] · 각 행이 전 배치 합쳐 **정확히 1회**
  ⑫ 결정적 멱등성 키 — 탭 2개 · 계획 저장 실패에도 작업이 1건
"""
from __future__ import annotations

import ast
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#  ★운영 데이터와 완전히 분리한다(계획 파일·세션·큐 모두 임시 폴더).
os.environ.setdefault("BLOG_DATA_DIR",
                      str(Path(tempfile.mkdtemp(prefix="blog_autobatch_"))))
os.environ.setdefault("BLOG_ACCOUNTS_REMOTE", "0")
os.environ.setdefault("BLOG_QUEUE_BACKEND", "local")
sys.path.insert(0, str(ROOT))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from v2 import batch_plan as bp                                # noqa: E402
from v2 import queue_store                                     # noqa: E402
from v2.job import Job                                         # noqa: E402

OK, NG = "  [o]", "  [X]"
fails: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print((OK if cond else NG) + f" {name}" + (f" - {extra}" if extra else ""))
    if not cond:
        fails.append(name)


def head(t: str) -> None:
    print("\n" + "=" * 76)
    print(f" {t}")
    print("=" * 76)


print(f"[격리] BLOG_DATA_DIR = {os.environ['BLOG_DATA_DIR']}")
print(f"[격리] 계획 폴더      = {bp.PLANS_DIR}")
assert str(bp.PLANS_DIR).startswith(os.environ["BLOG_DATA_DIR"]), \
    "계획 폴더가 운영 폴더를 가리킨다 — 중단"


# ══════════════════════════════════════════════════════════════════
#  흉내 — 큐 · 화면
# ══════════════════════════════════════════════════════════════════
class FakeStore:
    """큐 흉내. `client_key` 가 같으면 **기존 작업을 돌려준다**(서버와 같은 규칙)."""

    def __init__(self) -> None:
        self.jobs: dict = {}
        self.events: dict = {}
        self.by_key: dict = {}
        self.submits: list = []        # (kind, client_key, 새로 만들었나)
        self.n = 0

    def submit_fake(self, kind: str, title: str, client_key: str) -> str:
        if client_key and client_key in self.by_key:
            self.submits.append((kind, client_key, False))
            return self.by_key[client_key]
        self.n += 1
        jid = f"job{self.n}"
        self.jobs[jid] = {"id": jid, "kind": kind, "title": title,
                          "status": queue_store.PENDING, "published": [],
                          "exit_code": None, "error": ""}
        if client_key:
            self.by_key[client_key] = jid
        self.submits.append((kind, client_key, True))
        return jid

    # 화면이 쓰는 읽기 경로
    def get(self, jid: str):
        return self.jobs.get(jid)

    def read_events(self, jid: str):
        return list(self.events.get(jid) or []), 0

    # 테스트가 작업을 끝내 준다
    def finish(self, jid: str, status: str = queue_store.DONE, exit_code: int = 0,
               published=(), events=()) -> None:
        rec = self.jobs[jid]
        rec.update(status=status, exit_code=exit_code, published=list(published))
        self.events.setdefault(jid, []).extend(events)

    def created(self) -> int:
        return len([1 for *_x, new in self.submits if new])


class FakeSt:
    """`st` 자리 — `session_state` 와 안내 문구만 모은다."""

    def __init__(self) -> None:
        self.session_state: dict = {}
        self.errors: list = []
        self.infos: list = []

    def error(self, msg, **kw):
        self.errors.append(str(msg))

    def info(self, msg, **kw):
        self.infos.append(str(msg))

    def warning(self, msg, **kw):
        self.infos.append(str(msg))

    def caption(self, msg, **kw):
        pass


class Acc:
    id = "acc1"
    label = "테스트계정"
    login_id = "tester"
    ref_tab = "테스트 기준랜딩"
    blog_id = "testblog"


class Brand:
    id = "repurely"
    title = "리퓨어리"


ST = FakeSt()
STORE = FakeStore()
SESSION_FAIL = {"on": False}     # 세션 확인 작업 '등록 실패' 를 흉내 낼 스위치


def fake_submit_guarded(store_obj, job, *, kind="run", title="", target_agent="",
                        label="작업", client_key=""):
    jid = store_obj.submit_fake(kind, title, client_key)
    return queue_store.SubmitResult(queue_store.SUBMIT_OK, jid, client_key)


def fake_submit_session_job(store_obj, brand, account, action, device_id="",
                            ref_tab="", extra_args=None, client_key=""):
    if SESSION_FAIL["on"]:
        return queue_store.SubmitResult(queue_store.SUBMIT_FAILED, "", client_key,
                                        "큐에 등록하지 못했습니다(테스트)")
    jid = store_obj.submit_fake("session", f"세션 확인 {action}", client_key)
    return queue_store.SubmitResult(queue_store.SUBMIT_OK, jid, client_key)


# ── 화면 코드에서 함수만 꺼낸다(앱을 실행하지 않는다) ───────────────
APP = (ROOT / "streamlit_app.py").read_text(encoding="utf-8")
TREE = ast.parse(APP)
NS: dict = {"st": ST, "batch_plan": bp, "queue_store": queue_store, "Job": Job,
            "chr": chr, "submit_guarded": fake_submit_guarded,
            "submit_session_job": fake_submit_session_job}
WANT = ("session_ready", "collect_results", "plan_results", "plan_client_key",
        "published_rows_of",
        "plan_session_ok", "_job_status", "advance_plan")
for _n in TREE.body:
    if isinstance(_n, ast.FunctionDef) and _n.name in WANT:
        exec(compile(ast.Module([_n], []), "streamlit_app.py", "exec"), NS)
missing = [w for w in WANT if w not in NS]
check("화면에서 함수 8개를 꺼냈다(단일 작업 전환 후)", not missing, str(missing))

session_ready = NS["session_ready"]
plan_results = NS["plan_results"]
plan_client_key = NS["plan_client_key"]
published_rows_of = NS["published_rows_of"]
plan_session_ok = NS["plan_session_ok"]
advance_plan = NS["advance_plan"]

READY_EV = {"event": "session_ready", "session_ready": True,
            "blog_id": "testblog", "blog_verified": True,
            "grade": "manual", "grade_label": "사용자 확인(인증 아님)"}


def mkjob(count: int = 10) -> Job:
    return Job(flow="production", brand="repurely", account="acc1",
               media="메타", deficiency="팔자 / 머니", count=count,
               publish=True, mode="create")


def pub_events(rows) -> list:
    return [{"event": "published", "no": i + 1, "row": r,
             "url": f"https://blog.naver.com/testblog/{100 + r}"}
            for i, r in enumerate(rows)]


def step(plan):
    return advance_plan(STORE, plan, Brand(), Acc())


# ══════════════════════════════════════════════════════════════════
head("① 자동 체인 — 50건이 10×5 로 사람 조작 없이 이어진다")
# ══════════════════════════════════════════════════════════════════
plan = bp.create(mkjob().to_dict(), 50, title="자동 50건", brand="repurely",
                 account="acc1", flow="production", mode="create",
                 device="dev1", auto=True)
check("배치 5개 · 10건씩", plan["sizes"] == [10] * 5, str(plan["sizes"]))
check("자동 플래그 저장", plan.get("auto") is True)
check("1번만 pending · 나머지는 login_wait",
      [b["status"] for b in plan["batches"]]
      == [bp.PENDING] + [bp.LOGIN_WAIT] * 4)

checks_seen, row = 0, 0
for i in range(5):
    plan = step(plan)                       # pending/logging_in → 실행 등록
    cur = bp.current(plan)
    assert cur["status"] == bp.RUNNING, (i, cur["status"])
    rows = list(range(row + 1, row + 1 + cur["size"]))
    row += cur["size"]
    STORE.finish(cur["run_job"], published=[f"u{r}" for r in rows],
                 events=pub_events(rows))
    plan = step(plan)                       # 배치 완료 → (자동) 세션 확인 등록
    nxt = bp.current(plan)
    if nxt is not None:
        checks_seen += 1
        check(f"배치 {i + 1} 종료 → 세션 확인이 자동으로 걸렸다",
              nxt["status"] == bp.LOGGING_IN and bool(nxt["login_job"]),
              str(nxt["status"]))
        STORE.finish(nxt["login_job"], events=[READY_EV])

check("계획이 완주했다", plan["status"] == bp.DONE, str(plan["status"]))
check("완료 건수 = 50", bp.done_count(plan) == 50, str(bp.done_count(plan)))
check("세션 확인은 배치 전환마다 1회(총 4회)", checks_seen == 4, str(checks_seen))
check("사람이 누른 로그인 0회 — 자동 요청만", all(
    k == "session" or k == "run" for k, *_ in STORE.submits))
check("실행 작업 5건 + 세션 확인 4건 = 9건",
      STORE.created() == 9, str(STORE.created()))

# ══════════════════════════════════════════════════════════════════
head("② 수동 모드는 login_wait 에서 멈춘다(회귀)")
# ══════════════════════════════════════════════════════════════════
STORE = FakeStore()
plan = bp.create(mkjob().to_dict(), 20, flow="production", mode="create",
                 device="dev1", auto=False)
plan = step(plan)
cur = bp.current(plan)
STORE.finish(cur["run_job"], published=["u1"] * 10, events=pub_events(range(1, 11)))
plan = step(plan)
before = STORE.created()
for _ in range(5):                          # 여러 번 그려도 아무 일이 없어야 한다
    plan = step(plan)
cur = bp.current(plan)
check("다음 배치는 login_wait 그대로", cur["status"] == bp.LOGIN_WAIT,
      str(cur["status"]))
check("세션 확인·실행을 새로 넣지 않았다", STORE.created() == before,
      f"{before} → {STORE.created()}")
check("auto_tried 를 세우지도 않았다", not cur.get("auto_tried"))

# ══════════════════════════════════════════════════════════════════
head("③④⑤⑥ 세션 확인 실패 · 취소 · 등록 실패 → 재요청 0회")
# ══════════════════════════════════════════════════════════════════
for label, how in (("실패", queue_store.FAILED), ("취소", queue_store.CANCELED)):
    STORE = FakeStore()
    plan = bp.create(mkjob().to_dict(), 20, flow="production", mode="create",
                     device="dev1", auto=True)
    plan = step(plan)
    cur = bp.current(plan)
    STORE.finish(cur["run_job"], published=["u"] * 10,
                 events=pub_events(range(1, 11)))
    plan = step(plan)                       # 세션 확인 등록
    cur = bp.current(plan)
    STORE.finish(cur["login_job"], status=how, exit_code=1)
    plan = step(plan)
    cur = bp.current(plan)
    check(f"세션 확인 {label} → login_wait 복귀",
          cur["status"] == bp.LOGIN_WAIT, str(cur["status"]))
    check(f"세션 확인 {label} → 사유가 남는다", bool(cur.get("error")),
          str(cur.get("error"))[:60])
    n0 = STORE.created()
    for _ in range(6):
        plan = step(plan)
    check(f"세션 확인 {label} 뒤 자동 재요청 0회", STORE.created() == n0,
          f"{n0} → {STORE.created()}")
    #  수동으로 로그인하면 그 배치부터 다시 이어진다
    bp.mark_logging_in(plan, "manual-login")
    plan = bp.get(plan["id"])
    cur = bp.current(plan)
    check(f"수동 로그인은 {label} 뒤에도 가능하고 오류를 지운다",
          cur["status"] == bp.LOGGING_IN and not cur.get("error"))
    STORE.finish("manual-login", status=queue_store.DONE, events=[READY_EV]) \
        if "manual-login" in STORE.jobs else STORE.jobs.setdefault(
            "manual-login", {"id": "manual-login", "status": queue_store.DONE,
                             "published": [], "exit_code": 0})
    STORE.events["manual-login"] = [READY_EV]
    plan = step(plan)
    check(f"{label} → 수동 로그인 뒤 다음 배치가 실행된다",
          bp.current(plan)["status"] == bp.RUNNING,
          str(bp.current(plan)["status"]))

#  ⑤ 등록 자체가 실패하는 경우
STORE = FakeStore()
SESSION_FAIL["on"] = True
plan = bp.create(mkjob().to_dict(), 20, flow="production", mode="create",
                 device="dev1", auto=True)
plan = step(plan)
cur = bp.current(plan)
STORE.finish(cur["run_job"], published=["u"] * 10, events=pub_events(range(1, 11)))
plan = step(plan)
cur = bp.current(plan)
check("세션 확인 등록 실패 → login_wait 유지", cur["status"] == bp.LOGIN_WAIT,
      str(cur["status"]))
check("세션 확인 등록 실패 → 사유가 남는다",
      "등록하지 못했습니다" in str(cur.get("error")), str(cur.get("error"))[:80])
check("⑥ auto_tried 가 세워졌다(배치당 1회)", cur.get("auto_tried") is True)
n0 = len(STORE.submits)
for _ in range(6):
    plan = step(plan)
check("등록 실패 뒤 재요청 0회", len(STORE.submits) == n0,
      f"{n0} → {len(STORE.submits)}")
SESSION_FAIL["on"] = False

# ══════════════════════════════════════════════════════════════════
head("⑦ session_ready · blog_verified 가 없으면 통과하지 않는다")
# ══════════════════════════════════════════════════════════════════
cases = (
    ("응답 없음(옛 Agent)", []),
    ("blog_verified=False", [dict(READY_EV, blog_verified=False)]),
    ("session_ready=False", [dict(READY_EV, session_ready=False)]),
)
for label, evs in cases:
    STORE = FakeStore()
    plan = bp.create(mkjob().to_dict(), 20, flow="production", mode="create",
                     device="dev1", auto=True)
    plan = step(plan)
    cur = bp.current(plan)
    STORE.finish(cur["run_job"], published=["u"] * 10,
                 events=pub_events(range(1, 11)))
    plan = step(plan)
    cur = bp.current(plan)
    STORE.finish(cur["login_job"], status=queue_store.DONE, events=evs)
    plan = step(plan)
    cur = bp.current(plan)
    check(f"{label} → 자동 진행 안 함(login_wait)",
          cur["status"] == bp.LOGIN_WAIT, str(cur["status"]))
    check(f"{label} → 사유에 '세션 확인' 이 남는다",
          "세션 확인" in str(cur.get("error")), str(cur.get("error"))[:70])

ok, why = plan_session_ok(STORE, {"id": "x", "status": "done"})
check("plan_session_ok — 응답 없으면 거부", not ok, why)
STORE.events["gate-ok"] = [READY_EV]
STORE.jobs["gate-ok"] = {"id": "gate-ok", "status": "done"}
ok, why = plan_session_ok(STORE, STORE.jobs["gate-ok"])
check("plan_session_ok — 정상 응답이면 통과", ok, why)
check("session_ready 가 `event` 키로 이벤트를 찾는다",
      session_ready(STORE, STORE.jobs["gate-ok"]).get("blog_verified") is True)

# ══════════════════════════════════════════════════════════════════
head("⑧ prepare_retry 잔여 0 → 추가 발행 0 · 진행률 유지")
# ══════════════════════════════════════════════════════════════════
STORE = FakeStore()
plan = bp.create(mkjob().to_dict(), 10, flow="review", device="dev1", auto=False)
plan = step(plan)
cur = bp.current(plan)
STORE.finish(cur["run_job"], status=queue_store.FAILED, exit_code=1,
             published=[f"u{i}" for i in range(10)])   # 10건 발행 후 시트 기록 실패
plan = step(plan)
check("공통 오류 → recover_wait", bp.current(plan)["status"] == bp.RECOVER_WAIT,
      str(bp.current(plan)["status"]))
n0 = STORE.created()
plan = bp.prepare_retry(plan)
check("잔여 0 → 그 배치는 완료", plan["batches"][0]["status"] == bp.DONE,
      str(plan["batches"][0]["status"]))
check("잔여 0 → 계획도 완료", plan["status"] == bp.DONE, str(plan["status"]))
check("진행률이 줄지 않았다(10/10)", bp.done_count(plan) == 10,
      str(bp.done_count(plan)))
plan = step(plan)
check("추가 발행 작업이 생기지 않았다", STORE.created() == n0,
      f"{n0} → {STORE.created()}")
check("size 를 1 로 깎지 않았다(옛 max(1,…) 결함)",
      plan["batches"][0]["size"] == 10, str(plan["batches"][0]["size"]))

# ══════════════════════════════════════════════════════════════════
head("⑨⑩ prepare_retry — 실제 완료 행 번호 기준")
# ══════════════════════════════════════════════════════════════════
STORE = FakeStore()
plan = bp.create(mkjob().to_dict(), 4, flow="production", mode="convert",
                 device="dev1", rows=[41, 8, 30, 12])       # 순서가 섞여 들어와도
check("행 목록은 오름차순으로 정렬된다",
      plan["batches"][0]["rows"] == [8, 12, 30, 41],
      str(plan["batches"][0]["rows"]))
plan = step(plan)
cur = bp.current(plan)
check("job_for 가 그 배치 행만 --rows 로 넘긴다",
      bp.job_for(plan, cur)["rows"] == "8,12,30,41",
      bp.job_for(plan, cur)["rows"])
STORE.finish(cur["run_job"], status=queue_store.FAILED, exit_code=1,
             published=["u8", "u30"], events=pub_events([8, 30]))
plan = step(plan)
check("완료 행 번호가 기록됐다", bp.current(plan).get("published_rows") == [8, 30],
      str(bp.current(plan).get("published_rows")))
plan = bp.prepare_retry(
    plan, done_rows=published_rows_of(STORE, plan["batches"][0]["run_jobs"][0]
                                      if plan["batches"][0].get("run_jobs")
                                      else cur["run_job"]))
b = plan["batches"][0]
check("⑨ 남은 행만 다시 대상이 된다(개수 슬라이스 아님)",
      b["rows"] == [12, 41] and b["size"] == 2, f"{b['rows']} / {b['size']}")
check("완료된 8·30 은 다시 실행되지 않는다", 8 not in b["rows"] and 30 not in b["rows"])
check("attempt 가 올라가 다시 실행될 수 있다", b["attempt"] == 1, str(b["attempt"]))
check("오류·auto_tried 를 지워 자동이 다시 이어질 수 있다",
      not b.get("error") and not b.get("auto_tried"))

#  ⑩ 행 목록이 없는 convert — 완료 수만큼 start 이동
STORE = FakeStore()
plan = bp.create(mkjob().to_dict(), 30, flow="production", mode="convert",
                 device="dev1")
check("convert 의 배치 start 는 1·11·21",
      [b["start"] for b in plan["batches"]] == [1, 11, 21],
      str([b["start"] for b in plan["batches"]]))
plan["index"] = 1
plan = bp.save(plan)
b = bp.current(plan)
b["status"], b["published"], b["published_rows"] = bp.RECOVER_WAIT, 4, [12, 13, 14, 15]
plan = bp.save(plan)
plan = bp.prepare_retry(plan)
b = bp.current(plan)
check("⑩ start 가 완료 수만큼 이동(11 → 15)", b["start"] == 15, str(b["start"]))
check("⑩ 남은 건수 6", b["size"] == 6, str(b["size"]))

# ══════════════════════════════════════════════════════════════════
head("⑪ 실패 15건 재실행 — 배치 [10,5] · 각 행 정확히 1회")
# ══════════════════════════════════════════════════════════════════
rows15 = [5, 7, 9, 11, 13, 15, 17, 19, 21, 23, 25, 27, 29, 31, 33]
plan = bp.create(mkjob().to_dict(), 15, flow="production", mode="convert",
                 device="dev1", rows=rows15, auto=True)
check("배치가 [10,5] 로 쪼개진다", plan["sizes"] == [10, 5], str(plan["sizes"]))
got = [r for b in plan["batches"] for r in b["rows"]]
check("모든 행이 정확히 한 번씩만 들어간다",
      sorted(got) == rows15 and len(got) == len(set(got)), str(got))
check("배치 1 은 자기 10행만", plan["batches"][0]["rows"] == rows15[:10],
      str(plan["batches"][0]["rows"]))
check("배치 2 는 자기 5행만", plan["batches"][1]["rows"] == rows15[10:],
      str(plan["batches"][1]["rows"]))
j1 = bp.job_for(plan, plan["batches"][0])
j2 = bp.job_for(plan, plan["batches"][1])
check("--rows 가 배치별로 다르다", j1["rows"] != j2["rows"],
      f"{j1['rows']} / {j2['rows']}")
check("--rows 가 겹치지 않는다",
      not (set(j1["rows"].split(",")) & set(j2["rows"].split(","))))
check("count 도 그 배치 행 수와 같다", j1["count"] == 10 and j2["count"] == 5)
check("rows 계획의 start 는 1(시트 순서로 집는다)",
      j1["start"] == 1 and j2["start"] == 1)

# ══════════════════════════════════════════════════════════════════
head("⑫ 결정적 멱등성 키 — 탭 2개 · 계획 저장 실패")
# ══════════════════════════════════════════════════════════════════
k_plan = {"id": "P1"}
k_batch = {"no": 3, "attempt": 0}
check("같은 배치·같은 시도 → 같은 키",
      plan_client_key(k_plan, k_batch, "run")
      == plan_client_key(k_plan, k_batch, "run"))
check("배치가 다르면 키가 다르다",
      plan_client_key(k_plan, {"no": 4, "attempt": 0}, "run")
      != plan_client_key(k_plan, k_batch, "run"))
check("종류(run/chk)가 다르면 키가 다르다",
      plan_client_key(k_plan, k_batch, "chk")
      != plan_client_key(k_plan, k_batch, "run"))
check("시도 번호가 올라가면 키가 다르다(복구가 막히지 않는다)",
      plan_client_key(k_plan, {"no": 3, "attempt": 1}, "run")
      != plan_client_key(k_plan, k_batch, "run"))

#  (1) 큐에 등록은 됐는데 계획 저장이 실패한 경우 — 같은 배치를 다시 넣어도 1건
STORE = FakeStore()
plan = bp.create(mkjob().to_dict(), 20, flow="production", mode="create",
                 device="dev1", auto=True)
stale = dict(plan)                           # 저장 실패 흉내 = 옛 계획을 그대로 들고 있다
stale["batches"] = [dict(b) for b in plan["batches"]]
plan = step(plan)                            # 배치 1 등록(키 …:b1:run:0)
first = bp.current(plan)["run_job"]
stale2 = step(stale)                         # 같은 계획을 다시 진행 → 같은 키
check("계획 저장이 실패해도 작업은 1건", STORE.created() == 1,
      str(STORE.created()))
check("두 번째 제출은 기존 작업을 돌려받았다",
      bp.current(stale2)["run_job"] == first,
      f"{first} / {bp.current(stale2)['run_job']}")

#  (2) 탭 2개 — 다른 탭이 먼저 진행시키면 덮어쓰지 않는다
STORE = FakeStore()
plan = bp.create(mkjob().to_dict(), 20, flow="production", mode="create",
                 device="dev1", auto=True)
tabA = bp.get(plan["id"])
tabB = bp.get(plan["id"])
tabA = step(tabA)                            # A 가 먼저 진행 → rev 올라감
ST.infos.clear()
tabB = step(tabB)                            # B 는 옛 rev 로 저장하려 한다
check("탭 B 는 계획을 덮어쓰지 않는다(충돌 안내)",
      any("먼저 진행" in m for m in ST.infos), str(ST.infos)[:80])
check("탭 B 는 디스크의 최신 계획을 따른다",
      int(tabB.get("rev") or 0) >= int(tabA.get("rev") or 0),
      f"A rev={tabA.get('rev')} / B rev={tabB.get('rev')}")
check("탭이 둘이어도 작업은 1건", STORE.created() == 1, str(STORE.created()))

#  (3) 실제 큐(queue_store.submit_checked) 로도 같은 키는 1건
tmpq = Path(tempfile.mkdtemp(prefix="blog_autobatch_q_"))
local = queue_store.LocalStore(root=tmpq)
KEY = plan_client_key({"id": "P9"}, {"no": 1, "attempt": 0}, "run")
r1 = queue_store.submit_checked(local, mkjob(), label="배치", client_key=KEY)
r2 = queue_store.submit_checked(local, mkjob(), label="배치", client_key=KEY)
check("실제 큐 — 같은 키로 두 번 넣어도 작업 1건",
      len(list((tmpq / "pending").glob("*.json"))) == 1,
      str(len(list((tmpq / "pending").glob("*.json")))))
check("실제 큐 — 두 번째는 기존 작업을 돌려준다",
      r1.ok and r2.ok and r1.job_id == r2.job_id, f"{r1.job_id}/{r2.job_id}")
KEY2 = plan_client_key({"id": "P9"}, {"no": 1, "attempt": 1}, "run")
queue_store.submit_checked(local, mkjob(), label="배치", client_key=KEY2)
check("실제 큐 — 시도 번호가 바뀌면 새 작업이 생긴다",
      len(list((tmpq / "pending").glob("*.json"))) == 2,
      str(len(list((tmpq / "pending").glob("*.json")))))

# ══════════════════════════════════════════════════════════════════
head("추가 — 발행 완료 / 시트 기록 완료 분리 · 진행률")
# ══════════════════════════════════════════════════════════════════
STORE = FakeStore()
plan = bp.create(mkjob().to_dict(), 20, flow="production", mode="convert",
                 device="dev1")
plan["batches"][0]["run_job"] = "r1"
plan["batches"][1]["run_job"] = "r2"
STORE.jobs["r1"] = {"id": "r1", "status": "done", "published": ["a"] * 3}
STORE.jobs["r2"] = {"id": "r2", "status": "done", "published": ["b"] * 2}
STORE.events["r1"] = pub_events([8, 9, 10]) + [
    {"event": "stage", "stage": "sheet_mark_done", "status": "ok", "row": 8},
    {"event": "stage", "stage": "sheet_mark_done", "status": "ok", "row": 9},
    {"event": "stage", "stage": "sheet_mark_done", "status": "failed", "row": 10},
]
STORE.events["r2"] = pub_events([11, 12]) + [
    {"event": "stage", "stage": "sheet_mark_done", "status": "ok", "row": 11},
]
res = plan_results(STORE, plan)
check("발행 완료 5건", res["ok"] == 5, str(res["ok"]))
check("시트 기록 확인 3건", res["sheet_recorded"] == 3, str(res["sheet_recorded"]))
check("기록 미확인 2건", res["unrecorded"] == 2, str(res["unrecorded"]))
check("기록 실패 행이 보고된다", res["sheet_fail_rows"] == ["10"],
      str(res["sheet_fail_rows"]))

#  검수용 — 일괄 기록(sheet_written)
plan2 = bp.create(mkjob().to_dict(), 10, flow="review", device="dev1")
plan2["batches"][0]["run_job"] = "r3"
STORE.jobs["r3"] = {"id": "r3", "status": "done", "published": ["c"] * 10}
STORE.events["r3"] = [{"event": "published", "no": i + 1, "url": f"u{i}"}
                      for i in range(10)] + [
    {"event": "sheet_written", "written": 10, "rows": list(range(2, 12))}]
res2 = plan_results(STORE, plan2)
check("검수용 — 일괄 기록 10건이 집계된다", res2["sheet_recorded"] == 10,
      str(res2["sheet_recorded"]))
check("검수용 — 미확인 0건", res2["unrecorded"] == 0, str(res2["unrecorded"]))

#  복구로 run_job 이 바뀌어도 옛 작업의 결과가 사라지지 않는다
plan2["batches"][0]["run_jobs"] = ["r3"]
plan2["batches"][0]["run_job"] = ""
res3 = plan_results(STORE, plan2)
check("복구 뒤에도 앞선 발행 결과가 집계에 남는다", res3["ok"] == 10,
      str(res3["ok"]))

#  진행률은 총 건수를 넘지 않는다
for p in (plan, plan2):
    check(f"진행률이 총 건수를 넘지 않는다({p['total']}건)",
          bp.done_count(p) <= int(p["total"]), str(bp.done_count(p)))

# ══════════════════════════════════════════════════════════════════
head("정리")
# ══════════════════════════════════════════════════════════════════
left = list(bp.PLANS_DIR.glob("*.json"))
print(f"  임시 계획 파일 {len(left)}개 (임시 폴더 안: "
      f"{str(bp.PLANS_DIR).startswith(os.environ['BLOG_DATA_DIR'])})")

print()
if fails:
    print(f"실패 {len(fails)}건: {fails}")
    sys.exit(1)
print("전부 통과 [o]")
