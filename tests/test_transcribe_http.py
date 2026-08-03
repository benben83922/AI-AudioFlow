"""轉譯 HTTP 層：413 不重試、錯誤訊息人話化、逾時依音檔長度動態放寬。

背景（實機災情）：44.1 kHz 立體聲錄音約 176 kB/s，超過 101 分鐘就撞到 whisper server
預設的 1 GiB 上傳上限被回 413；舊碼對任何 exception 一律重試 3 次，把 GB 級檔案重傳
兩遍後才吐出 httpx 的英文原文，使用者完全無從得知該怎麼辦。
"""
import wave

import httpx
import pytest

from src import worker_main


def make_wav(path, seconds: float):
    """種一個「檔頭長度正確、資料極小」的 wav（只有 _audio_seconds 讀檔頭會用到）。"""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(100)                     # 低取樣率：一小時音檔也只有 360 KB
        w.writeframes(b"\x00" * int(100 * seconds))
    return path


def make_cfg(tmp_path, **overrides):
    kwargs = dict(
        watch_dir=tmp_path, outbox_dir=tmp_path, done_dir=None,
        whisper_url="http://localhost:9000", whisper_api_key=None,
        model="whisper-1", language="zh", response_format="text",
        poll_interval=5.0, stable_seconds=0.0, request_timeout=1800.0,
        max_retries=3, lock_port=47654,
    )
    kwargs.update(overrides)
    return worker_main.Config(**kwargs)


@pytest.fixture
def no_sleep(monkeypatch):
    """把重試的指數退避拿掉，測試不用真的等 2+4 秒。"""
    monkeypatch.setattr(worker_main.time, "sleep", lambda *_: None)


def fake_post(status: int, calls: list, body=None):
    """假的 httpx.Client.post：記錄呼叫次數並回傳指定狀態的真 Response。"""
    def _post(self, url, **kw):
        calls.append(url)
        return httpx.Response(
            status, json=body if body is not None else {"detail": "boom"},
            request=httpx.Request("POST", url),
        )
    return _post


# ── 修正 4：永久性錯誤不重試 ──

def test_413_fails_immediately_without_retry(tmp_path, monkeypatch, no_sleep):
    """413 是永久性錯誤：只該送一次，不該把大檔再傳兩遍。"""
    audio = make_wav(tmp_path / "長會議.wav", 60)
    calls = []
    monkeypatch.setattr(httpx.Client, "post", fake_post(413, calls, {
        "detail": "Uploaded audio is too large. Maximum allowed size is 1024 MB."}))

    with pytest.raises(RuntimeError) as ei:
        worker_main.transcribe(make_cfg(tmp_path), audio)

    assert len(calls) == 1
    assert "重試" not in str(ei.value)


def test_413_message_is_actionable(tmp_path, monkeypatch, no_sleep):
    """訊息要說「檔案多大、上限多少、怎麼辦」，而不是 httpx 的英文原文。"""
    audio = make_wav(tmp_path / "長會議.wav", 60)
    monkeypatch.setattr(httpx.Client, "post", fake_post(413, [], {
        "detail": "Uploaded audio is too large. Maximum allowed size is 1024 MB."}))

    with pytest.raises(RuntimeError) as ei:
        worker_main.transcribe(make_cfg(tmp_path), audio)

    msg = str(ei.value)
    assert "超過轉譯服務的單檔上限" in msg
    assert "WHISPER_MAX_UPLOAD_MB" in msg      # 告訴使用者/維運怎麼解
    assert "分段" in msg                        # 不改設定也能繞過的辦法
    assert "Client error" not in msg


def test_415_fails_immediately(tmp_path, monkeypatch, no_sleep):
    """格式不支援同樣是永久性錯誤。"""
    audio = make_wav(tmp_path / "怪格式.wav", 5)
    calls = []
    monkeypatch.setattr(httpx.Client, "post", fake_post(415, calls))

    with pytest.raises(RuntimeError):
        worker_main.transcribe(make_cfg(tmp_path), audio)
    assert len(calls) == 1


def test_500_still_retries(tmp_path, monkeypatch, no_sleep):
    """5xx 是暫時性錯誤：仍要用完重試次數。"""
    audio = make_wav(tmp_path / "會議.wav", 5)
    calls = []
    monkeypatch.setattr(httpx.Client, "post", fake_post(500, calls))

    with pytest.raises(RuntimeError) as ei:
        worker_main.transcribe(make_cfg(tmp_path, max_retries=3), audio)

    assert len(calls) == 3
    assert "重試 3 次仍失敗" in str(ei.value)


def test_429_still_retries(tmp_path, monkeypatch, no_sleep):
    """429（限流）雖是 4xx，但重試會好，屬例外。"""
    audio = make_wav(tmp_path / "會議.wav", 5)
    calls = []
    monkeypatch.setattr(httpx.Client, "post", fake_post(429, calls))

    with pytest.raises(RuntimeError):
        worker_main.transcribe(make_cfg(tmp_path, max_retries=2), audio)
    assert len(calls) == 2


# ── 修正 B：逾時依音檔長度動態放寬 ──

def test_timeout_scales_with_audio_length(tmp_path):
    """101 分鐘音檔（舊上限的臨界值）算出的 read 逾時要遠大於固定的 1800s。"""
    audio = make_wav(tmp_path / "101分鐘.wav", 101 * 60)
    t = worker_main._request_timeout(make_cfg(tmp_path, request_timeout=1800.0), audio)

    assert t.read == pytest.approx(300 + 101 * 60 * 1.5)
    assert t.read > 1800                       # 這正是舊設定會 timeout 的那段


def test_timeout_keeps_configured_value_as_floor(tmp_path):
    """短檔不該被縮到比 STT_REQUEST_TIMEOUT 還小。"""
    audio = make_wav(tmp_path / "短.wav", 30)
    t = worker_main._request_timeout(make_cfg(tmp_path, request_timeout=1800.0), audio)
    assert t.read == 1800


def test_timeout_falls_back_when_duration_unknown(tmp_path):
    """非 wav 讀不到長度 → 沿用設定值，不能變成 None 或 0。"""
    audio = tmp_path / "會議.m4a"
    audio.write_bytes(b"not a wav")
    t = worker_main._request_timeout(make_cfg(tmp_path, request_timeout=1800.0), audio)
    assert t.read == 1800


def test_only_read_timeout_is_widened(tmp_path):
    """connect/write/pool 是每次 socket 操作的上限，不該隨音檔長度膨脹。"""
    audio = make_wav(tmp_path / "三小時.wav", 3 * 3600)
    t = worker_main._request_timeout(make_cfg(tmp_path), audio)

    assert t.read > 10_000
    assert t.connect == 10.0
    assert t.write == 600.0
    assert t.pool == 10.0
