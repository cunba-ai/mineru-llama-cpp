"""审计 Linux ELF 下限与私有 C++ 运行库符号导出，修复 wheel 时保留 Vulkan loader 作为外部依赖。"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

GPU_RUNTIME_PREFIXES = ("libvulkan.so",)
PRIVATE_CPP_RUNTIME_SYMBOLS = frozenset(
    {
        "__once_proxy",
        "_ZSt11__once_call",
        "_ZSt15__once_callable",
        "__cxa_throw",
        "__cxa_get_globals",
        "_ZNSt6locale7classicEv",
    }
)

# 名字根：std 缩写（St/Sa/Sb/Ss/Si/So/Sd 等，均为 S+小写）或 __gnu_cxx / __cxxabiv1 源名的
# 首段；替换后向引用（S_、S0_）不算，避免把 llama 自己嵌了 std 实参的名字误判成运行库。
_CPP_RUNTIME_NAME_ROOT = r"(?:N?K?S[a-z]|N?K?9__gnu_cxx|N?K?10__cxxabiv1)"

# Itanium ABI 结构判定（只看重整名本身，不展开模板实参）：符号命名的实体根在
# std / __gnu_cxx / __cxxabiv1 —— 顶层、嵌套，或任何包装形态（typeinfo _ZTI、typeinfo 名
# _ZTS、vtable _ZTV、VTT _ZTT、构造 vtable _ZTC、guard 变量 _ZGV、函数局部实体 _ZZ、
# 引用临时 _ZGR、thunk _ZTh/_ZTv/_ZTc）—— 或者是 ABI 运行库 C 符号（__cxa_* / __gxx_*）
# 与 operator new/delete。与 cmake/llama_private_runtime.map 的 local: 模式同源互审。
CPP_RUNTIME_SYMBOL = re.compile(
    "(?:^(?:__cxa_|__gxx_|_Znw|_Zna|_Zdl|_Zda)"  # ABI C 符号与 operator new/delete
    "|^_Z(?:TI|TS|TV|TT|TC)" + _CPP_RUNTIME_NAME_ROOT +  # typeinfo / vtable / VTT / 构造 vtable
    "|^_Z" + _CPP_RUNTIME_NAME_ROOT +  # 顶层或嵌套实体
    "|^_Z(?:GV|Z|GR)+" + _CPP_RUNTIME_NAME_ROOT +  # guard / 函数局部实体 / 引用临时
    "|^_ZT[hvc].*_" + _CPP_RUNTIME_NAME_ROOT + ")"  # 跳转到运行库成员的 thunk
)


def is_cpp_runtime_symbol(name: str) -> bool:
    """按重整名结构判定符号是否属于 C++ 运行库（std / __gnu_cxx / __cxxabiv1 根）。"""
    return bool(CPP_RUNTIME_SYMBOL.search(name))


def _exported_symbol_names(path: Path) -> set[str]:
    """readelf 解析动态导出符号名（GLOBAL/WEAK/UNIQUE，DEFAULT/PROTECTED，排除 UND）。"""
    symbols = subprocess.check_output(["readelf", "--dyn-syms", "--wide", str(path)], text=True)
    names = set()
    for line in symbols.splitlines():
        fields = line.split()
        if len(fields) < 8 or fields[4] not in {"GLOBAL", "WEAK", "UNIQUE"}:
            continue
        if fields[5] not in {"DEFAULT", "PROTECTED"} or fields[6] == "UND":
            continue
        names.add(fields[7].split("@", 1)[0])
    return names


def inspect_runtime_exports(path: Path) -> set[str]:
    """检查可能干扰进程共享 libstdc++ 的私有运行库状态符号。"""
    return _exported_symbol_names(path) & PRIVATE_CPP_RUNTIME_SYMBOLS


def inspect_elf(path: Path) -> tuple[set[str], set[str]]:
    """读取 DT_NEEDED 和实际所需符号版本，忽略共享库提供的版本定义。"""
    dynamic = subprocess.check_output(["readelf", "-d", str(path)], text=True)
    needed = set(re.findall(r"Shared library: \[([^]]+)\]", dynamic))
    symbols = subprocess.check_output(["readelf", "--dyn-syms", "--wide", str(path)], text=True)
    versions = set()
    for line in symbols.splitlines():
        if " UND " in line:
            versions.update(re.findall(r"@([A-Za-z][A-Za-z0-9_]*_[0-9.]+)", line))
    # 无对应 UND 符号的 ABI 标记也属于依赖，例如 GLIBC_ABI_DT_RELR。
    information = subprocess.check_output(["readelf", "--version-info", "--wide", str(path)], text=True)
    if "Version needs section" in information:
        versions.update(re.findall(r"Name: ([A-Za-z][A-Za-z0-9_.]+)", information.split("Version needs section", 1)[1]))
    return needed, versions


def inspect_wheel(wheel: Path) -> tuple[dict, set[str]]:
    """审计每个 ELF 的动态依赖和系统 C/C++ ABI 下限，包括修复时加入的库。"""
    external = set()
    report = {}
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(root)
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            with path.open("rb") as source:
                if source.read(4) != b"\x7fELF":
                    continue
            needed, versions = inspect_elf(path)
            exports = _exported_symbol_names(path)
            external.update(name for name in needed if name.startswith(GPU_RUNTIME_PREFIXES))
            report[str(path.relative_to(root))] = {
                "needed": sorted(needed),
                "versions": sorted(versions),
                "runtime_exports": sorted(exports & PRIVATE_CPP_RUNTIME_SYMBOLS),
                "cpp_runtime_exports": sorted(name for name in exports if is_cpp_runtime_symbol(name)),
            }
    return report, external


def validate_report(report: dict) -> None:
    """对全部 ELF 执行 manylinux_2_28 的系统 C/C++ 符号版本下限检查。"""
    for path, info in report.items():
        if info.get("runtime_exports"):
            raise RuntimeError(f"{path} exports private C++ runtime symbols: {info['runtime_exports']}")
        # 静态链接 libstdc++ 的 ELF（DT_NEEDED 不含 libstdc++.so.6）不得导出任何运行库
        # 符号：头文件实例化的模板代码一旦导出，会被动态链接器与其他模块共享运行库的
        # 同名符号归一，对象因此跨越两份运行库（BPE 词表加载的 std::regex 崩溃）。
        exports = info.get("cpp_runtime_exports", [])
        if exports and "libstdc++.so.6" not in info.get("needed", []):
            preview = ", ".join(sorted(exports)[:4])
            raise RuntimeError(f"{path} embeds a private C++ runtime but exports {len(exports)} C++ runtime symbols: {preview}")
        for prefix, maximum in (("GLIBC_", (2, 28)), ("GLIBCXX_", (3, 4, 24)), ("CXXABI_", (1, 3, 11))):
            required = [
                tuple(map(int, value.removeprefix(prefix).split(".")))
                for value in info["versions"]
                if value.startswith(prefix) and value.removeprefix(prefix)[0].isdigit()
            ]
            if any(version > maximum for version in required):
                raise RuntimeError(f"{path} exceeds manylinux_2_28 {prefix} ABI floor: {info['versions']}")


def repair(wheel: Path, destination: Path) -> None:
    """先审计原包，排除外部 GPU 库后修复，再审计最终发布包的全部 ELF。"""
    before, external = inspect_wheel(wheel)
    # cibuildwheel 会复制 /project；CI 证据须写回 /host 挂载的真实工作区。
    workspace = os.environ.get("GITHUB_WORKSPACE")
    root = (
        Path("/host") / workspace.lstrip("/") if workspace and Path("/host").is_dir() else Path(__file__).resolve().parents[1]
    )
    diagnostics = root / "build/ci-wheel-audits"
    diagnostics.mkdir(parents=True, exist_ok=True)
    (diagnostics / (wheel.stem + ".json")).write_text(
        json.dumps({"external_gpu_runtime": sorted(external), "elf": before}, indent=2)
    )
    command = [
        "auditwheel",
        "repair",
        "--plat",
        "manylinux_2_28_" + ("aarch64" if "aarch64" in wheel.name else "x86_64"),
        "--disable-isa-ext-check",
        "-w",
        str(destination),
    ]
    for name in sorted(external):
        command.extend(["--exclude", name])
    command.append(str(wheel))
    try:
        validate_report(before)
        subprocess.run(command, check=True)
    except (subprocess.CalledProcessError, RuntimeError):
        # 失败候选单独保存，不参与五平台发布集合；保留证据供完整 ABI 诊断。
        shutil.copy2(wheel, diagnostics / wheel.name)
        subprocess.run(["auditwheel", "show", str(wheel)], check=False)
        print(json.dumps(before, indent=2), flush=True)
        raise
    prefix = wheel.name.rsplit("-", 1)[0] + "-"
    repaired = [path for path in destination.glob("*.whl") if path.name.startswith(prefix)]
    if len(repaired) != 1:
        raise RuntimeError(f"Expected one repaired wheel, got {repaired}")
    report, _ = inspect_wheel(repaired[0])
    validate_report(report)
    # 报告写在 wheelhouse 之外，发布目录只收集真正的 wheel。
    audit_dir = destination.parent / "wheel-audits"
    audit_dir.mkdir(parents=True, exist_ok=True)
    final_report = json.dumps({"external_gpu_runtime": sorted(external), "elf": report}, indent=2)
    (audit_dir / (wheel.stem + ".json")).write_text(final_report)
    # 保留修复后全部 ELF 的报告，包括 auditwheel 新加入的运行库，便于交付复核。
    (diagnostics / (repaired[0].stem + ".post.json")).write_text(final_report)


def main() -> None:
    """处理 cibuildwheel 的 repair 阶段参数。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    repair(args.wheel, args.destination)


if __name__ == "__main__":
    main()
