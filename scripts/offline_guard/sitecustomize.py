r"""오프라인 회귀 테스트용 **바깥 네트워크 차단막**.

이 폴더를 `PYTHONPATH` 맨 앞에 두면 파이썬이 시작할 때 `site` 가 이 파일을
자동으로 불러온다(`scripts/run_offline_tests.py` 가 그렇게 띄운다).

차단 범위 — **루프백(127.0.0.1 · ::1 · localhost) 밖으로 나가는 연결 전부**.
  · 운영 Supabase · 네이버 · 구글 시트 · 그 어떤 외부 호스트도 열리지 않는다.
  · 로컬 소켓(멀티프로세싱 등)은 막지 않는다 — 테스트가 헛되게 깨지지 않도록.

★왜 필요한가 — 2026-12-01 회귀 테스트를 일괄 실행하다 `test_revoke_e.py`·
  `test_gauth_envs.py` 가 **운영 서버로 HTTP 요청을 보냈다**. 목록에서 빼는 것만으로는
  다음에 또 새 테스트가 들어오면 같은 일이 생긴다. 그래서 '목록'이 아니라
  **런타임**에서 막는다.
★차단되면 조용히 통과시키지 않고 `OfflineBlocked` 예외로 **시끄럽게** 실패한다.
"""
from __future__ import annotations

import socket

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "", "0.0.0.0"}


class OfflineBlocked(RuntimeError):
    """오프라인 테스트에서 바깥으로 나가려 했다 — 테스트가 잘못된 것이다."""


def _host_of(address) -> str:
    if isinstance(address, (tuple, list)) and address:
        return str(address[0])
    return str(address)


def _guard(name, original):
    def wrapper(self, address, *a, **kw):
        host = _host_of(address)
        if host not in _LOOPBACK and not host.startswith("127."):
            raise OfflineBlocked(
                f"오프라인 테스트에서 외부 연결을 막았습니다 — {name}({host}). "
                f"외부 호출이 필요한 테스트는 scripts/run_offline_tests.py 의 "
                f"ONLINE 목록에 넣고 사람이 따로 실행하세요.")
        return original(self, address, *a, **kw)

    return wrapper


socket.socket.connect = _guard("connect", socket.socket.connect)      # type: ignore[method-assign]
socket.socket.connect_ex = _guard("connect_ex", socket.socket.connect_ex)  # type: ignore[method-assign]

_create_connection = socket.create_connection


def create_connection(address, *a, **kw):                      # noqa: D103
    host = _host_of(address)
    if host not in _LOOPBACK and not host.startswith("127."):
        raise OfflineBlocked(
            f"오프라인 테스트에서 외부 연결을 막았습니다 — "
            f"create_connection({host}).")
    return _create_connection(address, *a, **kw)


socket.create_connection = create_connection                   # type: ignore[assignment]
