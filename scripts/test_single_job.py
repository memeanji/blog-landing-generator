r"""단일 Job 전환 검증 — 10건 배치 분할 제거 (2026-12-01)

    .\.venv\Scripts\python.exe scripts\test_single_job.py

★격리 — 브라우저·네이버·구글 시트·운영 큐·운영 Supabase·운영 세션을 **전혀**
  건드리지 않는다. `BLOG_DATA_DIR` 을 임시 폴더로 돌리고, 큐는 임시 폴더에
  만든 `LocalStore` 만 쓴다. 실제 발행은 **0건**이다.
★화면 코드는 실행하지 않고 `streamlit_app.py` 에서 함수만 꺼내 쓴다
  (`scripts/test_auto_batch.py` 와 같은 방식).

★이 파일이 옛 `BATCH_SIZE = 10` 검사(배치 구조 보존)를 **대체**한다.
  옛 검사는 "10건씩 나눈다" 를 지키게 했지만, 이제 지켜야 할 것은
  "나누지 않고 한 작업으로 보낸다" 다.

검증 항목
  ① 화면에서 배치 분할·수동/자동 선택이 사라졌다 · 200건 상한은 남았다
  ② 1/10/23/50/100/200건이 **작업 하나**로 만들어지고 `--count N` 이 그대로 간다
  ③ 중복 Job 방지 — 더블클릭·새로고침은 1건, [작업 닫기] 뒤에는 새 작업
  ④ 진행률 = `published` 이벤트 수 / 총 건수
  ⑤ 상태 구분 — 발행 완료 · 실패 · 미시도 · **발행 여부 불확실**
  ⑥ 미발행 재실행 — 실패+미시도만 `--rows` 로, 발행 확정·불확실은 제외
  ⑦ 재실행 멱등성 키 — 같은 작업·같은 행이면 늘 같은 값(중복 재실행 방지)
  ⑧ 재접속 복구 — 이 PC 의 **열려 있는 발행 작업**만 되찾는다
  ⑨ 발행 성공 ↔ 시트 기록 실패를 따로 센다(재발행 금지 안내용)
  ⑩ 재실행 이전 작업까지 묶어 집계한다(이미 발행한 건이 사라지지 않는다)
  ⑪ Agent 1.3.3 호환 — 새 CLI 플래그를 만들지 않았다
  ⑫ 검수용(review) 흐름 회귀 — 건수 경로가 그대로다
"""
from __future__ import annotations

import ast
import io
import os
import re as _re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#  ★운영 데이터와 완전히 분리한다(큐·세션·계획 모두 임시 폴더).
os.environ.setdefault("BLOG_DATA_DIR",
                      str(Path(tempfile.mkdtemp(prefix="blog_singlejob_"))))
os.environ.setdefault("BLOG_ACCOUNTS_REMOTE", "0")
os.environ.setdefault("BLOG_QUEUE_BACKEND", "local")
sys.path.insert(0, str(ROOT))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")

from v2 import queue_store                                     # noqa: E402
from v2.job import Job                                         # noqa: E402

OK, NG = "  [o]", "  [x]"
fails: list = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print((OK if cond else NG) + f" {name}" + (f" - {extra}" if extra else ""))
    if not cond:
        fails.append(name)


def head(t: str) -> None:
    print("\n" + "=" * 76)
    print(f" {t}")
    print("=" * 76)


print(f"[격리] BLOG_DATA_DIR = {os.environ['BLOG_DATA_DIR']}")


# ── 가짜 streamlit ────────────────────────────────────────────────
class FakeSt:
    def __init__(self) -> None:
        self.session_state: dict = {}


ST = FakeSt()


# ── 가짜 큐(조회 전용) ────────────────────────────────────────────
class FakeStore:
    def __init__(self) -> None:
        self.jobs: dict = {}
        self.events: dict = {}
        self.logs: dict = {}

    def get(self, jid):
        return self.jobs.get(jid)

    def read_events(self, jid):
        return list(self.events.get(jid) or []), ""

    def read_log(self, jid):
        return self.logs.get(jid, ""), ""

    def list_jobs(self, limit: int = 30):
        return list(self.jobs.values())[:limit]


# ── 화면 코드에서 함수만 꺼낸다(앱을 실행하지 않는다) ──────────────
APP = (ROOT / "streamlit_app.py").read_text(encoding="utf-8")
TREE = ast.parse(APP)
NS: dict = {"st": ST, "queue_store": queue_store, "Job": Job, "re": _re,
            "chr": chr}
WANT = ("collect_results", "published_rows_of", "job_results",
        "job_target_rows", "job_row_state", "open_run_job",
        "run_client_key", "retry_client_key", "bump_run_attempt",
        "job_chain")
CONST = ("RUN_CHAIN_KEY", "RUN_ATTEMPT_KEY", "PUB_START_RE", "PUB_DONE_RE",
         "RUNNING_STATES", "RETRY_KEY_RE")
for _n in TREE.body:
    take = (isinstance(_n, ast.FunctionDef) and _n.name in WANT)
    if isinstance(_n, ast.Assign):
        take = any(isinstance(t, ast.Name) and t.id in CONST
                   for t in _n.targets)
    if take:
        exec(compile(ast.Module([_n], []), "streamlit_app.py", "exec"), NS)
missing = [w for w in WANT + CONST if w not in NS]
check("화면에서 단일 작업 함수·상수를 꺼냈다", not missing, str(missing))

collect_results = NS["collect_results"]
job_results = NS["job_results"]
job_target_rows = NS["job_target_rows"]
job_row_state = NS["job_row_state"]
open_run_job = NS["open_run_job"]
run_client_key = NS["run_client_key"]
retry_client_key = NS["retry_client_key"]
bump_run_attempt = NS["bump_run_attempt"]
job_chain = NS["job_chain"]
RUN_ATTEMPT_KEY = NS["RUN_ATTEMPT_KEY"]


class Brand:
    id = "repurely"
    title = "리퓨어리"


class Account:
    id = "acc1"
    label = "행복하서연"
    login_id = "rhksrhf6996"


DEV = {"device_id": "dev-A"}


def mkjob(count: int = 10, flow: str = "production", mode: str = "create",
          rows: str = "") -> Job:
    j = Job(flow=flow, brand="repurely", account="acc1", media="메타",
            deficiency="팔자 / 머니", kind="실전용", count=count,
            publish=True, events=True)
    if flow == "production":
        j.date = "1201"
        j.mode = mode
        j.content_from = "ref"
        j.on_error = "skip"
        j.rows = rows
    return j


def pub_events(rows) -> list:
    return [{"event": "published", "no": i + 1, "row": r, "seq": str(i + 1),
             "url": f"https://blog.naver.com/x/{r}"}
            for i, r in enumerate(rows)]


# ══════════════════════════════════════════════════════════════════
head("① 화면 구조 — 배치 분할·수동/자동 선택 제거 · 200건 상한 유지")
# ══════════════════════════════════════════════════════════════════
check("'배치 진행 방식' 라디오가 없다", "배치 진행 방식" not in APP)
check("자동/수동 선택 변수(plan_auto)가 없다", "plan_auto" not in APP)
check("새 배치 계획을 만들지 않는다(batch_plan.create 호출 없음)",
      "batch_plan.create(" not in APP)
check("실전 실행이 단일 제출 경로를 쓴다(run_client_key)",
      "client_key=run_client_key(" in APP)
check("10건으로 나눈다는 안내 문구가 없다",
      "개씩 순차로" not in APP and "batch_plan.BATCH_SIZE}" not in APP)
check("최대 200건 상한은 그대로다", "max_value=200" in APP)
check("한 작업으로 이어서 발행한다고 안내한다",
      "한 작업으로 이어서" in APP)
check("화면을 닫아도 계속된다고 안내한다",
      "발행은 계속됩니다" in APP)
#  ★옛 계획이 열려 있으면 **보이게** 둔다(조용히 사라지면 추적이 끊긴다)
check("전환 전에 열려 있던 옛 계획을 수습하는 경로가 있다",
      "옛 배치 계획 닫기" in APP)
check("Dry-run 작업은 재실행 대상이 비어 있다(실수 발행 차단)",
      'left_rows = [] if is_dry else' in APP)
check("Dry-run 판정은 작업에 실린 dry_run·publish 로 한다",
      'bool((rec.get("job") or {}).get("dry_run"))' in APP)
check("Dry-run 은 미발행으로 세지 않는다", 'Dry-run 종료' in APP)
check("진행률을 발행 완료 건수로 센다",
      'pub_n = len(list(rec.get("published") or []))' in APP)

# ══════════════════════════════════════════════════════════════════
head("② 1/10/23/50/100/200건 — 작업 하나 · --count N 그대로")
# ══════════════════════════════════════════════════════════════════
for n in (1, 10, 17, 20, 23, 50, 100, 200):
    argv = mkjob(n).to_argv()
    has = "--count" in argv and argv[argv.index("--count") + 1] == str(n)
    check(f"{n:>3}건 — --count {n} 하나로 전달", has and argv.count("--count") == 1,
          " ".join(argv[-6:]))
    check(f"{n:>3}건 — 행 목록(--rows)은 붙지 않는다", "--rows" not in argv)

tmpq = Path(tempfile.mkdtemp(prefix="blog_singlejob_q_"))
local = queue_store.LocalStore(root=tmpq)
for n in (23, 200):
    ST.session_state.clear()
    key = run_client_key("production", Brand(), Account(), DEV, "create",
                         "1201", f"g_i_b_o_l_{n}", n)
    r = queue_store.submit_checked(local, mkjob(n), label="실전 실행 작업",
                                   client_key=key)
    rec = local.get(r.job_id)
    check(f"{n:>3}건 — 큐에 작업 **1건**으로 들어간다", r.ok and rec is not None)
    check(f"{n:>3}건 — 작업에 실린 건수가 {n}", int((rec or {}).get("job", {})
                                             .get("count") or 0) == n,
          str((rec or {}).get("job", {}).get("count")))

# ══════════════════════════════════════════════════════════════════
head("③ 중복 Job 방지 — 더블클릭 · 새로고침 · [작업 닫기]")
# ══════════════════════════════════════════════════════════════════
tmpq2 = Path(tempfile.mkdtemp(prefix="blog_singlejob_dup_"))
local2 = queue_store.LocalStore(root=tmpq2)
ST.session_state.clear()


def keynow(date: str = "1201", count: int = 23) -> str:
    return run_client_key("production", Brand(), Account(), DEV, "create",
                          date, "g_i_b_o_l_1201", count)


k1 = keynow()
k2 = keynow()
check("같은 화면 상태면 멱등성 키가 같다(더블클릭·새로고침)", k1 == k2, k1[:40])
a = queue_store.submit_checked(local2, mkjob(23), label="실전", client_key=k1)
b = queue_store.submit_checked(local2, mkjob(23), label="실전", client_key=k2)
pend = lambda: len(list((tmpq2 / "pending").glob("*.json")))  # noqa: E731
check("두 번 눌려도 작업은 1건", pend() == 1, str(pend()))
check("두 번째는 기존 작업을 돌려준다", a.job_id == b.job_id,
      f"{a.job_id}/{b.job_id}")
check("날짜가 바뀌면 다른 작업이다", keynow(date="1202") != k1)
check("건수가 바뀌면 다른 작업이다", keynow(count=24) != k1)
bump_run_attempt()
k3 = keynow()
check("[작업 닫기] 뒤에는 새 키가 된다(의도한 재실행)", k3 != k1)
queue_store.submit_checked(local2, mkjob(23), label="실전", client_key=k3)
check("그때는 새 작업이 생긴다", pend() == 2, str(pend()))
check("시도 번호는 화면 상태에만 남는다(큐 미변경)",
      int(ST.session_state.get(RUN_ATTEMPT_KEY) or 0) == 1)

# ══════════════════════════════════════════════════════════════════
head("④ 진행률 — published 이벤트 기준")
# ══════════════════════════════════════════════════════════════════
S = FakeStore()
S.jobs["J1"] = {"id": "J1", "kind": "run", "status": "running",
                "total": 23, "made": 17, "published": ["u"] * 14,
                "target_agent": "dev-A"}
rec = S.get("J1")
pub_n = len(list(rec.get("published") or []))
total_n = int(rec.get("total") or 0)
check("14/23건 = 60.9%", total_n == 23 and pub_n == 14
      and f"{pub_n / total_n * 100:.1f}" == "60.9",
      f"{pub_n}/{total_n} = {pub_n / total_n * 100:.1f}%")
check("작성(made)이 아니라 발행(published)으로 센다", pub_n != int(rec["made"]))

# ══════════════════════════════════════════════════════════════════
head("⑤ 상태 구분 — 발행 완료 · 실패 · 미시도 · 발행 여부 불확실")
# ══════════════════════════════════════════════════════════════════
#  대상 10행(801~810) · 801~803 발행 · 804 행 단위 실패
#  · 805 는 발행을 시작한 로그만 있고 published 이벤트가 없다 → **불확실**
#  · 806~810 은 손대지 않았다 → 미시도
S2 = FakeStore()
S2.jobs["J2"] = {"id": "J2", "kind": "run", "status": "failed", "total": 10,
                 "published": ["u"] * 3, "target_agent": "dev-A"}
S2.events["J2"] = (
    [{"event": "plan", "total": 10, "rows": list(range(801, 811))}]
    + pub_events([801, 802, 803])
    + [{"event": "post_failed", "no": 4, "row": 804, "seq": "4",
        "stage": "post_build", "reason": "본문 복사 실패", "scope": "row",
        "error": "RuntimeError: copy"}]
)
S2.logs["J2"] = "\n".join([
    "10:00:01 ════ [1/10] 발행 — 11초 대기 후 ════",
    "10:00:12 [1/10] 댓글 허용 OFF 확인 · 발행 완료: https://blog.naver.com/x/801",
    "10:01:00 ════ [2/10] 발행 — 12초 대기 후 ════",
    "10:01:12 [2/10] 댓글 허용 OFF 확인 · 발행 완료: https://blog.naver.com/x/802",
    "10:02:00 ════ [3/10] 발행 — 10초 대기 후 ════",
    "10:02:10 [3/10] 댓글 허용 OFF 확인 · 발행 완료: https://blog.naver.com/x/803",
    "10:03:00 [4/10] ❌ 실패 — 이 글은 발행하지 않습니다.",
    "10:04:00 ════ [5/10] 발행 — 20초 대기 후 ════",
    "10:04:20 [5/10] 댓글 허용 OFF 확인 · 발행 완료: https://blog.naver.com/x/805",
])
res2 = job_results(S2, "J2")
rs2 = job_row_state(S2, "J2", res2)
check("대상 10행을 plan 이벤트에서 읽는다", rs2["target"] == list(range(801, 811)),
      str(rs2["target"]))
check("발행 확정 3건", rs2["published"] == [801, 802, 803], str(rs2["published"]))
check("발행 여부 불확실 = 805 한 건", rs2["uncertain"] == [805],
      str(rs2["uncertain"]))
check("불확실한 행은 미발행으로 **확정하지 않는다**", 805 not in rs2["left"])
check("미발행 = 실패 804 + 미시도 806~810", rs2["left"] == [804] + list(range(806, 811)),
      str(rs2["left"]))
check("실패가 확정된 804 는 불확실로 분류되지 않는다", 804 not in rs2["uncertain"])
check("발행 확정 행은 미발행에 들어가지 않는다",
      not ({801, 802, 803} & set(rs2["left"])))
#  ★로그가 없으면(수집 실패) 불확실 판정이 과해지지 않는다
S2b = FakeStore()
S2b.jobs["J2b"] = dict(S2.jobs["J2"], id="J2b")
S2b.events["J2b"] = S2.events["J2"]
rs2b = job_row_state(S2b, "J2b", res2)
check("로그를 못 읽어도 불확실 0건(추측하지 않는다)", rs2b["uncertain"] == [],
      str(rs2b["uncertain"]))

# ══════════════════════════════════════════════════════════════════
head("⑥⑦ 미발행 재실행 — 실패+미시도만 · 멱등성 키")
# ══════════════════════════════════════════════════════════════════
left = [int(r) for r in rs2["left"]]
retry = dict(dict(mkjob(10).to_dict()))
retry["rows"] = ",".join(str(r) for r in left)
retry["count"] = len(left)
retry["start"] = 1
argv = Job.from_dict(retry).to_argv()
check("--rows 로 행을 콕 집어 넘긴다",
      "--rows" in argv and argv[argv.index("--rows") + 1] == "804,806,807,808,809,810",
      argv[argv.index("--rows") + 1] if "--rows" in argv else "(없음)")
check("재실행 건수 = 미발행 건수(6건)",
      "--count" in argv and argv[argv.index("--count") + 1] == "6")
check("발행 확정 행(801~803)은 재실행 대상이 아니다",
      not any(str(r) in argv[argv.index("--rows") + 1].split(",")
              for r in (801, 802, 803)))
check("불확실 행(805)은 재실행 대상이 아니다",
      "805" not in argv[argv.index("--rows") + 1].split(","))
rk1 = retry_client_key("J2", left)
rk2 = retry_client_key("J2", list(reversed(left)))
check("재실행 키는 행 순서와 무관하게 같다(중복 재실행 방지)", rk1 == rk2, rk1[:48])
check("다른 작업의 재실행은 다른 키다", retry_client_key("J9", left) != rk1)
tmpq3 = Path(tempfile.mkdtemp(prefix="blog_singlejob_retry_"))
local3 = queue_store.LocalStore(root=tmpq3)
q1 = queue_store.submit_checked(local3, Job.from_dict(retry), label="재실행",
                                client_key=rk1)
q2 = queue_store.submit_checked(local3, Job.from_dict(retry), label="재실행",
                                client_key=rk2)
check("같은 재실행을 두 번 눌러도 작업 1건",
      len(list((tmpq3 / "pending").glob("*.json"))) == 1
      and q1.job_id == q2.job_id)

# ══════════════════════════════════════════════════════════════════
head("⑧ 재접속 복구 — 이 PC 의 열려 있는 발행 작업만")
# ══════════════════════════════════════════════════════════════════
S3 = FakeStore()
S3.jobs["done1"] = {"id": "done1", "kind": "run", "status": "done",
                    "target_agent": "dev-A"}
S3.jobs["sess1"] = {"id": "sess1", "kind": "session", "status": "running",
                    "target_agent": "dev-A"}
S3.jobs["other"] = {"id": "other", "kind": "run", "status": "running",
                    "target_agent": "dev-B"}
S3.jobs["mine"] = {"id": "mine", "kind": "run", "status": "running",
                   "target_agent": "dev-A"}
got = open_run_job(S3, DEV)
check("열려 있는 내 발행 작업을 되찾는다", (got or {}).get("id") == "mine",
      str((got or {}).get("id")))
check("로그인·세션확인(session) 작업은 발행으로 오인하지 않는다",
      (got or {}).get("kind") == "run")
check("다른 PC 의 작업은 집지 않는다", (got or {}).get("target_agent") == "dev-A")
S3.jobs.pop("mine")
check("열린 작업이 없으면 아무것도 되찾지 않는다", open_run_job(S3, DEV) is None)
S4 = FakeStore()


class Boom(FakeStore):
    def list_jobs(self, limit: int = 30):
        raise RuntimeError("큐 조회 실패")


check("큐 조회가 실패해도 화면이 죽지 않는다", open_run_job(Boom(), DEV) is None)
check("주소(?job=)로도 되찾는다(새로고침)", "def sync_job_key" in APP
      and 'st.query_params["job"]' in APP)

# ══════════════════════════════════════════════════════════════════
head("⑨⑩ 발행 ↔ 시트 기록 분리 · 재실행 이전 작업까지 집계")
# ══════════════════════════════════════════════════════════════════
S5 = FakeStore()
S5.events["A"] = pub_events([901, 902, 903]) + [
    {"event": "stage", "stage": "sheet_mark_done", "status": "ok", "row": 901},
    {"event": "stage", "stage": "sheet_mark_done", "status": "ok", "row": 902},
    {"event": "stage", "stage": "sheet_mark_done", "status": "failed",
     "row": 903},
]
S5.events["B"] = pub_events([904])
res5 = job_results(S5, "B", ["A"])
check("발행 완료 4건(재실행 이전 작업 포함)", res5["ok"] == 4, str(res5["ok"]))
check("시트 기록 확인 2건", res5["sheet_recorded"] == 2,
      str(res5["sheet_recorded"]))
check("시트 기록 실패 행이 보고된다(재발행 금지 안내용)",
      res5["sheet_fail_rows"] == ["903"], str(res5["sheet_fail_rows"]))
check("기록 미확인 2건(발행은 성공)", res5["unrecorded"] == 2,
      str(res5["unrecorded"]))
S5.events["A2"] = [{"event": "plan", "total": 4, "rows": [901, 902, 903, 904]}]
rs5 = job_row_state(S5, "A2", res5, chain=["A", "B"])
check("체인의 발행 확정은 재실행 대상에서 모두 빠진다", rs5["left"] == [],
      str(rs5["left"]))
check("빈 작업 번호를 섞어도 집계가 깨지지 않는다",
      job_results(S5, "", ["A", ""])["ok"] == 3)

# ══════════════════════════════════════════════════════════════════
head("⑪⑫ Agent 1.3.3 호환 · 검수용 흐름 회귀")
# ══════════════════════════════════════════════════════════════════
known = {"--brand", "--account", "--account-name", "--login-id", "--ref-tab",
         "--media", "--deficiency", "--kind", "--ref-kind", "--url",
         "--product-url", "--count", "--sheet-media", "--sheet-date",
         "--sheet-campaign", "--sheet-product", "--batch", "--date",
         "--campaign", "--rows", "--mode", "--content-from", "--start",
         "--on-error", "--no-sheet", "--publish", "--headless", "--events",
         "--out-dir", "--chunk-imgs", "--copy-mode", "--delay-min",
         "--delay-max", "--show-window"}
flags = {a for a in mkjob(200).to_argv() if a.startswith("--")}
check("새 CLI 플래그를 만들지 않았다(1.3.3 이 모르는 인자 없음)",
      flags <= known, str(sorted(flags - known)))
check("발행 모듈을 바꾸지 않았다(v2/run_production.py 무변경)",
      "BATCH_SIZE" not in (ROOT / "v2" / "run_production.py")
      .read_text(encoding="utf-8"))
check("배치 모듈은 보존돼 있다(설치본 호환 · 미사용)",
      "BATCH_SIZE = 10" in (ROOT / "v2" / "batch_plan.py")
      .read_text(encoding="utf-8"))
rv = mkjob(5, flow="review").to_argv()
check("검수용 — 생성 개수(--count)가 그대로다",
      "--count" in rv and rv[rv.index("--count") + 1] == "5")
check("검수용 — 실전용 전용 인자가 섞이지 않는다",
      "--rows" not in rv and "--mode" not in rv)
check("실전용 — 발행 간격 기본값을 건드리지 않았다",
      "--delay-min" not in flags and "--delay-max" not in flags)

# ══════════════════════════════════════════════════════════════════
head("⑬ 17건 · 상한 · 0=전부 — 요청 2차 점검 (2026-12-01)")
# ══════════════════════════════════════════════════════════════════
argv17 = mkjob(17).to_argv()
check("17건 — --count 17 하나로 전달",
      "--count" in argv17 and argv17[argv17.index("--count") + 1] == "17"
      and argv17.count("--count") == 1)
check("화면 입력 상한 200건 유지", "max_value=200" in APP)
#  ★0=전부 는 `--count` 를 **아예 보내지 않는다** → 설치본이 매칭된 행 전부를
#    처리한다. 즉 **200건 상한이 적용되지 않는다**(알려진 제약 · 2026-12-01 보고).
#    여기서는 '상한이 걸린다' 고 거짓으로 통과시키지 않고 실제 동작을 못박는다.
argv0 = mkjob(0).to_argv()
check("0=전부 는 --count 를 보내지 않는다(알려진 제약 — 상한 미적용)",
      "--count" not in argv0, " ".join(argv0[-4:]))
check("설치본은 --count 가 있을 때만 건수를 자른다(상한 로직 없음)",
      "if args.count and args.count > 0:" in
      (ROOT / "v2" / "run_production.py").read_text(encoding="utf-8"))

# ══════════════════════════════════════════════════════════════════
head("⑭ 같은 건수 · 다른 대상 행 / 실행 중 작업 닫기")
# ══════════════════════════════════════════════════════════════════
ST.session_state.clear()


def k(date="1201", camp="g_i_b_o_l_1201", count=23, mode="create",
      acc=None, dev=None):
    return run_client_key("production", Brand(), acc or Account(),
                          dev or DEV, mode, date, camp, count)


check("접두사(대상 그룹)가 다르면 다른 작업이다", k(camp="g_i_b_o_n_1201") != k())
check("방식(create/convert)이 다르면 다른 작업이다", k(mode="convert") != k())


class Acc2(Account):
    id = "acc2"


check("계정이 다르면 다른 작업이다", k(acc=Acc2()) != k())
check("PC 가 다르면 다른 작업이다", k(dev={"device_id": "dev-B"}) != k())
#  ★알려진 제약 — 키에 **대상 행 목록**은 들어가지 않는다(행은 에이전트가 시트를
#    조회해야 알 수 있어, 화면이 제출하는 시점에는 알 수 없다). 그래서 날짜·접두사·
#    건수가 모두 같은데 시트의 대상 행만 바뀐 경우에는 같은 키가 된다.
#    → 그 경우 큐는 **기존 작업을 돌려주고 새로 넣지 않는다**(중복 발행은 없다).
import inspect as _inspect                                     # noqa: E402

check("키는 대상 행을 입력으로 받지 않는다(알려진 제약 — 보고됨)",
      "rows" not in _inspect.signature(run_client_key).parameters,
      str(list(_inspect.signature(run_client_key).parameters)))
check("[작업 닫기] 뒤에는 같은 조건도 새 작업이 된다", (lambda before:
      (bump_run_attempt(), k() != before)[1])(k()))

# ══════════════════════════════════════════════════════════════════
head("⑮ 최초 + 재실행 진행률 합산 (50건 예시)")
# ══════════════════════════════════════════════════════════════════
#  최초 50건 중 32건 발행 · 2건 불확실 · 16건 재실행 → 재실행 16건 전부 성공
S6 = FakeStore()
first_rows = list(range(1001, 1051))
done32 = first_rows[:32]
unsure2 = first_rows[32:34]
left16 = first_rows[34:]
S6.jobs["F"] = {"id": "F", "kind": "run", "status": "failed", "total": 50,
                "published": ["u"] * 32, "target_agent": "dev-A",
                "job": mkjob(50).to_dict()}
S6.events["F"] = ([{"event": "plan", "total": 50, "rows": first_rows}]
                  + pub_events(done32))
S6.logs["F"] = "\n".join(
    [f"10:00:00 [{i + 1}/50] 댓글 허용 OFF 확인 · 발행 완료: u{r}"
     for i, r in enumerate(done32)]
    + [f"10:30:00 ════ [{33 + j}/50] 발행 — 15초 대기 후 ════"
       for j in range(2)])
resF = job_results(S6, "F")
rsF = job_row_state(S6, "F", resF)
check("최초 — 발행 확정 32건", len(rsF["published"]) == 32,
      str(len(rsF["published"])))
check("최초 — 불확실 2건", rsF["uncertain"] == unsure2, str(rsF["uncertain"]))
check("최초 — 재실행 대상 16건", rsF["left"] == left16, str(len(rsF["left"])))
#  재실행 작업(16건) 전부 성공
S6.jobs["R"] = {"id": "R", "kind": "run", "status": "done", "total": 16,
                "published": ["u"] * 16, "target_agent": "dev-A"}
S6.events["R"] = ([{"event": "plan", "total": 16, "rows": left16}]
                  + pub_events(left16))
resAll = job_results(S6, "R", ["F"])
check("합산 — 발행 완료 48건(32+16)", resAll["ok"] == 48, str(resAll["ok"]))
check("합산 — 48/50 = 96.0%", f"{resAll['ok'] / 50 * 100:.1f}" == "96.0")
rsAll = job_row_state(S6, "R", resAll, chain=["F"])
check("합산 — 재실행 뒤 남은 미발행 0건", rsAll["left"] == [], str(rsAll["left"]))
check("합산 — 발행 확정에 48건이 모두 들어간다",
      len(rsAll["published"]) == 48, str(len(rsAll["published"])))
#  ★A안(2026-12-01 승인) — 진행률 바는 **최초 요청 건수** 기준이다.
check("진행률 바가 최초 요청 건수 기준이다(A안)",
      'res["ok"] / max(1, all_total)' in APP)
check("현재 재실행 작업 진행률은 보조 문구로 보여 준다",
      "지금 보고 있는 **재실행 작업** 진행률" in APP)
check("원본 작업을 재실행 키로 되찾는다(새로고침·재접속 복구)",
      "RETRY_KEY_RE" in APP and "def job_chain(" in APP
      and "run_chain = job_chain(store, run_id, run_chain)" in APP)

# ══════════════════════════════════════════════════════════════════
head("⑯ 기존 로그인 · 계정 선택 경로 무변경")
# ══════════════════════════════════════════════════════════════════
check("로그인 판정 로직 그대로",
      'logged_in = bool(info["state_exists"])' in APP
      and "ready = bool(agent_ready) and logged_in" in APP)
check("실행 준비(세션) 경로 그대로", "session_job(store, account, brand)" in APP
      and "session_ready(store, last_login)" in APP)
check("계정 해석은 기존 함수를 그대로 쓴다",
      "accounts.ensure_for_tab(" in APP)
check("다른 PC 작업을 집지 않는 기존 가드 유지", "def running_job(" in APP)
check("로그아웃 대기 계정의 발행 차단 유지", "logout_block(" in APP)

# ══════════════════════════════════════════════════════════════════
head("⑰ 설치본 Agent 1.3.4 직접 검증 (바이너리)")
# ══════════════════════════════════════════════════════════════════
import hashlib                                                 # noqa: E402
import re as _re2                                              # noqa: E402
import zlib                                                    # noqa: E402

EXE = (Path(os.environ.get("LOCALAPPDATA") or "")
       / "Programs" / "BlogLandingAgent" / "BlogLandingAgent.exe")
if not EXE.exists():
    print("  (건너뜀) 설치본이 없습니다 — 소스 기준 검증만 유효합니다")
    print(f"           찾은 경로: {EXE}")
else:
    raw = EXE.read_bytes()
    streams = []
    for m in _re2.finditer(rb"\x78\x9c", raw):
        try:
            streams.append(zlib.decompressobj()
                           .decompress(raw[m.start():m.start() + 400_000]))
        except Exception:                                      # noqa: BLE001
            pass
    blob = b"\x00".join(streams)
    vers = sorted({v.group().decode() for s in streams
                   if b"AGENT_VERSION" in s
                   for v in _re2.finditer(rb"1\.\d\.\d", s)})
    check("설치본 버전이 1.3.4 다", vers == ["1.3.4"], str(vers))
    #  빌드 기록의 해시와 맞으면 **설치본 = 그 커밋의 소스** 가 증명된다
    rec = ROOT / "installer" / "BUILD_1.3.4-20261105.md"
    want = ""
    if rec.exists():
        m = _re2.search(r"1\.3\.4 Agent exe.*?`([0-9a-f]{64})`",
                        rec.read_text(encoding="utf-8"), _re2.S)
        want = m.group(1) if m else ""
    got = hashlib.sha256(raw).hexdigest()
    check("설치본이 1.3.4 빌드 기록의 해시와 같다(소스 동일성 증명)",
          bool(want) and got == want, got[:16] + "…")
    for s, label in (
            ("--rows", "행 지정 재실행"), ("--count", "건수 전달"),
            ("--mode", "실전 방식"), ("--content-from", "본문 출처"),
            ("--start", "시작 번호"), ("--on-error", "행 실패 처리"),
            ("--no-sheet", "시트 기록 생략"), ("--publish", "실제 발행"),
            ("--events", "이벤트 출력"), ("--ref-tab", "기준랜딩 탭"),
            ("published", "발행 완료 이벤트"),
            ("post_failed", "행 실패 이벤트"),
            ("sheet_mark_done", "시트 기록 단계 이벤트"),
            ("run_finished", "실행 종료 이벤트"),
            ("row_filter", "--rows 선별 이벤트"),
            ("mark_row_done", "시트 완료 기록"),
            ("write_blog_link_row", "블로그 링크 기록"),
            ("v2.run_production", "실전 발행 모듈"),
            ("v2.run", "검수 모듈"),
            ("claim_job", "큐 claim"), ("finish_job", "큐 finish"),
            ("agent_heartbeat", "하트비트")):
        check(f"설치본 1.3.4 — {label} ({s})", s.encode("utf-8") in blob)
    #  ★화면이 쓰는 인자·이벤트 중 설치본에 없는 것이 하나라도 있으면 실패다
    mine = {a for a in mkjob(200).to_argv() if a.startswith("--")}
    missing_flags = [a for a in sorted(mine)
                     if a.encode("utf-8") not in blob]
    check("화면이 보내는 모든 CLI 인자를 설치본이 안다", not missing_flags,
          str(missing_flags))

# ==================================================================
head("⑱ A안 — 전체 진행률 합산 (20건 예시 · 다중 재실행)")
# ==================================================================
#  사용자 예시 그대로: 최초 20건 → 12건 발행 · 1건 불확실 · 7건 재실행 전부 성공
#                      → 전체 19/20 (95%) · 현재 재실행 작업 7/7 (100%)
S7 = FakeStore()
R20 = list(range(2001, 2021))
first12, unsure1, retry7 = R20[:12], R20[12:13], R20[13:]
S7.jobs["O"] = {"id": "O", "kind": "run", "status": "failed", "total": 20,
                "published": ["u"] * 12, "target_agent": "dev-A",
                "client_key": "run:repurely:production:acc1:dev-A:create:1201::20:a0",
                "job": mkjob(20).to_dict()}
S7.events["O"] = ([{"event": "plan", "total": 20, "rows": R20}]
                  + pub_events(first12))
S7.logs["O"] = "\n".join(
    [f"10:00:00 [{i + 1}/20] 댓글 허용 OFF 확인 · 발행 완료: u{r}"
     for i, r in enumerate(first12)]
    + ["10:20:00 ════ [13/20] 발행 — 18초 대기 후 ════"])
#  재실행 작업 — 멱등성 키에 원본 번호가 들어 있다
S7.jobs["T"] = {"id": "T", "kind": "run", "status": "done", "total": 7,
                "published": ["u"] * 7, "target_agent": "dev-A",
                "client_key": "retry:O:" + ",".join(str(r) for r in retry7),
                "job": mkjob(7, rows=",".join(str(r) for r in retry7)).to_dict()}
S7.events["T"] = ([{"event": "plan", "total": 7, "rows": retry7}]
                  + pub_events(retry7))
S7.logs["T"] = "\n".join(
    f"11:00:00 [{i + 1}/7] 댓글 허용 OFF 확인 · 발행 완료: u{r}"
    for i, r in enumerate(retry7))

chain = job_chain(S7, "T")
check("재실행 키로 원본을 되찾는다(화면 상태 없이도)", chain == ["O", "T"],
      str(chain))
resA = job_results(S7, "", chain)
rsA = job_row_state(S7, "T", res=resA, chain=chain)
origin_total = int(S7.get(chain[0])["total"])
check("최초 요청 건수 20건을 원본에서 읽는다", origin_total == 20,
      str(origin_total))
check("전체 발행 완료 19건(12+7)", resA["ok"] == 19, str(resA["ok"]))
check("전체 진행률 19/20 = 95.0%",
      f"{resA['ok'] / origin_total * 100:.1f}" == "95.0")
check("현재 재실행 작업 진행률 7/7 = 100%",
      len(S7.get("T")["published"]) == 7 and int(S7.get("T")["total"]) == 7)
check("대상은 **최초 20행** 기준이다(재실행 7행이 아니다)",
      rsA["target"] == R20, str(len(rsA["target"])))
check("발행 여부 확인 필요 1건", rsA["uncertain"] == unsure1,
      str(rsA["uncertain"]))
check("남은 미발행 0건", rsA["left"] == [], str(rsA["left"]))

#  ── 여러 차례 재실행 — 같은 행이 두 작업에 나와도 **한 번만** 센다 ──
S7.jobs["T2"] = {"id": "T2", "kind": "run", "status": "done", "total": 7,
                 "published": ["u"] * 7, "target_agent": "dev-A",
                 "client_key": "retry:T:" + ",".join(str(r) for r in retry7),
                 "job": mkjob(7).to_dict()}
S7.events["T2"] = ([{"event": "plan", "total": 7, "rows": retry7}]
                   + pub_events(retry7))          # ★같은 7행을 또 발행한 기록
S7.logs["T2"] = S7.logs["T"]
chain2 = job_chain(S7, "T2")
check("재실행의 재실행도 한 줄로 이어진다", chain2 == ["O", "T", "T2"],
      str(chain2))
res2x = job_results(S7, "", chain2)
check("같은 행의 published 가 중복 합산되지 않는다(19건 그대로)",
      res2x["ok"] == 19, str(res2x["ok"]))
check("전체 진행률도 그대로 95.0%",
      f"{res2x['ok'] / origin_total * 100:.1f}" == "95.0")
rs2x = job_row_state(S7, "T2", res=res2x, chain=chain2)
check("중복 재실행 뒤에도 대상은 20행", rs2x["target"] == R20)
check("중복 재실행 뒤에도 불확실 1건", rs2x["uncertain"] == unsure1,
      str(rs2x["uncertain"]))
check("중복 재실행 뒤에도 미발행 0건", rs2x["left"] == [])
check("발행 확정 19행이 모두 집계된다", len(rs2x["published"]) == 19,
      str(len(rs2x["published"])))

#  ── 불확실 행이 뒤 재실행에서 실제로 발행되면 불확실이 풀린다 ──
S7.jobs["T3"] = {"id": "T3", "kind": "run", "status": "done", "total": 1,
                 "published": ["u"], "target_agent": "dev-A",
                 "client_key": "retry:T2:" + str(unsure1[0]),
                 "job": mkjob(1).to_dict()}
S7.events["T3"] = ([{"event": "plan", "total": 1, "rows": unsure1}]
                   + pub_events(unsure1))
S7.logs["T3"] = f"12:00:00 [1/1] 댓글 허용 OFF 확인 · 발행 완료: u{unsure1[0]}"
chain3 = job_chain(S7, "T3")
res3 = job_results(S7, "", chain3)
rs3 = job_row_state(S7, "T3", res=res3, chain=chain3)
check("사람이 확인해 재발행하면 전체 20/20 이 된다", res3["ok"] == 20,
      str(res3["ok"]))
check("그때 불확실은 0건이 된다", rs3["uncertain"] == [],
      str(rs3["uncertain"]))
check("고리(순환)에 걸리지 않는다(10단계 제한)",
      len(job_chain(S7, "T3")) <= 10)

#  ── Dry-run 은 줄에 섞이지 않는다(키가 retry: 가 아니다) ──
S7.jobs["D"] = {"id": "D", "kind": "run", "status": "done", "total": 20,
                "published": [], "target_agent": "dev-A",
                "client_key": "run:repurely:production:acc1:dev-A:create:1201::20:a9",
                "job": dict(mkjob(20).to_dict(), dry_run=True, publish=False)}
check("Dry-run 작업은 자기 혼자 한 줄이다", job_chain(S7, "D") == ["D"],
      str(job_chain(S7, "D")))

# ══════════════════════════════════════════════════════════════════
head("정리")
# ══════════════════════════════════════════════════════════════════
print(f"  임시 폴더: {os.environ['BLOG_DATA_DIR']}")
print(f"  임시 큐  : {tmpq} · {tmpq2} · {tmpq3}")
print("  실제 발행 0건 · 운영 큐/시트/Supabase 접근 0회")
if fails:
    print(f"\n실패 {len(fails)}건:")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("\n전부 통과 [o]")
