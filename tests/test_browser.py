"""ChromeSession 상태 검사. 실제 Chrome 없이 로컬 상태만 다룬다."""

from __future__ import annotations

import subprocess

import pytest

from ftd.adapter import BrowserGoneError
from ftd.browser import ChromeSession


def _session(tmp_path) -> ChromeSession:
    return ChromeSession(profile_dir=tmp_path / "profile", start_url="about:blank")


def test_unstarted_session_is_not_gone(tmp_path):
    assert _session(tmp_path).gone_reason() is None


def test_exited_chrome_process_is_gone_and_is_not_restarted(tmp_path):
    session = _session(tmp_path)
    session._process = subprocess.Popen(["true"])
    session._process.wait()

    assert session.gone_reason() == "Chrome 프로세스가 종료됐다(rc=0)"
    # 같은 세션으로 Chrome·드라이버를 다시 띄우지 않는다.
    with pytest.raises(BrowserGoneError, match="Chrome 프로세스가 종료됐다"):
        session.start()
    assert session._playwright is None


def test_chrome_output_goes_to_log_next_to_profiles(tmp_path):
    session = _session(tmp_path)
    assert session.chrome_log == tmp_path / "logs" / "chrome-profile.log"
    assert session._chrome_log_tail() == ""
