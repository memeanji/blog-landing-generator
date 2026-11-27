r"""자동 진행 갱신 예산 검증 — 무한 새로고침이 불가능한지 본다 (2026-11-27)

    .\.venv\Scripts\python.exe scripts\test_watch_plan.py

★브라우저·네이버·시트·운영 큐·운영 DB·운영 세션을 건드리지 않는다. **가상 시계**로
  규칙만 돌리므로 6시간 시나리오도 즉시 끝난다(실제 대기 없음).
★화면 코드는 실행하지 않고 `streamlit_app.py` 에서 함수·상수만 꺼낸다
  (`scripts/test_stage9_b1_budget.py` 와 같은 방식).

검증 항목 (사용자 요청 ⑬~⑮)
  ⑬ ticks · 무변화 경과 · 하드 상한이 소진되면 **갱신을 멈춘다**(작업 미변경)
  ⑭ 진행 신호가 바뀌면 ticks·무변화만 리셋되고 하드 상한은 그대로다
  ⑮ 어떤 경우에도 **무한 새로고침이 되지 않는다**(꼬리 루프 시뮬레이션)
  그 외 수동 모드·닫힌 계획은 갱신을 요청하지 않는다 · [상태 다시 확인] 동작
"""
from __future__ import annotations

import ast
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("BLOG_DATA_DIR",
                      str(Path(tempfile.mkdtemp(prefix="blog_watchplan_"))))
os.environ.setdefault("BLOG_ACCOUNTS_REMOTE", "0")
os.environ.setdefault("BLOG_QUEUE_BACKEND", "local")
sys.path.insert(0, str(ROOT))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from v2 import batch_plan as bp                                # noqa: E402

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


class Clock:
    """가상 시계 — 운영 코드가 `time.monotonic()`/`sleep()` 을 부르면 시간만 흐른다."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


class FakeSt:
    def __init__(self) -> None:
        self.session_state: dict = {}
        self.msgs: list = []

    def warning(self, msg, **kw):
        self.msgs.append(str(msg))

    def info(self, msg, **kw):
        self.msgs.append(str(msg))

    def error(self, msg, **kw):
        self.msgs.append(str(msg))

    def rerun(self):
        pass


CLOCK = Clock()
ST = FakeSt()

#  ── 화면에서 상수와 함수만 꺼낸다 ─────────────────────────────────
APP = (ROOT / "streamlit_app.py").read_text(encoding="utf-8")
TREE = ast.parse(APP)
NS: dict = {"st": ST, "time": CLOCK, "batch_plan": bp, "chr": chr}
for _n in TREE.body:                       # 대문자 상수
    if isinstance(_n, ast.Assign) and len(_n.targets) == 1:
        _tg = _n.targets[0]
        _names = ([getattr(e, "id", "") for e in _tg.elts]
                  if isinstance(_tg, ast.Tuple) else [getattr(_tg, "id", "")])
        if _names and all(x.isupper() for x in _names if x):
            try:
                _vals = ast.literal_eval(_n.value)
            except Exception:                                  # noqa: BLE001
                continue
            if isinstance(_tg, ast.Tuple):
                _vals = _vals if isinstance(_vals, tuple) else (_vals,)
                for _k, _v in zip(_names, _vals):
                    NS[_k] = _v
            else:
                NS[_names[0]] = _vals
WANT = ("begin_render", "render_scope", "render_seq", "plan_signal",
        "watch_plan", "watch_plan_reset", "watch_plan_wanted")
for _n in TREE.body:
    if isinstance(_n, ast.FunctionDef) and _n.name in WANT:
        exec(compile(ast.Module([_n], []), "streamlit_app.py", "exec"), NS)

missing = [w for w in WANT if w not in NS]
check("화면에서 함수 7개를 꺼냈다", not missing, str(missing))
for k in ("WATCH_PLAN_KEY", "WATCH_PLAN_TICKS", "WATCH_PLAN_STALE_SEC",
          "WATCH_PLAN_HARD_SEC"):
    check(f"상수 {k} 를 꺼냈다", k in NS)

begin_render = NS["begin_render"]
render_seq = NS["render_seq"]
watch_plan = NS["watch_plan"]
watch_plan_reset = NS["watch_plan_reset"]
watch_plan_wanted = NS["watch_plan_wanted"]
plan_signal = NS["plan_signal"]
PKEY = NS["WATCH_PLAN_KEY"]
TICKS = NS["WATCH_PLAN_TICKS"]
STALE = NS["WATCH_PLAN_STALE_SEC"]
HARD = NS["WATCH_PLAN_HARD_SEC"]

print(f"\n[예산] ticks={TICKS} · 무변화={STALE / 60:.0f}분 · 하드={HARD / 3600:.0f}시간")


def mkplan(auto: bool = True, status: str = bp.RUNNING) -> dict:
    return {"id": "P1", "auto": auto, "status": status, "index": 0, "rev": 1,
            "total": 50, "sizes": [10] * 5,
            "batches": [{"no": 1, "size": 10, "status": bp.LOGIN_WAIT,
                         "published": 0, "run_job": "", "login_job": ""}]}


def render_loop(plan, *, progress_every: int = 0, limit: int = 20000):
    """꼬리의 자동 새로고침 루프를 그대로 흉내 낸다 → (렌더 수, 멈춘 이유)."""
    n, why = 0, ""
    while True:
        begin_render()
        keep, why = watch_plan(plan)
        ST.session_state[PKEY] = render_seq() if keep else 0
        if not watch_plan_wanted():
            return n, why
        CLOCK.sleep(2.0)                   # 운영 꼬리: time.sleep(2.0) → st.rerun()
        n += 1
        if progress_every and n % progress_every == 0:
            #  진행 신호 — 발행이 한 건 끝난 것처럼 바꾼다
            plan["batches"][0]["published"] = int(
                plan["batches"][0]["published"]) + 1
        assert n < limit, "무한 루프 — 예산이 전혀 걸리지 않았다"


# ══════════════════════════════════════════════════════════════════
head("⑬ 예산 소진 → 갱신을 멈춘다 (아무 진행도 없는 경우)")
# ══════════════════════════════════════════════════════════════════
ST.session_state.clear()
CLOCK.t = 1000.0
plan = mkplan()
n, why = render_loop(plan)
check("유한 번 만에 멈춘다", 0 < n < 20000, f"{n}회 렌더")
check("멈춘 이유를 말한다", bool(why), why)
check("무변화 15분 안에 멈췄다", n * 2.0 <= STALE + 4.0, f"{n * 2.0:.0f}초")
check("작업을 취소하지 않았다(예산 상태만 남는다)",
      set(ST.session_state) <= {PKEY, NS["WATCH_PLAN_BUDGET_KEY"],
                                NS["RENDER_SEQ_KEY"]},
      str(sorted(ST.session_state)))
check("한 번 멈추면 계속 멈춘 상태다",
      watch_plan(plan) == (False, why), str(watch_plan(plan)))

# ══════════════════════════════════════════════════════════════════
head("⑭ 진행 신호 — ticks·무변화만 리셋 · 하드 상한은 그대로")
# ══════════════════════════════════════════════════════════════════
ST.session_state.clear()
CLOCK.t = 1000.0
plan = mkplan()
begin_render()
watch_plan(plan)
box = ST.session_state[NS["WATCH_PLAN_BUDGET_KEY"]]
t0_hard = box["hard_since"]
CLOCK.sleep(300.0)
plan["batches"][0]["published"] = 3        # 진행 신호
begin_render()
watch_plan(plan)
box = ST.session_state[NS["WATCH_PLAN_BUDGET_KEY"]]
check("진행 신호로 ticks 가 리셋된다", int(box["ticks"]) <= 1, str(box["ticks"]))
check("진행 신호로 무변화 경과가 리셋된다", box["since"] == CLOCK.t,
      f"{box['since']} / {CLOCK.t}")
check("하드 상한은 리셋되지 않는다", box["hard_since"] == t0_hard,
      f"{box['hard_since']} / {t0_hard}")
check("plan_signal 은 시간이 아니라 상태만 본다",
      plan_signal(plan) == plan_signal(plan))
sig0 = plan_signal(plan)
CLOCK.sleep(1000.0)
check("시간만 흘러도 신호는 같다", plan_signal(plan) == sig0)
plan["index"] = 1
check("배치가 넘어가면 신호가 바뀐다", plan_signal(plan) != sig0)

# ══════════════════════════════════════════════════════════════════
head("⑮ 진행이 계속 있어도 하드 상한에서 멈춘다 (무한 새로고침 불가)")
# ══════════════════════════════════════════════════════════════════
ST.session_state.clear()
CLOCK.t = 1000.0
plan = mkplan()
n2, why2 = render_loop(plan, progress_every=3)      # 6초마다 진행 신호
check("진행이 계속돼도 멈춘다", 0 < n2 < 20000, f"{n2}회 렌더")
check("멈춘 이유가 하드 상한이다", "시간" in why2, why2)
check("하드 상한(6시간) 안에서 멈췄다", n2 * 2.0 <= HARD + 4.0,
      f"{n2 * 2.0 / 3600:.2f}시간")

# ══════════════════════════════════════════════════════════════════
head("그 외 — 수동 모드 · 닫힌 계획 · [상태 다시 확인]")
# ══════════════════════════════════════════════════════════════════
ST.session_state.clear()
begin_render()
check("수동 모드는 갱신을 요청하지 않는다", watch_plan(mkplan(auto=False))[0] is False)
check("닫힌 계획(완료)은 갱신을 요청하지 않는다",
      watch_plan(mkplan(status=bp.DONE))[0] is False)
check("계획이 없으면 갱신을 요청하지 않는다", watch_plan({})[0] is False)

ST.session_state.clear()
CLOCK.t = 1000.0
plan = mkplan()
n3, why3 = render_loop(plan)
check("예산 소진 후에는 요청하지 않는다", not watch_plan(plan)[0])
watch_plan_reset()
begin_render()
keep, _ = watch_plan(plan)
check("[자동 진행 상태 다시 확인] 으로 다시 시작된다", keep is True)
check("다시 확인도 큐·작업을 건드리지 않는다",
      set(ST.session_state) <= {PKEY, NS["WATCH_PLAN_BUDGET_KEY"],
                                NS["RENDER_SEQ_KEY"]},
      str(sorted(ST.session_state)))

#  지난 렌더의 요청이 남아 갱신이 이어지지 않는다
ST.session_state.clear()
begin_render()
watch_plan(plan)
ST.session_state[PKEY] = render_seq()
begin_render()                            # 다음 렌더 — 요청은 갱신되지 않았다
check("지난 렌더의 요청은 무효다", watch_plan_wanted() is False)

print()
if fails:
    print(f"실패 {len(fails)}건: {fails}")
    sys.exit(1)
print("전부 통과 [o]")
