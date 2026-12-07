---
name: vllm-loongarch64-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  vLLM（上游 main 分支，CPU 后端）在龙芯 loongarch64 各 rpm 系发行版
  （openEuler 24.03 SP2/SP4、Loongnix Server 23.2/23.3、Kylin V11）的
  完整移植编译攻略。编 vllm、vllm-rs、碰到 cpu_extension.cmake 架构
  白名单、pydantic FailFast、manylinux_2_38、torch 选型、setuptools-rust
  静默 skip 时读这条。五单实战浓缩（3EEA7E/DFE638/9E70FC/AEACB5/8107E7）。
---

## 0. 一句话总纲

vllm 的 C++ 扩展（_C.abi3.so ~62MB）+ Rust 前端（vllm-rs ~60MB）是全部
难点；纯 python 部分无碍。核心姿势：**先修 cmake 架构白名单 → 语法预检
列全缺口 → torch 用 lpypi 官方 2.13 → rust 用货架件，一次点火**。
照抄本文的单据实测 110 分钟内完成；自由发挥的历史区间 86~240 分钟。

## 1. 开局三查（30 秒，替代 5 分钟散装探测）

```bash
# ① pip 必须 ≥24（lpypi 新 wheel 全打 manylinux_2_38 标签，
#    镜像自带 pip 23.3.1 直接 No matching distribution——8107E7 案 +492s）
python3 -m venv /work/build/venv && /work/build/venv/bin/pip install -q --upgrade "pip>=24"
# ② lpypi torch 最高可用版（当前答案见 §3，先自查防上游变动）
timeout 30 curl -s https://lpypi.loongnix.cn/loongson/pypi/+simple/torch/ \
  | grep -o 'torch-[0-9.]*-cp311[^"]*loongarch64\.whl' | sort -uV | tail -3
# ③ 货架 rust 工具链（免编 Rust 前置的钥匙）
ls /work/cache/rust/ 2>/dev/null   # 期望 rust-1.99.0-loongarch64-*.tar.xz（公共池，hits 已 4+）
cat /work/cache/INDEX.md | head -40
```

## 2. 源码补丁（唯一必改点，8 行）

`cmake/cpu_extension.cmake` 的架构检测白名单不含 loongarch64，
不改则 FATAL_ERROR。在 aarch64/riscv 分支后补（LoongArch 无
LSX/LASX 内核，走 scalar 回退即可）：

```cmake
elseif(CMAKE_SYSTEM_PROCESSOR MATCHES "^(loongarch64|loongarch32)$")
  message(STATUS "LoongArch64 detected: building scalar CPU backend")
  list(APPEND CXX_COMPILE_FLAGS "-march=loongarch64")
```
（原样 diff 见任务产物 source-changes.patch：T-20261204144541-8107E7
 仅 1 文件 +8 行，最干净版本；T-20261204095836-AEACB5 的 5 文件版
 含下述 FailFast/rust 缺件的源码级处理，已被本攻略 §5/§6 更优姿势取代）

其余缺口**不改源码**：cpu_wna16/int4/fp8 等 x86/RVV 专用内核在 scalar
回退路径下由编译器 #warning 提示、自动跳过（实测 rc=0）。

## 3. torch 选型定版（两单对撞出的结论，别再试错）

| 选项 | 判定 | 依据 |
|---|---|---|
| lpypi 官方 torch 2.13.0-cp311-manylinux_2_38 | **用这个** | numpy 2.x 世代自洽：numba 0.65/pillow 12.3/tokenizers 直接装，零 ABI 战（9E70FC/8107E7 双单验证）；自带 libgomp（torch/lib 实测） |
| 货架 dev torch 2.14.1a0+git5c48869 | 除非任务明确要 2.14 特性，**别用** | 它按 numpy 1.26.4 编，装上后全生态被迫钉旧：numba 要 numpy≤2.1、pillow≥13 永不满足、AEACB5 为此 +55→+88min 泥潭；且 vllm 上游 torch pin 按 platform_machine 白名单不含 loongarch64，用 2.13 完全合规（8107E7 METADATA 实测） |
| torch 2.16.0a0 货架件 | 更别用 | 更新≠更好，绑 python3.12 池且生态无对应件 |

安装姿势（先升级 pip，再装）：
```bash
/work/build/venv/bin/pip install "torch==2.13.0" "setuptools>=77,<81" \
  wheel "packaging>=24.2" "setuptools-scm>=8" "setuptools-rust>=1.9.0" ninja cmake
```

## 4. 构建段三板斧（顺序不可乱）

**① 语法预检（8107E7 发明，wheel 首出 214s 历史最快的原因）**
首编之前用真实编译 flags 对全部 CPU TU 做 `-fsyntax-only`：

```bash
V=/work/build/venv; TORCH=$($V/bin/python -c "import torch,os;print(os.path.dirname(torch.__file__))")
FLAGS="-O2 -g -DNDEBUG -std=gnu++20 -fPIC -fopenmp -DVLLM_CPU_EXTENSION"
INC="-I/work/src/csrc -isystem /usr/include/python3.11 -isystem $TORCH/include -isystem $TORCH/include/torch/csrc/api/include"
for f in csrc/cpu/*.cpp csrc/cpu/*.hpp csrc/cpu/sgl-kernels/*.cpp; do
  g++ $FLAGS $INC -fsyntax-only /work/src/$f 2>&1 | grep -m2 "error:" && echo "!! $f"
done
```
预检报的 error 集中在 x86/RVV 专用 TU——确认它们在 scalar 分支不参与
编译即可放行（cpu_extension.cmake 的 VLLM_EXT_SRC 列表为准）。这一步
把"编一个改一个"的循环压成零。

**② vllm-rs 前置（不装则 setuptools-rust optional=True 静默 skip，
wheel 缺件你都不知道——AEACB5 +4796s 案）**

```bash
dnf install -y perl-FindBin perl-IPC-Cmd perl-Time-Piece perl-ExtUtils-MakeMaker
# openssl-sys(vendored) 要 perl 全家；缺一条 cargo 就 101
mkdir -p /opt/rust && cd /opt/rust && tar xJf /work/cache/rust/rust-1.99.0-loongarch64-unknown-linux-gnu.tar.xz
./rust-1.99.0-loongarch64-unknown-linux-gnu/install.sh --prefix=/opt/rust/1.99
# ⚠ 禁用 pip/maturin 自动拉的 rustup 链：rustup 默认装最新 stable
#   (1.100+)，其 loongarch 规格给 ld 传 -Wl,--no-rosegment，龙芯系
#   binutils 2.41 不认 → 所有 rust build 依赖(pydantic-core/cbor2/
#   tokenizers)连环炸（8107E7 +5026s 实测）。锁货架 1.99 或
#   RUSTUP_TOOLCHAIN 指旧。装 lld 绕路实测 SIGSEGV，弃。
export PATH=/opt/rust/1.99/bin:$PATH
```

**③ 一次点火**

```bash
cd /work/src
VLLM_TARGET_DEVICE=cpu MAX_JOBS=$(nproc) \
VLLM_RS_BUILD_VERSION="$(/work/build/venv/bin/python -c "from setuptools_scm import get_version;print(get_version(root='.'))" 2>/dev/null | cut -d+ -f1)" \
/work/build/venv/bin/python -m pip wheel --no-deps --no-build-isolation -w /work/build/wheels .
# git describe 若因浅克隆无 tag 失败：先 git fetch --tags --depth=1
# origin && git fetch --deepen=800 origin main（一命令二连，别 ls-remote
# 四连试——平台 stage4a 修复在途，见 docs/TODO.md）
```
SETUPTOOLS_SCM 版本兜底：`export SETUPTOOLS_SCM_PRETEND_VERSION=0.35.0rc1.dev211` 可直接跳考古（值按 git log 日期定）。

## 5. lpypi 生态速查表（装验证环境直接用，含三颗实测雷）

| 包 | 可用姿势 | 雷（实测案号） |
|---|---|---|
| numba/llvmlite | `numba==0.65.0 llvmlite`（配 lpypi torch 2.13） | 配 dev torch 时被迫 0.61+numpy1.26（AEACB5）；numba 走 `--only-binary` 会拖 patchelf sdist 编译失败，直接 `--no-deps` 拿 whl |
| pillow | 钉 `pillow==12.3.0` cp311 loongarch64 whl | `>=13.0` 只有 sdist，47MB 下载抽风+meson 依赖（两单共踩 3 次） |
| tokenizers | `tokenizers==0.23.1/0.23.3` cp310-abi3 whl | 默认解析会挑 sdist 触发 rust 编译 → 死在 rosegment 雷（§4②），务必 `--no-deps` 显式装 whl |
| xgrammar/llguidance | lpypi 有 `xgrammar==0.2.9` abi3；llguidance 仅占位 0.0.1 | vllm requirements 按平台门控 x86/arm…，loongarch64 不在列 → 缺也正常，CLI 若硬 import 需平台侧门控补丁（AEACB5 backend_xgrammar 案） |
| msgspec/pybase64/setproctitle/watchfiles | 全部有 cp311 manylinux_2_38 whl | 老 pip 不识 2_38 标签=查无此包（§1①） |
| attrs | **装 `attrs`，别碰 `attr`** | lpypi 的 attr==0.3.2 是占位老包，装上 aiohttp 炸 "module 'attr' has no attribute 's'"（8107E7 +7710s 烧 10min） |
| huggingface_hub | `==2.5.0` 起（vllm 需 ResolvedRevision） | 2.4.x 报 ImportError（8107E7 +7565s） |
| triton | 有 git 构建件 3.4.0，但 loongarch CPU 后端不依赖 | requirements 门控不含 loongarch64，别装 |

## 6. pydantic FailFast 定论（写死，勿再逐版本试）

`python -m vllm.entrypoints.cli` 在 py3.11 容器必炸
`TypeError: unhashable type: 'FailFast'`。定性：pydantic≥2.12 的
FailFast 是带 eq 的 dataclass（`__hash__=None`）进了 Union 去重路径，
CPython 3.12+ 才有 unhashable_fallback 兜底。**跨架构缺陷**（x86 py3.11
同样命中，已核对 2.12.4/2.12.5/2.13.5/2.14.4 四版源码）。
处置定版：**不改 vllm 源码、不改交付 wheel**，验证环境放垫片：

```python
# /work/verify/shim/sitecustomize.py（核心两行）
import typing, pydantic
_orig = typing._remove_dups_flatten
def _safe(params):
    try: return _orig(params)
    except TypeError:
        seen, out = set(), []
        for p in params:
            try: key = hash(p)
            except TypeError: out.append(p); continue
            if key not in seen: seen.add(key); out.append(p)
        return tuple(out)
typing._remove_dups_flatten = _safe
```
运行带 `PYTHONPATH=/work/verify/shim`；RUN.md 必须把该垫片写成用户
步骤（否则起服务即崩）。长期正解是上游 pydantic/vllm 修，可提 PR。

## 7. 验证口径（定版：厚九件套 + 止损线）

干净 venv 依次断言（8107E7 verify.sh 结构）：
```
01 pip install 交付 whl      02 wheel 内件=LoongArch ELF
03 ldd _C 无缺失            04 import vllm（版本=METADATA）
05 import vllm._C/spinloop/fs_io_C
06 vllm CLI --help rc=0     07 vllm-rs --version
08 内核数值：rms_norm/silu_and_mul 对拍 maxdiff<1e-3
09 sampling：cpu_topk_sampling 语义断言
RESULT pass=N fail=0 即终局，PASS 后禁重跑（只允许 ELF/GLIBC 档案采集）
```
止损线（两单挤牙膏教训写死）：
- 夹具自身错误允许修 **2 轮**（8107E7 实测够用：漏 import/dtype/原地语义）
- 生态缺件类 FAIL 超 30 分钟未破 → 转 RUN.md"已知限制"，不算不过
- 全量依赖树安装必须后台化（nohup+rc 文件），前台干等>300s 即违规

## 8. 交付上架规范

```bash
mkdir -p /work/cache_out
cp /work/output/vllm-*.whl /work/cache_out/
cp <site-packages>/vllm/vllm-rs /work/cache_out/vllm-rs-<ver>-loongarch64  # 散件同步上货架（8107E7 首创，固化）
# meta 必带绑定字段（防混用，12-04 拍板）：
# {"name":"vllm", ..., "requires_torch":"2.13.0", "numpy_abi":"2.x",
#  "toolchain":{"python":"3.11.6","gcc":"12.3.0","glibc":"2.38","rust":"1.99.0"}}
```
meta.json 侧车文件名=交付物全名（引擎按全名剥），否则自动上架失败。

## 9. 耗时基线（五单实测，用于自校准）

| 案号 | 系统 | 结果 | 耗时 | 教训 |
|---|---|---|---|---|
| T-20261202103110-DFE638 | 23.2+dev torch | 墙钟处决 | >240min | 验证黑 hole 起点 |
| T-20261204095836-3EEA7E | 209 SP2 | 处决 | 240min | lpypi 慢+依赖圈 |
| T-20261203183743-9E70FC | SP2 | ✓ 薄5项 | 86min | 选型对+口径薄 |
| T-20261204095836-AEACB5 | 23.2+dev torch | ✓ 厚11项 | 206min | ABI 泥潭+FailFast 38min |
| T-20261204144541-8107E7 | 23.2+官方2.13 | ✓ 厚9项 | 180min | 三张新坑脸（pip tag/rustup/attr） |

照抄本攻略目标：**厚口径 ≤110min**（省的全是 §1/§5/§6 的重复探坑）。
