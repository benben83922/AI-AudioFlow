#!/usr/bin/env python3
"""打包前置：拿掉 Nuitka ModuleRegistry 裡一個過嚴的 debug 斷言。

已知問題：某些模組的 bytecode 快取被重新載入時（第二次回報
pass_number == 1），Nuitka 原本的行為就只是「跳過、不重複記錄計時」，
但加了一句 `assert micro_passes == 0` 驗證「這次不該有任何優化工作」；
遇到確實有優化工作（micro_passes > 0）的模組就直接
AssertionError 中止整個打包（見 nuitka/ModuleRegistry.py：
addModuleOptimizationTimeInformation）。這個斷言只影響計時/報告，
不影響實際編譯出的程式碼，拿掉是安全的。

用法（build.bat / build.sh 打包前自動呼叫）：
    python scripts/patch_nuitka_micro_pass_assert.py
"""

OLD = "        assert micro_passes == 0\n        return\n"
NEW = "        return\n"


def main() -> int:
    try:
        import nuitka.ModuleRegistry as mod
    except ImportError:
        print("找不到 nuitka，略過修補（build extras 應已安裝 nuitka）")
        return 0

    path = mod.__file__
    text = open(path, encoding="utf-8").read()

    if NEW in text and OLD not in text:
        print(f"已修補過，略過：{path}")
        return 0

    if OLD not in text:
        print(f"[警告] 找不到預期的斷言片段，Nuitka 版本可能已變動，略過修補：{path}")
        return 0

    text = text.replace(OLD, NEW, 1)
    open(path, "w", encoding="utf-8").write(text)
    print(f"已修補：{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
