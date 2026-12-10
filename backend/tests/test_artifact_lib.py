"""artifact_lib 纯函数回归套件（2026-12-10 补齐）。

覆盖对象=货架晋升门禁：kind 归类 / 归一 / meta 合同 / collect_promotables。
这些函数的注释里躺着七起真金白银的事故（A95824 子目录蒸发、0F81A1 剥名、
E226A6 目录级 meta、deb/jar 误归、protoc 文件名带点、node-pty 空 toolchain、
hermes 34-whl 缺 python 键）——每一条修了代码却没沉淀测试，本文件把它们锁死。
全离线：tmp 目录造假件，不碰 DB / docker / 网络（模块开头"可脱离 docker 单测"的自我承诺）。
"""
import json
from pathlib import Path

import pytest

from app.services.artifact_lib import (
    check_meta, collect_promotables, is_generic_name, kind_of,
    name_norm_of, safe_shelf_name, ver_tuple, version_of,
    wheel_python_tag, _cache_norms,
)


# ===================== kind_of（11-17 deb / 11-24 jar / 11-26 doc 三案）=====================

@pytest.mark.parametrize("fname, want", [
    ("x.whl", "whl"),
    ("x.tar.gz", "tgz"), ("x.tgz", "tgz"),            # cpython runtime 曾"缺 meta"被拒
    ("x.rpm", "rpm"), ("x.deb", "deb"),               # deb 独立 kind（曾误归 rpm）
    ("x.jar", "jar"),                                  # nacos 案：loongarch 专版 jar 被 other 拒
    ("RUN.md", "doc"), ("a.patch", "doc"),            # 文档附件 A 档
    ("libfoo.a", "a"), ("n.node", "node_binding"),
    ("x.tar.xz", "tool"), ("x.zip", "tool"),
    ("foo", "binary"),                                  # 无扩展名风格
    ("mystery.custom", "other"),                        # 带扩展名不认识 → 保守 other
])
def test_kind_of_ext_table(fname, want):
    assert kind_of(fname) == want


def test_kind_of_elf_magic_rescues_dotted_name(tmp_path):
    """protoc-31.0.0 案：版本号尾巴骗过扩展名判据，文件头 ELF magic 兜底归 binary。"""
    p = tmp_path / "protoc-31.0.0"
    p.write_bytes(b"\x7fELF" + b"\x00" * 64)
    assert kind_of("protoc-31.0.0", str(p)) == "binary"
    # 无 file_path / 非 ELF：维持保守 other，不许凭猜测放行
    assert kind_of("protoc-31.0.0") == "other"
    q = tmp_path / "data-31.0.0"
    q.write_bytes(b"not-elf")
    assert kind_of("data-31.0.0", str(q)) == "other"


# ===================== name_norm_of / version_of / 通用名 =====================

@pytest.mark.parametrize("fname, want", [
    ("torch-2.16.0+cpu-cp311-cp311-linux_loongarch64.whl", "torch"),
    ("node-pty-1.1.0.tgz", "node-pty"),
    ("node-v24.22.1-linux-loong64.tar.xz", "node"),
    ("rolldown-binding-linux-loong64-gnu-1.2.7.tgz", "rolldown-binding-linux-loong64-gnu"),
    ("hermes-agent-0.21.5-1.lns23.loongarch64.rpm", "hermes-agent"),
])
def test_name_norm_table(fname, want):
    assert name_norm_of(fname) == want


def test_version_of():
    assert version_of("torch-2.16.0+cpu.whl") == "2.16.0"
    assert version_of("node-v24.22.1.tar.xz") == "24.22.1"


def test_generic_name_and_safe_shelf_name():
    for f in ("artifacts.tar.gz", "output.tgz", "bundle", "dist.zip"):
        assert is_generic_name(f), f
    assert not is_generic_name("hermes-agent-0.21.5-loongarch64.tar.gz")
    # 通用名上货架必须改名：按 <名>-<版本>.<扩展名>
    shelf, renamed = safe_shelf_name("hermes-agent", "ha", "0.21.5", "artifacts.tar.gz")
    assert shelf == "hermes-agent-0.21.5.tar.gz" and renamed
    # 正常名原样放行
    name, r2 = safe_shelf_name("torch", "torch", "2.0", "torch-2.0.whl")
    assert name == "torch-2.0.whl" and not r2


def test_ver_tuple():
    assert ver_tuple("2.38") == (2, 38)
    assert ver_tuple("2.4.1") == (2, 4, 1)
    assert ver_tuple("") == (0,)
    assert ver_tuple("2.38") > ver_tuple("2.4.1")   # 数值段比较非字典序


# ===================== wheel_python_tag / check_meta（hermes 案核心）=====================

# 2026-12-09 T-...-9EEB25 实际拒收清单中的代表名（含 cp/py3/abi3 各种 tag 形态）
@pytest.mark.parametrize("fname, want", [
    ("aiohttp-3.14.5-cp314-cp314-linux_loongarch64.whl", "3.14"),
    ("audioop_lts-0.2.2-cp313-abi3-linux_loongarch64.whl", "3.13"),
    ("firecrawl_anydoc-0.2.4-cp310-abi3-manylinux_2_36_loongarch64.whl", "3.10"),
    ("psutil-7.2.2-cp36-abi3-linux_loongarch64.whl", "3.6"),
    ("tornado-6.6.1-cp311-abi3-linux_loongarch64.whl", "3.11"),
    ("charset_normalizer-3.5.2-py3-none-any.whl", "any"),
    ("python_olm-3.2.16-py3-none-any.whl", "any"),
    ("weird-1.0.whl", ""),               # 段数不足
    ("mystery-1.0-custom-arch-plat.whl", ""),  # 非 cp/py tag 解不出 → 空
])
def test_wheel_python_tag(fname, want):
    assert wheel_python_tag(fname) == want


def test_check_meta_whl_autofill_hermes_case():
    """hermes 案复现：AI 照抄晋升示例给 whl 填 gcc/glibc，缺 python 键——
    平台从文件名 tag 代笔补记并留痕，而不是让 34 件已编好的货白丢。"""
    meta = {"name": "aiohttp", "version": "3.14.5", "kind": "whl",
            "toolchain": {"gcc": "12.3.0", "glibc": "2.38"}}
    ok, why, tc = check_meta(meta, "whl",
                             "aiohttp-3.14.5-cp314-cp314-linux_loongarch64.whl")
    assert ok and why == ""
    assert tc["python"] == "3.14" and "_auto" in tc
    # 原 meta 对象不许被就地改（纯函数纪律）
    assert "python" not in meta["toolchain"]


def test_check_meta_keeps_explicit_python_key():
    ok, _, tc = check_meta({"toolchain": {"python": "3.14.9", "gcc": "12"}}, "whl",
                           "x-1.0-cp314-cp314-any.whl")
    assert ok and tc["python"] == "3.14.9" and "_auto" not in tc


def test_check_meta_rejects_without_fallback():
    # 解不出 tag 的 whl → 维持拒收
    ok, why, _ = check_meta({"toolchain": {"gcc": "1"}}, "whl", "mystery-1.0-custom-a-b.whl")
    assert not ok and "缺 python" in why
    # node_binding 缺 node：无兜底，照旧拒
    ok, why, _ = check_meta({"toolchain": {"gcc": "1"}}, "node_binding", "b-1.0.node")
    assert not ok and "缺 node" in why
    # meta 缺失 / 空 toolchain / 非 dict：与补记逻辑无关的老路径
    assert check_meta(None, "whl", "x-1.0-cp314-cp314-a-b.whl")[1] == "缺 meta.json"
    ok, why, _ = check_meta({"toolchain": {"gcc": "  "}}, "whl", "x-1.0-cp314-cp314-a-b.whl")
    assert not ok and "空" in why


def test_check_meta_kind_no_hardkey_passes():
    """binary/tgz 等按表软校验：gcc/glibc/node/python 任一即过（pnpm 案甲修口径）。"""
    ok, _, _ = check_meta({"toolchain": {"node": "v26.9.0"}}, "binary", "node.exe")
    assert ok
    ok, _, _ = check_meta({"toolchain": {"node": "v26"}}, "tgz", "x.tar.gz")
    assert ok


# ===================== collect_promotables 门禁（三起事故 + 预算闸）=====================

def _mk(cout: Path, name: str, meta: dict | None, body: bytes = b"fake"):
    cout.mkdir(parents=True, exist_ok=True)
    f = cout / name
    f.write_bytes(body)
    if meta is not None:
        f.with_name(name + ".meta.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return f


def test_promote_happy_path_whl_autofill_sidcar_written(tmp_path):
    """hermes 案端到端：补记件放行 + python 键写回侧车（两本账不错位）。"""
    cout = tmp_path / "cache_out"
    f = _mk(cout, "grpcio-1.84.0-cp314-cp314-linux_loongarch64.whl",
            {"name": "grpcio", "version": "1.84.0", "kind": "whl",
             "toolchain": {"gcc": "12.3.0"}})
    items, rejects = collect_promotables(cout, 1)
    assert rejects == [] and len(items) == 1
    it = items[0]
    assert it["name"] == "grpcio-1.84.0-cp314-cp314-linux_loongarch64.whl"
    assert it["toolchain"]["python"] == "3.14"
    side = json.loads(f.with_name(f.name + ".meta.json").read_text())
    assert side["toolchain"]["python"] == "3.14" and side["toolchain"]["_auto"]


def test_promote_recurses_subdirs_a95824(tmp_path):
    """A95824 事故锁：11MB 归档放进 cache_out/llama.cpp/ 子目录，
    顶层 iterdir 失明 → 无声蒸发。现在必须递归点名（相对路径留痕）。"""
    cout = tmp_path / "cache_out"
    sub = cout / "llama.cpp"
    sub.mkdir(parents=True)
    _mk(sub, "llama-b4000-loongarch64.tgz",
        {"name": "llama.cpp", "version": "b4000", "kind": "tgz", "toolchain": {"gcc": "12"}})
    items, rejects = collect_promotables(cout, 1)
    assert rejects == [] and len(items) == 1
    assert items[0]["file"].parent == sub


def test_promote_dir_level_meta_e226a6(tmp_path):
    """E226A6 案锁：目录级 meta.json 的 files{name:{...}} 条目 ⊕ 目录级本体合并；
    逐件侧车优先级最高。"""
    cout = tmp_path / "cache_out"
    cout.mkdir()
    f = _mk(cout, "foo-1.0.tgz", None)
    (cout / "meta.json").write_text(json.dumps({
        "toolchain": {"gcc": "12.3"},
        "files": {"foo-1.0.tgz": {"name": "foo", "version": "1.0", "kind": "tgz",
                                  "toolchain": {"gcc": "12.4"}}},
    }), encoding="utf-8")
    items, rejects = collect_promotables(cout, 1)
    assert rejects == []
    assert items[0]["name_norm"] == "foo" and items[0]["version"] == "1.0"
    assert items[0]["toolchain"]["gcc"] == "12.4"          # files 条目覆盖目录级


def test_promote_stripped_ext_sidecar_0f81a1(tmp_path):
    """0F81A1 案锁：AI 把侧车写成剥掉最后扩展名的 <stem>.meta.json，兜底要认。"""
    cout = tmp_path / "cache_out"
    cout.mkdir()
    (cout / "foo.tgz").write_bytes(b"fake")
    (cout / "foo.meta.json").write_text(json.dumps(
        {"name": "foo", "version": "1.0", "kind": "tgz", "toolchain": {"node": "24"}}))
    items, rejects = collect_promotables(cout, 1)
    assert rejects == [] and len(items) == 1


def test_promote_all_rejected_leaves_reasons(tmp_path):
    """全拒也要点名：缺 meta / kind 不在白名单，拒因逐条可读。"""
    cout = tmp_path / "cache_out"
    _mk(cout, "no_meta.so", None)
    _mk(cout, "config.mk", {"name": "x", "kind": "tgz", "toolchain": {"gcc": "1"}})
    items, rejects = collect_promotables(cout, 1)
    assert items == [] and len(rejects) == 2
    assert any("缺 meta.json" in r for r in rejects)
    assert any("kind" in r for r in rejects)
    # 拒收件不许被顺手搬移/改名（纯判定纪律）
    assert (cout / "no_meta.so").is_file()


def test_promote_budget_caps(monkeypatch, tmp_path):
    """单件 ≤max_item_mb、总量 ≤per_task：超限点名拒收，前件已占满则后件截尾。"""
    import app.services.artifact_lib as al
    cout = tmp_path / "cache_out"
    import os
    meta = {"name": "n", "version": "1", "kind": "tgz", "toolchain": {"gcc": "12"}}
    # 稀疏文件判 size 不判内容（sha256 只过合格件，600KB 秒级）
    os.truncate(_mk(cout, "aa.tgz", meta), 600 * 1024)
    os.truncate(_mk(cout, "bb.tgz", meta), 600 * 1024)
    os.truncate(_mk(cout, "cc.tgz", meta), 2 * 1024 * 1024)
    monkeypatch.setattr(al, "get_cfg", lambda key, default=None, **kw: {
        "artifact_cache.promote_kinds": "whl,tgz,rpm,binary,so,a",
        "artifact_cache.max_item_mb": 1,        # 单件上限 1MB
        "artifact_cache.per_task_promote_mb": 1,  # 总预算 1MB
    }.get(key, default))
    items, rejects = collect_promotables(cout, 1)
    # aa 600KB 过闸；bb 使总量超 1MB → 截尾点名；cc 单件 2MB → 超上限点名
    assert [i["name"] for i in items] == ["aa.tgz"]
    assert any("超单任务晋升总量" in r for r in rejects)
    assert any("超上限" in r for r in rejects)


def test_promote_generic_name_renamed(tmp_path):
    """artifacts.tar.gz 这类通用名不许原样上货架：按名+版本规范化。"""
    cout = tmp_path / "cache_out"
    _mk(cout, "artifacts.tar.gz",
        {"name": "myapp", "version": "2.1", "kind": "tgz", "toolchain": {"gcc": "12"}})
    items, rejects = collect_promotables(cout, 1)
    assert items[0]["name"] == "myapp-2.1.tar.gz" and items[0]["renamed"]


def test_promote_missing_dir(tmp_path):
    items, rejects = collect_promotables(tmp_path / "nonexistent", 1)
    assert items == [] and rejects == []


# ===================== _cache_norms（hits/views 记账解析）=====================

def test_cache_norms_parsing():
    # 目录级/文件级均计；裸池根与 INDEX.md 表头不计；./cache 相对写法兼容
    assert _cache_norms("cp /work/cache/torch/x.whl /tmp") == {"torch"}
    assert _cache_norms("ls -la /work/cache/lsx") == {"lsx"}
    assert _cache_norms("cat /work/cache/ && cat /work/cache/INDEX.md") == set()
    assert _cache_norms("ls ./cache/node/") == {"node"}
