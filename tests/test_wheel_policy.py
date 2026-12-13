"""验证五平台分发矩阵、稳定 ABI、Windows 架构、Linux 系统 ABI 下限与私有 C++ 运行库导出审计。"""

import fnmatch
import importlib
import re
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest


@pytest.fixture
def wheel_tools(monkeypatch):
    """导入生产审计工具，使用临时 wheel 而不运行跨平台构建。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    return importlib.import_module("verify_wheels"), importlib.import_module("repair_linux_wheel")


def make_wheel(directory, platform, backends, extra=None):
    """构造最小标签及 PE 头，专门验证分发规则而非原生代码执行。"""
    data = bytearray(128)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 60, 64)
    data[64:68] = b"PE\0\0"
    struct.pack_into("<H", data, 68, 0xAA64 if platform == "win_arm64" else 0x8664)
    windows = platform.startswith("win_")
    module_suffix = ".dll" if windows else ".so"
    module_prefix = "" if windows else "lib"
    extension_suffix = ".pyd" if windows else ".abi3.so"
    contents = {f"mineru_llama_cpp/_mineru_llama_cpp{extension_suffix}": bytes(data)}
    contents.update({f"mineru_llama_cpp/bin/{module_prefix}ggml-{backend}{module_suffix}": bytes(data) for backend in backends})
    contents.update(extra or {})
    wheel = directory / f"mineru_llama_cpp-0.1.2-cp311-abi3-{platform}.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in contents.items():
            archive.writestr(name, content)
    return wheel


def test_five_platform_matrix(wheel_tools, tmp_path):
    """五平台保持完整，Linux/Windows 仅要求 CPU 和 Vulkan。"""
    verifier, _ = wheel_tools
    wheels = [make_wheel(tmp_path, platform, backends) for platform, backends in verifier.PLATFORMS.items()]
    assert len(verifier.verify(wheels)) == 5
    assert verifier.PLATFORMS["manylinux_2_28_x86_64"] == {"cpu", "vulkan"}
    assert verifier.PLATFORMS["win_amd64"] == {"cpu", "vulkan"}


def test_wheel_set_requires_all_platforms(wheel_tools, tmp_path):
    """自动发布仍拒绝缺少平台的集合，手动发布可以校验明确选择的子集。"""
    verifier, _ = wheel_tools
    platform = "macosx_14_0_arm64"
    wheel = make_wheel(tmp_path, platform, verifier.PLATFORMS[platform])
    with pytest.raises(ValueError, match="Expected five wheels"):
        verifier.verify([wheel])
    assert len(verifier.verify([wheel], require_all=False)) == 1


def test_wheel_requires_stable_abi_tag(wheel_tools, tmp_path):
    """普通 CPython 扩展标签仍不能混入 cp311-abi3 发布集合。"""
    verifier, _ = wheel_tools
    platform = "macosx_14_0_arm64"
    wheel = make_wheel(tmp_path, platform, verifier.PLATFORMS[platform])
    wheel = wheel.rename(wheel.with_name(wheel.name.replace("cp311-abi3", "cp312-cp312")))
    with pytest.raises(ValueError, match="Unexpected package or ABI tag"):
        verifier.verify([wheel], require_all=False)


@pytest.mark.parametrize("tag", ["cp310-abi3", "cp312-abi3", "cp311-cp311"])
def test_wheel_requires_python311_abi_floor(wheel_tools, tmp_path, tag):
    """发布集合仅接受统一的 cp311-abi3 标签，不能混入旧基线或逐版本扩展。"""
    verifier, _ = wheel_tools
    platform = "macosx_14_0_arm64"
    wheel = make_wheel(tmp_path, platform, verifier.PLATFORMS[platform])
    wheel = wheel.rename(wheel.with_name(wheel.name.replace("cp311-abi3", tag)))
    with pytest.raises(ValueError, match="Unexpected package or ABI tag"):
        verifier.verify([wheel], require_all=False)


@pytest.mark.parametrize("platform", [
    "macosx_14_0_x86_64", "macosx_14_0_universal2",
    "macosx_14_0_arm64.macosx_14_0_x86_64",
    "macosx_14_0_arm64.macosx_14_0_universal2",
])
@pytest.mark.parametrize("require_all", [False, True])
def test_macos_intel_and_universal_wheels_are_rejected(wheel_tools, tmp_path, platform, require_all):
    """完整集合和手动子集均拒绝 Intel 标签，包括伪装成 arm64 的压缩标签。"""
    verifier, _ = wheel_tools
    wheel = make_wheel(tmp_path, platform, {"cpu", "metal"})
    with pytest.raises(ValueError, match="Unsupported platform"):
        verifier.verify([wheel], require_all=require_all)


@pytest.mark.parametrize("platform", ["macosx_14_0_x86_64", "macosx_14_0_universal2"])
def test_macos_audit_rejects_unsupported_wheel_before_unpacking(wheel_tools, tmp_path, monkeypatch, platform):
    """macOS 专项审计在调用系统工具前即拒绝已移除的平台。"""
    auditor = importlib.import_module("verify_macos_wheel")
    wheel = tmp_path / f"mineru_llama_cpp-0.1.5-cp311-abi3-{platform}.whl"
    monkeypatch.setattr(sys, "argv", ["verify_macos_wheel.py", str(wheel)])
    with pytest.raises(AssertionError, match="expected macosx_14_0_arm64 wheel"):
        auditor.main()


@pytest.mark.parametrize("platform", ["macosx_14_0_x86_64", "macosx_14_0_universal2"])
def test_macos_audit_rejects_hidden_metadata_architecture(wheel_tools, tmp_path, monkeypatch, platform):
    """arm64 文件名不能掩盖 WHEEL 元数据额外宣称的 Intel 或通用架构。"""
    auditor = importlib.import_module("verify_macos_wheel")
    metadata = f"Wheel-Version: 1.0\nTag: cp311-abi3-macosx_14_0_arm64\nTag: cp311-abi3-{platform}\n"
    wheel = make_wheel(tmp_path, "macosx_14_0_arm64", {"cpu", "metal"},
                       {"mineru_llama_cpp-0.1.2.dist-info/WHEEL": metadata})
    monkeypatch.setattr(sys, "argv", ["verify_macos_wheel.py", str(wheel)])
    with pytest.raises(AssertionError, match=platform):
        auditor.main()


@pytest.mark.parametrize("architectures", ["x86_64", "arm64 x86_64"])
def test_macos_audit_rejects_non_arm64_binary(wheel_tools, tmp_path, monkeypatch, architectures):
    """即使 wheel 标签合法，Mach-O 中混入 Intel 切片也不能通过原生审计。"""
    auditor = importlib.import_module("verify_macos_wheel")
    monkeypatch.setattr(auditor.subprocess, "check_output", lambda *args, **kwargs: architectures)
    with pytest.raises(AssertionError, match="unexpected architectures"):
        auditor.inspect_binary(tmp_path / "libggml-cpu.so", "arm64")


def test_wheel_requires_configured_backend_modules(wheel_tools, tmp_path):
    """平台对应的必需模块仍需完整，例如 Linux 不能漏掉配置中的 Vulkan 模块。"""
    verifier, _ = wheel_tools
    wheel = make_wheel(tmp_path, "manylinux_2_28_aarch64", {"cpu"})
    with pytest.raises(ValueError, match="Missing vulkan MODULE"):
        verifier.verify([wheel], require_all=False)


def test_wheel_rejects_wrong_windows_architecture(wheel_tools, tmp_path):
    """ARM64 wheel 中的 AMD64 原生产物仍必须被架构检查拒绝。"""
    verifier, _ = wheel_tools
    platform = "win_arm64"
    wheel = make_wheel(tmp_path, platform, verifier.PLATFORMS[platform])
    with zipfile.ZipFile(wheel) as archive:
        contents = {name: archive.read(name) for name in archive.namelist()}
    extension = "mineru_llama_cpp/_mineru_llama_cpp.pyd"
    data = bytearray(contents[extension])
    struct.pack_into("<H", data, 68, 0x8664)
    contents[extension] = bytes(data)
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in contents.items():
            archive.writestr(name, content)
    with pytest.raises(ValueError, match="Wrong PE architecture"):
        verifier.verify([wheel], require_all=False)


def test_vulkan_dependencies_and_cpu_abi_remain_supported(wheel_tools):
    """Vulkan loader 仍为外部依赖，CPU 的 manylinux ABI 下限保持原规则。"""
    _, repair = wheel_tools
    repair.validate_report(
        {"libggml-vulkan.so": {"needed": ["libvulkan.so.1"], "versions": ["GLIBC_2.28", "GLIBCXX_3.4.24", "CXXABI_1.3.11"]}}
    )
    assert repair.GPU_RUNTIME_PREFIXES == ("libvulkan.so",)
    with pytest.raises(RuntimeError, match="ABI floor"):
        repair.validate_report({"libllama.so.0": {"needed": [], "versions": ["GLIBC_2.29"]}})


@pytest.mark.parametrize("symbol", ["__once_proxy", "_ZSt11__once_call", "_ZSt15__once_callable", "__cxa_throw"])
def test_private_cpp_runtime_exports_are_rejected(wheel_tools, symbol):
    """验证 wheel 审计会拒绝暴露私有 C++ 运行库状态的产物。"""
    _, repair = wheel_tools
    with pytest.raises(RuntimeError, match="private C\\+\\+ runtime symbols"):
        repair.validate_report({"libllama.so.0": {"needed": [], "versions": [], "runtime_exports": [symbol]}})


# 真实重整名样本：libllama.so.0（0.2.1 Linux x86_64 wheel）与 libstdc++.so.6 导出表的原文。
# __cxxabiv1 嵌套名、thunk、operator new/delete 与 __cxa_*/__gxx_* 在 libllama 里已被
# --exclude-libs 与版本脚本藏净，故取 libstdc++ 自身导出表的真实符号补齐这些家族。
CPP_RUNTIME_CORPUS = [
    # 运行库 → True：顶层 std 模板、嵌套 std 成员、const 成员、__gnu_cxx、__cxxabiv1
    ("_ZSt11regex_matchIN9__gnu_cxx17__normal_iteratorIPKcNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEEEEcNS4_12regex_traitsIcEEEbT_SD_RKNS4_11basic_regexIT0_T1_EENSt15regex_constants15match_flag_typeE", True),
    ("_ZNSt10_HashtableINSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEESt4pairIKS5_S5_ESaIS8_ENSt8__detail10_Select1stESt8equal_toIS5_ESt4hashIS5_ENSA_18_Mod_range_hashingENSA_20_Default_ranged_hashENSA_20_Prime_rehash_policyENSA_17_Hashtable_traitsILb1ELb0ELb1EEEE4findERS7_", True),
    ("_ZNKSt5ctypeIcE8do_widenEc", True),
    ("_ZN9__gnu_cxx12__to_xstringINSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEEcEET_PFiPT0_mPKS8_P13__va_list_tagEmSB_z", True),
    ("_ZN10__cxxabiv116__enum_type_infoD0Ev", True),
    # 运行库 → True：typeinfo / typeinfo 名 / vtable（模板实参里嵌 llama 类型仍按 std 根判定）
    ("_ZTISt23_Sp_counted_ptr_inplaceINSt8__detail4_NFAINSt7__cxx1112regex_traitsIcEEEESaIvELN9__gnu_cxx12_Lock_policyE2EE", True),
    ("_ZTSSt14default_deleteI18llama_adapter_cvecE", True),
    ("_ZTVSt19_Sp_counted_deleterIP18llama_adapter_cvecSt14default_deleteIS0_ESaIvELN9__gnu_cxx12_Lock_policyE2EE", True),
    ("_ZTVNSt13__future_base13_State_baseV2E", True),
    # 运行库 → True：std 函数内的 guard 与局部实体、thunk、ABI C 符号、operator new/delete
    ("_ZGVZNKSt8__detail11_AnyMatcherINSt7__cxx1112regex_traitsIcEELb0ELb0ELb0EEclEcE5__nul", True),
    ("_ZZNKSt7__cxx1112regex_traitsIcE16lookup_classnameIPKcEENS1_10_RegexMaskET_S6_bE12__classnames", True),
    ("_ZThn16_NSt13basic_fstreamIcSt11char_traitsIcEED0Ev", True),
    ("_ZTv0_n24_NSdD0Ev", True),
    ("__cxa_throw", True),
    ("__gxx_personality_v0", True),
    ("_Znwm", True),
    ("_Znaj", True),
    ("_ZdlPv", True),
    ("_ZdaPv", True),
    # llama 自有 → False：C API、llm_arch_*、成员、llama 类 vtable/typeinfo
    ("llama_init_from_model", False),
    ("llama_tokenize", False),
    ("_Z12llm_arch_allv", False),
    ("_Z13llm_arch_name8llm_arch", False),
    ("_ZN13llama_context10get_logitsEv", False),
    ("_ZN11llama_modelD0Ev", False),
    ("_ZNK11llama_model10print_infoEv", False),
    # thunk 到 llama 成员（导出表无现成样本：真实 thunk 前缀 + 真实成员名拼出）
    ("_ZThn16_N13llama_context10get_logitsEv", False),
    ("_ZTV11llama_model", False),
    ("_ZTI11llama_model", False),
    # llama 自有 → False：嵌 std 实参的模板成员、llama 函数内 guard/局部实体、参数带 std 类型
    ("_ZN17llama_model_saver6add_kvE6llm_kvRKSt6vectorINSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEESaIS7_EE", False),
    ("_ZN18llama_model_loader7get_keyINSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEEEEb6llm_kvRT_b", False),
    ("_ZGVZN25llm_tokenizer_bpe_session8tokenizeERKNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEERSt6vectorIiSaIiEEE4zwnjB5cxx11", False),
    ("_ZZNK20llm_tokenizer_plamo26encodeERKNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEEE6prefix", False),
    ("_Z11replace_allRNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEERKS4_S7_", False),
    ("_Z19unicode_regex_splitRKNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEERKSt6vectorIS4_SaIS4_EEb", False),
    ("_Z14gguf_kv_to_strB5cxx11PK12gguf_contextim", False),
]

HERE = Path(__file__).resolve().parents[1]


def _local_patterns(text):
    """解析 GNU ld 版本脚本：剥注释后取唯一 local: 块内每行一个的裸模式，形态异常抛 ValueError。"""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    blocks = re.findall(r"local:\s*(.*?)(?:\bglobal:|\};)", text, flags=re.S)
    if len(blocks) != 1:
        raise ValueError(f"expected exactly one local: block, got {len(blocks)}")
    patterns = []
    for line in blocks[0].splitlines():
        entry = line.strip()
        if not entry:
            continue
        if not entry.endswith(";"):
            raise ValueError("every local: pattern must end with a semicolon")
        pattern = entry[:-1].strip()
        if not pattern or ";" in pattern:
            raise ValueError("every local: pattern line must hold exactly one pattern")
        if any(character.isspace() or character == '"' for character in pattern):
            raise ValueError("local: patterns must be unquoted globs, one per line")
        patterns.append(pattern)
    if not patterns:
        raise ValueError("version script local: block must contain at least one pattern")
    return patterns


@pytest.mark.parametrize("name, expected", CPP_RUNTIME_CORPUS)
def test_cpp_runtime_symbol_classifier(wheel_tools, name, expected):
    """结构分类器按重整名根判定：std/__gnu_cxx/__cxxabiv1 为运行库，llama 自有符号判否。"""
    _, repair = wheel_tools
    assert repair.is_cpp_runtime_symbol(name) is expected


def test_validate_report_rejects_header_instantiated_exports(wheel_tools):
    """内嵌私有运行库的 ELF 导出头文件实例化模板符号即拒绝（两份运行库跨越的根因）。"""
    _, repair = wheel_tools
    with pytest.raises(RuntimeError, match="embeds a private C\\+\\+ runtime"):
        repair.validate_report({
            "libllama.so.0": {
                "needed": [],
                "versions": [],
                "runtime_exports": [],
                "cpp_runtime_exports": ["_ZNKSt5ctypeIcE8do_widenEc"],
            }
        })


def test_validate_report_allows_runtime_exports_with_shared_libstdcxx(wheel_tools):
    """DT_NEEDED 已含 libstdc++.so.6 的模块导出同款符号不触发新规则。"""
    _, repair = wheel_tools
    repair.validate_report({
        "libllama-common.so.0": {
            "needed": ["libstdc++.so.6", "libc.so.6"],
            "versions": ["GLIBC_2.28", "GLIBCXX_3.4.24", "CXXABI_1.3.11"],
            "runtime_exports": [],
            "cpp_runtime_exports": ["_ZNKSt5ctypeIcE8do_widenEc", "_ZTVNSt13__future_base13_State_baseV2E"],
        }
    })


def test_validate_report_allows_clean_elf_and_legacy_report(wheel_tools):
    """无导出的私有运行库 ELF 通过；缺 cpp_runtime_exports 键的旧报告仍按原规则校验。"""
    _, repair = wheel_tools
    repair.validate_report({"libllama.so.0": {"needed": [], "versions": [], "runtime_exports": [], "cpp_runtime_exports": []}})
    repair.validate_report({"libllama.so.0": {"needed": [], "versions": []}})


# readelf --dyn-syms --wide 的真实版式，条目为构造样本（覆盖 UND / LOCAL / HIDDEN / 带版本后缀）。
READELF_DYNSYM = "\n".join(
    [
        "Symbol table '.dynsym' contains 8 entries:",
        "   Num:    Value          Size Type    Bind   Vis      Ndx Name",
        "     0: 0000000000000000     0 FUNC    GLOBAL DEFAULT  UND __cxa_atexit@GLIBC_2.2.5",
        "     1: 0000000000001119     4 FUNC    GLOBAL DEFAULT   14 llama_init",
        "     2: 0000000000001120    24 FUNC    WEAK   DEFAULT   14 _ZNKSt5ctypeIcE8do_widenEc",
        "     3: 0000000000001138    24 OBJECT  UNIQUE DEFAULT   14 _ZTV11llama_model",
        "     4: 0000000000001150     4 FUNC    GLOBAL PROTECTED 14 __cxa_throw",
        "     5: 0000000000001154     4 FUNC    LOCAL  DEFAULT   14 hidden_thing",
        "     6: 0000000000001158     4 IFUNC   GLOBAL DEFAULT   14 memcpy@GLIBC_2.14",
        "     7: 0000000000001160     0 OBJECT  GLOBAL HIDDEN    14 _ZSt11__once_call",
    ]
)


def test_exported_symbol_names_follow_readelf_layout(wheel_tools, monkeypatch):
    """导出符号只取 GLOBAL/WEAK/UNIQUE × DEFAULT/PROTECTED 的已定义项，并剥掉版本后缀。"""
    _, repair = wheel_tools
    monkeypatch.setattr(repair.subprocess, "check_output", lambda *args, **kwargs: READELF_DYNSYM)
    assert repair._exported_symbol_names(Path("libllama.so.0")) == {
        "llama_init",
        "_ZNKSt5ctypeIcE8do_widenEc",
        "_ZTV11llama_model",
        "__cxa_throw",
        "memcpy",
    }


def test_inspect_wheel_reports_runtime_exports_from_one_symbol_table(wheel_tools, tmp_path, monkeypatch):
    """两个运行库导出字段出自同一份动态符号表：审计名单是结构判定结果的子集，内嵌运行库即拒绝。"""
    _, repair = wheel_tools
    elf = tmp_path / "libllama.so.0"
    elf.write_bytes(b"\x7fELF" + bytes(28))
    wheel = tmp_path / "mineru_llama_cpp-0.2.1-cp311-abi3-manylinux_2_28_x86_64.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.write(elf, "mineru_llama_cpp/lib/libllama.so.0")
    monkeypatch.setattr(repair, "inspect_elf", lambda path: ({"libc.so.6"}, {"GLIBC_2.28"}))
    monkeypatch.setattr(repair.subprocess, "check_output", lambda *args, **kwargs: READELF_DYNSYM)
    report, external = repair.inspect_wheel(wheel)
    assert external == set()
    assert report == {
        str(Path("mineru_llama_cpp/lib/libllama.so.0")): {
            "needed": ["libc.so.6"],
            "versions": ["GLIBC_2.28"],
            "runtime_exports": ["__cxa_throw"],
            "cpp_runtime_exports": ["_ZNKSt5ctypeIcE8do_widenEc", "__cxa_throw"],
        }
    }
    with pytest.raises(RuntimeError, match=r"exports private C\+\+ runtime symbols: \['__cxa_throw'\]"):
        repair.validate_report(report)


def test_version_script_patterns_match_classifier_corpus(wheel_tools):
    """链接期 local: 模式与审计分类器互审：运行库符号全命中、llama 符号零命中。"""
    text = (HERE / "cmake" / "llama_private_runtime.map").read_text(encoding="utf-8")
    patterns = _local_patterns(text)
    assert not re.search(r"\bglobal:", re.sub(r"/\*.*?\*/", "", text, flags=re.S))
    for name, expected in CPP_RUNTIME_CORPUS:
        if expected:
            assert any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns), name
        else:
            assert not any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns), name


@pytest.mark.parametrize(
    "script, message",
    [
        ("{\n  global:\n    keep;\n};", "expected exactly one"),
        ("{\n  local:\n    a*;\n};\n{\n  local:\n    b*;\n};", "expected exactly one"),
        # GNU ld matches a quoted pattern as a literal symbol name, so a quoted glob hides nothing
        ('{\n  local:\n    "*";\n};', "must be unquoted globs"),
        ('{\n  local:\n    _ZSt*;\n    "junk*";\n};', "must be unquoted globs"),
        ("{\n  local:\n    _ZSt* extra;\n};", "must be unquoted globs"),
        ("{\n  local:\n    _ZSt*\n};", "must end with a semicolon"),
        ("{\n  local:\n    ;\n};", "exactly one pattern"),
        ("{\n  local:\n    _ZSt*;;\n};", "exactly one pattern"),
        ("{\n  local:\n};", "at least one pattern"),
    ],
    ids=[
        "no-local-block",
        "two-local-blocks",
        "quoted-pattern",
        "quoted-pattern-after-valid",
        "two-patterns-on-one-line",
        "missing-semicolon",
        "empty-pattern-line",
        "double-semicolon",
        "empty-local-block",
    ],
)
def test_local_pattern_parser_rejects_malformed_scripts(script, message):
    """解析器对零/多 local: 块、带引号模式、一行多模式、空模式行、缺分号或空 local: 块抛 ValueError。"""
    with pytest.raises(ValueError, match=message):
        _local_patterns(script)


def test_local_pattern_parser_reads_bare_globs_and_skips_comments():
    """合法脚本解析出裸模式列表，块内注释与空行被忽略。"""
    script = '{\n  local:\n    /* std */\n    _ZSt*;\n\n    a[b]?;\n};'
    assert _local_patterns(script) == ["_ZSt*", "a[b]?"]


HAS_GNU_LD = sys.platform == "linux" and all(shutil.which(tool) for tool in ("g++", "nm"))


@pytest.mark.skipif(not HAS_GNU_LD, reason="needs the GNU link editor; only Linux jobs run the real link")
def test_version_script_hides_runtime_symbols_at_link_time(wheel_tools, tmp_path):
    """真链接契约：仓库的版本脚本让头文件实例化的运行库符号从导出表消失，自有符号保留。
    匹配语义由 ld 决定——带引号的模式按字面量匹配、不通配——Python 侧的 fnmatch 互审代替不了它。"""
    _, repair = wheel_tools
    source = tmp_path / "probe.cpp"
    source.write_text(
        "#include <map>\n#include <regex>\n#include <string>\n#include <vector>\n"
        'extern "C" int llama_probe() { return 1; }\n'
        "bool probe_regex(const std::string& s) {\n"
        '    static const std::regex re("a+b+");\n'
        "    std::smatch m;\n"
        "    return std::regex_search(s, m, re);\n"
        "}\n"
        "std::vector<std::string> probe_vec(std::map<int, std::string>& m) {\n"
        "    std::vector<std::string> v;\n"
        "    for (auto& kv : m) v.push_back(kv.second);\n"
        "    return v;\n"
        "}\n",
        encoding="utf-8",
    )

    def exported_names(*linker_options):
        library = tmp_path / f"probe{len(linker_options)}.so"
        command = ["g++", "-std=c++17", "-O0", "-fPIC", "-shared", str(source), *linker_options, "-o", str(library)]
        subprocess.run(command, check=True)
        # nm on purpose, not the audit's readelf parser: this test cross-checks the audit's verdict.
        listing = subprocess.check_output(["nm", "-D", "--defined-only", str(library)], text=True)
        return {line.split()[-1].split("@")[0] for line in listing.splitlines()}

    def runtime(exported):
        return {name for name in exported if repair.is_cpp_runtime_symbol(name)}

    # The probe must export header-instantiated runtime symbols on its own, otherwise the check is vacuous.
    assert runtime(exported_names()), "the probe does not export any runtime symbol"
    scripted = exported_names(f"-Wl,--version-script={HERE / 'cmake' / 'llama_private_runtime.map'}")
    assert "llama_probe" in scripted
    assert any("probe_vec" in name for name in scripted), "llama-style symbols over std types must stay exported"
    assert not runtime(scripted), sorted(runtime(scripted))[:5]


def test_linux_block_links_private_runtime_version_script():
    """根 CMakeLists 在 Linux 分支给 llama 目标同时挂静态 libstdc++、exclude-libs 与版本脚本。"""
    cmake = (HERE / "CMakeLists.txt").read_text(encoding="utf-8")
    linux_block = re.search(r'if \(CMAKE_SYSTEM_NAME STREQUAL "Linux"\)(.*?)endif\(\)', cmake, re.S)
    assert linux_block, "root CMakeLists has no Linux block"
    call = re.search(r"target_link_options\s*\(\s*llama\s+PRIVATE\s+(.*?)\)", linux_block.group(1), re.S)
    assert call, "llama target has no target_link_options in the Linux block"
    assert re.search(r"-static-libstdc\+\+", call.group(1))
    assert re.search(r"--exclude-libs,libstdc\+\+\.a", call.group(1))
    assert re.search(r"--version-script=\$\{CMAKE_SOURCE_DIR\}/cmake/llama_private_runtime\.map", call.group(1))
    assert (HERE / "cmake" / "llama_private_runtime.map").is_file()
