r"""블로그 랜딩 생성기 — Streamlit UI.

    실행_Streamlit.bat   (또는  python -m streamlit run streamlit_app.py)

★이 화면은 **Playwright 를 직접 실행하지 않는다.** 고른 값으로 `Job` 을 만들어 큐에 넣기만
  하고(`v2.queue_store`), 실제 실행은 그 PC 의 로컬 에이전트(`v2.agent`)가 한다.

    Streamlit(UI) ──submit──▶ 큐 ──claim──▶ Local Agent ──▶ v2.run / v2.run_production
                     ▲                          │
                     └────── 로그·@@EVENT ───────┘

  · 화면이 하는 일은 **Job 조립 + 큐 저장 + 상태 보기** 뿐이다.
  · 브랜드를 고르면 기준시트와 UTM 빌더가 **한 세트로** 따라온다(`brands.json`).
  · `ready:false` 인 브랜드(준비 중)는 실행 버튼이 잠긴다. CLI 쪽에서도 한 번 더 막는다.
  · 네이버 로그인 세션은 항상 실행하는 PC 의 `sessions/<account>/` 에만 남는다.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from v2 import (accounts, batch_plan, brands, catalog, landing_sheet,  # noqa: E402
                queue_store, session_store, sheets, timeutil)
from v2 import pairing                                                   # noqa: E402
from v2.login_state import LABEL as GRADE_LABEL                          # noqa: E402
from v2.job import FLOWS, KINDS, PROD_MODES, Job, python_exe              # noqa: E402

st.set_page_config(page_title="시리즈빌더", page_icon="📝", layout="wide")

# ── 표시용 CSS (기능과 무관) ──────────────────────────────────────
#   · 제목은 기본보다 살짝 작게
#   · 브랜드/기준시트/UTM 빌더 안내는 **본문 글씨 크기·색**으로(st.caption 은 작고 연하다)
st.markdown("""
<style>
  /* 상단 여백을 '조금만' 줄인다.
     ★Streamlit 고정 헤더가 약 3.75rem 이라 그보다 작게 주면 제목이 헤더 뒤로 잘린다.
       기본값(약 6rem)에서 4.75rem 으로만 줄인다 — 음수 margin·translate 는 쓰지 않는다. */
  .block-container, [data-testid="stMainBlockContainer"] {
      padding-top: 4.75rem !important;
  }
  h1 { font-size: 1.9rem !important;
       padding-top: .25rem !important; padding-bottom: .1rem !important;
       margin-bottom: .35rem !important; }
  /* 라벨 → 줄바꿈 → 값. 항목마다 한 칸 띄운다(한 줄에 이어붙이지 않는다) */
  .info-block { margin: 0 0 .5rem 0; }
  .info-item  { margin: 0 0 .6rem 0; }
  .info-label { font-size: 1rem; font-weight: 700; line-height: 1.35;
                color: inherit; }
  .info-value { font-size: 1rem; line-height: 1.35; color: inherit; }
  .pair-code  { font-size: 2rem; font-weight: 700; letter-spacing: .35em;
                text-align: center; padding: .5rem 0; margin: .3rem 0;
                border: 1px dashed currentColor; border-radius: .5rem; }
</style>
""", unsafe_allow_html=True)


def info_block(*pairs: tuple[str, str]) -> str:
    """`라벨 / 값` 을 항목마다 줄을 바꿔 쌓는다(본문 크기 · 라벨만 굵게)."""
    items = "".join(
        f"<div class='info-item'><div class='info-label'>{label}</div>"
        f"<div class='info-value'>{value}</div></div>"
        for label, value in pairs)
    return f"<div class='info-block'>{items}</div>"

RUNNING_STATES = (queue_store.PENDING, queue_store.RUNNING)
NEWLINE = chr(10)
BADGE = {queue_store.PENDING: "⏳ 대기", queue_store.RUNNING: "▶ 실행 중",
         queue_store.DONE: "✅ 완료", queue_store.FAILED: "❌ 실패",
         queue_store.CANCELED: "⏹ 중단됨"}

# @@EVENT 의 stage 이름 → 사람이 읽는 단계 이름
STAGE_LABELS = {
    "brand_config": "브랜드 설정",
    "reference_sheet_selected": "기준시트 선택",
    "reference_sheet_access": "기준시트 접근",
    "utm_sheet_selected": "UTM 빌더 선택",
    "utm_sheet_access": "UTM 빌더 접근",
    "reference_lookup": "기준글 조회",
    "result_columns": "결과 기록 열 확인",
    "row_match": "대상 행 매칭",
    "product_url_lookup": "최종 제품 URL 조회",
    "product_link_find": "기존 제품링크 탐색",
    "product_link_remove": "기존 제품링크 제거",
    "product_link_insert": "신규 제품링크 입력",
    "product_link_verify": "신규 링크 검증",
    "post_build": "글 작성",
    "sheet_mark_done": "시트 완료 표시",
}


# ══════════════════════════════════════════════════════════════════
# 캐시 (읽기 전용 — 브라우저를 켜지 않는다)
# ══════════════════════════════════════════════════════════════════
@st.cache_resource
def get_store():
    """큐 연결 객체(프로세스에 한 번 만들어 재사용한다).

    ★2026-11-03 — 원격 큐를 쓰는 설정이면 **strict**: 붙지 못하면 로컬 큐로
      조용히 내려가지 않고 예외를 던진다. 예전에는 조용히 내려간 객체가 이
      캐시에 박혀서, 작업을 넣어도 PC 가 못 보는 상태를 **관리자 재부팅** 말고는
      풀 수 없었다. 예외는 캐시되지 않으므로 [연결 다시 맺기]·새로고침으로
      곧바로 다시 시도된다.
    """
    return queue_store.get_store(strict=queue_store.wants_remote())


@st.cache_data(ttl=300, show_spinner=False)
def load_catalog(brand_id: str, account_id: str, ref_tab: str,
                 refresh: bool = False) -> dict:
    """★브랜드가 캐시 키의 맨 앞이다 — 브랜드끼리 목록이 섞이면 안 된다."""
    # ★시트를 읽는 데 필요한 것은 **브랜드와 탭**이다. 계정 목록 파일이 있느냐에
    #   매이면 안 된다(클라우드에는 그 파일이 없어 시트조차 못 읽었다).
    try:
        acc = accounts.resolve(account_id) if account_id else None
    except Exception:                                          # noqa: BLE001
        acc = None
    return catalog.load(acc, ref_tab=ref_tab, refresh=refresh, brand=brand_id)


@st.cache_data(ttl=300, show_spinner=False)
def load_tabs(brand_id: str, refresh: bool = False) -> dict:
    """`기준 계정` 선택지 = **그 브랜드 기준시트의 `… 기준랜딩` 탭들**.

    ★코드에 계정을 박지 않는다. 시트에 탭을 추가하면 화면에 그대로 늘어난다.
    """
    return catalog.load_tabs(brand_id, refresh=refresh)


@st.cache_data(ttl=120, show_spinner=False)
def preview_rows(brand_id: str, flow: str, media: str, deficiency: str, kind: str,
                 date: str, campaign: str, mode: str) -> dict:
    """실행 전에 시트만 읽어 '무엇이 매칭됐고 어떤 제품 URL 이 들어가는지' 보여준다.

    ★읽기 전용이다. Playwright 도, 시트 쓰기도 하지 않는다(쓰기 자리 확인은 Dry-run 에서).
    """
    from v2.config import load_settings
    brand = brands.resolve(brand_id)
    brand.require_ready()
    sheets.set_brand(brand)
    landing_sheet.set_brand(brand)
    settings = load_settings()
    settings.check()
    lines: list[str] = []
    out: dict = {"brand": brand.summary(), "rows": [], "reference": None,
                 "log": lines}

    def log(msg: str = "") -> None:
        lines.append(str(msg))

    ref = sheets.find_reference(settings.service_account_json,
                                settings.spreadsheet_id, media, deficiency, kind)
    out["reference"] = {"url": ref.url, "row": ref.row,
                        "product_url": ref.product_url}
    if flow == "production":
        finder = (landing_sheet.find_pending_rows if mode == "create"
                  else landing_sheet.find_published_rows)
        rows = finder(settings.service_account_json, settings.spreadsheet_id,
                      media, date, log, campaign=campaign or "",
                      note=deficiency or "", on_missing="drop")
        out["rows"] = [{"행": r["row"], "순번": r.get("seq", ""),
                        "utm_campaign": r.get("campaign", ""),
                        "최종 제품 URL": r.get("product_url", ""),
                        "블로그 링크": r.get("blog_url", "")} for r in rows]
    return out


# ══════════════════════════════════════════════════════════════════
# 접근 · 내 PC(Agent) — 실행은 언제나 **사용자 PC 의 Agent** 가 한다.
#   화면은 큐에 넣기만 하고, Playwright 는 클라우드에서 절대 돌지 않는다.
# ══════════════════════════════════════════════════════════════════
# 화면 버전 — 배포할 때마다 바뀐다. "지금 보는 게 최신인가" 를 눈으로 확인하려고 둔다.
#   (클라우드는 새로고침해도 옛 화면이 잠깐 남을 수 있어, 이 번호로 가른다)
APP_VERSION = "11-27 12:52"


def _job_has(field: str) -> bool:
    """지금 import 된 `Job` 이 이 필드를 아는가.

    ★클라우드가 화면(streamlit_app.py)만 새로 읽고 `v2.job` 은 옛 모듈을 그대로 쓸 때가 있다.
      새 옵션을 생성자에 그냥 넘기면 그 순간 화면 전체가 TypeError 로 죽으므로,
      **넘기기 전에 물어본다.** 옛 모듈이면 그 옵션만 빠지고 화면은 산다.
    """
    try:
        return field in Job.__dataclass_fields__                # noqa: SLF001
    except Exception:                                           # noqa: BLE001
        return False

AGENT_DOWNLOAD_URL = ("https://github.com/memeanji/blog-landing-generator/"
                      "releases/latest/download/BlogLandingAgentSetup.exe")
AGENT_RELEASES_URL = "https://github.com/memeanji/blog-landing-generator/releases/latest"


# 비밀번호를 담는 키 이름(먼저 찾은 것을 쓴다). ★값은 코드에 두지 않는다.
PASSWORD_KEYS = ("TEAM_PASSWORD", "APP_PASSWORD")


def app_password() -> str:
    """팀 공용 비밀번호 — `.streamlit/secrets.toml` 또는 Streamlit Secrets 에서 읽는다.

    로컬:      .streamlit/secrets.toml   TEAM_PASSWORD = "…"
    클라우드:  앱 Settings → Secrets      TEAM_PASSWORD = "…"
    ★코드·로그·화면 어디에도 값이 남지 않는다(비교만 한다).
    """
    for key in PASSWORD_KEYS:
        try:
            v = st.secrets.get(key, "")
        except Exception:                                      # noqa: BLE001
            v = ""
        v = str(v or os.getenv(key) or "").strip()
        if v:
            return v
    return ""


def require_password() -> bool:
    """비밀번호가 설정돼 있으면 통과할 때까지 화면을 막는다."""
    want = app_password()
    if not want:                       # 설정 전(로컬 개발 등) — 막지 않는다
        return True
    if st.session_state.get("authed"):
        return True
    st.title("네이버 블로그 랜딩 생성기")
    st.markdown(info_block(("접근", "팀 공용 비밀번호를 입력해 주세요")),
                unsafe_allow_html=True)
    with st.form("gate"):
        pw = st.text_input("비밀번호", type="password", key="gate_pw")
        if st.form_submit_button("들어가기", type="primary"):
            if pw == want:
                st.session_state["authed"] = True
                st.rerun()
            else:
                st.error("비밀번호가 다릅니다.")
    st.caption("비밀번호는 앱 Secrets 에만 저장됩니다(저장소·코드에는 없습니다).")
    return False


def my_device(store) -> dict | None:
    """이 브라우저가 연결한 PC. 링크(?device=…) → 살아 있는 Agent 순으로 찾는다."""
    want = st.query_params.get("device") or st.session_state.get("device_id") or ""
    if isinstance(want, (list, tuple)):   # 주소에 같은 이름이 여러 번 올 수 있다
        want = want[0] if want else ""
    want = str(want).strip()
    if want:
        dev = store.device(want) if hasattr(store, "device") else None
        if dev:
            st.session_state["device_id"] = dev["device_id"]
            return dev
    # 자동으로 잡아 주는 건 **내 PC 에서 띄운 화면**일 때만이다.
    #   ★서버 화면에서도 이렇게 했더니, 팀 비밀번호만 아는 사람이 들어와
    #     [실행] 을 누르면 **남의 PC 에서 그 사람 네이버 계정으로** 글이 올라갔다.
    #     서버 화면에서는 아래 '어느 PC 에서 돌릴지' 를 직접 고르게 한다.
    if not sys.platform.startswith("win"):
        return None
    alive = [a for a in store.agents(max_age_sec=30)
             if a.get("alive") and a.get("state") != "stopped"]
    if len(alive) == 1:
        a = alive[0]
        return {"device_id": a["agent"],
                "label": a.get("label") or a.get("host") or a["agent"],
                "state": a.get("state", "idle"), "alive": True,
                "version": a.get("version", ""), "last_seen": a.get("at", "")}
    return None


def link_device(device_id: str) -> None:
    """이 브라우저가 쓸 PC 를 정한다.

    ★주소(query params)는 여기서 바꾸지 않는다. 화면을 그리는 도중에 바꾸면
      그것만으로도 다시 그리기가 걸려, 방금 그린 요소와 부딪혀 빨간 오류
      (removeChild)가 났다. 바꾸는 일은 맨 위 `sync_address()` 에서 한 번만 한다.
    """
    st.session_state["device_id"] = device_id
    st.session_state["_address"] = device_id       # 다음 그리기 때 주소에 반영
    st.session_state["_just_linked"] = device_id   # 알림도 다음 그리기 때


def unlink_device() -> None:
    """연결을 끊는다(주소 정리는 마찬가지로 맨 위에서 한 번만)."""
    st.session_state.pop("device_id", None)
    st.session_state["_address"] = ""
    st.session_state.pop("_just_linked", None)


def sync_address() -> None:
    """주소를 세션 상태에 맞춘다 — **화면을 그리기 전에 한 번만** 부른다."""
    # ★확인 대기 중인 멱등성 키는 `_address` 와 **무관하게** 항상 맞춘다
    #   (아래 early return 뒤에 두면 새로고침 복구가 안 된다).
    sync_pending_key()
    sync_plan_key()
    sync_job_key()
    want = st.session_state.pop("_address", None)
    if want is None:
        return
    try:
        if want:
            if st.query_params.get("device") != want:
                st.query_params["device"] = want
        else:
            st.query_params.pop("device", None)
    except Exception:                              # noqa: BLE001
        pass


def sync_pending_key() -> None:
    """'등록 여부 확인 불가' 멱등성 키를 **주소에도** 남긴다.

    ★`st.session_state` 는 브라우저를 새로 고치면 사라진다. 그러면 확인해야 할
      작업의 키를 잃어버리고, 사용자는 같은 작업을 다시 넣게 된다(중복 발행).
      주소(`?pending=…`)에 있으면 새로고침·재접속 후에도 그 작업을 조회할 수 있다.
      ※키는 무작위 식별자일 뿐이라 주소에 남아도 비밀이 새지 않는다.
    """
    try:
        pend = st.session_state.get("_pending_submit") or {}
        key = pend.get("key") or ""
        if not key:                                # 세션에 없으면 주소에서 되살린다
            from_url = st.query_params.get("pending") or ""
            if isinstance(from_url, (list, tuple)):
                from_url = from_url[0] if from_url else ""
            if from_url:
                st.session_state["_pending_submit"] = {
                    "key": str(from_url), "label": "작업", "at": "",
                    "from_url": True}
            return
        if st.query_params.get("pending") != key:
            st.query_params["pending"] = key
    except Exception:                              # noqa: BLE001
        pass


def sync_plan_key() -> None:
    """진행 중인 배치 계획 번호를 **주소에도** 남긴다(새로고침·재접속 복구용).

    ★`st.session_state` 는 브라우저를 새로 고치면 사라진다. 주소(`?plan=…`)에
      있으면 어느 계획을 보고 있었는지 정확히 되찾는다(열린 계획이 둘 이상일 때
      '가장 최근' 을 집어 엉뚱한 계획을 붙잡는 일이 없다).
    ★**열려 있는 계획만** 되살린다 — 닫은 계획이 다시 뜨면 안 된다.
    """
    try:
        pid = str(st.session_state.get("plan_id") or "")
        if pid:
            if st.query_params.get("plan") != pid:
                st.query_params["plan"] = pid
            return
        from_url = st.query_params.get("plan") or ""
        if isinstance(from_url, (list, tuple)):
            from_url = from_url[0] if from_url else ""
        if not from_url:
            return
        got = batch_plan.get(str(from_url))
        if got is not None and batch_plan.is_open(got):
            st.session_state["plan_id"] = str(from_url)
        else:
            st.query_params.pop("plan", None)
    except Exception:                              # noqa: BLE001
        pass

def sync_job_key() -> None:
    """진행 중인 **발행 작업 번호**를 주소에도 남긴다(새로고침·재접속 복구용).

    ★단일 작업으로 바뀐 뒤에는 이 번호가 '지금 발행 중인 것' 의 유일한 표지다.
      `st.session_state` 는 새로고침이면 사라지므로 주소(`?job=...`)에 함께 둔다.
    ★여기서는 큐를 **건드리지 않는다**. 번호가 살아 있는지는 화면이 그릴 때
      `store.get()` 으로 확인하고, 없으면 그때 주소에서 지운다.
    """
    try:
        jid = str(st.session_state.get("job_id") or "")
        if jid:
            if st.query_params.get("job") != jid:
                st.query_params["job"] = jid
            return
        from_url = st.query_params.get("job") or ""
        if isinstance(from_url, (list, tuple)):
            from_url = from_url[0] if from_url else ""
        if from_url:
            st.session_state["job_id"] = str(from_url)
    except Exception:                              # noqa: BLE001
        pass


def drop_job_key() -> None:
    """주소에서 작업 번호를 지운다(작업·큐는 건드리지 않는다)."""
    try:
        st.query_params.pop("job", None)
    except Exception:                              # noqa: BLE001
        pass


def clear_pending_key() -> None:
    """확인이 끝났으면 세션과 주소에서 모두 지운다."""
    st.session_state.pop("_pending_submit", None)
    try:
        st.query_params.pop("pending", None)
    except Exception:                              # noqa: BLE001
        pass


def running_job(store, device) -> str:
    """이 PC 에서 지금 돌고 있는 작업 제목(없으면 빈 문자열) — 중복 실행 방지용."""
    if not device:
        return ""
    want = device.get("device_id")
    for rec in store.list_jobs(limit=12):
        if rec.get("status") not in (queue_store.PENDING, queue_store.RUNNING):
            continue
        if rec.get("target_agent") in ("", want) or rec.get("agent") == want:
            return str(rec.get("title") or rec.get("id"))
    return ""


def render_agent_panel(store) -> dict | None:
    """사이드바 — 🟢/🔴 상태 · 설치 버튼 · 6자리 페어링."""
    st.header("내 PC Agent")
    dev = my_device(store)
    just = st.session_state.pop("_linked_name", None)
    if just:
        st.toast(f"연결됐습니다 — {just}")
    if dev and dev.get("alive"):
        st.success("🟢 연결됨")
        st.markdown(info_block(("PC 이름", dev.get("label") or dev["device_id"]),
                               ("마지막 연결", (dev.get("last_seen") or "")[11:16] or "-")),
                    unsafe_allow_html=True)
        if dev.get("version"):
            st.caption(f"Agent 버전 {dev['version']}")
        if st.button("연결 해제", use_container_width=True):
            unlink_device()
            st.rerun()
        return dev

    if dev and not dev.get("alive"):
        st.warning("🟡 연결은 돼 있지만 Agent 가 꺼져 있습니다")
        st.markdown(info_block(("PC 이름", dev.get("label") or dev["device_id"])),
                    unsafe_allow_html=True)
        st.caption("그 PC 를 켜고 작업표시줄에 **블로그 랜딩 Agent** 가 있는지 "
                   "확인해 주세요.")
        return dev

    # 이미 등록된 PC 가 있으면, 그중 내 PC 를 고르게 한다(한 번 고르면 기억한다)
    known = [a for a in store.agents(max_age_sec=30)
             if a.get("state") != "stopped"]
    if known:
        st.info("어느 PC 에서 돌릴지 골라 주세요.")
        def _name(a):
            mark = "🟢" if a.get("alive") else "🔴"
            return f"{mark} {a.get('label') or a.get('host') or a.get('agent')}"
        pick = st.selectbox("내 PC", known, format_func=_name,
                            index=None, placeholder="PC 선택",
                            key="device_pick")
        if pick is not None and st.button("이 PC 로 연결", use_container_width=True,
                                          type="primary"):
            link_device(pick["agent"])
            st.rerun()
        st.caption("한 번 고르면 이 브라우저는 계속 그 PC 를 씁니다. "
                   "**내 PC 가 목록에 없으면** 아래에서 설치하고 연결해 주세요.")
        st.divider()

    st.error("🔴 Agent 연결 안 됨")
    st.link_button("⬇ Windows Agent 설치", AGENT_DOWNLOAD_URL,
                   use_container_width=True, type="primary")
    st.caption(f"[릴리스 페이지 열기]({AGENT_RELEASES_URL})")

    code = st.session_state.get("pair_code")
    if st.button("연결 코드 받기", use_container_width=True):
        try:
            got = store.create_pairing(minutes=10)
            st.session_state["pair_code"] = got["code"]
            code = got["code"]
        except Exception as exc:                   # noqa: BLE001
            st.error(f"코드를 만들지 못했습니다: {exc}")
    if code:
        st.markdown(f"<div class='pair-code'>{code}</div>", unsafe_allow_html=True)
        st.caption("설치 후 트레이 아이콘 → **연결** 에 이 번호를 입력하세요 (10분간 유효)")
        got = None
        try:
            got = store.pairing_result(code)
        except Exception:                          # noqa: BLE001
            got = None
        if got:
            # 알림은 다음 그리기에서 보여 준다(여기서 그리면 곧 지워질 요소가
            # 다시 그리기와 부딪혀 빨간 오류가 났다)
            st.session_state["_linked_name"] = (got.get("label")
                                                or got["device_id"])
            link_device(got["device_id"])
            st.session_state.pop("pair_code", None)
            st.rerun()
        else:
            st.caption("연결을 기다리는 중…")
            if st.button("연결 확인", use_container_width=True):
                st.rerun()
    return None


@st.cache_data(ttl=60, show_spinner=False)
def brand_names() -> dict:
    """내부 브랜드 키 → 화면 표시명 (repurely → 리퓨어리 …)."""
    try:
        return {b.id: b.title for b in brands.load_brands(include_disabled=True)}
    except Exception:                                          # noqa: BLE001
        return {}


def brand_name(key: str) -> str:
    """★화면에는 항상 한글 브랜드명으로 보여 준다.
    내부 Job/queue/CLI 는 키(`repurely` · `doctor_nuscent`)를 그대로 쓴다.
    설정에 없는 키가 들어오면(옛 기록 등) 원문을 그대로 둔다."""
    k = (key or "").strip()
    return brand_names().get(k, k)


def today_tag() -> str:
    now = datetime.now()
    return f"{now.month}{now.day:02d}"


def start_local_agent() -> str:
    """이 PC 에 에이전트를 하나 띄운다(창 없이)."""
    flags = 0
    if sys.platform == "win32":
        flags = 0x00000008 | 0x08000000          # DETACHED_PROCESS | CREATE_NO_WINDOW
    subprocess.Popen([python_exe(), "-m", "v2.agent"], cwd=str(ROOT),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL, creationflags=flags)
    return f"{python_exe()} -m v2.agent"


# ══════════════════════════════════════════════════════════════════
# 실행 준비 — 로그인(수동) + 에이전트 확보를 버튼 하나로 묶는다.
#   ★기존 기능을 지우지 않고 **내부 함수로 재사용**한다.
#     · 로그인 창      = `v2.session --login <계정>`  (큐 kind="session")
#     · 세션 확인      = `v2.session --check <계정>`  (headless, 화면 버튼은 없앴지만 유지)
#     · 에이전트 시작  = `python -m v2.agent`         (이미 살아 있으면 띄우지 않는다)
#   ★로그인 창은 **에이전트가 도는 PC** 에서 열린다. 그래서 에이전트를 먼저 확보한 뒤
#     로그인 작업을 큐에 넣는다(순서를 바꾸면 로그인 창이 뜨지 않는다).
# ══════════════════════════════════════════════════════════════════
def live_agents(store) -> list[dict]:
    return [a for a in store.agents(max_age_sec=30)
            if a.get("alive") and a.get("state") != "stopped"]


def ensure_agent(store) -> bool:
    """에이전트가 없을 때만 이 PC 에 하나 띄운다. 띄웠으면 True."""
    if live_agents(store):
        return False                      # ★이미 돌고 있으면 중복 실행하지 않는다
    start_local_agent()
    for _ in range(10):                   # 하트비트가 찍힐 때까지 잠깐 기다린다
        time.sleep(0.5)
        if live_agents(store):
            break
    return True


def submit_session_job(store, brand, account, action: str,
                       device_id: str = "", ref_tab: str = "",
                       extra_args: list | None = None,
                       client_key: str = ""):
    """세션 작업(`--login` / `--check`)을 **내 PC 의 Agent** 앞으로 넣는다.

    ★어느 기준랜딩 탭인지도 함께 보낸다. 계정(세션 폴더)이 그 PC 에 아직
      없으면 **그 PC 에서** 만들어 쓰기 위해서다(여기서 만들면 서버 안에만 생긴다).
    ★2026-11-03 — 제출도 3상태로 확인한다(`SubmitResult`). 로그인 작업은
      중복으로 들어가도 창만 두 번 뜨지만, '확인 불가' 를 실패로 보면 사용자가
      계속 다시 누르게 되므로 같은 규칙을 쓴다.
    """
    titles = {"--login": "로그인", "--check": "세션 확인",
              "--logout": "로그아웃", "--confirm": "계정 확인 기록"}
    tab = ref_tab or getattr(account, "ref_tab", "") or ""
    extra = [action, account.id, "--events"]
    if tab:
        extra += ["--ref-tab", tab, "--brand", brand.id]
    extra += [a for a in (extra_args or []) if a]
    who = account.label or account.id
    got_id = getattr(account, "login_id", "") or ""
    return submit_guarded(
        store,
        Job(brand=brand.id, brand_config=brands.config_json(),
            account=account.id, ref_tab=tab,
            account_name=who, login_id=got_id, extra=extra),
        kind="session",
        title=f"{titles.get(action, action)} — {who}"
              + (f" ({got_id})" if got_id else ""),
        target_agent=device_id,
        label=f"{titles.get(action, action)} 작업",
        client_key=client_key)


def resolve_account(brand, ref_tab: str):
    """기준랜딩 탭을 고르면 **그 자리에서** 계정이 정해진다.

    ★예전에는 로컬 accounts.json 을 읽어야만 계정을 알 수 있었다. 클라우드
      화면에는 그 파일이 없으니 계정이 빈칸이 되고, "로그인했는가" 판단이
      아예 안 돼서 [실전 실행] 이 영영 잠겼다. 이제 파일에 기대지 않는다.

    찾는 순서
      1) 로컬 계정 목록 (각자 PC 에서 화면을 띄웠을 때 — 예전 그대로)
      2) 브랜드 설정의 `accounts` (화면·PC 양쪽에 이미 전달되는 설정)
      3) 탭 이름에서 만든 값 (설정에 없어도 빈칸이 되지 않게)
    세션 폴더 id 는 탭 이름에서 만들므로 어디서 계산하든 같다.
    """
    tab = (ref_tab or "").strip()
    found = accounts.ensure_for_tab(tab, brand, create=False)
    if found is not None:
        return found
    info = brand.account_of(tab) if hasattr(brand, "account_of") else {}
    # ★계정 키(세션 폴더 이름)는 설정에 적힌 값을 먼저 쓴다. 없을 때만 탭에서
    #   만든 값을 쓰는데, 그 값은 **PC 가 기준랜딩 탭으로 다시 풀어** 실제 계정을
    #   찾으므로 어긋나지 않는다(옛 설정이 깔린 화면에서도 안전하다).
    return accounts.Account(
        id=info.get("session_id") or accounts.tab_slug(tab, brand),
        label=info.get("name") or brand.account_name_of(tab) or tab,
        login_id=info.get("login_id", ""), blog_id=info.get("blog_id", ""),
        ref_tab=tab, brand=brand.id)


def session_ready(store, rec: dict) -> dict:
    """PC 가 돌려준 '준비 완료' 응답. 없으면 빈 dict.

    ★화면은 로컬 파일이 아니라 **이 응답**으로 로그인 여부를 판단한다.
    """
    if not rec or rec.get("status") != "done":
        return {}
    try:
        events, _ = store.read_events(rec["id"])
    except Exception:                                          # noqa: BLE001
        return {}
    for ev in reversed(events or []):
        #  ★`Log.event()` 가 만드는 키는 **`event`** 다(`v2/logger.py`).
        #    예전에는 `stage`·`name` 만 봐서 이 이벤트를 한 번도 찾지 못하고 늘
        #    아래 옛-Agent 폴백으로 떨어졌다 — `blog_verified` 를 볼 수 없었다.
        if (ev.get("event") == "session_ready"
                or ev.get("stage") == "session_ready"
                or ev.get("name") == "session_ready"):
            return ev
    # 옛 Agent 는 이 응답을 보내지 않는다 — 작업이 성공했으면 준비된 것으로 본다
    return {"session_ready": True, "legacy": True}


def session_job(store, account, brand=None) -> dict | None:
    """이 계정의 가장 최근 세션(로그인) 작업 기록.

    ★화면과 PC 가 같은 계정을 다른 이름으로 부를 수 있다. 화면(클라우드)에는
      계정 목록이 없어 탭에서 만든 이름을 쓰고, PC 는 원래 쓰던 이름을 쓴다.
      그래서 **둘 다** 같은 것으로 본다. 아니면 진행 상황을 못 찾는다.
    """
    names = {account.id}
    tab = getattr(account, "ref_tab", "") or ""
    if tab:
        try:
            names.add(accounts.tab_slug(tab, brand))
        except Exception:                                      # noqa: BLE001
            pass
    for rec in store.list_jobs(limit=20):
        if rec.get("kind") != "session":
            continue
        if (rec.get("job") or {}).get("account") not in names:
            continue
        return rec
    return None


def session_job_state(store, account) -> str:
    """이 계정의 최근 세션 작업 상태 — running / pending / done / failed / ''."""
    rec = session_job(store, account, getattr(account, "brand", None))
    return (rec or {}).get("status") or ""


#  수동 로그아웃 결과 3상태 — **창에서 무엇을 눌렀는지로 판단하지 않는다.**
#    PC 가 쿠키 없이 그 프로필을 다시 열어 로그인되는지 본 결과(`auto_login`)가
#    유일한 근거다. 'clean' 이 아니면 로그아웃됐다고 말하지 않는다.
LOGOUT_VERDICT = {
    "clean": ("✅ 로그아웃 확인됨",
              "이 계정은 재로그인이 필요한 상태입니다. 다른 계정으로 로그인해도 "
              "됩니다."),
    "auto_login_detected": ("⚠ 아직 로그인돼 있습니다",
                            "프로필만으로 다시 들어가집니다 — **로그아웃되지 "
                            "않았습니다.** 창에서 로그아웃을 마쳤는지 확인하고 "
                            "다시 눌러 주세요."),
    "unknown": ("❓ 확인하지 못했습니다",
                "로그아웃됐는지 **알 수 없습니다.** 로그아웃된 것으로 보지 마시고 "
                "[로그인 상태 다시 확인] 을 눌러 주세요."),
}


def logout_peers(account) -> tuple[list, str]:
    """이 등록과 **세션을 공유할 수 있는** 다른 등록 → `(목록, 실패사유)`.

    ★화면이 직접 본다 — 영향 범위를 보여 주고 **사용자 확인을 받기** 위해서다.
      판정 자체는 Agent 가 다시 한다(여기서는 보여 줄 거리만 만든다).
    ★계정 목록은 `load_accounts()` 가 **원격(Supabase) 우선**으로 가져온다 —
      이 PC 의 `accounts.json` 8건이 아니라 **등록 전체**를 본다.
    ★`has_session`(쿠키 보유)은 **PC 에서만** 알 수 있다. 화면(클라우드)에는
      세션 파일이 없어 전부 False 로 나온다 — 그래서 그 숫자는 쓰지 않는다.
    ★조회에 실패해도 **로그아웃을 막지 않는다**(막는 것은 발행 중·큐 조회 실패뿐).
      다만 '확인 못 했다' 는 사실은 그대로 알린다.
    """
    try:
        from v2 import login_state as _ls

        return list(_ls.session_peers(account) or []), ""
    except Exception as exc:                                   # noqa: BLE001
        return [], f"{type(exc).__name__}: {exc}"


def logout_verdict(store_obj, rec: dict | None) -> tuple[str, str, str] | None:
    """끝난 로그아웃 작업의 결과를 `(상태키, 제목, 설명)` 으로 돌려준다.

    ★`logout_done` 이벤트의 `auto_login` 값만 본다. 작업이 '완료' 로 끝났다는
      것과 **로그아웃이 됐다는 것은 다른 이야기**다 — 섞으면 안 된다.
    ★이벤트를 못 읽으면 `unknown` 이다(없는 것을 성공으로 만들지 않는다).
    """
    if not rec or not is_logout_job(rec):
        return None
    if (rec.get("status") or "") in RUNNING_STATES:
        return None                       # 아직 진행 중 — 판정하지 않는다
    try:
        events, _ = store_obj.read_events(rec.get("id") or "")
    except Exception:                                          # noqa: BLE001
        events = []
    got = ""
    for ev in reversed(list(events or [])):
        if (ev or {}).get("event") == "logout_done":
            got = str(ev.get("auto_login") or "")
            break
        if (ev or {}).get("event") == "logout_blocked":
            return ("blocked", "⛔ 로그아웃하지 않았습니다",
                    "PC 가 **이 화면에서는 안 보이는 공유 후보**를 찾아 중단했습니다"
                    "(PC 에만 있는 별칭 기록 등). 아래 버튼이 **확인 단계**로 "
                    "바뀌었으니, 영향 범위를 확인하고 한 번 더 눌러 주세요.")
    key = got if got in LOGOUT_VERDICT else "unknown"
    title, desc = LOGOUT_VERDICT[key]
    return (key, title, desc)


def render_progress(store, rec: dict, title: str = "진행 상황") -> None:
    """지금 무엇을 하고 있는지 짧게 보여 준다.

    ★사람이 PC 앞에서 기다리는 동안 "돌고는 있나?" 를 알 수 있어야 한다.
      자세한 내용은 아래 상세 화면에 그대로 있고, 여기서는 마지막 몇 줄만 본다.
    """
    if not rec:
        return
    status = rec.get("status") or ""
    started = (rec.get("created_at") or "")[11:19]
    passed = ""
    try:
        t0 = datetime.fromisoformat((rec.get("created_at") or "").replace("Z", ""))
        sec = int((datetime.now() - t0).total_seconds())
        passed = f"{sec // 60}분 {sec % 60}초" if sec >= 60 else f"{sec}초"
    except Exception:                                          # noqa: BLE001
        pass

    with st.container(border=True):
        head = st.columns([3, 1])
        head[0].markdown(f"**{title}** · {BADGE.get(status, status)}")
        head[1].caption(f"{started} 시작" + (f" · {passed} 지남" if passed else ""))

        total = int(rec.get("total") or 0)
        made = int(rec.get("made") or 0)
        published = list(rec.get("published") or [])
        if total or made or published:
            m = st.columns(3)
            m[0].metric("전체", total or "—")
            m[1].metric("작성", made)
            m[2].metric("발행", len(published))
            if total:
                st.progress(min(1.0, made / total), text=f"{made}/{total}건")

        try:
            text, _ = store.read_log(rec["id"])
        except Exception:                                      # noqa: BLE001
            text = ""
        lines = [ln for ln in text.splitlines() if ln.strip()]
        # 사람이 읽을 줄만 남긴다(내부 명령줄·빈 줄은 뺀다)
        lines = [ln for ln in lines if not ln.startswith("[agent] C:")]
        st.code(NEWLINE.join(lines[-6:]) or "시작하는 중입니다…", language="log")

        if status in RUNNING_STATES:
            st.caption("몇 초마다 저절로 갱신됩니다. 이 화면을 그대로 두셔도 됩니다.")
        elif status == "failed":
            why = (rec.get("error") or "").strip().splitlines()
            st.error("실패했습니다" + (f" — {why[0][:150]}" if why else ""))


# ══════════════════════════════════════════════════════════════════
# 배치 진행 — 10개씩 **순차**로. 배치가 바뀔 때마다 사람이 다시 로그인한다.
#   ★큐·에이전트·CLI 는 그대로다. 여기서는 "다음에 무엇을 큐에 넣을지"만 판단한다.
#     한 번에 한 배치만 큐에 올리므로 동시에 도는 일이 없다.
# ══════════════════════════════════════════════════════════════════
def _job_status(store, job_id: str) -> tuple[str, dict]:
    rec = store.get(job_id) if job_id else None
    return ((rec or {}).get("status") or ""), (rec or {})


def collect_results(store, pairs: list) -> dict:
    """작업들의 로그(@@EVENT)를 모아 **건별 성공/실패**를 정리한다.

    `pairs` = `[(묶음번호, 작업번호), ...]` - 단일 작업이면 한 쌍만 넣는다
    (10건 배치 시절의 계획은 배치마다 한 쌍씩 넣는다 -> `plan_results`).

    같은 행이 여러 번 나오면(재실행) **마지막 결과**를 쓰고, 한 번이라도 성공했으면
    성공으로 본다 - 이미 성공한 건이 실패 목록에 남지 않게 하기 위해서다.
    """
    by_row: dict = {}
    order: list = []
    #  ★발행 완료와 **시트 기록 완료**는 서로 다른 사실이다 - 따로 센다.
    #    · 실전용 : 행마다 `stage=sheet_mark_done` (ok/failed)
    #    · 검수용 : 배치 끝에 한 번 `sheet_written {written, rows}`
    sheet_ok: list = []
    sheet_bad: list = []
    bulk_written = 0
    for _bno, jid in pairs:
        if not jid:
            continue
        try:
            events, _ = store.read_events(jid)
        except Exception:                                      # noqa: BLE001
            continue
        events, _ = store.read_events(jid)
        for e in events:
            name = e.get("event")
            if name == "stage" and e.get("stage") == "sheet_mark_done":
                row = str(e.get("row") or "")
                (sheet_ok if e.get("status") == "ok" else sheet_bad).append(row)
                continue
            if name == "sheet_written":
                bulk_written += int(e.get("written") or 0)
                continue
            if name not in ("published", "post_failed"):
                continue
            row = str(e.get("row") or e.get("no") or "")
            item = {
                "batch": _bno,
                "행": e.get("row") or "",
                "순번": e.get("seq") or e.get("no") or "",
                "utm_campaign": e.get("campaign") or "",
                "블로그 URL": e.get("url") or e.get("blog_url") or "",
            }
            if name == "published":
                item.update({"ok": True, "단계": "발행", "사유": ""})
            else:
                item.update({"ok": False,
                             "단계": e.get("stage") or "post_build",
                             "사유": e.get("reason") or "",
                             "오류": (e.get("error") or "")[:200],
                             "구분": "공통" if e.get("scope") == "common"
                                     else "행"})
            if row not in by_row:
                order.append(row)
            prev = by_row.get(row)
            # 한 번이라도 성공했으면 성공을 남긴다
            by_row[row] = item if (prev is None or item["ok"]
                                   or not prev["ok"]) else prev
    items = [by_row[r] for r in order]
    fails = [x for x in items if not x["ok"]]
    ok_n = len([x for x in items if x["ok"]])
    #  ★시트 기록 확인 수 - 실전용은 행 단위, 검수용은 일괄 기록 건수.
    recorded = len({r for r in sheet_ok if r}) + int(bulk_written)
    return {"items": items, "ok": ok_n,
            "fail": len(fails), "fails": fails,
            "failed_rows": [str(x["행"]) for x in fails if x["행"]],
            "sheet_recorded": min(recorded, ok_n),
            "sheet_fail_rows": sorted({r for r in sheet_bad if r}),
            "unrecorded": max(0, ok_n - recorded)}


def plan_results(store, plan: dict) -> dict:
    """옛 10건 배치 계획의 건별 결과 - `collect_results` 로 넘긴다.

    ★전환 시점에 **열려 있던 계획**을 화면에서 보여 주기 위해 남겨 둔다.
      새 계획은 더 만들지 않는다(`v2/batch_plan.py` 는 미사용 · 보존).
    ★복구로 다시 돌린 배치는 옛 작업 번호가 `run_jobs` 에 쌓인다 - 그것까지
      읽어야 이미 발행한 건이 집계에서 사라지지 않는다.
    """
    pairs: list = []
    for b in plan.get("batches") or []:
        for jid in [b.get("run_job")] + list(b.get("run_jobs") or []):
            if jid:
                pairs.append((b.get("no"), jid))
    return collect_results(store, pairs)


def plan_client_key(plan: dict, batch: dict, what: str) -> str:
    """계획 제출용 **결정적** 멱등성 키 — 같은 배치·같은 시도면 언제나 같은 값.

    ★이것이 중복 등록을 막는 핵심이다. 탭이 둘이어도, 계획 저장이 실패해 같은
      배치를 다시 넣으려 해도 키가 같으므로 큐가 **기존 작업을 돌려준다**
      (`queue_store.submit_checked` 는 키를 받으면 넣기 전에 먼저 조회한다).
    ★의도한 재실행은 `batch["attempt"]` 가 올라가 **다른 키**가 된다.
    """
    return (f"plan:{plan.get('id') or '?'}:b{int(batch.get('no') or 0)}"
            f":{what}:{int(batch.get('attempt') or 0)}")


def published_rows_of(store, job_id: str) -> list:
    """그 작업이 **실제로 발행을 끝낸 시트 행 번호**(순서 유지 · 중복 제거).

    ★복구가 '발행 개수' 로 자르지 않고 이 목록으로 대상을 고른다. 실전용은
      `published` 이벤트에 `row` 가 실려 온다. 검수용은 행 번호가 없어 빈 목록이다
      (그때는 개수로 계산한다 — `batch_plan.prepare_retry`).
    """
    if not job_id:
        return []
    try:
        events, _ = store.read_events(job_id)
    except Exception:                                          # noqa: BLE001
        return []
    out: list = []
    for e in events or []:
        if e.get("event") != "published":
            continue
        raw = str(e.get("row") or "").strip()
        if not raw.isdigit():
            continue
        row = int(raw)
        if row not in out:
            out.append(row)
    return out


# =================================================================
# 단일 작업(요청 건수 전체를 Job 하나로) - 2026-12-01
#   ★여기 함수들은 큐를 **읽기만** 한다. 제출·취소는 화면 쪽에서만 한다.
#   ★`published` 이벤트(= 네이버에 실제로 올라간 사실)를 유일한 '발행 확정'
#     근거로 쓴다. 이벤트가 없다는 것만으로 '미발행' 으로 확정하지 않는다.
# =================================================================
RUN_CHAIN_KEY = "_run_chain"          # 재실행 이전 작업 번호들(집계를 이어 붙인다)
RUN_ATTEMPT_KEY = "_run_attempt"      # 멱등성 키의 '시도' 번호
#  ★진행 로그에서 발행 '시작' 과 '완료' 를 찾는 식. 자식이 찍는 문구와 1:1 이다.
#      시작 : `==== [3/23] 발행 - 17초 대기 후 ====`
#      완료 : `[3/23] 댓글 허용 OFF 확인 · 발행 완료: https://...`
PUB_START_RE = re.compile(r"\[(\d+)/(\d+)\]\s*발행\s*[-—–]")
PUB_DONE_RE = re.compile(r"\[(\d+)/(\d+)\].*발행 완료:")


def bump_run_attempt() -> None:
    """[작업 닫기] - 다음 실행이 **다른 멱등성 키**를 쓰게 한다."""
    st.session_state[RUN_ATTEMPT_KEY] = (
        int(st.session_state.get(RUN_ATTEMPT_KEY) or 0) + 1)


def run_client_key(flow, brand, account, device, mode, date, campaign,
                   count) -> str:
    """실전 실행용 **결정적** 멱등성 키 - 같은 화면 상태·같은 시도면 늘 같은 값.

    ★이것이 중복 Job 생성을 막는 핵심이다. 버튼이 두 번 눌려도(더블클릭,
      제출 직후 새로고침) 키가 같으므로 큐가 넣기 전에 먼저 조회해
      **기존 작업을 돌려준다**(`queue_store.submit_checked`).
    ★조건(브랜드·흐름·계정·PC·방식·날짜·접두사·건수)이 하나라도 다르면 다른 작업이다.
    """
    attempt = int(st.session_state.get(RUN_ATTEMPT_KEY) or 0)
    return "run:" + ":".join([
        str(getattr(brand, "id", "") or ""), str(flow or ""),
        str(getattr(account, "id", "") or ""),
        str((device or {}).get("device_id") or ""), str(mode or ""),
        str(date or "").strip(), str(campaign or "").strip(),
        str(int(count or 0)), "a%d" % attempt])


def retry_client_key(job_id: str, rows: list) -> str:
    """미발행 재실행용 멱등성 키 - **원래 작업 + 그 행 목록**이면 늘 같은 값."""
    return ("retry:%s:" % job_id) + ",".join(
        str(int(r)) for r in sorted(rows))


def open_run_job(store, device) -> dict | None:
    """이 PC 에서 **열려 있는 발행 작업**(대기·실행 중) 중 가장 최근 것.

    ★화면을 닫았다 다시 열었을 때 진행 상태를 되찾는 경로다. 큐를 **조회만** 한다.
    ★`kind='run'` 만 본다 - 로그인·세션확인(session) 작업을 발행으로 오인하지 않는다.
    """
    want = str((device or {}).get("device_id") or "")
    try:
        rows = store.list_jobs(limit=30)
    except Exception:                                          # noqa: BLE001
        return None
    for rec in rows or []:
        if (rec.get("kind") or "run") != "run":
            continue
        if (rec.get("status") or "") not in RUNNING_STATES:
            continue
        if want and not (rec.get("target_agent") in ("", want)
                         or rec.get("agent") == want):
            continue
        return rec
    return None


RETRY_KEY_RE = re.compile(r"^retry:([^:]+):")


def job_chain(store, job_id: str, extra=()) -> list:
    """이 작업의 **원본까지 거슬러 올라간** 작업 번호들(오래된 것부터).

    ★재실행 작업의 멱등성 키에 원본 번호가 들어 있다(`retry:<원본>:<행>`).
      그래서 화면 상태를 잃어도 — 새로고침·재접속 — 원본을 되찾아
      **최초 요청 건수 기준 전체 진행률**을 그대로 복원할 수 있다.
    ★재실행을 여러 번 해도 한 줄로 이어진다(재실행의 재실행도 같은 규칙).
    ★큐를 **조회만** 한다. 고리(순환)에 걸리지 않게 10단계로 끊는다.
    """
    recs: dict = {}
    cur = str(job_id or '')
    for _ in range(10):
        if not cur or cur in recs:
            break
        rec = store.get(cur) or {}
        recs[cur] = rec
        m = RETRY_KEY_RE.match(str(rec.get('client_key') or ''))
        cur = m.group(1) if m else ''
    for j in (extra or ()):
        if j and j not in recs:
            recs[j] = store.get(j) or {}
    #  만든 시각 순으로 세운다(원본 → 재실행 → 재실행의 재실행)
    return [j for _, j in sorted(
        ((str((recs[j] or {}).get('created_at') or ''), j)
         for j in recs), key=lambda t: (t[0], t[1]))]


def job_results(store, job_id: str, chain=()) -> dict:
    """작업 하나(재실행 이전 작업까지 묶어)의 **건별 성공/실패**."""
    jids = [j for j in list(chain or []) if j] + ([job_id] if job_id else [])
    return collect_results(store, [(0, j) for j in jids])


def job_target_rows(store, job_id: str) -> list:
    """그 작업이 대상으로 잡은 **시트 행 목록**(`plan` 이벤트 · 순서 그대로).

    ★순번(n)과 행 번호를 잇는 유일한 표다 - 로그의 `[n/total]` 을 행으로 바꿀 때 쓴다.
    """
    if not job_id:
        return []
    try:
        events, _ = store.read_events(job_id)
    except Exception:                                          # noqa: BLE001
        return []
    out: list = []
    for e in events or []:
        if (e or {}).get("event") != "plan":
            continue
        got = [int(r) for r in (e.get("rows") or [])
               if str(r).strip().isdigit()]
        if got:
            out = got                       # 마지막 plan 이벤트를 쓴다
    return out


def job_row_state(store, job_id: str, res: dict, chain=()) -> dict:
    """발행 확정 · **불확실** · 미발행(실패+미시도)을 사실 근거로 가른다.

    ★`published` 이벤트가 없다는 것만으로 '미발행' 으로 확정하지 않는다.
      이벤트·시트 기록이 실패해도 네이버에는 글이 올라가 있을 수 있다.
        · 확정 발행 = `published` 이벤트가 있는 행(재실행 이전 작업까지 포함)
        · 불확실    = 진행 로그에 발행을 **시작/완료**한 흔적이 있는데 그 행의
                      `published` 이벤트가 없고 `post_failed` 도 없는 행
                      -> 자동 재발행 금지. 사람이 블로그를 확인해야 한다.
        · 미발행    = 대상 행에서 위 둘을 뺀 나머지(실패 + 아예 시도 안 한 행)
    """
    jids = [j for j in list(chain or []) if j]
    if job_id and job_id not in jids:
        jids.append(job_id)
    #  ★대상 행은 **줄의 첫 작업**(= 최초 요청) 기준이다. 재실행 작업의
    #    대상(남은 행)만 보면 전체 몇 건 중 몇 건인지 알 수 없다.
    rows = job_target_rows(store, jids[0]) if jids else []
    #  ★발행 확정은 줄 전체에서 모은다 — 같은 행이 여러 작업에 나와도
    #    번호로 모으므로 **중복 합산되지 않는다**.
    done: list = []
    for jid in jids:
        for r in published_rows_of(store, jid):
            if r not in done:
                done.append(r)
    #  실패가 **확정된** 행은 불확실이 아니다(발행되지 않았음이 로그에 남는다)
    failed = {int(r) for r in (res or {}).get("failed_rows") or []
              if str(r).strip().isdigit()}
    #  ★불확실은 **작업마다 그 작업의 대상 목록으로** 센다 — 로그의
    #    `[n/total]` 순번은 그 작업의 대상 순서라서, 다른 작업의 목록에
    #    대입하면 엉뚱한 행을 가리킨다.
    seen = set(done)
    uncertain: list = []
    for jid in jids:
        rows_j = job_target_rows(store, jid)
        if not rows_j:
            continue
        try:
            text, _ = store.read_log(jid)
        except Exception:                                      # noqa: BLE001
            continue
        touched: set = set()
        for ln in (text or "").splitlines():
            m = PUB_DONE_RE.search(ln) or PUB_START_RE.search(ln)
            if m:
                touched.add(int(m.group(1)))
        for n in sorted(touched):
            if not (1 <= n <= len(rows_j)):
                continue
            row = rows_j[n - 1]
            if row in seen or row in failed or row in uncertain:
                continue
            uncertain.append(row)
    left = [r for r in rows if r not in seen and r not in uncertain]
    return {"target": rows, "published": done,
            "uncertain": uncertain, "left": left}



def plan_session_ok(store, rec: dict) -> tuple[bool, str]:
    """자동 진행 게이트 — `session_ready` **와** `blog_verified` 를 둘 다 본다.

    ★작업이 `done` 인 것만으로 통과시키지 않는다. 옛 Agent(응답을 보내지 않는
      버전)도 통과시키지 않는다 — 조용한 우회를 만들지 않기 위해서다. 통과하지
      못하면 자동이 멈추고 **기존 수동 경로**로 떨어진다.
    """
    info = session_ready(store, rec) or {}
    if not info.get("session_ready"):
        return False, "PC 가 세션 확인 응답(session_ready)을 보내지 않았습니다"
    if info.get("legacy"):
        return False, ("이 PC 의 Agent 가 세션 확인 결과를 보내지 않습니다"
                       "(옛 버전) — 직접 로그인해 주세요")
    if not info.get("blog_verified"):
        return False, ("발행 대상 블로그 대조(blog_verified)가 확인되지 "
                       "않았습니다")
    return True, ""


def advance_plan(store, plan: dict, brand=None, account=None) -> dict:
    """큐 상태를 보고 계획을 한 칸 진행시킨다(화면을 그릴 때마다 호출).

    판단은 `v2.batch_plan.advance()` 가 하고, 여기서는 큐를 읽고/넣는 일만 한다.

    ★자동 연속 실행(2026-11-27) — `plan["auto"]` 면 배치가 끝날 때 **세션 확인**
      (`v2.session --check`, 세션이 살아 있으면 창이 뜨지 않는다)을 걸고, 그
      작업이 `done` 이면서 `session_ready`·`blog_verified` 가 확인될 때만 다음
      배치를 큐에 넣는다. 하나라도 어긋나면 `login_wait` 로 되돌아가 **사람이
      누르는 기존 경로**가 된다.
    ★한 렌더에서 **더 바뀔 것이 없을 때까지** 돌린다 — `advance()` 는 변화 한
      건마다 돌려주므로 한 번만 부르면 '배치 종료 → 다음 배치 등록' 사이에 렌더가
      한 번 더 필요해 자동 진행이 멈춰 보인다(상한 4회).
    """
    def submit_run(batch: dict) -> str:
        total = len(plan.get("batches") or [])
        res = submit_guarded(
            store, Job.from_dict(batch_plan.job_for(plan, batch)),
            title=f"{plan.get('title')} — 배치 {batch['no']}/{total}",
            target_agent=plan.get("device") or "",
            label=f"배치 {batch['no']}/{total}",
            client_key=plan_client_key(plan, batch, "run"))
        if not res.ok:
            # ★확인 불가도 여기서 멈춘다 — 계획을 진행시키면 다음 그리기에서
            #   같은 배치를 또 넣게 된다(중복 발행). 사람이 확인한 뒤 잇는다.
            raise RuntimeError(res.message or "등록 결과를 알 수 없습니다")
        return res.job_id

    def submit_check(batch: dict) -> str:
        """자동 진행용 **세션 확인** 작업(`--check`). 기존 명령·기존 Agent 그대로."""
        if brand is None or account is None:
            raise RuntimeError("브랜드·계정을 확인하지 못했습니다")
        res = submit_session_job(
            store, brand, account, "--check", plan.get("device") or "",
            ref_tab=getattr(account, "ref_tab", "") or "",
            client_key=plan_client_key(plan, batch, "chk"))
        if not res.ok:
            raise RuntimeError(res.message or "등록 결과를 알 수 없습니다")
        return res.job_id

    def job_status(jid: str):
        status, rec = _job_status(store, jid)
        #  ★세션 확인 작업은 `done` 만으로 통과시키지 않는다.
        cur = batch_plan.current(plan) or {}
        if status == queue_store.DONE and jid and jid == (cur.get("login_job") or ""):
            ok, why = plan_session_ok(store, rec)
            if not ok:
                return queue_store.FAILED, dict(
                    rec, error=f"세션 확인이 되지 않았습니다 — {why}")
        return status, rec

    for _ in range(4):
        before = int(plan.get("rev") or 0)
        try:
            plan, changed = batch_plan.advance(
                plan, job_status=job_status, submit_run=submit_run,
                submit_check=submit_check,
                done_rows=lambda jid: published_rows_of(store, jid))
        except Exception as exc:                               # noqa: BLE001
            # ★등록에 실패했거나 확인되지 않았으면 계획 상태를 **바꾸지 않는다**
            #   (save 하지 않는다) — "넣은 줄 알았는데 안 들어간" 상태와, 반대로
            #   "안 넣은 줄 알고 또 넣는" 상태를 모두 막기 위해서다.
            st.error(f"다음 배치를 큐에 넣지 못했습니다.{chr(10)}{chr(10)}{exc}")
            return plan
        if not changed:
            break
        try:
            plan = batch_plan.save_checked(plan, expect_rev=before)
        except batch_plan.PlanConflict as exc:
            #  ★다른 탭이 먼저 진행시켰다 — 내 판단으로 덮어쓰지 않고 그쪽을 따른다.
            #    제출은 결정적 키로 막혀 있어 작업이 두 번 들어가지 않는다.
            st.info(f"다른 화면이 이 계획을 먼저 진행시켰습니다 — 그 상태를 "
                    f"따릅니다.{chr(10)}{chr(10)}{exc}")
            return batch_plan.get(plan.get("id") or "") or plan
    return plan


def start_batch_login(store, plan: dict, brand, account,
                      device_id: str = "") -> None:
    """다음 배치를 위한 **수동 로그인**을 띄운다(사용자가 버튼을 눌렀을 때만)."""
    if batch_plan.current(plan) is None:
        return
    res = submit_session_job(store, brand, account, "--login", device_id)
    if not res.ok:
        # 안내는 submit_guarded 가 이미 화면에 그렸다. 계획 상태는 바꾸지 않는다.
        return
    batch_plan.mark_logging_in(plan, res.job_id)


def job_summary(rec: dict) -> dict:
    """최근 실행 기록 한 줄 — 시간·브랜드·계정·작업 종류·매체·결핍·건수·결과."""
    job = rec.get("job") or {}
    flow = job.get("flow") or ""
    kind_label = FLOWS.get(flow, {}).get("label", flow)
    if rec.get("kind") == "session":
        kind_label = "세션/로그인"
    elif flow == "production":
        kind_label = f"실전용 · {job.get('mode', '')}"
    elif job.get("dry_run"):
        kind_label = f"{kind_label} (dry-run)"
    err = (rec.get("error") or "").strip().splitlines()
    return {
        "시간": (rec.get("created_at") or "")[5:16].replace("T", " "),
        "브랜드": brand_name(rec.get("brand") or job.get("brand") or ""),
        "계정": ((job.get("account_name") or job.get("account") or "")
                + (f" ({job['login_id']})" if job.get("login_id") else "")),
        "작업": kind_label,
        "매체": job.get("media") or "",
        "결핍": job.get("deficiency") or "",
        # 표는 열마다 형이 같아야 한다(숫자·빈칸이 섞이면 경고가 뜬다)
        "건수": str(job.get("count")) if job.get("count") is not None else "",
        "결과": BADGE.get(rec.get("status"), rec.get("status") or ""),
        "발행": len(rec.get("published") or []),
        "실패 사유": (err[0][:80] if err else ""),
    }


def render_steps(events: list[dict]) -> None:
    """@@EVENT 를 사람이 읽는 진행 단계로."""
    if not events:
        st.caption("아직 단계 정보가 없습니다.")
        return
    lines: list[str] = []
    for e in events:
        name = e.get("event")
        if name == "run_started":
            lines.append(f"▶ 시작 — 브랜드 "
                         f"{e.get('brand_label') or brand_name(e.get('brand', ''))}"
                         f" · {e.get('media', '')} / {e.get('deficiency', '')}")
        elif name == "stage":
            label = STAGE_LABELS.get(e.get("stage"), e.get("stage"))
            ok = e.get("status") == "ok"
            tail = ""
            if e.get("row"):
                tail += f" (행 {e['row']})"
            if e.get("matched"):
                tail += f" — {e['matched']}건"
            if not ok:
                tail += f" — {e.get('reason', '')}"
            lines.append(f"{'✅' if ok else '❌'} {label}{tail}")
        elif name == "plan":
            lines.append(f"📋 계획 — {e.get('total', 0)}건")
        elif name == "post_ready":
            lines.append(f"📝 작성 완료 [{e.get('no')}/{e.get('total')}]")
        elif name == "published":
            lines.append(f"🚀 발행 [{e.get('no')}/{e.get('total')}] {e.get('url', '')}")
        elif name == "post_failed":
            lines.append(f"❌ 실패 [{e.get('no')}] {e.get('reason') or e.get('error', '')}")
        elif name == "run_finished":
            if e.get("ok"):
                lines.append(f"🏁 종료 — 발행 {len(e.get('published') or [])}건"
                             + (f" · 건너뛴 행 {e.get('failed_rows')}"
                                if e.get("failed_rows") else ""))
            else:
                lines.append(f"🛑 종료(실패) — {str(e.get('error', ''))[:120]}")
    st.markdown("  \n".join(lines[-60:]))


if not require_password():          # ★팀 공용 비밀번호(Secrets)
    st.stop()

sync_address()                      # ★화면을 그리기 전에 주소를 한 번만 맞춘다

def cloud_not_wired(store_obj=None) -> list[str]:
    """서버에서 도는 화면인데 원격 큐에 안 붙어 있으면, 빠진 설정 이름을 돌려준다.

    ★이 상태를 알아채기가 아주 어려웠다 — [연결 코드 받기] 는 멀쩡히 6자리를
      만들어 주지만, 그 코드는 **서버가 아니라 이 화면 안에만** 있어서 PC 에서
      아무리 입력해도 붙지 않는다. 그래서 화면에 대놓고 적어 둔다.
    """
    if sys.platform.startswith("win"):
        return []                          # 각자 PC 에서 띄운 화면이면 정상이다
    if type(store_obj if store_obj is not None else store).__name__ != "LocalStore":
        return []                          # 이미 원격 큐에 붙어 있다
    need = ("BLOG_QUEUE_BACKEND", "SUPABASE_URL", "SUPABASE_SERVICE_KEY")
    missing = []
    for key in need:
        got = os.getenv(key)
        if not got:
            try:
                got = st.secrets.get(key)
            except Exception:                                  # noqa: BLE001
                got = None
        if not got:
            missing.append(key)
    return missing or list(need)


# ══════════════════════════════════════════════════════════════════
# 연결(큐) — 관리자 재부팅 없이 사용자가 다시 맺을 수 있게 (2026-11-03, 1단계)
# ══════════════════════════════════════════════════════════════════
#   ★[연결 다시 맺기] 가 하는 일 / 하지 않는 일을 여기서 못박는다.
#       한다    : 큐 연결 객체 · 기준랜딩 탭 목록 · 결핍/제품 목록 · 시트 미리보기
#                 · 브랜드 이름 · 계정 목록 메모리 캐시 — **읽기 캐시만** 버린다.
#       안 한다 : 작업 제출 · 작업 취소 · 큐 파일/행 삭제 · 세션(쿠키) 변경.
#                 추적 중인 작업 번호(job_id · plan_id)도 **그대로 둔다** —
#                 지우면 같은 작업을 또 넣을 위험이 생긴다.
RECONNECT_SCOPE = ("큐 연결", "기준랜딩 탭 목록", "결핍·제품 목록",
                   "시트 미리보기", "브랜드 이름", "계정 목록 캐시")


def reconnect() -> list[str]:
    """화면이 들고 있던 읽기 캐시를 버린다(큐 데이터는 건드리지 않는다)."""
    done: list[str] = []
    for label, fn in (("큐 연결", get_store.clear),
                      ("기준랜딩 탭 목록", load_tabs.clear),
                      ("결핍·제품 목록", load_catalog.clear),
                      ("시트 미리보기", preview_rows.clear),
                      ("브랜드 이름", brand_names.clear)):
        try:
            fn()
            done.append(label)
        except Exception:                                      # noqa: BLE001
            pass
    try:
        accounts.refresh()                 # 계정 목록 메모리 캐시만 버린다
        done.append("계정 목록 캐시")
    except Exception:                                          # noqa: BLE001
        pass
    return done


def backend_label(store_obj=None) -> tuple[str, str]:
    """(표시 문구, 심각도) — 심각도는 'ok' | 'warn' | 'error'."""
    info = queue_store.backend_info()
    kind = type(store_obj).__name__ if store_obj is not None else (info.get("kind") or "")
    if kind == "SupabaseStore":
        mode = getattr(store_obj, "mode", "") or info.get("mode") or ""
        return f"Supabase 원격 큐{f' ({mode})' if mode else ''}", "ok"
    if info.get("fallback"):
        return "로컬 큐 — ⚠ 원격 큐 연결 실패로 내려온 상태", "error"
    if queue_store.wants_remote():
        return "로컬 큐 — ⚠ 설정은 원격인데 로컬로 돌고 있습니다", "error"
    return "로컬 큐 (이 컴퓨터 안)", "ok" if sys.platform.startswith("win") else "warn"


def render_connection_panel(store_obj, device: dict | None) -> None:
    """지금 무엇에 붙어 있는지 · 마지막 통신 시각 · [연결 다시 맺기]."""
    text, level = backend_label(store_obj)
    st.header("연결 상태")
    (st.success if level == "ok" else st.warning if level == "warn"
     else st.error)(f"큐: {text}")
    last = ""
    try:
        last = store_obj.last_contact()
    except Exception:                                          # noqa: BLE001
        last = ""
    st.markdown(info_block(
        ("큐 마지막 통신", (f"{timeutil.fmt(last)} ({timeutil.ago(last)})"
                         if last else "아직 없음")),
        ("내 PC Agent", (f"🟢 {device.get('label') or device.get('device_id')}"
                        f"{chr(32)}· 신호 {timeutil.ago(device.get('last_seen'))}"
                        if device and device.get("alive") else "🔴 연결 안 됨")),
    ), unsafe_allow_html=True)
    if st.button("연결 다시 맺기", use_container_width=True,
                 help="관리자 재부팅 없이 이 화면이 들고 있던 읽기 캐시를 버리고 "
                      "큐에 다시 붙습니다. 작업을 새로 넣거나 취소하지 않습니다."):
        got = reconnect()
        st.toast("연결을 다시 맺었습니다 — " + ", ".join(got))
        st.rerun()
    st.caption("다시 맺는 범위: " + " · ".join(RECONNECT_SCOPE)
               + f"{chr(10)}작업 제출·취소·삭제는 하지 않으며, 진행 중인 작업 번호도 "
                 "그대로 둡니다.")


def connect_store():
    """큐에 붙는다. 못 붙으면 **조용히 로컬로 가지 않고** 화면을 멈춘다."""
    try:
        got = get_store()
    except Exception as exc:                                   # noqa: BLE001
        st.error("🔌 **작업 큐(Supabase)에 연결하지 못했습니다.**"
                 + chr(10) + chr(10) +
                 "이 상태에서는 작업을 넣어도 **각자 PC 의 Agent 가 보지 못합니다.** "
                 "그래서 실행 버튼을 열지 않고 여기서 멈춥니다."
                 + chr(10) + chr(10) + f"원인: `{type(exc).__name__}: {exc}`")
        st.info("아래 **[연결 다시 맺기]** 를 먼저 눌러 보세요. 그래도 같으면 "
                "**Settings → Secrets** 의 `SUPABASE_URL` · `SUPABASE_SERVICE_KEY` · "
                "`BLOG_QUEUE_BACKEND` 를 확인해 주세요. "
                "(관리자 재부팅은 필요하지 않습니다)")
        if st.button("연결 다시 맺기", type="primary"):
            reconnect()
            st.rerun()
        st.caption("※ 이 화면은 작업을 넣기만 합니다. 연결이 끊긴 동안 **이미 넣은 "
                   "작업은 그대로** 있고, 취소되지 않습니다.")
        st.stop()
    # ★서버(클라우드)에서 로컬 큐는 **쓸 수 없다.** 설정이 빠져 백엔드가 local 로
    #   잡힌 경우가 여기 걸린다(이때는 예외가 아니라 조용히 LocalStore 가 된다).
    #   그 상태로 두면 작업이 서버 컨테이너 안으로 들어가 PC 가 못 본다.
    missing = cloud_not_wired(got)
    if missing:
        st.error("🔌 **이 화면이 각자 PC 와 이어져 있지 않습니다 — 작업 큐 설정이 "
                 "빠졌습니다.**"
                 + chr(10) + chr(10) +
                 "이 상태에서는 작업이 **이 서버 안에만** 쌓여 PC 의 Agent 가 보지 "
                 "못합니다. 그래서 실행 버튼을 열지 않고 멈춥니다."
                 + chr(10) + chr(10) +
                 "**Settings → Secrets** 에 다음을 넣고 저장해 주세요 → "
                 + ", ".join(f"`{k}`" for k in missing))
        if st.button("연결 다시 맺기", type="primary"):
            reconnect()
            st.rerun()
        st.caption("※ 이미 넣은 작업은 그대로 있고, 취소되지 않습니다.")
        st.stop()
    return got


# ══════════════════════════════════════════════════════════════════
# 선택 계정 로그아웃 (Stage 2 · 2026-11-03)
#   ★기존 발행 흐름은 건드리지 않는다. 전부 **보조 기능**이다.
#   ★상태는 PC 의 파일이 아니라 **큐**에서 읽는다 — 클라우드 화면에는 sessions/ 가 없고,
#     큐는 화면·PC 가 함께 보는 유일한 공용 저장소다.
#   ★판단 기준은 **login_id** 뿐이다. blog_id 로 묶지 않는다.
# ══════════════════════════════════════════════════════════════════
def is_logout_job(rec: dict) -> bool:
    job = (rec or {}).get("job") or {}
    return "--logout" in list(job.get("extra") or [])


#  큐 조회가 일시적으로 실패할 때 다시 시도하는 횟수·간격(2026-11-04).
#    ★`list_by_status` 자체가 안에서 총건수를 한 번 더 확인하므로 **여기서
#      다시 시도하면 비용만 2배**가 된다(2026-11-05 실측: 타임아웃 시 8초 → 16초).
#      그래서 1회로 둔다. 일시 오류는 사용자가 다시 그리면 자연히 재시도된다.
QUEUE_READ_TRIES, QUEUE_READ_WAIT = 1, 0.6

#  ★빠르게 실패한 경우에만 한 번 더 시도한다(2026-11-05).
#    느린 실패(타임아웃)를 다시 시도하면 예산을 두 배로 쓰고도 같은 결과일
#    가능성이 높다(실측: 8초 → 16초). 반대로 503·DNS·SSL 처럼 **즉시** 실패한
#    것은 일시적인 경우가 많아 한 번 더 시도하면 그대로 복구된다.
QUEUE_FAST_RETRY_SEC, QUEUE_FAST_EXTRA = 1.5, 1

#  ★다시 시도해도 결과가 같은 오류 — 인증·권한·요청 형식 문제(2026-11-05).
#    401·403 은 키가 틀렸거나 권한이 없는 것이라 1초 뒤에 다시 물어도 같다.
#    429(요청 과다)·409(충돌)·5xx 는 **넣지 않는다** — 일시적일 수 있다.
QUEUE_PERMANENT_STATUS = (400, 401, 403, 404, 405, 422)

#  렌더 1회가 **조회에 쓸 수 있는 전체 시간**(초, 2026-11-05).
#    ★이 예산은 '조회 경로' 에만 적용된다. 진행 중인 HTTP 요청은 끊을 수 없으므로
#      실제 상한은 `예산 + 요청 1회`(≈18+8=26초)이고, 구글 시트·그림 그리기 등
#      **렌더 전체의 절대 상한은 아니다**(2026-11-05 실측 근거).
RENDER_QUERY_BUDGET = 18.0

#  렌더 번호를 남겨 두는 자리 — 경계가 **눈에 보이게** 한다(테스트·디버깅용).
RENDER_SEQ_KEY = "_render_seq"


def begin_render() -> int:
    """이 렌더의 조회 캐시·예산을 **새로** 시작한다. 모듈 본문에서 한 번만 부른다.

    ★왜 이렇게 바꿨나(2026-11-05) — 처음에는 "Streamlit 은 렌더마다 모듈을 다시
      실행하므로 모듈 변수가 저절로 비워진다" 는 **전제**에 기댔다. 그 전제가
      틀리면 `deadline` 이 살아남아 **예산이 영구히 소진**되고, 그러면 모든 계정의
      조회가 '확인 불가' 가 되어 **발행이 전부 차단**된다. 전제에 기대지 않고
      렌더 시작점에서 **직접 비운다.**
    ★여기서 의존하는 것은 "본문이 렌더마다 처음부터 실행된다" 하나뿐이다 —
      그건 Streamlit 의 기본 동작이고 AppTest 로 확인할 수 있다
      (`scripts/test_stage8_render_scope.py`).
    ★`st.session_state` 에 렌더 번호를 남긴다. 쓸 수 없는 환경(bare 실행·일부
      테스트)에서는 모듈 변수로 센다 — 어느 쪽이든 **비우는 것은 똑같이** 한다.
    """
    try:
        seq = int(st.session_state.get(RENDER_SEQ_KEY, 0) or 0) + 1
        st.session_state[RENDER_SEQ_KEY] = seq
    except Exception:                                          # noqa: BLE001
        seq = int(globals().get("_render_seq_fallback", 0) or 0) + 1
        globals()["_render_seq_fallback"] = seq
    globals()["_render_box"] = {RENDER_SEQ_KEY: seq}
    return seq


def render_scope() -> dict:
    """렌더 1회 동안만 사는 저장소(조회 캐시 + 공용 deadline).

    ★`begin_render()` 가 렌더 시작에서 새로 만들어 둔다. 여기서는 받아 쓰기만
      한다 — 본문보다 먼저 불린 경우에도 터지지 않게 빈 칸만 만들어 준다.
    ★세션 상태가 아니라 모듈 변수에 담는다 — 사용자 사이에 섞이지 않는다.
    """
    box = globals().get("_render_box")
    if not isinstance(box, dict):
        box = {}
        globals()["_render_box"] = box
    return box


def render_seq() -> int:
    """지금 몇 번째 렌더인가(0 = 아직 시작 표시가 없음)."""
    return int(render_scope().get(RENDER_SEQ_KEY, 0) or 0)


def query_deadline() -> float:
    """이 렌더의 조회 예산 만료 시각(monotonic).

    ★**렌더당 한 번만** 정해진다 — 호출할 때마다 다시 계산하면 예산이 끝없이
      늘어나 무한 로딩을 막지 못한다(2026-11-05).
    """
    box = render_scope()
    if "deadline" not in box:
        budget = globals().get("RENDER_QUERY_BUDGET", 18.0)
        box["deadline"] = time.monotonic() + float(budget)
    return box["deadline"]


# ══════════════════════════════════════════════════════════════════
#  ★렌더 경계 — 여기가 이 렌더의 시작점이다.
#    조회 캐시와 조회 예산(deadline)을 **반드시 여기서** 새로 만든다.
#    아래 본문에서 큐를 조회하는 코드(render_account_tools · logout_block)보다
#    먼저 실행되어야 한다. 새 조회 코드를 이 위로 올리지 말 것.
# ══════════════════════════════════════════════════════════════════
begin_render()


# ══════════════════════════════════════════════════════════════════
#  B1 — 로그인(세션) 작업 자동 새로고침 예산 (2026-11-05)
#    ★무엇을 막나 — 로그인 작업이 `pending`/`running` 으로 남아 있으면 화면이
#      2초마다 영원히 다시 그려졌다(= 무한 로딩). 그 갱신을 **끝나게** 한다.
#    ★무엇을 하지 않나 — 로그인 작업을 **취소하지 않는다.** `cancel_requested`
#      를 쓰지 않고 큐·작업 상태를 바꾸지 않는다. 15분은 작업 실패 판정이 아니라
#      **화면 자동 새로고침의 최대 유지시간**이다.
#    ★발행 작업 감시(`_auto_refresh`)는 건드리지 않는다 — 거기엔 예산이 없다.
# ══════════════════════════════════════════════════════════════════
WATCH_WANT_KEY = "_watch_login"            # 로그인 경로가 이 렌더에 갱신을 요청했나
WATCH_BUDGET_KEY = "_watch_login_budget"   # 예산 상태(렌더 사이에 이어진다)
WATCH_HARD_SEC = 900.0                     # 하드 상한 15분 — 다섯 등급 공통

#  등급 → (ticks, 무변화 경과 초)
#    ★ticks 는 그물이다. 운영 주기는 `time.sleep(2.0)` 이라 2초 이상이고,
#      그러면 시간 예산이 항상 먼저 걸린다(2026-11-05 시뮬레이션 28조합 확인).
#      누가 sleep 을 줄이거나 없애면 ticks 가 대신 잡는다.
#      ticks = ceil(시간 / 2.0 x 1.5)
WATCH_BUDGET = {
    "pending_idle":   (90,  120.0),   # PC 는 살아 있고 이 작업을 집기만 하면 된다
    "pending_busy":   (675, 900.0),   # ★PC 가 다른 작업(10건 배치 등) 중 = 정당한 대기
    "pending_dead":   (23,  30.0),    # PC 무응답 — 집어갈 사람이 없다
    "running_mine":   (540, 720.0),   # 사람이 로그인하는 중(Agent 대기 600초 + 여유)
    "running_orphan": (45,  60.0),    # PC 무응답이거나 다른 작업을 들고 있다(고아)
}
WATCH_LABEL = {
    "pending_idle": "PC 가 이 작업을 아직 집지 않았습니다",
    "pending_busy": "PC 가 다른 작업을 처리하는 중입니다 — 끝나면 이어집니다",
    "pending_dead": "PC 가 응답하지 않습니다",
    "running_mine": "PC 가 이 로그인 작업을 처리하는 중입니다",
    "running_orphan": "PC 가 응답하지 않거나 다른 작업을 들고 있습니다",
}


def agent_of(alive_list, device_id: str) -> dict:
    """이 PC 의 Agent 현황 한 줄(없으면 빈 dict).

    ★`live_agents()` 가 매 렌더 이미 받아 온 목록을 나눠 쓴다 — 추가 조회 0회.
    ★목록에 없으면 무응답이다(`live_agents` 는 하트비트가 싱싱한 것만 담는다).
    """
    want = str(device_id or "").strip()
    if not want:
        return {}
    for a in alive_list or []:
        if str(a.get("device_id") or a.get("agent") or "") == want:
            return dict(a)
    return {}


def watch_grade(rec: dict | None, agent: dict | None) -> str:
    """로그인 작업 감시 등급 — 연결 상태로 **고르기만** 한다.

    ★이 함수는 예산을 리셋하지 않는다. 등급이 느슨해져도 이미 흐른 시간은 그대로
      남는다 — 연결 상태는 진행 신호가 아니다.
    ★무응답이면 무응답 등급이 **먼저**다. 'PC 가 다른 작업 중' 은 Agent 가 실제로
      살아 있고(`alive`) 다른 **유효한** 작업 번호를 들고 있을 때만 준다.
    """
    status = ((rec or {}).get("status") or "").strip()
    job_id = str((rec or {}).get("id") or "").strip()
    alive = bool((agent or {}).get("alive"))
    cur = str((agent or {}).get("job") or "").strip()
    if status == queue_store.RUNNING:
        if alive and cur and cur == job_id:
            return "running_mine"
        return "running_orphan"
    if not alive:
        return "pending_dead"
    if cur and cur != job_id:
        return "pending_busy"
    return "pending_idle"


def watch_signal(rec: dict | None) -> tuple:
    """진행 신호 — 작업 레코드의 **실제 변화**만 본다.

    ★시간이 흐르는 것만으로는 예산을 리셋하지 않는다. 연결 상태(alive·state)도
      여기에 넣지 않는다 — 하트비트가 2초마다 와도 진행이 아니다.
    """
    r = rec or {}
    return (r.get("status"), r.get("started_at"), r.get("made"), r.get("total"),
            len(r.get("published") or []), r.get("error"))


def watch_login(rec: dict | None, agent: dict | None) -> tuple[bool, str, str]:
    """`(갱신을 계속할까, 등급, 멈춘 이유)`.

    ★ticks · 무변화 경과 · 하드 상한을 **독립**으로 본다(어느 하나라도 소진되면
      중단). 진행 신호는 ticks 와 무변화 경과만 리셋하고 **하드 상한은 리셋하지
      않는다** — 대상이 바뀌거나 [상태 다시 확인] 을 눌렀을 때만 새로 시작한다.
    """
    job_id = str((rec or {}).get("id") or "").strip()
    if not job_id:
        return False, "", ""
    grade = watch_grade(rec, agent)
    ticks_max, stale_max = WATCH_BUDGET[grade]
    now = time.monotonic()
    sig = watch_signal(rec)

    box = st.session_state.get(WATCH_BUDGET_KEY)
    if not isinstance(box, dict) or box.get("job") != job_id:
        #  대상이 바뀌었다 → 예산과 하드 상한을 모두 새로 시작한다
        box = {"job": job_id, "sig": sig, "ticks": 0, "since": now,
               "hard_since": now, "stopped": ""}
    elif box.get("sig") != sig:
        #  ★진행 신호 — ticks·무변화 경과만 리셋(하드 상한은 그대로)
        box.update(sig=sig, ticks=0, since=now, stopped="")
    st.session_state[WATCH_BUDGET_KEY] = box

    if box.get("stopped"):
        return False, grade, str(box["stopped"])

    why = ""
    if int(box.get("ticks") or 0) >= ticks_max:
        why = f"자동 확인을 {ticks_max}번 했는데 진행 변화가 없었습니다"
    elif now - float(box.get("since") or now) >= stale_max:
        why = (f"{stale_max / 60:.0f}분 동안 진행 변화가 없었습니다"
               if stale_max >= 60 else
               f"{stale_max:.0f}초 동안 진행 변화가 없었습니다")
    elif now - float(box.get("hard_since") or now) >= WATCH_HARD_SEC:
        why = f"자동 확인을 {WATCH_HARD_SEC / 60:.0f}분 동안 계속했습니다"
    if why:
        box["stopped"] = why
        return False, grade, why

    box["ticks"] = int(box.get("ticks") or 0) + 1
    return True, grade, ""


def watch_login_reset() -> None:
    """[상태 다시 확인] — 로그인 감시 예산과 하드 상한을 새로 시작한다.

    ★조회 예산(`deadline`)은 따로 비우지 않아도 된다 — 버튼을 누르면 렌더가 다시
      돌고 `begin_render()` 가 새 예산을 만든다.
    ★로그인 작업은 건드리지 않는다(취소·큐 변경 없음).
    """
    st.session_state.pop(WATCH_BUDGET_KEY, None)
    st.session_state[WATCH_WANT_KEY] = 0


def watch_login_wanted() -> bool:
    """로그인 경로가 **이 렌더에서** 갱신을 요청했는가.

    ★렌더 번호를 함께 적어 둔다 — 지난 렌더의 요청이 남아 갱신이 이어지는 일이
      없다(따로 비우는 코드가 필요 없다).
    """
    try:
        want = st.session_state.get(WATCH_WANT_KEY)
    except Exception:                                          # noqa: BLE001
        return False
    seq = render_seq()
    return bool(seq) and want == seq


# ══════════════════════════════════════════════════════════════════
#  계획 자동 진행 — 갱신 예산 (2026-11-27)
#    ★왜 필요한가 — 자동 연속 실행은 '배치가 끝나고 다음 배치가 올라가기까지' 의
#      빈 구간에도 화면이 다시 그려져야 이어진다. 그 갱신을 `_auto_refresh` 로
#      걸면 **예산이 없어서** 조건이 안 풀릴 때 영원히 2초마다 그려진다
#      (2026-11-04 무한 로딩과 같은 구조). 그래서 `watch_login` 과 똑같이
#      ticks · 무변화 경과 · 하드 상한을 **독립**으로 두고 끝나게 만든다.
#    ★작업·큐를 건드리지 않는다. 예산 소진은 '화면 자동 갱신을 멈춘다' 는 뜻일
#      뿐이고, 돌고 있는 배치는 그대로 끝까지 간다.
# ══════════════════════════════════════════════════════════════════
WATCH_PLAN_KEY = "_watch_plan"              # 계획 경로가 이 렌더에 갱신을 요청했나
WATCH_PLAN_BUDGET_KEY = "_watch_plan_budget"
WATCH_PLAN_TICKS = 450                      # 그물(운영 주기 2초 → 시간이 먼저 걸린다)
WATCH_PLAN_STALE_SEC = 900.0                # 무변화 15분이면 멈춘다
WATCH_PLAN_HARD_SEC = 21600.0               # 하드 상한 6시간(총 200건 상한 대비)


def plan_signal(plan: dict) -> tuple:
    """진행 신호 — 계획의 **실제 변화**만 본다(시간이 흐르는 것은 신호가 아니다)."""
    cur = batch_plan.current(plan) or {}
    return (plan.get("status"), int(plan.get("index") or 0), cur.get("status"),
            int(cur.get("published") or 0), cur.get("run_job") or "",
            cur.get("login_job") or "", int(plan.get("rev") or 0))


def watch_plan(plan: dict) -> tuple[bool, str]:
    """`(갱신을 계속할까, 멈춘 이유)`. 자동 모드로 열려 있는 계획에만 적용된다."""
    pid = str((plan or {}).get("id") or "")
    if not pid or not plan.get("auto") or not batch_plan.is_open(plan):
        return False, ""
    now = time.monotonic()
    sig = plan_signal(plan)

    box = st.session_state.get(WATCH_PLAN_BUDGET_KEY)
    if not isinstance(box, dict) or box.get("plan") != pid:
        box = {"plan": pid, "sig": sig, "ticks": 0, "since": now,
               "hard_since": now, "stopped": ""}
    elif box.get("sig") != sig:
        #  ★진행 신호 — ticks·무변화 경과만 리셋(하드 상한은 그대로)
        box.update(sig=sig, ticks=0, since=now, stopped="")
    st.session_state[WATCH_PLAN_BUDGET_KEY] = box

    if box.get("stopped"):
        return False, str(box["stopped"])

    why = ""
    if int(box.get("ticks") or 0) >= WATCH_PLAN_TICKS:
        why = f"자동 확인을 {WATCH_PLAN_TICKS}번 했는데 진행 변화가 없었습니다"
    elif now - float(box.get("since") or now) >= WATCH_PLAN_STALE_SEC:
        why = f"{WATCH_PLAN_STALE_SEC / 60:.0f}분 동안 진행 변화가 없었습니다"
    elif now - float(box.get("hard_since") or now) >= WATCH_PLAN_HARD_SEC:
        why = f"자동 진행을 {WATCH_PLAN_HARD_SEC / 3600:.0f}시간 동안 이어 왔습니다"
    if why:
        box["stopped"] = why
        return False, why

    box["ticks"] = int(box.get("ticks") or 0) + 1
    return True, ""


def watch_plan_reset() -> None:
    """[자동 진행 상태 다시 확인] — 예산과 하드 상한을 새로 시작한다(큐 미변경)."""
    st.session_state.pop(WATCH_PLAN_BUDGET_KEY, None)
    st.session_state[WATCH_PLAN_KEY] = 0


def watch_plan_wanted() -> bool:
    """계획 경로가 **이 렌더에서** 갱신을 요청했는가(지난 렌더 요청은 무효)."""
    try:
        want = st.session_state.get(WATCH_PLAN_KEY)
    except Exception:                                          # noqa: BLE001
        return False
    seq = render_seq()
    return bool(seq) and want == seq


def store_takes_deadline(store_obj, method: str = "list_by_status") -> bool:
    """그 저장소의 `method` 가 `deadline` 을 받는가(렌더당 1회만 확인).

    ★`try: ... except TypeError:` 로 떠보지 않는다 — 조회 **안쪽**에서 난 진짜
      TypeError 를 삼켜 '예산 없이 다시 조회' 로 넘어가 버린다.
    ★`method` 는 2026-11-05 에 더했다(배너의 `list_active` 도 같은 판정이 필요).
      기본값이 예전 그대로라 **기존 호출부는 한 글자도 바뀌지 않는다.**
    """
    box = render_scope()
    key = ("takes_deadline", type(store_obj).__name__, method)
    if key not in box:
        try:
            import inspect
            box[key] = "deadline" in inspect.signature(
                getattr(store_obj, method)).parameters
        except Exception:                                      # noqa: BLE001
            box[key] = False
    return box[key]


def logout_state(store_obj, login_id: str, account_id: str = "", *,
                 fresh: bool = False) -> dict:
    """`_logout_state_read` 의 결과를 **렌더 안에서만** 재사용한다(2026-11-05).

    ★왜 캐시하나 — 한 렌더에서 `render_account_tools`(표시)와 `logout_block`
      (제출 판정)이 각각 불러 같은 조회가 **두 번** 나갔다(실측 6회 → 3회).
    ★`fresh=True` 는 캐시를 **버리고 반드시 다시 읽는다.** 제출 직전 판정은
      반드시 이것을 쓴다 — 렌더 시점 이후에 보류가 걸렸는데 캐시를 재사용하면
      '보류 없음' 으로 오판해 발행이 그대로 나간다(실측으로 재현했다).
    ★계정마다 키가 다르다(`lid`·`aid`) — 다른 계정의 결과를 쓰지 않는다.
    """
    lid, aid = (login_id or "").strip(), (account_id or "").strip()
    if not lid and not aid:
        return _logout_state_read(store_obj, lid, aid)
    box = render_scope()
    key = ("logout_state", lid, aid)
    if fresh:
        box.pop(key, None)
    elif key in box:
        return box[key]
    out = _logout_state_read(store_obj, lid, aid)
    box[key] = out
    return out


def _logout_state_read(store_obj, login_id: str, account_id: str = "") -> dict:
    """그 계정의 로그아웃 진행 상태. 큐를 한 번만 읽는다.

        {"login_id", "account_id", "held"(보류 작업),
         "running"(끝나길 기다리는 배치),
         "logout_job"(대기/실행 중인 로그아웃 작업), "pending"(대기 중인가)}

    ★식별자는 **login_id 1순위, 없으면 account.id(세션 폴더) 정확일치**다.
      `blog_id` 로는 고르지 않는다 — 같은 blog_id 에 로그인 계정이 둘 이상일 수 있다.
    """
    lid, aid = (login_id or "").strip(), (account_id or "").strip()
    out = {"login_id": lid, "account_id": aid, "held": [], "running": [],
           "waiting": [], "logout_job": None, "pending": False,
           "read_error": ""}
    if not lid and not aid:
        return out

    # ★상태별로 좁혀 조회한다(2026-11-04). 예전에는 `list_jobs(limit=120)` 를 훑어
    #   그 안에서 held 를 골랐다 — 작업이 많으면 **보류 작업이 조회 창 밖으로
    #   밀려나 '보류 없음' 으로 보이고**, 로그아웃 대기 중인 계정에 새 발행 작업이
    #   다시 만들어졌다. held·running 은 몇 건뿐이라 상태로 좁히면 밀리지 않는다.
    # ★일시적인 오류는 **제한적으로만** 다시 시도한다(2026-11-04).
    #   화면을 그릴 때마다 불리는 함수라 길게 매달리면 화면이 멈춘다.
    def by_status(status: str, kind: str = "") -> list:
        last = None
        for i in range(QUEUE_READ_TRIES + QUEUE_FAST_EXTRA):
            if i:
                time.sleep(QUEUE_READ_WAIT)
            started = time.monotonic()
            try:
                #  ★렌더 예산을 저장소까지 넘긴다(2026-11-05). 받는 쪽은 요청
                #    사이에서 남은 시간을 확인하고, 넘기면 **예외**를 던진다
                #    (부분 결과를 성공으로 쓰지 않는다).
                if store_takes_deadline(store_obj):
                    return store_obj.list_by_status(
                        status, lid, aid, kind=kind, deadline=query_deadline())
                #  예산을 모르는 옛 저장소 — 기존 동작 그대로.
                return store_obj.list_by_status(status, lid, aid, kind=kind)
            except AttributeError:
                raise                      # 옛 저장소 → 아래 폴백으로 넘긴다
            except Exception as exc:                           # noqa: BLE001
                last = exc
                #  ★느리게 실패했으면 다시 시도하지 않는다(타임아웃 등).
                if time.monotonic() - started >= QUEUE_FAST_RETRY_SEC:
                    break
                #  ★영구 오류(인증·권한·요청 형식)는 다시 시도하지 않는다.
                #    같은 결과가 돌아올 뿐이고 예산만 쓴다.
                if getattr(exc, "status", None) in QUEUE_PERMANENT_STATUS:
                    break
                #  ★남은 예산이 없으면 더 시도하지 않는다.
                if time.monotonic() >= query_deadline():
                    break
        raise last if last else RuntimeError("큐를 읽지 못했습니다")

    try:
        # ★조회는 **세 번만** 한다(held · running · pending). running 을 두 번
        #   읽지 않고 한 번 읽어 나눠 쓴다 — 화면을 그릴 때마다 불리는 함수라
        #   요청 수를 늘리면 그대로 느려진다.
        out["held"] = by_status(queue_store.HELD)
        running_all = by_status(queue_store.RUNNING)
        out["running"] = [r for r in running_all
                          if (r.get("kind") or "run") == "run"]
        pending_all = by_status(queue_store.PENDING)
        #  ★표시용 — 로그아웃 전에 "지금 대기 중인 발행 작업이 몇 건인지" 보여 준다.
        #    이미 받아 온 목록을 나눠 쓰는 것뿐이고, 조회를 더 하지 않는다.
        out["waiting"] = [r for r in pending_all
                          if (r.get("kind") or "run") == "run"]
        for rec in pending_all + running_all:
            if is_logout_job(rec):
                out["logout_job"] = rec
                break
    except AttributeError:
        # 옛 저장소(상태별 조회가 없는 구현) — 예전 방식으로 훑는다.
        try:
            rows = store_obj.list_jobs(limit=200)
        except Exception as exc:                               # noqa: BLE001
            out["read_error"] = f"{type(exc).__name__}: {exc}"
            return out
        for rec in rows:
            if not queue_store.matches(rec, lid, aid):
                continue
            status = rec.get("status") or ""
            kind = (rec.get("kind") or "run")
            if status == queue_store.HELD:
                out["held"].append(rec)
            elif status == queue_store.RUNNING and kind == "run":
                out["running"].append(rec)
            elif status == queue_store.PENDING and kind == "run":
                out["waiting"].append(rec)
            elif is_logout_job(rec) and status in RUNNING_STATES:
                out["logout_job"] = out["logout_job"] or rec
    except Exception as exc:                                   # noqa: BLE001
        # 큐를 못 읽으면 아무것도 단정하지 않는다 — 다만 **못 읽었다는 사실을 남긴다.**
        out["read_error"] = f"{type(exc).__name__}: {exc}"
        return out

    out["pending"] = bool(out["held"] or out["logout_job"])
    return out


def logout_block(store_obj, login_id: str = "", account_id: str = "", *,
                 who: str = "") -> str:
    """새 작업을 만들지 못하게 할 이유를 돌려준다(없으면 빈 문자열).

    막는 경우
      ① 그 계정이 로그아웃 대기 중이다(보류 작업·로그아웃 작업이 있다)
      ② **큐를 읽지 못했다** — 보류가 있는지 없는지 모른다(2026-11-04, fail-safe)

    ★②가 왜 차단인가 — 예전에는 조회 실패를 '보류 없음' 과 같이 다뤄 새 발행이
      그대로 만들어졌다. 로그아웃을 눌러 둔 계정에 다음 배치가 올라가면
      사용자 의도와 정반대가 된다. 모르면 막는 쪽이 안전하다.
    ★이 판단은 **그 계정 하나의 조회 결과**로만 한다. 다른 계정은 각자 자기
      조회로 판단하므로, 한 계정이 막혀도 나머지는 그대로 발행할 수 있다.
    ★범위는 **account.id 하나**다(2026-11-05). 같은 네이버 ID 를 여러 등록으로
      나눠 쓰므로 login_id 로 조회하면 다른 등록의 작업까지 보게 된다.
      `login_id`·`who` 는 **표시에만** 쓴다.
    ★③ 식별자가 없으면 **막는다** — 보류가 있는지 없는지 확인할 방법이 없는데
      '없다' 로 단정하면 로그아웃 대기 계정에 발행이 나갈 수 있다.
    """
    aid = (account_id or "").strip()
    label = who or login_id or (f"계정 {aid}" if aid else "이 계정")
    if not aid:
        tail = f"{chr(10)}{chr(10)}대상: {label}" if (who or login_id) else ""
        return (f"**계정을 특정할 수 없어 새 작업을 만들지 않았습니다** "
                f"(안전을 위해 막았습니다).{tail}"
                f"{chr(10)}{chr(10)}계정 식별자(account.id)가 비어 있어 보류 작업을 "
                f"확인할 수 없습니다. 화면을 새로 고치고 계정을 다시 고른 뒤 "
                f"시도해 주세요."
                f"{chr(10)}{chr(10)}※ 다른 계정의 발행은 영향받지 않습니다.")
    #  ★제출 직전 판정은 **캐시를 쓰지 않는다**(2026-11-05). 렌더 시점 이후에
    #    걸린 보류를 놓치면 로그아웃 대기 계정에 발행이 그대로 나간다.
    stt = logout_state(store_obj, "", aid, fresh=True)
    who = label
    if stt.get("read_error"):
        return (f"**{who} 의 보류 작업을 확인하지 못해 새 작업을 만들지 "
                f"않았습니다**(안전을 위해 막았습니다)."
                f"{chr(10)}{chr(10)}큐를 읽지 못하면 그 계정이 로그아웃 대기 중인지 "
                f"알 수 없습니다. 왼쪽 **연결 상태** 에서 [연결 다시 맺기] 를 "
                f"누른 뒤 다시 시도해 주세요."
                f"{chr(10)}{chr(10)}원인: `{stt['read_error']}`"
                f"{chr(10)}{chr(10)}※ 다른 계정의 발행은 영향받지 않습니다.")
    if not stt["pending"]:
        return ""
    bits = []
    if stt["held"]:
        bits.append(f"보류된 작업 {len(stt['held'])}건")
    if stt["running"]:
        bits.append(f"끝나기를 기다리는 배치 {len(stt['running'])}건")
    if stt["logout_job"]:
        bits.append("로그아웃 작업 대기")
    #  ★`label` 을 그대로 쓴다(2026-11-05). 여기서 다시 계산하면 호출한 쪽이
    #    준 표시 이름(`who`)이 무시되고 **세션 폴더 이름(account.id)이 화면에
    #    노출**된다(2026-09-17 결정 위반).
    return (f"**{label} 는 로그아웃 대기 상태입니다** — 새 작업을 만들지 "
            f"않습니다({' · '.join(bits)})."
            f"{chr(10)}{chr(10)}재로그인(**[실행 준비]**) 뒤 **[보류 작업 재개]** 를 "
            f"누르면 이어서 진행됩니다. 다른 계정의 작업은 영향받지 않습니다.")


def agent_can_logout(device: dict | None) -> bool:
    """이 PC 의 Agent 가 선택 계정 로그아웃을 할 수 있는 버전인가.

    ★`v2.session --logout` 은 1.3.0 에서 생긴 명령이다. 옛 설치본에 보내면
      argparse 가 거부해 **작업이 실패**한다 → 그 PC 에서는 버튼을 잠근다.
    """
    return pairing.supports((device or {}).get("version") or "", "logout")


def grade_line(ready_info: dict) -> str:
    """PC 가 돌려준 검증 등급 한 줄. 등급이 없으면(옛 Agent) 빈 문자열."""
    g = (ready_info or {}).get("grade") or ""
    if not g:
        return ""
    label = (ready_info or {}).get("grade_label") or GRADE_LABEL.get(g, g)
    tail = (" · 발행 대상 블로그 일치 확인됨"
            if (ready_info or {}).get("blog_verified") else "")
    extra = "" if g == "authenticated" else "  ※ 네이버 인증 ID 확인은 아닙니다"
    return f"· 로그인 계정 확인: **{label}**{tail}{extra}"


def render_account_tools(store_obj, brand, account, ready_info: dict,
                         device: dict | None = None, *,
                         logged_in: bool | None = None,
                         job_state: str = "") -> None:
    """**네이버 계정 관리** — 상태확인 / 로그아웃 / 보류 재개.

    ★2026-11-04 — 자리만 옮겼다(실행 준비 영역 안의 접힌 패널 → 메인 화면
      상단 오른쪽). **기능은 하나도 바꾸지 않았다**: 식별자 결정(login_id 1순위,
      없으면 account.id), `logout_state` 조회, `do_logout`/`do_resume`,
      버전 게이트, 공유 세션 확인 체크박스가 모두 그대로다.
    ★`logged_in`·`job_state` 는 **표시용**이다(없으면 그 줄을 생략한다).
      판단 로직은 호출하는 쪽(기존 실행 준비 영역)이 그대로 갖고 있다.
    """
    device_id = (device or {}).get("device_id") or ""
    can_logout = agent_can_logout(device)
    lid = (getattr(account, "login_id", "") or "").strip()
    #  ★발행 작업(조회·보류·재개)의 식별자는 **account.id 하나**다(2026-11-05).
    #    왜 login_id 를 쓰지 않나 — 같은 네이버 ID 를 브랜드별로 나눠 등록해 쓴다
    #    (`…_re` / `…_dn`). 그건 오류가 아니라 **의도된 운영 구조**다. 그래서
    #      · login_id 로 조회하면 **다른 등록의 작업까지** 끌어온다(과도)
    #      · 등록 전에 만든 작업은 payload.login_id 가 비어 **놓친다**(누락)
    #    `payload.account` 는 발행·세션 작업 **모두에 항상** 채워지므로
    #    account.id 하나로 누락도 침범도 없다.
    #  ★login_id 는 **표시**와 **공유 세션 영향 분석**(Agent 쪽 logout_allowed)에
    #    쓴다 — 거기서는 같은 네이버 계정 전체를 봐야 맞다(층이 다르다).
    aid = (getattr(account, "id", "") or "").strip()
    stt = logout_state(store_obj, "", aid)

    st.markdown("##### 🔐 네이버 계정 관리")
    st.markdown(f"**{account.label or account.id}**")
    #  ★세션 폴더 이름(account.id)은 화면에 노출하지 않는다(2026-09-17 결정).
    #    login_id 가 없으면 '이 계정 전용 세션 기준' 이라고만 적는다.
    st.caption(("아이디 `" + lid + "`") if lid
               else "login_id 미등록 — 이 계정 전용 세션 기준")

    # ── 로그인 상태(표시용) ──────────────────────────────────────
    if logged_in is None:
        pass                               # 호출한 쪽이 알려주지 않았다 → 생략
    elif logged_in:
        st.success("● 로그인됨", icon="✅")
    elif job_state in RUNNING_STATES:
        st.info("▶ 로그인 진행 중 — PC 에서 네이버 로그인을 마쳐 주세요")
    else:
        st.warning("○ 로그인 안 됨 — 아래 **[실행 준비]** 로 로그인해 주세요")
    line = grade_line(ready_info)
    if line:
        st.caption(line.lstrip("· "))

    # ── 이 계정의 작업 현황 ──────────────────────────────────────
    #   ★로그아웃을 누르기 **전에** 무엇이 멈추고 무엇이 끝까지 가는지 보이게 한다.
    if stt.get("read_error"):
        # 큐를 못 읽었으면 '0건' 이 아니라 **모른다**는 뜻이다. 숫자를 지어내지 않는다.
        st.warning("작업 큐를 읽지 못해 **보류 상태를 확인하지 못했습니다** — "
                   "로그아웃 대기 중일 수 있습니다. 왼쪽 **연결 상태** 에서 "
                   "[연결 다시 맺기] 뒤 다시 확인해 주세요."
                   f"{chr(10)}{chr(10)}이 계정의 새 발행은 **안전을 위해 막혀 "
                   f"있습니다**(다른 계정은 영향 없음)."
                   f"{chr(10)}원인: `{stt['read_error']}`")
    else:
        m1, m2, m3 = st.columns(3)
        m1.metric("대기", len(stt.get("waiting") or []),
                  help="아직 시작하지 않은 발행 작업 — 로그아웃하면 **보류**됩니다")
        m2.metric("실행 중", len(stt["running"]),
                  help="지금 돌고 있는 배치 — 로그아웃해도 **끝까지 발행**합니다")
        m3.metric("보류", len(stt["held"]),
                  help="로그아웃 때문에 멈춰 둔 작업 — [보류 작업 재개] 로 되돌립니다")

    if stt["pending"]:
        bits = []
        if stt["running"]:
            bits.append(f"**실행 중인 배치 {len(stt['running'])}건은 끝까지 "
                        f"발행합니다**(중간에 끊지 않습니다)")
        if stt["held"]:
            bits.append(f"대기 작업 {len(stt['held'])}건을 **보류**했습니다")
        if stt["logout_job"]:
            bits.append("배치가 끝나면 로그아웃이 실행됩니다")
        st.warning("로그아웃 대기 — " + " · ".join(bits)
                   + f"{chr(10)}{chr(10)}재로그인은 아래 **[실행 준비]** 로 하고, 그 뒤 "
                     "**[보류 작업 재개]** 를 눌러 주세요.")

    c1, c2 = st.container(), st.container()
    with c1:
        if st.button("로그인 상태 다시 확인", use_container_width=True,
                     disabled=not device_id,
                     help="창을 띄우지 않고 저장된 세션이 살아 있는지, 발행 대상 "
                          "블로그가 맞는지 확인합니다"):
            res = submit_session_job(store_obj, brand, account, "--check",
                                     device_id,
                                     ref_tab=getattr(account, "ref_tab", ""))
            if res.ok:
                st.session_state["job_id"] = res.job_id
                st.toast("로그인 상태를 확인하고 있습니다.")
                st.rerun()

    with c2:
        #  ★직전 로그아웃 결과 — '작업 완료' 가 아니라 **실제 인증 상태**를 말한다.
        _last = session_job(store_obj, account, getattr(account, "brand", None))
        _ver = logout_verdict(store_obj, _last)
        if _ver:
            _key, _title, _desc = _ver
            (st.success if _key == "clean" else
             st.warning if _key == "auto_login_detected" else st.error)(
                f"**{_title}** — {_desc}")

        if not stt["pending"]:
            #  ★2026-11-05 정책 — 같은 네이버 ID 를 브랜드별로 나눠 쓰는 것이
            #    의도된 운영 구조다. 그래서 '같은 blog_id 등록이 있다'·
            #    'login_id 가 미등록이다' 를 **차단 사유로 쓰지 않는다.**
            #    전에는 '공유 세션 확인' 체크박스를 **매번 체크해야** 넘어갔다.
            #    이제는 안내만 하고, 체크는 요구하지 않는다.
            #    ※`confirm_shared=True` 를 그대로 보낸다 — Agent 쪽 안전망
            #      (`logout_allowed`)이 혹시 막더라도 이 정책대로 통과시키기 위해서다.
            #  ★순차 운영 — 한 계정 발행을 **다 끝낸 뒤** 로그아웃하고 다음
            #    계정으로 넘어간다. 그래서 그 계정이 **실행 중**이면 막는다.
            #    (대기 작업은 기존대로 로그아웃이 **보류**로 옮긴다 — 보류·재개
            #     동작은 바꾸지 않았다.)
            _busy = list(stt.get("running") or [])
            if _busy:
                st.warning(
                    f"⏳ **이 계정의 발행이 아직 돌고 있습니다({len(_busy)}건)** — "
                    f"끝난 뒤에 로그아웃해 주세요."
                    f"{chr(10)}{chr(10)}발행 도중에 로그아웃하면 그 배치가 중간에서 "
                    f"끊깁니다. 지금 멈춰야 한다면 위 **[진행 중인 작업]** 에서 "
                    f"중단한 뒤 다시 눌러 주세요.")
            #  ★큐를 못 읽었으면 막는다 — 돌고 있는 작업이 있는지 **모르는** 것이지
            #    '없다' 가 아니다. 모르는 채로 로그아웃하면 발행 중인 배치를 끊는다.
            _unknown = bool(stt.get("read_error"))
            if _unknown:
                st.warning("⚠ **작업 큐를 읽지 못해 발행 중인 작업이 있는지 "
                           "확인하지 못했습니다** — 로그아웃을 잠급니다."
                           f"{chr(10)}{chr(10)}잠시 뒤 화면을 다시 그려 주세요.")
            #  ★2026-11-05 정책 — **버튼 한 번으로 실행한다.**
            #    같은 blog_id 거나 브랜드가 다른 등록이 있어도 추가 확인을
            #    요구하지 않는다. 사용자가 [선택 계정 로그아웃] 을 누른 것 자체가
            #    명시적 요청이므로, 영향 안내는 **참고 문구**로만 둔다.
            #    (막는 것은 발행 중·큐 조회 실패·계정 특정 불가 뿐이다.)
            _peers, _peers_err = logout_peers(account)
            _off = (not (device_id and (lid or aid) and can_logout)
                    or bool(_busy) or _unknown)

            if _peers:
                _names = " · ".join(
                    f"{p.get('label') or p.get('id')}(id={p.get('id')})"
                    for p in _peers[:4])
                _more = f" 외 {len(_peers) - 4}건" if len(_peers) > 4 else ""
                st.caption(f"※ 같은 네이버 계정일 수 **있는** 등록 "
                           f"{len(_peers)}건 — {_names}{_more}. 네이버에서 "
                           f"로그아웃하면 그 등록도 다시 로그인해야 할 수 "
                           f"있습니다. 선택한 등록 외의 쿠키·프로필·계정 정보는 "
                           f"건드리지 않습니다.")
            elif _peers_err:
                st.caption(f"※ 같은 세션을 쓰는 등록이 있는지 확인하지 "
                           f"못했습니다(`{_peers_err}`). 참고만 하세요 — "
                           f"로그아웃은 그대로 진행됩니다.")
            if st.button("선택 계정 로그아웃", use_container_width=True,
                         disabled=_off,
                         help="이 PC 에서 그 계정의 브라우저 창이 열립니다. "
                              "네이버 화면에서 **직접 로그아웃**한 뒤 **창을 "
                              "닫아** 주세요"):
                #  ★보류는 account.id 범위다 — login_id 를 넘기면 같은 네이버 ID 를
                #    쓰는 **다른 등록**의 대기 작업까지 보류된다(2026-11-05).
                #  ★`confirm_shared` 는 보내지 않는다 — 우회가 아니라, Agent 쪽
                #    정책이 '공유 후보만으로는 막지 않는다' 로 바뀌었기 때문이다
                #    (`login_state.logout_allowed`). 그 변경이 들어간 Agent 가
                #    필요하다 — 옛 설치본은 여전히 막는다.
                do_logout(store_obj, brand, account, "", device_id,
                          account_id=aid, confirm_shared=False)
            st.caption("※ 로그아웃은 **수동**입니다 — 그 PC 에 브라우저 창이 "
                       "뜨면 네이버에서 직접 로그아웃하고 **창을 닫아** 주세요. "
                       "기다리는 동안 화면을 건드리지 않으니 자유롭게 쓰셔도 "
                       "됩니다. 창을 닫으면 PC 가 **실제 로그인 상태를 한 번 "
                       "확인**해 결과를 여기에 보여 줍니다. 10분 안에 닫지 "
                       "않으면 자동으로 닫고 확인하며, 급히 멈추려면 화면 맨 위 "
                       "**[진행 중인 작업]** 에서 중단하면 됩니다.")
            if not (lid or aid):
                st.caption("※ 계정을 특정할 수 없습니다(세션 폴더 이름도 비어 "
                           "있음) — 로그아웃 대상을 고르지 않습니다.")
            elif not lid:
                st.caption("※ login_id 가 등록되지 않은 계정입니다. 초기화는 "
                           "**이 등록 전용 세션**에만 합니다. login_id 가 없다는 "
                           "이유로 로그아웃을 막지는 않습니다(2026-11-05 정책) — "
                           "다만 같은 네이버 ID 를 쓰는 다른 등록이 있으면 그쪽도 "
                           "다시 로그인해야 할 수 있습니다.")
            if device_id and not can_logout:
                st.caption("※ 이 PC 의 Agent 가 "
                           f"{(device or {}).get('version') or '옛 버전'} 입니다 — "
                           "로그아웃 기능은 **"
                           + ".".join(str(n) for n in pairing.NEEDS["logout"])
                           + " 이상**에서 동작합니다. "
                           "왼쪽에서 설치본을 다시 받아 설치하면 열립니다"
                           "(설치해도 저장된 로그인 세션은 그대로입니다).")
        elif st.button("보류 작업 재개", type="primary", use_container_width=True,
                       disabled=not (lid or aid),
                       help="보류해 둔 작업을 다시 대기 상태로 돌립니다"):
            #  ★재개도 같은 범위(account.id)로 되돌린다.
            do_resume(store_obj, "", device_id, account_id=aid)
    st.caption("※ 여기서 하는 일은 **이 계정에만** 적용됩니다. 다른 로그인 계정·"
               "다른 PC 의 세션과 작업은 건드리지 않습니다.")

    # ── 카드 맨 아래 — 참고용 랜딩 기준 시트 바로가기 (2026-11-04 이동) ──
    #   ★가운데 발행 설정 영역에 있던 버튼을 여기로 옮긴 것이다.
    #     URL 은 하드코딩하지 않고 **선택한 브랜드 설정**에서 만든다(동작 동일).
    ref_url = brand.sheet_url(brand.reference_sheet_id) if brand else ""
    if ref_url:
        st.divider()
        st.link_button("📄 랜딩 기준 시트 열기", ref_url,
                       use_container_width=True,
                       help=f"{brand.title} 참고용 랜딩 기준 시트가 새 탭에서 "
                            f"열립니다")


def do_logout(store_obj, brand, account, login_id: str, device_id: str,
              account_id: str = "", confirm_shared: bool = False) -> None:
    """① 대기 작업 보류 → ② 로그아웃 작업 등록. 순서를 바꾸면 안 된다.

    ★②를 먼저 하면 그 사이에 Agent 가 다음 배치를 집어 가 로그아웃 뒤에 발행이
      이어질 수 있다. ①이 먼저여야 "보류된 것은 절대 집히지 않는다" 가 성립한다.
    ★①은 **status 가 아직 pending 인 것만** 바꾸는 조건부 변경이다. 그 순간
      Agent 가 집어간 작업(running)은 조건에 걸리지 않고 끝까지 간다.
    """
    try:
        held = store_obj.hold_account(login_id, device=device_id or "",
                                      account_id=account_id)
    except NotImplementedError:
        st.error("이 큐에서는 보류를 지원하지 않습니다 — 로그아웃을 하지 않았습니다.")
        return
    except Exception as exc:                                   # noqa: BLE001
        # ★보류가 **일부만** 반영됐을 수 있다(50건씩 나눠 보낸다).
        #   그때 "하나도 못 했다" 고 안내하면 사용자가 보류된 작업을 방치한다.
        #   성공 확인 건수 / 실패 건수를 나눠 보여 주고, 확인조차 못 했으면
        #   **0건이라고 하지 않고 '확인 불가'** 로 안내한다(2026-11-04).
        hint = ("{nl}{nl}[보류 작업 재개] 를 눌러 **대기 상태로 되돌린 뒤** 다시 "
                "시도해 주세요.").format(nl=chr(10))
        n = getattr(exc, "confirmed", None)
        if n is None:                              # 부분 실패 정보가 없는 예외
            held_now = None
            try:
                held_now = len(store_obj.held_jobs(login_id, account_id))
            except Exception:                                  # noqa: BLE001
                held_now = None
            n = -1 if held_now is None else held_now
        if n < 0:
            st.error(f"대기 작업 보류 결과를 **확인하지 못했습니다** — "
                     f"보류된 작업이 있을 수 있습니다(0건이 아닙니다). "
                     f"**로그아웃은 하지 않았습니다.**"
                     f"{chr(10)}{chr(10)}원인: `{type(exc).__name__}: {exc}`" + hint)
        elif n:
            failed = len(getattr(exc, "remaining", []) or [])
            st.error(f"대기 작업을 **일부만 보류했습니다** — 보류 확인 "
                     f"**{n}건**"
                     + (f" · 실패/미확인 **{failed}건**" if failed else "")
                     + f". **로그아웃은 하지 않았습니다.**"
                     f"{chr(10)}{chr(10)}원인: `{type(exc).__name__}: {exc}`" + hint)
        else:
            st.error(f"대기 작업을 보류하지 못해 **로그아웃을 하지 않았습니다**"
                     f"(보류된 작업 0건 — 확인했습니다)."
                     f"{chr(10)}{chr(10)}원인: `{type(exc).__name__}: {exc}`")
        return

    running = []
    try:
        running = store_obj.running_for_login(login_id, account_id)
    except Exception:                                          # noqa: BLE001
        pass

    res = submit_session_job(store_obj, brand, account, "--logout", device_id,
                             ref_tab=getattr(account, "ref_tab", ""),
                             extra_args=["--confirm-shared"] if confirm_shared
                             else None)
    if not res.ok:
        # ★로그아웃 작업이 안 들어갔다 → 보류를 **되돌린다**(작업이 멈춘 채
        #   방치되지 않게). 안내는 submit_guarded 가 이미 그렸다.
        try:
            store_obj.resume_account(login_id, device=device_id or "",
                                     account_id=account_id)
            st.info("로그아웃 작업을 등록하지 못해 보류를 되돌렸습니다 "
                    "(작업은 그대로 대기 상태입니다).")
        except Exception:                                      # noqa: BLE001
            st.warning("로그아웃 작업 등록에 실패했고 보류도 되돌리지 못했습니다 — "
                       "[보류 작업 재개] 를 눌러 주세요.")
        return
    st.session_state["job_id"] = res.job_id

    # ★2차 스윕 — 로그아웃 작업을 등록하는 **사이**에 들어온 대기 작업을 한 번 더
    #   보류한다(2026-11-04). ①보류 → ②등록 순서라, 그 틈에 제출된 작업은
    #   ①을 지나쳐 pending 으로 남는다. 여기서 한 번 더 긁어 가면 창이 훨씬 좁아진다.
    #   ※ 창이 **완전히** 닫히지는 않는다(아래 보고서 참고) — DB 수준 처리가 필요하다.
    swept: list = []
    try:
        swept = store_obj.hold_account(login_id, device=device_id or "",
                                       account_id=account_id)
    except Exception:                                          # noqa: BLE001
        swept = []                     # 2차 스윕 실패는 로그아웃을 되돌리지 않는다

    msg = [f"보류 {len(held) + len(swept)}건"
           + (f"(2차 스윕 {len(swept)}건 포함)" if swept else "")]
    if running:
        msg.append(f"실행 중인 배치 {len(running)}건은 **끝까지 발행**합니다")
    msg.append("그 뒤 로그아웃이 실행됩니다")
    st.success("로그아웃을 예약했습니다 — " + " · ".join(msg))
    st.rerun()


def do_resume(store_obj, login_id: str, device_id: str,
              account_id: str = "") -> None:
    try:
        back = store_obj.resume_account(login_id, device=device_id or "",
                                        account_id=account_id)
    except Exception as exc:                                   # noqa: BLE001
        # ★재개도 50건씩 나눠 보낸다 → 일부만 되돌아갔을 수 있다.
        n = getattr(exc, "confirmed", None)
        if n is None or n < 0:
            st.error(f"보류 작업 재개 결과를 **확인하지 못했습니다** — 일부가 "
                     f"되돌아갔을 수 있습니다(0건이 아닙니다). 잠시 뒤 "
                     f"[보류 작업 재개] 를 다시 눌러 주세요."
                     f"{chr(10)}{chr(10)}원인: `{type(exc).__name__}: {exc}`")
        else:
            st.error(f"보류 작업을 **일부만 재개했습니다** — 재개 확인 **{n}건**. "
                     f"[보류 작업 재개] 를 다시 누르면 남은 것만 이어서 "
                     f"되돌립니다(이미 돌아간 것은 다시 건드리지 않습니다)."
                     f"{chr(10)}{chr(10)}원인: `{type(exc).__name__}: {exc}`")
        return
    if not back:
        # ★중복 재개 방지 — 이미 재개됐으면 아무것도 바꾸지 않고 그렇게 알린다.
        #   (조건부 UPDATE 라 held 가 아닌 작업은 애초에 대상이 아니다)
        st.info("되돌릴 보류 작업이 없습니다 — 이미 재개된 상태입니다.")
        st.rerun()
        return
    st.success(f"보류 작업 {len(back)}건을 다시 대기 상태로 돌렸습니다.")
    st.rerun()


#  중단 결과 3상태 — '요청' 과 '확정' 을 섞지 않는다.
CANCEL_DONE, CANCEL_ASKED, CANCEL_FAIL = "canceled", "requested", "failed"


def cancel_job(store_obj, job_id: str) -> str:
    """작업을 중단한다 → `CANCEL_DONE` / `CANCEL_ASKED` / `CANCEL_FAIL`.

    ★두 길이 다르다.
      · **아직 안 집힌 작업**(pending) — `cancel_pending()` 이 조건부로 그 자리에서
        `canceled` 로 바꾼다. 바뀌었으면 **확정**이다(PC 는 띄우지도 않는다).
      · **이미 도는 작업**(running) — 서버에서 상태를 바꾸면 안 된다. 요청만
        남기고(`request_cancel`) Agent 가 프로세스를 정리한 뒤 스스로 끝낸다.
    ★`cancel_pending()` 이 False 면 **그 사이 Agent 가 집어 간 것**이다. 그때
      '취소됐다' 고 말하면 화면과 PC 가 어긋난다 — 그래서 요청으로 내려간다.
    ★조건부 변경을 못 하는 저장소는 기본 구현이 False 라 예전과 똑같이 '요청' 이다.
    """
    jid = (job_id or "").strip()
    if not jid:
        return CANCEL_FAIL
    try:
        if store_obj.cancel_pending(jid):
            return CANCEL_DONE
    except Exception:                                          # noqa: BLE001
        #  조건부 취소가 안 되는 경우(권한·모드·네트워크) — 요청 길로 내려간다.
        pass
    try:
        store_obj.request_cancel(jid)
    except Exception as exc:                                   # noqa: BLE001
        st.error(f"중단 요청을 보내지 못했습니다 — **작업은 계속 돌고 "
                 f"있을 수 있습니다.**{chr(10)}{chr(10)}"
                 f"원인: `{type(exc).__name__}: {exc}`")
        return CANCEL_FAIL
    return CANCEL_ASKED


def cancel_guarded(store_obj, job_id: str, label: str = "작업") -> bool:
    """예전 호출부를 위한 껍데기 — 중단을 '보냈는가' 만 알려 준다.

    ★기존 버튼(배치 전체 중단 등)의 동작을 바꾸지 않으려고 남겨 둔다.
      3상태가 필요한 곳은 `cancel_job()` 을 직접 쓴다.
    """
    return cancel_job(store_obj, job_id) != CANCEL_FAIL


# ══════════════════════════════════════════════════════════════════
# 진행 중 작업 — 화면 **맨 위**에 띄운다
#   ★왜 만들었나 — 중단 버튼은 전에도 있었지만 화면 **맨 아래 상세 패널**에,
#     그것도 `session_state["job_id"]` 가 살아 있을 때만 그려졌다. 새로고침하거나
#     다시 접속하거나 다른 탭에서 넣은 작업이면 **버튼 자체가 사라졌다**.
#     이 배너는 큐를 보고 그리므로 세션 상태와 무관하다.
#   ★조회를 늘리지 않는다 — '최근 실행 기록' 이 쓰던 `list_jobs(limit=20)` **하나**를
#     위로 올려 둘이 나눠 쓴다(요청 수는 그대로다).
# ══════════════════════════════════════════════════════════════════
def active_jobs(rows, device_id: str) -> tuple[list, list]:
    """(이 PC 작업, 다른 PC 작업) — 둘 다 진행 중(running)·대기(pending)만.

    ★권한 — 중단은 **이 화면에서 고른 PC 의 작업**만 할 수 있다. `target_agent`
      가 다르거나 비어 있으면 '다른 PC' 로 보내 **버튼을 주지 않는다.**
      다른 사람 PC 에서 돌고 있는 글쓰기를 여기서 끊어 버리면 안 된다.
    """
    mine, others = [], []
    dev = (device_id or "").strip()
    for r in rows or []:
        if (r.get("status") or "") not in RUNNING_STATES:
            continue
        tgt = (r.get("target_agent") or "").strip()
        (mine if (dev and tgt == dev) else others).append(r)
    order = {queue_store.RUNNING: 0, queue_store.PENDING: 1}
    mine.sort(key=lambda r: (order.get(r.get("status"), 9),
                            r.get("created_at") or ""))
    others.sort(key=lambda r: (order.get(r.get("status"), 9),
                               r.get("created_at") or ""))
    return mine, others


def active_line(rec: dict) -> str:
    """배너 한 줄 — 무슨 작업이 누구 계정으로 어디까지 갔는지."""
    job = rec.get("job") or {}
    who = job.get("account_name") or job.get("account") or "(계정 미상)"
    total = int(rec.get("total") or 0)
    made = int(rec.get("made") or 0)
    done = len(rec.get("published") or [])
    step = f" · 작성 {made}/{total} · 발행 {done}/{total}" if total else ""
    badge = BADGE.get(rec.get("status"), rec.get("status"))
    if rec.get("cancel_requested") and rec.get("status") in RUNNING_STATES:
        #  ★'요청' 과 '끝남' 은 다르다 — 요청만 간 상태를 그대로 보여 준다.
        badge = "⏹ 중단 요청됨(정리 중)"
    return (f"{badge} · **{rec.get('title') or '(제목 없음)'}** · {who}{step}"
            f" · {(rec.get('created_at') or '')[5:16].replace('T', ' ')}")


def render_active_banner(store_obj, rows, err: str, device_id: str) -> None:
    """진행 중·대기 작업과 **중단 버튼**. 아무것도 없으면 그리지 않는다."""
    if err:
        #  ★못 읽은 것을 '진행 중 없음' 으로 보여 주지 않는다(fail-safe 원칙).
        st.warning(f"⚠ 진행 중 작업을 **확인하지 못했습니다** — 돌고 있는 작업이 "
                   f"있을 수 있습니다. 아래 '최근 실행 기록' 으로 확인해 주세요."
                   f"{chr(10)}{chr(10)}원인: `{err}`")
        return
    mine, others = active_jobs(rows, device_id)
    if not mine and not others:
        return
    with st.container(border=True):
        st.markdown("##### ▶ 진행 중인 작업")
        for rec in mine:
            c = st.columns([5, 1])
            c[0].markdown(active_line(rec))
            asked = bool(rec.get("cancel_requested"))
            if c[1].button("중단", key=f"stopnow_{rec['id']}",
                           type="secondary", use_container_width=True,
                           disabled=asked):
                res = cancel_job(store_obj, rec["id"])
                if res == CANCEL_DONE:
                    st.success("**중단했습니다** — 아직 시작되지 않은 작업이라 "
                               "PC 에서 창이 뜨지 않습니다.")
                elif res == CANCEL_ASKED:
                    st.info("**중단을 요청했습니다** — 이미 실행 중이라 PC 가 "
                            "브라우저를 정리한 뒤 끝납니다. 아직 '중단됨' 이 "
                            "아닙니다.{}{}**이미 올라간 글은 지우지 않습니다.**"
                            .format(chr(10), chr(10)))
                if res != CANCEL_FAIL:
                    time.sleep(1.0)
                    st.rerun()
            if asked:
                c[1].caption("요청 보냄")
        for rec in others:
            tgt = (rec.get("target_agent") or "").strip() or "(대상 미지정)"
            st.caption(f"{active_line(rec)} — **다른 PC 작업**({tgt})이라 "
                       f"여기서는 중단할 수 없습니다.")


def submit_guarded(store_obj, job, *, kind: str = "run", title: str = "",
                   target_agent: str = "", label: str = "작업",
                   client_key: str = ""):
    """`queue_store.submit_checked` + 결과를 **화면에 그려 준다** → `SubmitResult`.

    판단은 큐 계층이 하고(테스트가 브라우저 없이 그걸 검증한다), 여기서는
    상태별로 무엇을 누르면 되는지만 덧붙인다.
      · 성공 확인   → 조용히 통과(호출한 쪽이 작업 번호를 추적한다)
      · 실패 확정   → 빨간 안내. 다시 눌러도 **중복 발행 위험 없음**
      · 확인 불가   → 노란 안내 + **자동 재제출 금지**. 멱등성 키를 남겨
                      [등록 여부 다시 확인] 으로 되찾게 한다.
    """
    # ★로그아웃 대기 중인 계정의 **랜딩 작업(run)** 은 새로 만들지 않는다.
    #   로그인·세션확인·로그아웃(session)은 복구 수단이므로 막지 않는다.
    #   아직 아무것도 보내지 않았으므로 '실패 확정' 이 맞다(중복 위험 없음).
    if kind == "run":
        #  ★발행 직전 확인도 **account.id 기준**이다(2026-11-05).
        #    `payload.account` 는 언제나 채워지므로 login_id 등록 여부와 무관하게
        #    그 등록의 보류 작업을 빠짐없이 본다.
        why = logout_block(store_obj, "",
                           getattr(job, "account", "") or "",
                           who=getattr(job, "account_name", "") or "")
        if why:
            st.error(why)
            return queue_store.SubmitResult(queue_store.SUBMIT_FAILED, message=why)

    #  ★`client_key` 를 주면 큐가 **넣기 전에 먼저 조회**한다(중복 등록 방지).
    #    주지 않으면 예전과 똑같이 매번 새 키로 넣는다.
    res = queue_store.submit_checked(
        store_obj, job, kind=kind, title=title, target_agent=target_agent,
        label=label, client_key=client_key)
    body = (res.message or "").replace(chr(10), chr(10) + chr(10))
    if res.status == queue_store.SUBMIT_FAILED:
        st.error(body + f"{chr(10)}{chr(10)}왼쪽 **연결 상태** 에서 "
                 "[연결 다시 맺기] 를 누른 뒤 다시 시도해 주세요.")
    elif res.unknown:
        st.session_state["_pending_submit"] = {
            "key": res.client_key, "label": label,
            "at": timeutil.now_kst().isoformat(timespec="seconds")}
        sync_pending_key()                 # 새로고침해도 키를 잃지 않게 주소에도
        st.warning("⚠ " + body + f"{chr(10)}{chr(10)}**같은 작업을 다시 넣지 "
                   "마세요.** 아래 **[등록 여부 다시 확인]** 으로 먼저 확인해 "
                   "주세요(중복 발행을 막기 위해서입니다).")
    elif res.message:                      # 성공이지만 알려 줄 것이 있는 경우
        st.info(body)
    return res


def render_pending_submit(store_obj) -> None:
    """'등록 여부 확인 불가' 가 남아 있으면 **조회로만** 되찾게 한다(재제출 안 함)."""
    pend = st.session_state.get("_pending_submit") or {}
    key = pend.get("key") or ""
    if not key:
        return
    when = timeutil.fmt(pend.get("at"), "%H:%M:%S")
    st.warning(f"⚠ **{pend.get('label') or '작업'}의 등록 여부가 확인되지 "
               f"않았습니다**" + (f" ({when} 제출)" if when else "")
               + ". 아래 버튼으로 확인하기 전에는 다시 넣지 마세요."
               + (f"{chr(10)}{chr(10)}※ 새로고침 전에 제출한 작업입니다"
                  "(주소에 남겨 둔 확인용 번호로 찾습니다)."
                  if pend.get("from_url") else ""))
    if st.button("등록 여부 다시 확인", use_container_width=True,
                 help="작업을 새로 넣지 않고, 멱등성 키로 이미 등록된 작업만 찾습니다"):
        rec, why = queue_store.find_job_by_client_key(store_obj, key, tries=2)
        if rec:
            st.session_state["job_id"] = rec.get("id") or ""
            clear_pending_key()
            st.toast("등록돼 있었습니다 — 그 작업을 이어서 보여 드립니다.")
            st.rerun()
        elif why:
            st.error("아직 확인하지 못했습니다 — 다시 넣지 마세요."
                     f"{chr(10)}{chr(10)}원인: `{why}`")
        else:
            clear_pending_key()
            st.info("등록되지 않은 것으로 확인했습니다 — 이제 다시 실행하셔도 "
                    "**중복 발행 위험이 없습니다.**"
                    f"{chr(10)}{chr(10)}※ 그래도 아래 **최근 실행 기록**에 같은 "
                    "작업이 보이면 그것을 이어서 쓰세요(늦게 처리된 경우).")


store = connect_store()

# ══════════════════════════════════════════════════════════════════
# 사이드바 — 브랜드만 (계정/실행 준비는 본문에서 고른다)
# ══════════════════════════════════════════════════════════════════
with st.sidebar:
    # ══ 최상단: 브랜드 ══ 고르면 기준시트 + UTM 빌더가 **한 세트로** 따라온다.
    st.header("브랜드")
    try:
        # ★strict — 설정을 못 읽으면 **다른 브랜드로 대체하지 않고** 여기서 멈춘다.
        brand_rows = brands.load_brands(strict=True)
    except Exception as exc:                                   # noqa: BLE001
        st.error(f"브랜드 설정을 읽지 못했습니다.{chr(10)}{chr(10)}{exc}")
        st.stop()
    if not brand_rows:
        st.error("`brands.json` 에 브랜드가 없습니다.")
        st.stop()

    brand_labels = {b.id: (b.title if b.ready else f"{b.title} (준비 중)")
                    for b in brand_rows}
    brand_id = st.selectbox("브랜드", list(brand_labels), key="brand_id",
                            format_func=lambda i: brand_labels[i])
    brand = next(b for b in brand_rows if b.id == brand_id)
    if brand.ready:
        st.success(f"● 실행 가능 — {brand.title}")
    else:
        st.warning(f"○ 준비 중 — {brand.title}")
    st.markdown(info_block(("기준시트", brand.reference_title),
                           ("UTM 빌더", brand.utm_title)),
                unsafe_allow_html=True)

    st.divider()
    device = render_agent_panel(store)      # 🟢/🔴 · 설치 · 6자리 페어링
    agent_ready = bool(device and device.get("alive"))

    st.divider()
    render_connection_panel(store, device)  # 큐 백엔드 · 마지막 통신 · 다시 맺기

    st.caption("네이버 로그인 세션은 실행하는 PC 안에만 저장됩니다"
               "(큐로 나가지 않습니다).")
    st.caption(f"화면 버전 {APP_VERSION}")

# ══════════════════════════════════════════════════════════════════
# 계정(기준 계정) — 화면에서는 본문의 `기준 계정` 으로 고른다.
#   ★내부 구조는 그대로다: accounts.json · sessions/<id>/ · --account.
#     계정마다 기준랜딩 탭(ref_tab)이 다르므로, 그 탭 이름을 그대로 선택지로 쓴다.
# ══════════════════════════════════════════════════════════════════
alive = live_agents(store)          # 실행 에이전트 현황(아래 여러 곳에서 쓴다)

#  '최근 실행 기록' 목록(최신 20건). 끝난 작업까지 섞인 **표시용**이다.
JOBS_ERR = ""
try:
    jobs = store.list_jobs(limit=20)
except Exception as _exc:                                      # noqa: BLE001
    jobs, JOBS_ERR = None, f"{type(_exc).__name__}: {_exc}"

#  ★배너는 **상태로 좁혀** 따로 조회한다 — '최신 20건' 을 나눠 쓰면 안 된다.
#    그 창에는 끝난 작업도 들어차므로, 새 작업이 20건 넘게 쌓이면
#      · 오래 도는 running 이 밀려나고
#      · **다음에 실행될 가장 오래된 대기**가 먼저 밀려난다
#    → 배너에서 사라지고 중단 버튼이 없어진다(2026-11-05 재현해서 확인).
#    요청이 1회 늘지만 결과가 작고(진행 중·대기만) 렌더 예산 안에서 끊긴다.
ACTIVE_ERR = ""
try:
    active = (store.list_active(limit=100, deadline=query_deadline())
              if store_takes_deadline(store, "list_active")
              else store.list_active(limit=100))
except Exception as _exc:                                      # noqa: BLE001
    active, ACTIVE_ERR = None, f"{type(_exc).__name__}: {_exc}"

render_active_banner(store, active, ACTIVE_ERR,
                     (device or {}).get("device_id") or "")

# ══════════════════════════════════════════════════════════════════
# 본문
# ══════════════════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════════════════
# 레이아웃 — 왼쪽(약 69%) 작업 영역 / 오른쪽(약 31%) 네이버 계정 관리
#            + 아래쪽은 **전체 너비**(최근 실행 기록 · 진행 상황)
#   (2026-11-04 2차: 상단을 두 줄로 나눠 놓았더니 오른쪽 계정 패널 높이만큼
#    '무엇을 만들까요' 영역이 아래로 밀려 **왼쪽에 큰 공백**이 생겼다.
#    → 칸을 한 쌍으로 합치고, 작업 영역을 그 왼쪽 칸 **안쪽**에 넣는다.)
#
#   ★기존 `with left:` 블록(작업 설정 전체)은 한 줄도 바꾸지 않는다.
#     `left` 가 가리키는 **그릇만** 바꿔 끼운다 — 위젯 key·session_state·
#     callback·계정 식별 값이 그대로 유지된다.
#   ★`ACCOUNT_BOX` 는 `st.empty()` 로 자리만 잡아 두고, 계정·로그인 상태가
#     정해진 뒤 그 안을 채운다(순서를 바꾸지 않기 위해서다).
#     `st.empty()` 자체는 높이를 만들지 않는다 — 안을 채우기 전에는 0 이다.
# ══════════════════════════════════════════════════════════════════
MAIN_COL, SIDE_COL = st.columns([2.2, 1], gap="large")

#  오른쪽 칸 — 계정 관리 자리. 아래에서 `with ACCOUNT_BOX.container(...)` 로 채운다.
ACCOUNT_BOX = SIDE_COL.empty()
with ACCOUNT_BOX.container(border=True):
    st.markdown("##### 🔐 네이버 계정 관리")
    st.caption("왼쪽에서 **기준 계정**을 고르면 여기에 로그인 상태와 "
               "로그아웃·보류 기능이 나타납니다.")

#  왼쪽 칸 — 제목 · 브랜드/기준시트/UTM · 연결 경고
with MAIN_COL:
    st.title("네이버 블로그 랜딩 생성기")
    st.markdown(info_block(("브랜드", brand.title),
                           ("기준시트", brand.reference_title),
                           ("UTM 빌더", brand.utm_title)),
                unsafe_allow_html=True)

    _gap = cloud_not_wired()
    if _gap:
        st.error("🔌 **이 화면이 아직 각자 PC 와 이어져 있지 않습니다.**"
                 + chr(10) + chr(10) +
                 "지금은 [연결 코드 받기] 를 눌러도 그 코드가 이 화면 안에만 "
                 "만들어져서, PC 에서 입력해도 연결되지 않습니다."
                 + chr(10) + chr(10) +
                 "**Settings → Secrets** 에 다음 항목을 넣고 저장해 주세요 → "
                 + ", ".join(f"`{k}`" for k in _gap))
    elif not agent_ready:
        st.warning("⚠ **아직 어느 PC 에서 돌릴지 정해지지 않았습니다.**"
                   f"{chr(10)}{chr(10)}왼쪽 **내 PC** 에서 본인 컴퓨터를 고르세요. "
                   "목록에 없으면 그 컴퓨터에 Agent 를 **한 번만** 설치하면 됩니다 — "
                   "**[⬇ Windows Agent 설치]** → 설치 → **[연결 코드 받기]** 의 6자리 입력."
                   f"{chr(10)}{chr(10)}※ 다른 사람 PC 를 고르면 **그 사람 컴퓨터에서 "
                   "그 사람 네이버 계정으로** 글이 올라갑니다. 꼭 본인 PC 를 고르세요.")

#  ★`left` = 왼쪽 칸 안쪽(작업 설정이 여기로 들어간다 — 아래 `with left:` 그대로)
#  ★`right` = **컬럼 밖** 하단 전체 너비(최근 실행 기록 — 아래 `with right:` 그대로)
#    컬럼 뒤에 만든 그릇이므로 두 칸 아래에 한 줄로 깔린다.
left = MAIN_COL.container()
right = st.container()

# ── 왼쪽: 작업 설정 ────────────────────────────────────────────────
with left:
    if not brand.ready:
        # ★준비 중인 브랜드 — 화면에는 보이되 **실행은 잠근다**.
        st.subheader(f"{brand.title} — 준비 중")
        st.warning(f"**{brand.title}** 은(는) 아직 실행할 수 없습니다."
                   + (f"{chr(10)}{chr(10)}사유: {brand.status_note}"
                      if brand.status_note else ""))
        st.markdown(
            "- 기준시트(매체 · 결핍 · 검수용/실전용 블로그랜딩 · 제품 링크) 작성\n"
            "- UTM 빌더에 서비스 계정 편집 권한 부여\n"
            f"- 끝나면 `brands.json` 의 `{brand.id}` 항목에서 "
            "`\"ready\": true` 로만 바꾸면 됩니다(코드 수정 없음)")
        st.caption(f"기준시트 ID: `{brand.reference_sheet_id}`")
        st.caption(f"UTM 빌더 ID: `{brand.utm_sheet_id}`")
        b1, b2 = st.columns(2)
        b1.button("Dry-run (브라우저 안 켬)", use_container_width=True, disabled=True,
                  key="dry_locked")
        b2.button("실전 실행", type="primary", use_container_width=True, disabled=True,
                  key="run_locked")
        st.caption("⛔ 준비 중인 브랜드라 실행 버튼이 잠겨 있습니다. "
                   "왼쪽 사이드바에서 리퓨어리를 선택하세요.")
    else:
        st.subheader("무엇을 만들까요")
        # ── 작업 종류 × 참고 랜딩 종류 → 내부 flow/mode 매핑 (2026-09-17) ──
        #   ★화면은 두 축만 묻는다: '무엇을 할지(새 글/기존 글)' 와
        #     '어느 참고글을 쓸지(검수용/실전용)'. 내부 flow(review/production)와
        #     mode(create/convert)는 아래 표로 **자동 결정**한다.
        #     예전에는 `실전용 방식` 을 따로 골라야 했는데, '기존 글 수정' 안에
        #     '새 글로 만들기' 가 숨어 있어 찾을 수 없었다(사용자 지적).
        #   ⚠️`v2.run`/`v2.run_production` 내부와 review/production 키는 건드리지 않는다 —
        #     바뀐 것은 화면 선택값을 그 키로 옮기는 **매핑 규칙**뿐이다.
        TASKS = {"new": "새 글 생성", "edit": "기존 글 수정"}
        ROUTES = {
            #  (작업 종류, 참고 랜딩) → (내부 flow, production mode)
            ("new", "검수용"): ("review", "convert"),       # v2.run
            ("new", "실전용"): ("production", "create"),    # v2.run_production
            ("edit", "실전용"): ("production", "convert"),  # v2.run_production
            #  ("edit", "검수용") 는 지원하지 않는다 — 아래에서 막는다.
        }
        task = st.radio("작업 종류", list(TASKS), format_func=lambda k: TASKS[k],
                        horizontal=True, key="task_kind")
        kind = st.radio("참고 랜딩 종류 (기준시트 컬럼)", KINDS, horizontal=True,
                        index=1 if task == "edit" else 0, key=f"kind_{task}",
                        help="검수용 블로그랜딩 / 실전용 블로그랜딩 중 어느 참고글을 "
                             "읽을지 고릅니다.")

        route = ROUTES.get((task, kind))
        if route is None:
            # ★임의로 다른 경로로 보내지 않는다. 여기서 멈추고 무엇을 고르면 되는지 알려준다.
            st.error(
                f"**{TASKS[task]} + {kind}** 은 지원하지 않는 조합입니다."
                f"{chr(10)}{chr(10)}"
                f"· 검수용 참고글로 **새로** 쓰려면 → `새 글 생성 + 검수용`{chr(10)}"
                f"· 이미 올린 글을 실전용으로 고치려면 → `기존 글 수정 + 실전용`")
            st.stop()
        flow, prod_mode = route
        is_prod = flow == "production"
        st.caption(f"→ 실행 경로: `{FLOWS[flow]['module']}`"
                   + (f" · mode=`{prod_mode}`" if is_prod else ""))

        # ★`기준 계정` 선택지는 **브랜드 기준시트에서 자동으로** 읽는다.
        #   시트에 `<이름> 기준랜딩` 탭을 추가하면 코드 수정 없이 그대로 늘어난다.
        #   위젯은 왼쪽부터 매체 · 결핍 · 기준 계정 순서로 보이지만, 탭이 정해져야
        #   결핍 목록을 읽을 수 있으므로 **탭을 먼저 만든다**(자리 배치는 그대로).
        mcol, dcol, acol = st.columns([1, 2, 2])
        try:
            tabinfo = load_tabs(brand.id)
        except Exception as exc:                               # noqa: BLE001
            st.error(f"[{brand.title}] 기준시트의 탭 목록을 읽지 못했습니다."
                     f"{chr(10)}{chr(10)}{exc}")
            st.stop()
        tab_list = tabinfo.get("tabs") or []
        if not tab_list:
            st.warning(f"[{brand.title}] 기준시트에 `기준랜딩` 이 이름에 들어간 탭이 "
                       f"없습니다. `<계정이름> 기준랜딩` 탭을 만들면 여기에 자동으로 "
                       f"나옵니다.")
            st.stop()

        ref_tab = acol.selectbox("기준 계정", tab_list, key=f"ref_tab_{brand.id}",
                                 help="기준시트의 어느 기준랜딩 탭을 쓸지 고릅니다. "
                                      "목록은 시트에서 자동으로 읽어옵니다")
        account = resolve_account(brand, ref_tab)

        # ── 선택 계정의 로그인 ID ─────────────────────────────────
        #   ★로그인 ID 는 accounts.json(git 제외)에서 읽어 **표시만** 한다.
        #     비밀번호는 저장하지도 보여주지도 않는다.
        #   ★'참고용 랜딩 기준 시트 열기' 버튼은 2026-11-04 에 오른쪽
        #     **네이버 계정 관리 카드 맨 아래**로 옮겼다(URL·동작은 그대로).
        if account and account.login_id:
            st.markdown(info_block((account.title, f"ID: {account.login_id}")),
                        unsafe_allow_html=True)
        elif account:
            st.caption(f"{account.title} · 로그인 ID 미등록"
                       f"(accounts.json 의 login_id 에 적으면 여기에 표시됩니다)")
        else:
            st.caption("이 기준랜딩 탭은 아직 계정이 없습니다 — "
                       "[실행 준비] 를 누르면 만들어집니다")

        try:
            cat = load_catalog(brand.id, account.id if account else "", ref_tab)
        except Exception as exc:                               # noqa: BLE001
            st.error(f"[{brand.title}] 기준시트를 읽지 못했습니다.{chr(10)}{chr(10)}{exc}")
            st.stop()
        if not (cat.get("media") or []):
            st.warning(f"[{brand.title}] `{cat.get('tab')}` 탭에 매체/결핍 행이 없습니다. "
                       f"기준시트를 먼저 채워 주세요.")
            st.stop()

        media_list = cat.get("media") or []
        media = mcol.selectbox("매체", media_list, key="media")
        defs = catalog.deficiencies(cat, media, kind) or catalog.deficiencies(cat, media)
        deficiency = dcol.selectbox("결핍 / 제품", defs, key=f"def_{media}_{kind}")
        cap = st.columns([3, 1])
        cap[0].caption(f"목록 출처: `{brand.reference_title}` / `{cat.get('tab')}` · "
                       f"{str(cat.get('cached_at'))[:16]}"
                       f"{' (캐시)' if cat.get('from_cache') else ''} — "
                       f"기준랜딩 탭·결핍이 늘면 기준시트만 채우면 됩니다")
        if cap[1].button("목록 새로고침", use_container_width=True,
                         help="이 브랜드 기준시트에서 기준랜딩 탭 목록과 "
                              "결핍/제품 목록을 다시 읽어옵니다"):
            load_tabs.clear()
            load_catalog.clear()
            load_tabs(brand.id, refresh=True)                  # 기준 계정(탭) 목록
            load_catalog(brand.id, account.id if account else "", ref_tab,
                         refresh=True)                          # 결핍/제품 목록
            st.rerun()

        # ★캠페인 접두사는 'UTM 빌더 시트의 행을 좁힐 때' 만 쓴다.
        #   · 실전용  — 항상 쓴다(대상 행을 고르는 기준)
        #   · 검수용  — 날짜를 넣어 시트에 기록할 때만 쓴다. 날짜가 없으면 기록 자체를
        #               하지 않으므로 입력칸을 숨긴다(쓰이지 않는 값이라 혼란만 준다).
        needs_campaign = is_prod or bool(st.session_state.get("date", today_tag()).strip())

        cols = st.columns(3 if needs_campaign else 2)
        count = cols[0].number_input(
            "처리 건수 (0=전부)" if is_prod else "생성 개수",
            min_value=0, max_value=200,
            value=0 if is_prod else 1, step=1, key=f"count_{flow}")
        date = cols[1].text_input("시트 날짜", value=today_tag(), key="date",
                                  help="UTM 빌더 시트에서 이 날짜 행을 대상으로 합니다")
        if needs_campaign:
            campaign = cols[2].text_input(
                "utm_campaign 접두사", value="", key=f"camp_{flow}",
                placeholder="예: g_i_b_o_l_0831",
                help="같은 날짜에 그룹이 여럿일 때 그 그룹만 고릅니다. "
                     "`g_i_b_o_l_0831` 을 넣으면 `_1` 부터 `_20`, `_100` 까지 "
                     "순번 자릿수와 관계없이 모두 매칭됩니다. 비우면 그 날짜 전체입니다.")
        else:
            campaign = ""
            st.caption("· 시트 날짜가 비어 있어 `utm_campaign 접두사` 는 쓰이지 않습니다"
                       "(입력칸 숨김).")

        # ★`실전용 방식`(prod_mode) 선택 UI 는 없앴다 — 위 '작업 종류 + 참고 랜딩'
        #   조합이 이미 정하므로 중복이었다(같은 걸 두 번 묻고 서로 어긋날 수 있었다).
        #   `제목/본문 출처`(content_from) 는 다른 축이라 그대로 둔다.
        if is_prod:
            content_from = st.selectbox(
                "제목/본문 출처", ("ref", "review"),
                format_func=lambda k: ("ref — 실전용 참고글" if k == "ref"
                                       else "review — 기존 검수용 글"),
                key="content_from")
        else:
            content_from = "ref"

        # ★key 를 명시한다(2026-11-04). 예전에는 key 가 없어 위젯 id 가 **놓인
        #   자리**에서 만들어졌다 — 칸·컨테이너 구조를 바꾸면 id 가 달라져
        #   체크 상태가 기본값으로 돌아갔다. key 를 주면 자리와 무관하게 유지된다.
        #   ★기본값(value)·disabled·동작은 그대로다.
        show_window = st.checkbox("브라우저 창 보기", value=False,
                                  key="show_window",
                                  help="끄면 창 없이(headless) 돕니다. "
                                       "로그인할 때만 창이 뜹니다")
        keep_going = st.checkbox("한 건 실패해도 나머지 계속 (실전용)", value=True,
                                 key="keep_going",
                                 disabled=not is_prod,
                                 help="실패한 건은 발행하지 않고 시트에도 남기지 않습니다. "
                                      "끄면 예전처럼 그 배치를 통째로 멈춥니다")
        # ★테스트 계정처럼 `랜딩` 탭에 기록할 자리가 없을 때 쓰는 스위치(2026-09-04 사용자 요청).
        #   글이 제대로 써지고 발행되는지만 보고 싶은데 '기록할 자리가 0개' 로 막히면 확인 자체를 못 한다.
        no_sheet = st.checkbox("시트에 기록하지 않기 (발행만 테스트)", value=False,
                               key=f"no_sheet_{flow}",
                               help="`랜딩` 탭의 빈 행 확인과 발행 URL 기록을 모두 건너뜁니다. "
                                    "테스트 계정으로 작성·발행만 확인할 때 켜세요")
        if no_sheet:
            st.caption("· 시트 인자를 아예 보내지 않습니다 — **Agent 버전과 무관하게** "
                       "`랜딩` 탭을 건드리지 않습니다.")

        # ── Job 조립 ─────────────────────────────────────────────
        #   ★고급 CLI 옵션(--ref-tab · --batch · --url · --product-url ·
        #     --sheet-product · --start · --copy-mode · --ref-copy-from · --no-sheet)은
        #     **화면에 두지 않는다.** 값을 넣지 않으면 각 CLI 의 기존 기본값이 그대로
        #     쓰인다(옵션 자체는 CLI 에 그대로 살아 있다 — 필요하면 터미널에서 준다).
        #       · --ref-tab       비움 → 계정(같은 브랜드) → 브랜드 기본 탭
        #       · --sheet-product 안 줌 → 결핍 앞 단어로 자동 대조 (run.py `_sheet_product`)
        #       · --batch/--start/--copy-mode/--ref-copy-from → CLI 기본값
        def build_job(dry: bool) -> Job:
            job = Job(flow=flow, brand=brand.id,
                      # ★화면이 보고 있는 브랜드 설정을 그대로 실어 보낸다.
                      #   PC 에 그 브랜드가 없어도 화면과 같은 시트를 쓴다.
                      brand_config=brands.config_json(),
                      account=account.id,
                      # ★계정 이름·로그인 ID 도 함께 싣는다. 실행 기록이
                      #   "계정=행복하서연 (rhksrhf6996)" 로 남아야 나중에 볼 수 있다.
                      account_name=account.label or account.id,
                      login_id=getattr(account, "login_id", "") or "",
                      ref_tab=ref_tab,          # ★고른 기준랜딩 탭을 그대로 넘긴다
                      media=media, deficiency=deficiency, kind=kind,
                      count=int(count), publish=not dry, dry_run=dry,
                      headless=(False if show_window else None), events=True)
            # ★새로 생긴 Job 필드는 **생성자 대신 나중에** 붙인다.
            #   Streamlit Cloud 는 파일이 바뀌면 이 스크립트만 다시 돌리고, 이미 import 해 둔
            #   `v2.*` 모듈은 옛것을 그대로 쓸 때가 있다. 그때 새 인자를 생성자에 넘기면
            #   `TypeError: unexpected keyword argument` 로 **화면이 통째로 죽는다**(2026-09-04 실제 발생).
            #   여기서 걸러 두면 옛 모듈일 때는 그 옵션만 조용히 빠진다
            #   (`Job.from_dict` 가 모르는 키를 버리는 것과 같은 태도).
            if _job_has("no_sheet"):
                job.no_sheet = bool(no_sheet)
            if is_prod:
                job.date = date.strip()
                job.campaign = campaign.strip()
                job.mode = prod_mode
                job.content_from = content_from
                job.on_error = "skip" if keep_going else "abort"
            else:
                job.count = max(1, int(count))
                # ★'시트에 기록하지 않기' 면 **시트 인자를 아예 안 보낸다.**
                #   `--no-sheet` 플래그에만 기대면 그 옵션을 아는 새 Agent 가 깔려 있어야 하는데,
                #   설치가 안 된 PC 에서는 옛 Agent 가 플래그를 버리고 그대로 사전검사에 걸린다
                #   (2026-09-04 실제로 겪음). 반면 **인자를 안 주는 것**은 예전부터 있던 동작이라
                #   Agent 버전이 무엇이든 시트를 건드리지 않는다. 버전에 안 매이게 이쪽을 쓴다.
                #   (`--no-sheet` 는 그대로 같이 보낸다 — 새 Agent 에서는 의도가 로그에 남는다.)
                if date.strip() and not no_sheet:
                    job.sheet_media = catalog.sheet_media_for(media)
                    job.sheet_date = date.strip()
                    job.sheet_campaign = campaign.strip()
                # job.sheet_product 는 None 그대로 = --sheet-product 를 주지 않는다
                #   → run.py 가 결핍 앞 단어로 자동 대조한다(기존 동작).
            return job

        preview = build_job(dry=False)
        problems = preview.validate()
        if problems:
            st.warning(" · ".join(problems))

        # ── 실행 전 확인 (읽기 전용 · 브라우저 안 켬) ──────────────
        with st.expander("실행 전 확인", expanded=True):
            st.write({
                "브랜드": brand.title,
                "기준 계정": ref_tab,
                "작업 종류": f"{TASKS[task]} + {kind}"
                          + f"  →  {FLOWS[flow]['module']}"
                          + (f" · mode={prod_mode}" if is_prod else ""),
                "참고 랜딩 종류": kind,
                "매체": media,
                "결핍": deficiency,
                "날짜": date.strip() or "(없음)",
                "캠페인": campaign.strip() or "(전체)",
                "건수": int(count) if int(count) else "전부",
                "기준시트": f"{brand.reference_title} / {cat.get('tab')}",
                "네이버 계정(세션)": (account.title if account
                                 else "(아직 없음 — 실행 준비 때 만듭니다)"),
                "UTM 빌더": brand.utm_title,
            })
            if st.button("시트 조회해서 매칭 확인 (읽기 전용)",
                         use_container_width=True):
                try:
                    info = preview_rows(brand.id, flow, media, deficiency, kind,
                                        date.strip(), campaign.strip(), prod_mode)
                except Exception as exc:                       # noqa: BLE001
                    st.error(f"{exc}")
                else:
                    ref = info.get("reference") or {}
                    st.success(f"기준시트 {ref.get('row')}행 — 참고글 {ref.get('url')}")
                    if ref.get("product_url"):
                        st.caption(f"기준시트 제품 링크: {ref['product_url']}")
                    rows = info.get("rows") or []
                    if rows:
                        st.caption(f"매칭된 행 {len(rows)}개 · "
                                   f"최종 제품 URL 은 행마다 다릅니다")
                        st.dataframe(rows, use_container_width=True, hide_index=True)
                    elif flow == "production":
                        st.warning("매칭된 행이 없습니다.")
                    else:
                        st.caption("검수용은 기록할 자리 확인을 Dry-run 에서 합니다.")
                    with st.popover("시트 조회 로그"):
                        st.code(chr(10).join(info.get("log") or []) or "(없음)")

        # ── 실행 준비 (로그인 + 실행 준비를 버튼 하나로) ──────────
        #   ★기존 기능을 그대로 재사용한다: `v2.session --login` 을 큐에 넣고
        #     그 PC 의 에이전트가 로그인 창을 연다. 로그인은 사람이 직접 한다.
        info = session_store.describe(account) if account else {
            "state_exists": False, "cookies": 0, "saved_at": "", "profile": ""}
        st.session_state["_auto_refresh"] = False
        last_login = session_job(store, account, brand) if account else None
        job_state = (last_login or {}).get("status") or ""
        ready_info = session_ready(store, last_login)
        # ★로컬에 계정 파일이 있느냐로 판단하지 않는다. 그 PC 가 "준비됐다" 고
        #   돌려준 응답(session_ready)과, 화면에서 고른 계정으로 판단한다.
        logged_in = bool(info["state_exists"]) or bool(ready_info.get("session_ready"))
        ready = bool(agent_ready) and logged_in

        st.divider()
        if ready:
            who = ready_info.get("account_name") or account.label
            got_id = ready_info.get("login_id") or account.login_id
            st.success(f"● 실행 준비 완료 — {who}"
                       + (f" ({got_id})" if got_id else "")
                       + f" · {ref_tab}")
            # ★로그인 다음은 **자동으로 이어지지 않는다**(실수 발행을 막으려고).
            #   그 사실을 적어 두지 않아 "멈춘 것 같다" 는 이야기가 나왔다.
            st.info("여기서 자동으로 글이 써지지는 않습니다."
                    f"{chr(10)}{chr(10)}**바로 아래**로 내려가서 **[Dry-run (발행 없음)]** 을 먼저 눌러 "
                    "어떤 행이 잡히는지 확인하고, 괜찮으면 **[실전 실행]** 을 눌러 주세요.")
        elif job_state in RUNNING_STATES:
            # 로그인이 끝나면 저절로 바뀌도록, 이 화면을 잠시 뒤 다시 그린다
            #   (아래 맨 끝에서 한 번만 건다 — 그리는 도중에 걸면 화면이 깨진다)
            #  ★B1(2026-11-05) — 예산이 남아 있을 때만 갱신을 요청한다.
            #    `_auto_refresh`(발행 경로)는 건드리지 않는다.
            _keep, _grade, _why = watch_login(
                last_login,
                agent_of(alive, (device or {}).get("device_id") or ""))
            st.session_state[WATCH_WANT_KEY] = render_seq() if _keep else 0
            st.info("▶ 로그인 창이 열렸습니다 — 네이버 로그인을 직접 마쳐 주세요."
                    f"{chr(10)}로그인이 끝나면 세션이 저장되고 자동으로 준비 완료가 됩니다.")
            if not _keep:
                st.warning(
                    f"**자동 확인을 멈췄습니다** — {_why}."
                    f"{chr(10)}{chr(10)}★**로그인 작업은 취소되지 않았습니다.** "
                    f"PC 에서 그대로 진행 중일 수 있습니다"
                    f"(큐와 작업 상태를 바꾸지 않았습니다)."
                    f"{chr(10)}{chr(10)}지금 상태: {WATCH_LABEL.get(_grade, _grade)}"
                    f"{chr(10)}{chr(10)}아래 버튼을 누르면 다시 확인합니다.")
                if st.button("상태 다시 확인", key="_watch_recheck",
                             use_container_width=True,
                             help="로그인 진행 상태를 지금 다시 읽고 자동 확인을 "
                                  "처음부터 다시 시작합니다(작업은 건드리지 않습니다)"):
                    watch_login_reset()
                    st.rerun()
        else:
            st.warning("○ 준비 필요 — 아래 [실행 준비] 를 눌러 주세요")

        st.caption("※ 로그인창은 **이 화면 안에 뜨지 않습니다.** "
                   "Agent 가 설치된 PC 의 바탕화면에 Chromium 창이 열립니다.")
        if st.button("실행 준비", type="primary", use_container_width=True,
                     disabled=not agent_ready,
                     help="네이버 로그인 창을 엽니다. 직접 로그인하면 세션이 저장되고 "
                          "실행 준비가 끝납니다"):
            # ★이 기준랜딩 탭에 계정(세션 폴더)이 아직 없으면 여기서 만든다.
            #   기존 계정이 있으면 그대로 쓴다(세션 재사용).
            # 계정이 없으면 **로그인하는 PC 에서** 만든다. 여기(서버)서 만들면
            # 서버 안에만 생겨서 PC 는 "계정을 찾지 못했습니다" 가 난다.
            # 탭 이름이 같으면 id 도 같으므로 미리 계산해 보내면 어긋나지 않는다.
            # 계정은 위에서 이미 정해 뒀다(없으면 탭 이름으로 만든 것).
            #   실제 등록은 **로그인하는 PC 에서** 한다.
            res = submit_session_job(store, brand, account, "--login",
                                     device["device_id"] if device else "",
                                     ref_tab=ref_tab)
            if res.ok:
                st.session_state["job_id"] = res.job_id
                st.toast("실행 준비를 시작했습니다 — 로그인 창을 확인해 주세요.")
                st.rerun()
            # 실패·확인 불가 안내는 submit_guarded 가 이미 그렸다(여기서 다시 넣지 않는다)

        # 지금 어디까지 왔는지 — 버튼 바로 아래에서 보인다
        watching = session_job(store, account, brand) if account else None
        if watching:
            render_progress(store, watching, "실행 준비 진행 상황")

        st.caption(("· 로그인 세션: 있음 "
                    f"(쿠키 {info['cookies']}개 · {info['saved_at'][:16]})"
                    if logged_in else "· 로그인 세션: 없음")
                   + f"{chr(10)}· 네이버 로그인은 매번 직접 하셔야 합니다.")

        # ── 계정 세션 관리(보조) ─────────────────────────────────
        #   ★평소 발행에는 **아무것도 누를 필요가 없다.** 접어 둔다.
        #   ★여기서 하는 일은 모두 **고른 계정 하나**에만 적용된다.
        if account:
            # ★맨 위 오른쪽 칸을 **지금** 채운다(계정·로그인 상태가 정해진 뒤).
            #   같은 함수를 그대로 쓰므로 로그아웃·보류·재개 동작은 동일하다.
            with ACCOUNT_BOX.container(border=True):
                render_account_tools(store, brand, account, ready_info, device,
                                     logged_in=logged_in, job_state=job_state)

        if not agent_ready:
            st.info("이 컴퓨터의 **Agent 가 연결되면** 실행 버튼이 열립니다 "
                    "(왼쪽에서 설치·연결).")
        elif not ready:
            st.info("**실행 준비**(네이버 로그인)를 끝내면 [실전 실행] 이 열립니다. "
                    "Dry-run 은 로그인 없이도 지금 눌러 볼 수 있습니다.")

        # ★Dry-run 은 시트만 읽고 브라우저를 켜지 않는다 → **네이버 로그인 전에도 가능**.
        #   실전 실행만 로그인 세션까지 요구한다.
        busy = running_job(store, device)

        # ★버튼이 회색이면 왜 그런지 그 자리에서 알려 준다.
        #   예전에는 아무 말 없이 잠겨 있어 "눌러도 안 된다" 로만 보였다.
        blockers = []
        if problems:
            blockers.append("시트에서 걸린 것이 있습니다 — " + " · ".join(problems))
        if not agent_ready:
            blockers.append("이 화면에 PC 가 연결돼 있지 않습니다(왼쪽 [내 PC] 확인)")
        if busy:
            blockers.append(f"이 PC 에서 다른 작업이 도는 중입니다 — {busy}")
        if blockers:
            st.error("**지금은 실행할 수 없습니다**" + chr(10) + chr(10)
                     + chr(10).join(f"- {b}" for b in blockers))
        elif not ready:
            st.info("**[실전 실행]** 은 위쪽 **[실행 준비]**(네이버 로그인)를 끝내야 열립니다."
                    f"{chr(10)}**[Dry-run]** 은 로그인 없이 지금 눌러 보실 수 있습니다.")
        else:
            st.caption("아래 두 버튼 중 하나를 누르면 글쓰기가 시작됩니다. "
                       "**[Dry-run]** 은 글을 올리지 않습니다.")

        b1, b2 = st.columns(2)
        if b1.button("Dry-run (발행 없음)", use_container_width=True,
                     disabled=bool(problems) or not agent_ready or bool(busy),
                     help="실제로 글을 올리지 않습니다. 시트에서 어떤 행이 잡히는지만 "
                          "확인합니다(네이버 로그인 없이도 됩니다)"):
            job = build_job(dry=True)
            res = submit_guarded(
                store, job,
                title=f"[dry][{brand.title}] {FLOWS[flow]['label']} · "
                      f"{media}/{deficiency}",
                target_agent=device["device_id"] if device else "",
                label="Dry-run 작업")
            if res.ok:
                st.session_state["job_id"] = res.job_id
                st.rerun()

        # ★확인 체크박스는 두지 않는다(2026-08-31 사용자 요청).
        #   오발행 방지는 **실행 준비 완료 상태에서만 버튼이 열리는 것**으로 갈음한다.
        if b2.button("실전 실행", type="primary", use_container_width=True,
                     disabled=bool(problems) or not ready or bool(busy)):
            job = build_job(dry=False)
            title = (f"[{brand.title}] {FLOWS[flow]['label']} · "
                     f"{media}/{deficiency}")
            #  ★단일 작업 - 요청한 **전체 건수**를 작업 하나로 넘긴다(2026-12-01).
            #    건수 0(=전부)도 같은 경로다. 10건 배치 분할은 없앴다.
            #  ★중복 등록 방지 - 더블클릭·새로고침으로 두 번 눌려도 멱등성 키가
            #    같아 큐가 **이미 넣은 작업을 돌려준다**(새 작업이 생기지 않는다).
            #    의도한 재실행은 [작업 닫기] 를 누르면 시도 번호가 올라가 새 키가 된다.
            res = submit_guarded(
                store, job, title=title,
                target_agent=device["device_id"] if device else "",
                label="실전 실행 작업",
                client_key=run_client_key(flow, brand, account, device,
                                          prod_mode, date, campaign, count))
            if res.ok:
                st.session_state["job_id"] = res.job_id
                st.session_state.pop(RUN_CHAIN_KEY, None)
                st.rerun()
        # 등록 여부를 확인하지 못한 제출이 있으면 **조회로만** 되찾는다
        render_pending_submit(store)

        # == 발행 진행 - **작업 하나**로 끝까지 ====================
        #   ★2026-12-01 - 10건 배치 분할을 걷어냈다. 화면은 큐를 **조회만** 한다.
        #     그래서 탭을 옮기거나 화면을 닫아도, 브라우저가 죽어도 발행은 계속된다.
        #   ★진행률은 **실제 발행 완료 건수**(`published` 이벤트)로 센다.
        run_chain = [j for j in (st.session_state.get(RUN_CHAIN_KEY) or []) if j]
        run_id = str(st.session_state.get("job_id") or "")
        rec = store.get(run_id) if run_id else None
        if run_id and rec is None:
            # 없는 번호를 붙잡고 있으면 조용히 놓는다(주소에서도 지운다)
            st.session_state.pop("job_id", None)
            drop_job_key()
            run_id = ""
        if rec is None:
            #  ★재접속 복구 - 이 PC 에서 **열려 있는 발행 작업**을 되찾는다.
            #    큐를 조회만 한다(제출·취소하지 않는다).
            rec = open_run_job(store, device)
            if rec:
                run_id = str(rec.get("id") or "")
                st.session_state["job_id"] = run_id

        # 지금 어디까지 왔는지 - 실행 버튼 바로 아래에서 보인다
        if rec:
            render_progress(store, rec, "실행 진행 상황")
            if (rec.get("status") or "") in RUNNING_STATES:
                st.session_state["_auto_refresh"] = True

        st.caption("버튼을 누르면 **큐에 넣기만** 합니다. 실제 실행은 에이전트가 합니다."
                   f"{chr(10)}건수를 넣으면 **그 건수를 한 작업으로 이어서** 발행합니다"
                   "(0=전부 · 최대 200건). 10건씩 나누지 않으므로 **중간 재로그인이 "
                   "없습니다** - 이 화면을 닫거나 다른 탭으로 가셔도 발행은 계속됩니다.")

        if rec:
            st.divider()
            status = str(rec.get("status") or "")
            #  ★Dry-run 작업은 발행하지 않는다 — '미발행' 으로 세면 안 되고,
            #    재실행 버튼이 열리면 **실수로 실제 발행**이 된다(절대 금지).
            is_dry = (bool((rec.get("job") or {}).get("dry_run"))
                      or not bool((rec.get("job") or {}).get("publish")))
            #  ★전체 진행률 - **최초 요청 건수** 기준으로 센다(2026-12-01).
            #    재실행 작업을 보고 있어도 '7/7' 이 아니라 '19/20' 이 메인이다.
            #    원본은 재실행 키(`retry:<원본>:<행>`)로 되찾으므로 새로고침·
            #    재접속으로 화면 상태를 잃어도 그대로 복원된다.
            run_chain = job_chain(store, run_id, run_chain)
            st.session_state[RUN_CHAIN_KEY] = run_chain
            origin = store.get(run_chain[0]) if run_chain else None
            all_total = int((origin or rec).get("total") or 0)
            total_n = int(rec.get("total") or 0)
            pub_n = len(list(rec.get("published") or []))
            is_retry = bool(run_chain) and run_id != run_chain[0]
            #  ★같은 행은 여러 번 재실행해도 **한 번만** 센다
            #    (`collect_results` 가 행 번호로 모은다).
            res = job_results(store, "", run_chain)
            st.markdown(f"#### 발행 진행 - {rec.get('title') or run_id}")
            if all_total:
                st.progress(min(1.0, res["ok"] / max(1, all_total)),
                            text=f"전체 {res['ok']}/{all_total}건 "
                                 f"({res['ok'] / all_total * 100:.1f}%)")
            else:
                st.progress(0.0, text=f"발행 {res['ok']}건 - 대상 건수를 아직 "
                                      f"받지 못했습니다(시트 조회 중입니다)")
            if is_retry:
                st.caption(f"· 지금 보고 있는 **재실행 작업** 진행률: "
                           f"{pub_n}/{total_n}건"
                           + (f" ({pub_n / total_n * 100:.0f}%)"
                              if total_n else "")
                           + f" · 위 진행률은 **최초 요청 {all_total}건** "
                             f"기준입니다(재실행까지 합산).")
            elif len(run_chain) > 1:
                st.caption(f"· 재실행 {len(run_chain) - 1}회분까지 합산한 "
                           f"전체 진행률입니다.")
            if status in RUNNING_STATES:
                st.caption("· 이 화면을 닫거나 다른 탭으로 가셔도 **발행은 계속됩니다** "
                           "- 돌아와서 다시 열면 진행 상태가 그대로 보입니다.")

            #  (res 는 위에서 줄 전체로 계산했다 - 재실행 이전 작업까지 포함)
            if res["items"]:
                #  ★발행 완료와 시트 기록 완료는 **다른 사실**이다 - 따로 보여 준다.
                st.caption(f"· 발행 완료 {res['ok']}건 · 시트 기록 확인 "
                           f"{res.get('sheet_recorded', 0)}건"
                           + (f" · ⚠ 기록 미확인 {res['unrecorded']}건"
                              if res.get("unrecorded") else "")
                           + (f" · ❌ 실패 {res['fail']}건" if res["fail"] else ""))
                if res.get("sheet_fail_rows"):
                    st.warning("시트 기록에 실패한 행이 있습니다 - "
                               f"{', '.join(res['sheet_fail_rows'][:20])}"
                               f"{chr(10)}{chr(10)}**발행은 끝났습니다.** 다시 "
                               f"발행하지 마시고 그 행을 직접 확인해 주세요.")
                elif res.get("unrecorded"):
                    st.warning(f"발행은 됐지만 시트 기록이 확인되지 않은 건이 "
                               f"{res['unrecorded']}건 있습니다 - **다시 발행하지 "
                               f"마시고** 아래 [발행 URL] 과 시트를 맞춰 보세요.")
                with st.expander(f"건별 결과 ({len(res['items'])}건)",
                                 expanded=bool(res["fail"])):
                    st.markdown("  \n".join(
                        (f"✅ 순번 {x['순번']} - 완료" if x["ok"] else
                         f"❌ 순번 {x['순번']} - 실패: {x['사유']}"
                         + (f" ({x.get('구분')} 오류)" if x.get("구분") else ""))
                        + (f"  · {x['행']}행" if x["행"] else "")
                        for x in res["items"][-60:]))
            if res["fails"]:
                st.error(f"실패 {res['fail']}건 - 아래 목록을 확인하세요")
                st.dataframe(
                    [{"순번": x["순번"], "utm_campaign": x["utm_campaign"],
                      "시트 행": x["행"], "실패 단계": x["단계"],
                      "실패 사유": x["사유"], "구분": x.get("구분", ""),
                      "블로그 URL": x["블로그 URL"], "오류": x.get("오류", "")}
                     for x in res["fails"]],
                    use_container_width=True, hide_index=True)

            # -- 남은 행 - **미발행**과 **불확실**을 가른다 ---------
            rs = job_row_state(store, run_id, res, chain=run_chain)
            if rs["uncertain"] and not is_dry:
                st.warning(
                    f"⚠ **발행 여부가 불확실한 행 {len(rs['uncertain'])}개** - "
                    f"{', '.join(str(r) for r in rs['uncertain'][:20])}"
                    f"{chr(10)}{chr(10)}발행을 시작한 기록은 있는데 완료 이벤트가 "
                    f"없습니다(네이버에는 글이 올라가 있을 수 있습니다). "
                    f"**자동으로 다시 발행하지 않습니다** - 블로그를 직접 확인한 "
                    f"뒤에 결정해 주세요.")
            if is_dry and rs["target"]:
                st.caption(f"· Dry-run — 발행하지 않았습니다"
                           f"(대상 {len(rs['target'])}행만 확인했습니다).")
            elif rs["target"] and status not in RUNNING_STATES:
                st.caption(f"· 대상 {len(rs['target'])}행 · 발행 확정 "
                           f"{len(rs['published'])} · 미발행 {len(rs['left'])}"
                           f" · 불확실 {len(rs['uncertain'])}")

            if status in RUNNING_STATES:
                if st.button("발행 중단", use_container_width=True,
                             help="지금 돌고 있는 작업을 중단합니다. 이미 발행된 "
                                  "글과 시트 기록은 그대로 남습니다"):
                    cancel_guarded(store, run_id, "발행")
                    st.rerun()
            else:
                if is_dry:
                    st.info(f"🏁 Dry-run 종료 — 실제 발행은 0건입니다"
                            f"(대상 {len(rs['target'])}행 확인).")
                elif res["fail"] or rs["left"]:
                    st.warning(f"🏁 작업 종료 - 발행 {res['ok']}건"
                               + (f" · 실패 {res['fail']}건" if res["fail"] else "")
                               + (f" · 미발행 {len(rs['left'])}건"
                                  if rs["left"] else "")
                               + (f" · 불확실 {len(rs['uncertain'])}건"
                                  if rs["uncertain"] else ""))
                else:
                    st.success(f"🏁 작업 완료 - 발행 {res['ok']}건")
                cc = st.columns(2)
                left_rows = [] if is_dry else [int(r) for r in rs["left"]]
                if left_rows and flow == "production" and cc[0].button(
                        f"미발행 {len(left_rows)}건만 재실행", type="primary",
                        use_container_width=True,
                        disabled=bool(problems) or not ready or bool(busy),
                        help="발행이 확인된 행과 **불확실한 행은 제외**하고, "
                             "실패·미시도 행만 다시 큐에 넣습니다. 행 번호를 "
                             "콕 집어 넘기므로(--rows) 성공한 건은 다시 "
                             "실행되지 않습니다"):
                    #  ★작업에 **실려 있던 설정**을 그대로 쓴다(화면 입력값이
                    #    그 사이 바뀌었어도 같은 조건으로 이어 간다).
                    retry = dict(rec.get("job") or {})
                    retry["rows"] = ",".join(str(r) for r in left_rows)
                    retry["count"] = len(left_rows)
                    retry["start"] = 1
                    r2 = submit_guarded(
                        store, Job.from_dict(retry),
                        title=f"{rec.get('title') or run_id} · 미발행 "
                              f"{len(left_rows)}건 재실행",
                        target_agent=(rec.get("target_agent")
                                      or (device["device_id"] if device else "")),
                        label="미발행 재실행 작업",
                        client_key=retry_client_key(run_id, left_rows))
                    if r2.ok:
                        #  run_chain 에는 지금 작업이 이미 들어 있다
                        #  (새 작업은 다음 렌더에서 키로 이어 붙는다).
                        st.session_state[RUN_CHAIN_KEY] = run_chain
                        st.session_state["job_id"] = r2.job_id
                        st.rerun()
                if cc[1].button("작업 닫기", use_container_width=True,
                                help="이 결과 패널을 닫습니다(작업·발행 기록은 "
                                     "그대로 남습니다). 닫으면 같은 조건으로 "
                                     "다시 실행할 수 있습니다"):
                    st.session_state.pop("job_id", None)
                    st.session_state.pop(RUN_CHAIN_KEY, None)
                    bump_run_attempt()
                    drop_job_key()
                    st.rerun()

        # -- 남아 있는 옛 배치 계획 수습 --------------------------
        #   ★단일 작업으로 바꾼 뒤에는 계획을 **새로 만들지 않는다**. 전환 시점에
        #     열려 있던 계획만 보이게 두고 사람이 닫게 한다 - 조용히 사라지면
        #     "어디까지 발행됐는지" 를 알 수 없다.
        legacy = batch_plan.get(st.session_state.get("plan_id") or "")
        if legacy is None:
            _open = [q for q in batch_plan.list_plans(8) if batch_plan.is_open(q)]
            legacy = _open[0] if _open else None
        if legacy is not None:
            st.divider()
            st.warning(f"옛 **10건 배치 계획**이 남아 있습니다 - "
                       f"{batch_plan.summary(legacy)}"
                       f"{chr(10)}{chr(10)}이제는 요청한 건수를 **한 작업으로** "
                       f"발행합니다. 아래에서 이 계획을 닫고 다시 실행해 주세요 "
                       f"(**이미 발행된 글과 시트 기록은 그대로 남습니다**).")
            _lres = plan_results(store, legacy)
            st.caption(f"· 이 계획으로 발행된 건: {_lres['ok']}건"
                       + (f" · 실패 {_lres['fail']}건" if _lres["fail"] else ""))
            if _lres["failed_rows"]:
                st.caption(f"· 실패한 시트 행: "
                           f"{', '.join(_lres['failed_rows'][:20])}")
            if st.button("옛 배치 계획 닫기", use_container_width=True):
                _cur = batch_plan.current(legacy) or {}
                for _k in ("run_job", "login_job"):
                    if _cur.get(_k):
                        cancel_guarded(store, _cur[_k], "배치")
                batch_plan.cancel(legacy)
                st.session_state.pop("plan_id", None)
                st.rerun()
        #  ★계획 자동 진행(watch_plan) 경로는 쓰지 않는다 - 요청하지 않는다.
        st.session_state[WATCH_PLAN_KEY] = 0

# ── 오른쪽: 최근 실행 기록 ────────────────────────────────────────
with right:
    st.subheader("최근 실행 기록")
    #  ★위에서 이미 한 번 조회했다(배너와 공유) — 다시 부르지 않는다.
    if JOBS_ERR:
        st.error(f"작업 목록을 읽지 못했습니다 — `{JOBS_ERR}`")
    elif not jobs:
        st.caption("아직 실행한 작업이 없습니다.")
    else:
        st.dataframe([job_summary(r) for r in jobs], use_container_width=True,
                     hide_index=True, height=340)
        pick = {f"{BADGE.get(r.get('status'), '')} {r.get('title')}  "
                f"[{r['id'][9:15]}]": r["id"] for r in jobs}
        chosen = st.selectbox("자세히 볼 작업", list(pick), key="pick_job")
        if st.button("이 작업 열기", use_container_width=True):
            st.session_state["job_id"] = pick[chosen]
            st.rerun()

# ══════════════════════════════════════════════════════════════════
# 아래 — 진행 상황 / 단계 / 로그 / 발행 URL
# ══════════════════════════════════════════════════════════════════
st.divider()
job_id = st.session_state.get("job_id")
rec = store.get(job_id) if job_id else None

if rec is None:
    st.info("작업을 실행하면 여기에 진행 상황과 발행 URL 이 나옵니다.")
else:
    status = rec.get("status")
    head = st.columns([3, 1, 1, 1, 1])
    head[0].markdown(f"### {BADGE.get(status, status)} — {rec.get('title')}")
    total = int(rec.get("total") or 0)
    made = int(rec.get("made") or 0)
    published = list(rec.get("published") or [])
    head[1].metric("전체", total or "—")
    head[2].metric("작성", made)
    head[3].metric("발행", len(published))
    if status in RUNNING_STATES:
        #  ★권한 — 이 화면에서 고른 PC 의 작업만 끊는다(다른 PC 작업은 잠근다).
        _mine = ((rec.get("target_agent") or "").strip()
                 and (rec.get("target_agent") or "").strip()
                 == ((device or {}).get("device_id") or "").strip())
        _asked = bool(rec.get("cancel_requested"))
        if head[4].button("중단", type="secondary", use_container_width=True,
                          disabled=not _mine or _asked):
            res = cancel_job(store, rec["id"])
            if res == CANCEL_DONE:
                st.toast("중단했습니다(시작 전).")
            elif res == CANCEL_ASKED:
                st.toast("중단을 요청했습니다 — 정리 중입니다.")
            if res != CANCEL_FAIL:
                time.sleep(1.0)
                st.rerun()
        if _asked:
            head[4].caption("요청 보냄 · 정리 중")
        elif not _mine:
            head[4].caption("다른 PC 작업")
    else:
        head[4].caption(f"코드 {rec.get('exit_code')}")

    st.caption(f"브랜드 {brand_name(rec.get('brand')) or '(없음)'} · "
               f"계정 {(rec.get('job') or {}).get('account') or '(기본)'} · "
               f"에이전트 {rec.get('agent') or '—'} · {rec.get('created_at', '')[:19]}")

    if total:
        st.progress(min(1.0, (made + len(published)) / max(1, total * 2)),
                    text=f"작성 {made}/{total} · 발행 {len(published)}/{total}")
    elif status == queue_store.RUNNING:
        st.progress(0.0, text="시작하는 중…")

    if rec.get("error"):
        st.error(rec["error"])
    if status == queue_store.PENDING and not alive:
        st.warning("대기 중입니다 — 에이전트가 떠 있지 않으면 실행되지 않습니다"
                   "(왼쪽에서 시작하세요).")

    events, _ = store.read_events(rec["id"])
    tab_step, tab_log, tab_url, tab_ev = st.tabs(
        ["진행 단계", "진행 로그", f"발행 URL ({len(published)})", "원본 이벤트"])
    with tab_step:
        render_steps(events)
    with tab_log:
        text, _ = store.read_log(rec["id"])
        st.code(text[-12000:] or "(아직 출력이 없습니다)", language="log")
    with tab_url:
        if published:
            st.code(chr(10).join(published), language="text")
            for url in published:
                st.markdown(f"- [{url}]({url})")
        else:
            st.caption("아직 발행된 URL 이 없습니다.")
    with tab_ev:
        st.json(events[-40:] if events else [], expanded=False)

    auto = st.checkbox("자동 새로고침 (실행 중일 때)", value=True, key="auto_refresh")
    if auto and status in RUNNING_STATES:
        time.sleep(1.5)
        st.rerun()


# ══════════════════════════════════════════════════════════════════
# 작업이 도는 동안 — 스스로 새로고침
#   ★사람이 PC 에서 로그인을 마치거나 글이 올라가는 순간을 화면은 알 수 없다.
#     그래서 도는 동안만 몇 초마다 다시 그려, 끝나면 저절로 결과가 보이게 한다.
#   ★반드시 **맨 끝에서 한 번만** 건다. 화면을 그리는 도중에 걸면 방금 그린
#     것과 부딪혀 빨간 오류(removeChild)가 난다.
# ══════════════════════════════════════════════════════════════════
#   ★B1(2026-11-05) — 두 경로를 **구분**한다.
#       `_auto_refresh`         = 발행 작업 감시가 요청(기존 그대로, **예산 없음**)
#       `_watch_login`(렌더번호) = 로그인 작업 감시가 요청(예산이 남을 때만)
#     발행 쪽이 요청했으면 **무조건** 갱신한다 — 로그인 예산과 무관하다.
#     그래서 발행이 도는 동안은 예전과 100% 같게 동작한다.
#       `_watch_plan`(렌더번호)   = 계획 자동 진행이 요청(예산이 남을 때만)
if st.session_state.get("_auto_refresh") or watch_login_wanted() \
        or watch_plan_wanted():
    time.sleep(2.0)
    st.rerun()
