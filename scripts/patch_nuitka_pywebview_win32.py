#!/usr/bin/env python3
"""打包前置：把 `webview.platforms.win32` 加進 Nuitka pywebview plugin 的 Windows 白名單。

已知問題：Nuitka 內建的 pywebview plugin（standalone 模式強制啟用）以白名單
決定要收哪些 `webview.platforms.*` 模組，Windows 只列了 winforms / edgechromium
/ edgehtml / mshtml / cef——沒有 `win32`。但 pywebview 5.1+ 的 winforms.py 於
模組層級就 `from webview.platforms import win32`，被排除後打包出的 exe 一啟動
即 ImportError（pywebview 誤報為「pythonnet cannot be loaded」），視窗建立前
就死，GUI 模式下使用者只看到雙擊沒反應（見 %LOCALAPPDATA%\\AudioFlow\\app.log）。
上游至 4.1.3 與 develop 分支（2026-07 查證）皆未修，故打包前自行修補。

不能改用 --include-module / --follow-import-to 硬包：Nuitka 遇到使用者指令與
plugin 決策衝突會直接 sysexit 中止建置（nuitka/importing/Recursion.py）。

用法（build.bat 打包前自動呼叫）：
    python scripts/patch_nuitka_pywebview_win32.py
"""

from pathlib import Path

OLD = '''                result = module_name in (
                    "webview.platforms.winforms",
'''
NEW = '''                result = module_name in (
                    "webview.platforms.win32",
                    "webview.platforms.winforms",
'''


def main() -> int:
    try:
        import nuitka.plugins.standard as std
    except ImportError:
        print("找不到 nuitka，略過修補（build extras 應已安裝 nuitka）")
        return 0

    path = Path(std.__file__).parent / "PywebViewPlugin.py"
    if not path.is_file():
        print(f"[警告] 找不到 {path}，Nuitka 版本可能已變動，略過修補")
        return 0

    text = path.read_text(encoding="utf-8")

    if '"webview.platforms.win32"' in text:
        print(f"已修補過（或上游已修），略過：{path}")
        return 0

    if OLD not in text:
        print(f"[警告] 找不到預期的白名單片段，Nuitka 版本可能已變動，略過修補：{path}")
        return 0

    path.write_text(text.replace(OLD, NEW, 1), encoding="utf-8")
    print(f"已修補：{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
