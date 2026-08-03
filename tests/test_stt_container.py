"""whisper 容器建立參數：上傳上限 + 參數變更時自動重建。

背景（實機災情）：docker 的 -e 只在容器「建立」時生效，而 ensure_stt_container 見容器
在跑就直接 return，所以光改 _stt_run_args() 完全不會生效——既有容器會永遠抱著舊參數
（同 llm-service 換 token 那次）。這裡把「參數版本戳不符就砍掉重建」釘住。
"""
import subprocess

import pytest

from src.bridge import _docker


def fake_run_docker(script: dict, calls: list):
    """依 docker 子命令回傳預設好的結果，並記錄所有呼叫。"""
    def _run(args, timeout=20):
        calls.append(args)
        sub = args[0]
        out = script.get(sub, "")
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")
    return _run


@pytest.fixture
def docker_ok(bridge, monkeypatch):
    monkeypatch.setattr(bridge, "_docker_state", lambda: ("ok", ""))
    return bridge


def cmds(calls):
    return [c[0] for c in calls]


# ── 修正 2：上傳上限進到建立參數 ──

def test_run_args_lift_upload_limit(bridge):
    """server 預設 1024 MB，錄音 101 分鐘就會 413 → 必須顯式設成不限。"""
    args = bridge._stt_run_args()
    assert "WHISPER_MAX_UPLOAD_MB=0" in args


def test_run_args_carry_spec_label(bridge):
    """沒有版本戳，之後再改參數又會無聲無息不生效。"""
    args = bridge._stt_run_args()
    assert f"{_docker.STT_SPEC_LABEL}={_docker.STT_SPEC_VERSION}" in args


# ── 參數變更 → 重建 ──

def test_recreates_running_container_with_stale_spec(docker_ok, monkeypatch):
    """舊容器（沒有 label）即使正在跑，也要砍掉重建才吃得到新的上傳上限。"""
    calls = []
    monkeypatch.setattr(_docker, "_run_docker", fake_run_docker(
        {"ps": "running", "inspect": ""}, calls))       # inspect 空 = 舊容器無 label

    docker_ok.ensure_stt_container()

    assert "rm" in cmds(calls)
    assert "run" in cmds(calls)
    rm_call = next(c for c in calls if c[0] == "rm")
    assert "-f" in rm_call and _docker.STT_CONTAINER in rm_call


def test_keeps_running_container_with_current_spec(docker_ok, monkeypatch):
    """版本戳相符就別亂動——重建會中斷正在進行的轉譯。"""
    calls = []
    monkeypatch.setattr(_docker, "_run_docker", fake_run_docker(
        {"ps": "running", "inspect": _docker.STT_SPEC_VERSION}, calls))

    docker_ok.ensure_stt_container()

    assert "rm" not in cmds(calls)
    assert "run" not in cmds(calls)


def test_recreates_stopped_container_with_stale_spec(docker_ok, monkeypatch):
    """停著的舊容器不能只 start（start 不會套用新 env），同樣要重建。"""
    calls = []
    monkeypatch.setattr(_docker, "_run_docker", fake_run_docker(
        {"ps": "exited", "inspect": "1"}, calls))

    docker_ok.ensure_stt_container()

    assert "rm" in cmds(calls)
    assert "run" in cmds(calls)
    assert "start" not in cmds(calls)


def test_starts_stopped_container_with_current_spec(docker_ok, monkeypatch):
    """版本戳相符的停止容器：直接 start，不要多花時間重建。"""
    calls = []
    monkeypatch.setattr(_docker, "_run_docker", fake_run_docker(
        {"ps": "exited", "inspect": _docker.STT_SPEC_VERSION}, calls))

    docker_ok.ensure_stt_container()

    assert "start" in cmds(calls)
    assert "rm" not in cmds(calls)


def test_absent_container_is_created_without_inspect(docker_ok, monkeypatch):
    """容器不存在時不該去 inspect（會失敗），直接建立。"""
    calls = []
    monkeypatch.setattr(_docker, "_run_docker", fake_run_docker(
        {"ps": "", "inspect": ""}, calls))

    docker_ok.ensure_stt_container()

    assert "inspect" not in cmds(calls)
    assert "run" in cmds(calls)


def test_recreate_failure_surfaces_manual_fix(docker_ok, monkeypatch):
    """rm 失敗要留下可行動訊息，而不是默默用著舊容器繼續 413。"""
    calls = []

    def _run(args, timeout=20):
        calls.append(args)
        rc = 1 if args[0] == "rm" else 0
        out = {"ps": "running", "inspect": ""}.get(args[0], "")
        return subprocess.CompletedProcess(args, rc, stdout=out, stderr="permission denied")

    monkeypatch.setattr(_docker, "_run_docker", _run)
    docker_ok.ensure_stt_container()

    assert "run" not in cmds(calls)             # 沒砍成功就不該再建一個同名容器
    assert docker_ok._stt_status == "error"
    assert "docker rm -f" in docker_ok._stt_message
