#!/usr/bin/env python3
"""STT worker — 輪詢錄音資料夾，送 whisper 容器轉譯，逐字稿原子化寫出。

此模組是 worker 的「唯一真相」。兩種啟動方式都走這支：
    - 打包後：主 exe 以 `app.exe --worker` 重新拉起自己（內嵌 worker 模式）。
    - 原始碼：`python -m src.main --worker`（或 stt-worker/worker.py 薄殼）。

與錄音端的交接約定：
    - 只處理已完整落地的檔（錄音端用 temp → os.replace 原子改名）。
    - 略過點開頭檔與 .part 暫存檔，只收 recording_*.wav 等完成檔。
逐字稿輸出同樣採原子化寫入（temp → os.replace），供 openclaw 後續消費。

設定全走環境變數（由 app 啟動時帶入；見 stt-worker/.env.example）。
"""

from __future__ import annotations

import os
import sys
import time
import json
import wave
import signal
import logging
from dataclasses import dataclass
from pathlib import Path

import httpx

try:
    from src import stt_lock                 # 原始碼模式
except ImportError:
    import stt_lock                          # 打包後為頂層模組

_log_file = os.environ.get("STT_LOG_FILE")
logging.basicConfig(
    level=os.environ.get("STT_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] stt-worker: %(message)s",
    # force：worker 由 `python -m src.main --worker` 啟動，src/main.py 在模組載入時已先
    # basicConfig 給 root 裝了 StreamHandler，使這裡的 filename 變 no-op。force=True 強制
    # 移除既有 handler 改裝 FileHandler，logs 才會真正寫進 STT_LOG_FILE。
    force=True,
    **({"filename": _log_file} if _log_file else {}),
)
logger = logging.getLogger("stt-worker")

AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".flac", ".ogg"}

# 值得重試的 HTTP 狀態：5xx（服務端暫時性）加上這兩個。其餘 4xx 是永久性錯誤
# （413 檔案太大 / 415 格式不支援 / 400 參數錯），重試只是把同一個大檔再傳一遍，
# 花好幾分鐘後得到一模一樣的失敗。
RETRYABLE_STATUS = {408, 429}

# 轉譯耗時 ÷ 音檔長度的實機比率：large-v3-turbo / CPU int8 / 16 threads / beam=5
# 量到約 0.36（386 秒音檔 → 139 秒）。真實會議（中文、多人、雜訊、語音重疊）比
# 乾淨單人語音慢，取 1.5 當上限係數，留約 4 倍餘裕。
TIMEOUT_FACTOR = 1.5
TIMEOUT_BASE = 300.0            # 與音檔長度無關的固定開銷（上傳、模型載入、排隊）


@dataclass(frozen=True)
class Config:
    watch_dir: Path
    outbox_dir: Path
    done_dir: Path | None          # 若設定，處理後把來源檔移到這裡（封存）
    whisper_url: str               # 例：http://localhost:9000
    whisper_api_key: str | None
    model: str                     # OpenAI 相容欄位，多數 server 會忽略（模型由容器 env 決定）
    language: str | None           # 例：zh；None = 讓 server 自動偵測
    response_format: str           # text | json | verbose_json | srt | vtt
    poll_interval: float           # 輪詢秒數
    stable_seconds: float          # 檔案大小需連續穩定的秒數（完整性雙保險）
    request_timeout: float         # 單檔 HTTP 逾時（長錄音要夠大）
    max_retries: int
    lock_port: int                 # 單例互斥用的 localhost port
    # ── 後端選擇與 native（無 Docker）模式參數 ──
    backend: str = "docker"        # docker（HTTP→whisper 容器）| native（本機 faster-whisper）
    results_dir: Path | None = None        # native：會議紀錄 .md 輸出（docker 模式由 openclaw 負責）
    whisper_model: str = "large-v3-turbo"  # native faster-whisper 模型
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    download_root: str | None = None       # native 模型快取 / 隨包附帶目錄
    claude_model: str = "opus"             # native 整理用 claude -p 模型
    claude_token: str = ""
    claude_timeout: float = 600.0
    summary_prompt: str = ""               # 自訂會議紀錄 prompt（空＝預設）
    # 自動 vs 手動：False＝每檔需「轉逐字稿」請求標記才轉譯，整理一律留給 app（按鈕）
    auto: bool = True

    @staticmethod
    def from_env() -> "Config":
        outbox = Path(os.environ.get("STT_OUTBOX_DIR", "~/stt-outbox")).expanduser()
        done_raw = os.environ.get("STT_DONE_DIR", "").strip()
        backend = os.environ.get("STT_BACKEND", "docker").strip().lower()
        results_raw = os.environ.get("STT_RESULTS_DIR", "").strip()
        download_root = os.environ.get("WHISPER_DOWNLOAD_ROOT", "").strip()
        return Config(
            watch_dir=Path(os.environ.get("STT_WATCH_DIR", "/mnt/d/record")).expanduser(),
            outbox_dir=outbox,
            done_dir=Path(done_raw).expanduser() if done_raw else None,
            whisper_url=os.environ.get("WHISPER_URL", "http://localhost:9000").rstrip("/"),
            whisper_api_key=os.environ.get("WHISPER_API_KEY") or None,
            model=os.environ.get("STT_MODEL", "whisper-1"),
            language=os.environ.get("STT_LANGUAGE") or None,
            response_format=os.environ.get("STT_RESPONSE_FORMAT", "text"),
            poll_interval=float(os.environ.get("STT_POLL_INTERVAL", "5")),
            stable_seconds=float(os.environ.get("STT_STABLE_SECONDS", "2")),
            request_timeout=float(os.environ.get("STT_REQUEST_TIMEOUT", "600")),
            max_retries=int(os.environ.get("STT_MAX_RETRIES", "3")),
            lock_port=int(os.environ.get("STT_LOCK_PORT", "47654")),
            backend=backend if backend in ("docker", "native") else "docker",
            results_dir=Path(results_raw).expanduser() if results_raw else None,
            whisper_model=os.environ.get("WHISPER_MODEL", "large-v3-turbo"),
            whisper_device=os.environ.get("WHISPER_DEVICE", "cpu"),
            whisper_compute_type=os.environ.get("WHISPER_COMPUTE_TYPE", "int8"),
            download_root=download_root or None,
            claude_model=os.environ.get("CLAUDE_MODEL", "opus"),
            claude_token=os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", ""),
            claude_timeout=float(os.environ.get("CLAUDE_TIMEOUT", "600")),
            summary_prompt=os.environ.get("SUMMARY_PROMPT", ""),
            auto=os.environ.get("STT_AUTO", "1").strip().lower() not in ("0", "false", "no"),
        )


# ── 完成標記 / 過濾 ──

def _output_ext(cfg: Config) -> str:
    return {"json": ".json", "verbose_json": ".json", "srt": ".srt", "vtt": ".vtt"}.get(
        cfg.response_format, ".txt"
    )


def _transcript_path(cfg: Config, audio: Path) -> Path:
    return cfg.outbox_dir / (audio.stem + _output_ext(cfg))


def is_candidate(path: Path) -> bool:
    """是否為要處理的音檔（略過暫存 / 隱藏 / 非音訊）。"""
    name = path.name
    if name.startswith("."):            # 隱藏 / .recording_xxx.wav.part
        return False
    if path.suffix.lower() == ".part":
        return False
    if path.suffix.lower() not in AUDIO_EXTS:
        return False
    return path.is_file()


def already_done(cfg: Config, audio: Path) -> bool:
    """冪等：逐字稿已存在就跳過（重啟不重跑）。"""
    return _transcript_path(cfg, audio).exists()


def is_stable(path: Path, stable_seconds: float) -> bool:
    """完整性雙保險：檔案大小在 stable_seconds 內未變動才視為寫完。

    錄音端已用原子改名，理論上看到的就是完整檔；此檢查防止其他來源
    （手動複製等）放進半截檔。
    """
    try:
        size1 = path.stat().st_size
    except FileNotFoundError:
        return False
    if size1 == 0:
        return False
    time.sleep(min(stable_seconds, 2.0))
    try:
        return path.stat().st_size == size1
    except FileNotFoundError:
        return False


# ── 轉譯 ──

def _file_mb(audio: Path) -> float:
    try:
        return audio.stat().st_size / (1024 * 1024)
    except OSError:
        return 0.0


def _http_error_message(e: httpx.HTTPStatusError, audio: Path) -> str:
    """把 httpx 的英文原文換成使用者看得懂、能行動的說明。

    這段字會被 write_transcribe_error 寫進失敗標記、直接顯示在前端「轉譯失敗詳情」，
    所以要講「發生什麼」與「怎麼辦」，而不是丟 `Client error '413 ...' for url`。
    """
    status = e.response.status_code
    try:
        body = e.response.json()
        detail = body.get("detail", "") if isinstance(body, dict) else ""
    except Exception:
        detail = (e.response.text or "").strip()[:200]

    if status == 413:
        return (
            f"錄音檔 {_file_mb(audio):.0f} MB 超過轉譯服務的單檔上限"
            + (f"（服務端說明：{detail}）" if detail else "")
            + "。請把 whisper 容器的 WHISPER_MAX_UPLOAD_MB 調大或設 0（不限）後重建容器，"
              "或改用錄音頁的「分段」把長會議切成多段。"
        )
    if status == 415:
        return f"轉譯服務不支援這個音檔格式（{audio.suffix or '無副檔名'}）。{detail}"
    if status in (401, 403):
        return f"轉譯服務拒絕存取（HTTP {status}）：請確認 WHISPER_API_KEY 設定。{detail}"
    return f"轉譯服務回應 HTTP {status}：{detail or e}"


def _request_timeout(cfg: Config, audio: Path) -> httpx.Timeout:
    """依音檔長度算出這一檔的 HTTP 逾時。

    只有 read 需要隨音檔放寬：非串流模式下伺服器在整段推論跑完前不吐任何 byte，
    所以「整段推論」必須塞進單一個 read 窗口。connect/write 是每次 socket 操作的
    上限而非總預算，固定值就夠（GB 級檔案走 localhost 上傳只需數秒到數十秒）。

    STT_REQUEST_TIMEOUT 從此是「下限」：短檔仍用它，長檔自動放寬，避免「固定值總有
    一天不夠」與「伺服器卡死就傻等幾小時」兩邊都踩。讀不到長度（非 wav）則沿用設定值。
    """
    seconds = _audio_seconds(audio)
    read = cfg.request_timeout
    if seconds:
        read = max(read, TIMEOUT_BASE + seconds * TIMEOUT_FACTOR)
    return httpx.Timeout(read, connect=10.0, write=600.0, pool=10.0)


def transcribe(cfg: Config, audio: Path) -> str:
    """POST 音檔到 whisper 的 OpenAI 相容端點，回傳逐字稿文字內容。"""
    url = f"{cfg.whisper_url}/v1/audio/transcriptions"
    headers = {}
    if cfg.whisper_api_key:
        headers["Authorization"] = f"Bearer {cfg.whisper_api_key}"

    data = {"model": cfg.model, "response_format": cfg.response_format}
    if cfg.language:
        data["language"] = cfg.language

    timeout = _request_timeout(cfg, audio)
    logger.info("送轉譯：%s（%.0f MB，read 逾時 %.0fs）",
                audio.name, _file_mb(audio), timeout.read)

    last_err: Exception | None = None
    for attempt in range(1, cfg.max_retries + 1):
        try:
            with open(audio, "rb") as f:
                files = {"file": (audio.name, f, "application/octet-stream")}
                with httpx.Client(timeout=timeout) as client:
                    resp = client.post(url, headers=headers, data=data, files=files)
            resp.raise_for_status()
            # text/srt/vtt 直接回字串；json 系列回 JSON，取 text 欄位但保留原文
            if cfg.response_format in ("json", "verbose_json"):
                return resp.text
            return resp.text
        except httpx.HTTPStatusError as e:
            msg = _http_error_message(e, audio)
            status = e.response.status_code
            if status < 500 and status not in RETRYABLE_STATUS:
                # 永久性錯誤：立刻放棄，別把 GB 級檔案再傳兩遍拖幾分鐘
                logger.error("轉譯失敗（HTTP %d，不重試）：%s", status, msg)
                raise RuntimeError(msg) from e
            last_err = RuntimeError(msg)
        except Exception as e:
            last_err = e

        if attempt < cfg.max_retries:
            wait = min(2 ** attempt, 30)
            logger.warning("轉譯失敗（第 %d/%d 次）：%s — %ds 後重試",
                           attempt, cfg.max_retries, last_err, wait)
            time.sleep(wait)
        else:
            logger.warning("轉譯失敗（第 %d/%d 次）：%s",
                           attempt, cfg.max_retries, last_err)
    raise RuntimeError(f"轉譯重試 {cfg.max_retries} 次仍失敗：{last_err}")


def _transcribe_native(cfg: Config, audio: Path) -> str:
    """native 模式：本機 faster-whisper in-process 轉譯（不需 Docker / HTTP）。"""
    try:
        from src import stt_engine
    except ImportError:
        import stt_engine                       # 打包入口為頂層模組時
    return stt_engine.transcribe(
        audio, model=cfg.whisper_model, device=cfg.whisper_device,
        compute_type=cfg.whisper_compute_type, language=cfg.language,
        download_root=cfg.download_root,
    )


def write_transcript(cfg: Config, audio: Path, content: str) -> Path:
    """原子化寫入逐字稿（temp → os.replace）。"""
    out = _transcript_path(cfg, audio)
    tmp = out.with_name(f".{out.name}.part")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, out)
    return out


def _audio_seconds(audio: Path) -> float | None:
    """讀 wav 檔頭取得音訊長度（秒）；非 wav 或失敗回 None。"""
    if audio.suffix.lower() != ".wav":
        return None
    try:
        with wave.open(str(audio), "rb") as w:
            rate = w.getframerate()
            if rate:
                return w.getnframes() / rate
    except Exception:
        pass
    return None


def _progress_path(cfg: Config, audio: Path) -> Path:
    """進度標記檔（點開頭隱藏檔，app 端讀它算「正在轉譯哪個檔、跑多久了」）。"""
    return cfg.outbox_dir / f".{audio.stem}.progress"


def write_progress(cfg: Config, audio: Path) -> None:
    """開始轉譯某檔時寫進度標記：記下開始時間與音訊長度（供前端估算 %）。"""
    data = {"started": time.time(), "audio_seconds": _audio_seconds(audio)}
    try:
        _progress_path(cfg, audio).write_text(json.dumps(data), encoding="utf-8")
    except Exception as e:
        logger.warning("寫入進度標記失敗：%s", e)


def clear_progress(cfg: Config, audio: Path) -> None:
    try:
        _progress_path(cfg, audio).unlink()
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("清除進度標記失敗：%s", e)


# ── 失敗標記（轉譯 / 整理）── app 端讀它把該筆顯示成「失敗」+ 提供「重試」。
# 不留這個標記，失敗只會默默退回「待轉譯 / 待整理」，使用者無從得知。

def _transcribe_error_path(cfg: Config, audio: Path) -> Path:
    return cfg.outbox_dir / f".{audio.stem}.transcribe.error"


def write_transcribe_error(cfg: Config, audio: Path, err) -> None:
    data = {"stage": "transcribe", "error": str(err)[:2000], "ts": time.time()}
    try:
        _transcribe_error_path(cfg, audio).write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        logger.warning("寫入轉譯錯誤標記失敗：%s", e)


def clear_transcribe_error(cfg: Config, audio: Path) -> None:
    try:
        _transcribe_error_path(cfg, audio).unlink()
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("清除轉譯錯誤標記失敗：%s", e)


def _summary_error_path(cfg: Config, stem: str) -> Path | None:
    if cfg.results_dir is None:
        return None
    return cfg.results_dir / f".{stem}.summary.error"


def write_summary_error(cfg: Config, stem: str, err) -> None:
    p = _summary_error_path(cfg, stem)
    if p is None:
        return
    data = {"stage": "summary", "error": str(err)[:2000], "ts": time.time()}
    try:
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        logger.warning("寫入整理錯誤標記失敗：%s", e)


def clear_summary_error(cfg: Config, stem: str) -> None:
    p = _summary_error_path(cfg, stem)
    if p is None:
        return
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("清除整理錯誤標記失敗：%s", e)


# ── 手動觸發：轉譯請求標記（app 寫入 watch_dir，worker 取走轉譯後消費）──

def _request_path(cfg: Config, audio: Path) -> Path:
    """某錄音的「轉逐字稿」請求標記（點開頭隱藏檔，不會被 is_candidate 當成音檔）。"""
    return cfg.watch_dir / f".{audio.stem}.transcribe.request"


def transcribe_requested(cfg: Config, audio: Path) -> bool:
    return _request_path(cfg, audio).exists()


def clear_request(cfg: Config, audio: Path) -> None:
    try:
        _request_path(cfg, audio).unlink()
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("清除轉譯請求標記失敗：%s", e)


def archive_source(cfg: Config, audio: Path) -> None:
    if cfg.done_dir is None:
        return
    cfg.done_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(audio, cfg.done_dir / audio.name)
    except OSError as e:
        # 跨檔案系統（done_dir 與來源不同磁碟）無法 rename；此時放棄搬移、保留原檔
        logger.warning("無法搬移來源檔到 done（可能跨磁碟）：%s — 保留原檔", e)


def process_summary(cfg: Config, stem: str) -> None:
    """native 模式：逐字稿 → 會議紀錄（claude -p）。

    docker 模式此步由 openclaw 容器負責，這裡直接略過。
    claude 不可用 / 失敗時略過，留待下一輪補掃或前端手動「生成會議紀錄」補跑——
    錄音與轉譯永不被 claude 卡住。
    """
    if cfg.backend != "native" or cfg.results_dir is None:
        return
    try:
        from src import claude_cli
        from src.prompts import build_summary_prompt
    except ImportError:
        import claude_cli                        # 打包入口為頂層模組時
        from prompts import build_summary_prompt

    out = cfg.results_dir / f"{stem}.md"
    if out.exists():
        return                                   # 冪等：已整理過
    if not claude_cli.available():
        logger.info("Claude CLI 尚未就緒，暫不整理：%s（逐字稿已保留）", stem)
        return

    txt = cfg.outbox_dir / f"{stem}.txt"
    if not txt.exists():
        return

    logger.info("整理中（claude -p）：%s", stem)
    clear_summary_error(cfg, stem)               # 新嘗試：先清舊錯誤標記
    t0 = time.time()
    try:
        md = claude_cli.run(
            build_summary_prompt(txt.read_text(encoding="utf-8"), cfg.summary_prompt),
            model=cfg.claude_model, token=cfg.claude_token, timeout=cfg.claude_timeout,
        )
        cfg.results_dir.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f".{out.name}.part")
        tmp.write_text(md, encoding="utf-8")
        os.replace(tmp, out)                     # 原子化落地
    except claude_cli.ClaudeError as e:
        logger.warning("整理失敗（%s）：%s", stem, e)
        write_summary_error(cfg, stem, e)        # 失敗留痕：前端顯示「失敗」並提供重試
        return
    logger.info("會議紀錄完成：%s（%.1fs）", out.name, time.time() - t0)


# ── 主迴圈 ──

def process_file(cfg: Config, audio: Path) -> None:
    if already_done(cfg, audio):
        return
    # 手動模式：未收到該檔的「轉逐字稿」請求標記就不處理（等使用者按按鈕）
    if not cfg.auto and not transcribe_requested(cfg, audio):
        return
    if not is_stable(audio, cfg.stable_seconds):
        logger.debug("檔案尚未穩定，稍後再試：%s", audio.name)
        return

    logger.info("轉譯中：%s", audio.name)
    t0 = time.time()
    clear_transcribe_error(cfg, audio)  # 新嘗試：先清舊錯誤標記，狀態回到「轉譯中」
    write_progress(cfg, audio)          # 標記「開始轉譯」，供前端顯示進度
    try:
        content = _transcribe_native(cfg, audio) if cfg.backend == "native" else transcribe(cfg, audio)
        out = write_transcript(cfg, audio, content)
    except Exception as e:
        write_transcribe_error(cfg, audio, e)  # 失敗留痕：前端顯示「失敗」並提供重試
        raise
    finally:
        clear_progress(cfg, audio)      # 不論成功失敗都清掉進度標記
        if not cfg.auto:
            clear_request(cfg, audio)   # 手動：成功 / 失敗都消費請求標記（失敗由前端重試）
    logger.info("完成：%s → %s（%.1fs）", audio.name, out.name, time.time() - t0)
    archive_source(cfg, audio)
    if cfg.auto and cfg.backend == "native":
        process_summary(cfg, audio.stem)   # 全自動 + native：緊接著整理（手動模式留待 app 按鈕）


class _Stop:
    flag = False


def main() -> int:
    cfg = Config.from_env()

    # 單例守衛 + 陌生程式漂移：
    #   acquired → 綁到 port（可能因陌生程式佔用 base 而漂移到範圍內其他 port）。
    #   running  → 範圍內已有「我們的 worker」在跑（握手辨識）→ 去重，直接結束。
    #   blocked  → 範圍內全被非 worker 的程式佔滿 → 無法啟動，報錯結束。
    # app 端偵測同樣掃描此範圍並靠握手認出 worker，故漂移後仍找得到，不需 port 檔。
    lock, port, status = stt_lock.acquire(cfg.lock_port)
    if status == "running":
        logger.info("另一個 STT worker 已在執行（port %d），本實例結束。", port)
        return 0
    if status == "blocked":
        logger.error("port %d–%d 全被其他程式佔用，STT worker 無法取得單例鎖，結束。",
                     cfg.lock_port, cfg.lock_port + stt_lock.PORT_SPAN - 1)
        return 1
    if port != cfg.lock_port:
        logger.warning("單例鎖 port %d 被其他程式佔用，已改用 %d。", cfg.lock_port, port)

    cfg.outbox_dir.mkdir(parents=True, exist_ok=True)
    if cfg.backend == "native" and cfg.results_dir is not None:
        cfg.results_dir.mkdir(parents=True, exist_ok=True)

    if not cfg.watch_dir.exists():
        logger.error("監看資料夾不存在：%s", cfg.watch_dir)
        return 1

    stop = _Stop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: setattr(stop, "flag", True))

    logger.info("啟動 — backend=%s watch=%s outbox=%s whisper=%s 格式=%s 輪詢=%ss",
                cfg.backend, cfg.watch_dir, cfg.outbox_dir, cfg.whisper_url,
                cfg.response_format, cfg.poll_interval)

    while not stop.flag:
        try:
            for path in sorted(cfg.watch_dir.iterdir()):
                if stop.flag:
                    break
                if not is_candidate(path):
                    continue
                try:
                    process_file(cfg, path)
                except Exception as e:
                    logger.error("處理 %s 失敗：%s", path.name, e)
        except Exception as e:
            logger.error("輪詢迴圈錯誤：%s", e)

        # native + 全自動：補掃有逐字稿但缺會議紀錄者（手動模式整理一律由 app 按鈕觸發）
        if cfg.auto and cfg.backend == "native" and cfg.results_dir is not None and not stop.flag:
            try:
                for txt in sorted(cfg.outbox_dir.glob("*.txt")):
                    if stop.flag:
                        break
                    if not (cfg.results_dir / f"{txt.stem}.md").exists():
                        process_summary(cfg, txt.stem)
            except Exception as e:
                logger.error("整理補掃錯誤：%s", e)

        # 可被中斷的等待
        for _ in range(int(cfg.poll_interval * 10)):
            if stop.flag:
                break
            time.sleep(0.1)

    logger.info("結束。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
