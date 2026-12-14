---
name: codex-loongarch64-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  OpenAI Codex CLI（codex-rs，Rust 巨型 workspace）在龙芯 loongarch64 的
  完整移植编译打包攻略。编 codex、碰 R_LARCH_B26 重定位越界、GNU ld 在
  thin-LTO 段假死、rust-lld thunk 不覆盖 crt/PLT、rusty_v8 无本架构件、
  seccompiler 缺 loongarch64 表、protoc-bin-vendored 不认本架构、
  codex 配国产 OpenAI 网关撞 wire_api=chat 已废——都读这条。实战浓缩
  （平台单 T-20261211173750-494CB7 撞墙 + 平台外续编成功，12-12 实测）。
---

## 0. 一句话总纲

codex 主二进制 .text ≈300MB **超 LoongArch B26 分支 ±128MiB 物理上限**，
链接器（ld/lld）谁都救不了——**唯一正解=开局即 no-LTO + opt-level=s +
panic=abort 把代码压回射程**，别先试上游默认 profile 烧一小时再回头。
其余四坑（v8 摘除、seccompiler fork、protoc 三级解析、wire_api=responses）
全有定式。照抄本攻略 约 40 分钟出包；自由发挥历史=平台单撞墙全损。

## 1. 开局四查（照做，30 秒）

```bash
# ① 版本基准：Cargo.toml 的 0.0.0 是占位，真实版要查 GitHub releases
curl -s https://api.github.com/repos/openai/codex/releases/latest | grep -m1 tag_name
# ② 货架 rust（官方 dist 站 ~1.5MB/s 会撞 execute 超时，必走货架）
ls /work/cache/rust/   # 期望 rust-1.99.x-loongarch64-unknown-linux-gnu.tar.xz
# ③ crates 直连极慢（实测 static.crates.io 42KB/s），fetch 前必配 USTC：
#    见 §3 cargo-home 配置
# ④ 目标 commit 在不在 tag 上（浅克隆常无 tag；describe 失败就查 GitHub API
#    取同日 rust-vX.Y.Z，别死磕 fetch --tags——tag-rescue 已知不可靠）
```

## 2. 环境与依赖（dnf 一把过）

```bash
dnf -q install -y gcc-c++ cmake openssl-devel libcap-devel zlib-devel \
  xz-devel clang llvm-devel make protobuf-compiler rust-ripgrep git
```
- 包名坑：**ripgrep 叫 rust-ripgrep**；ninja 没有（cargo 路线不需要）
- clang/llvm-devel = aws-lc-sys 的 bindgen 要 libclang（实测 aws-lc-sys
  v0.45 通用 C 回退路径在 loongarch64 可编，无需垫片）
- protobuf-compiler 25.1 顶替 protoc-bin-vendored（见 §4③）
- rust 装法：`tar xJf 货架件 && ./install.sh --prefix=/opt/rust/1.99.0`；
  上游 rust-toolchain.toml 钉 1.99.1，货架 1.99.0 实测可编（补丁级差）

## 3. fetch（约 20 分钟，必须镜像）

```toml
# /work/build/cargo-home/config.toml —— 独立 CARGO_HOME，不改系统
[source.crates-io]
replace-with = "ustc"
[source.ustc]
registry = "sparse+https://mirrors.ustc.edu.cn/crates.io-index/"
[net]
retry = 3
git-fetch-with-cli = true
```
- **必须先摘 v8 再 fetch**（见 §4②），否则卡在 chromium git 子模块 1h 无进展
- 1307 crates ≈ 3.5G registry；FETCH_RC=0 才算过

## 4. 源码补丁四件套（动手前全打完）

**① v8 摘除**（loongarch64 无 rusty_v8 预编译件，源码建 V8 需 depot_tools 数十 GB）：
`codex-rs/Cargo.toml` 删 `[workspace] members` 里 `"code-mode-host"`、
`"code-mode-runtime"`、`"v8-poc"` 三行 + `v8 = "=152.2.0"` 一行 +
`[patch.crates-io]` 的 `v8 = { git = ...rusty_v8... }` 一行。
依赖面已核实：codex 主 CLI/exec/proxy/sandbox/bwrap 都不依赖它们
（code-mode-host 是独立 bin，运行时按需查找；codex-core 用无 v8 的
codex-code-mode 纯 RPC 客户端）。后果=JS code mode 不可用，记已知限制。

**② protoc 三级解析**（protoc-bin-vendored 无 loongarch64 枚举，build.rs 直接炸）：
`code-mode-protocol/build.rs` 的 `protoc_bin_vendored::protoc_bin_path()?`
改 `$PROTOC 环境变量 → PATH 上 protoc → vendored 回退` 三级函数，
构建时 `PROTOC=/usr/bin/protoc`。本架构通用修法，别平台不受影响。

**③ seccompiler loongarch64 fork**（linux-sandbox 网络隔离 panic
`unsupported architecture`，seccompiler 0.5.0 枚举只有 x86_64/aarch64/riscv64）：
下载 seccompiler-0.5.0 源码放 `third_party/seccompiler/`，加四处：
- `backend/bpf.rs`：`pub const AUDIT_ARCH_LOONGARCH64: u32 = 258 | 0x8000_0000 | 0x4000_0000;`
- `backend/mod.rs`：TargetArch 加 `loongarch64` 变体 + get_audit_value +
  TryFrom 分支 + **use 导入别漏**
- `syscall_table/loongarch64.rs`：由目标机 `cpp -dM -include sys/syscall.h`
  展开取值生成；**loongarch64 走 generic ABI 的 __NR3264_* 别名**
  （mmap=222、fcntl=25、fstat=80…与 riscv64 表数值一致，交叉校验 0 冲突）
- codex `Cargo.toml` `[patch.crates-io]` 加 `seccompiler = { path = "../../third_party/seccompiler" }`；
  `linux-sandbox/src/seccomp.rs` 的 arch 分支加 `cfg!(target_arch="loongarch64")`
验收锚点：fork 后 `cargo test --lib --features json` **16 passed**（原版同批
在 loongarch64 上 7 failed）。integration_tests 里真 prctl 用例在容器内必
（Seccomp:2），不作验收依据。

**④ 版本注入**：打包传 `--package-version <rust-vX.Y.Z>`（源码树全是 0.0.0 占位）。

## 5. 构建（⚡ 核心铁律：直接上 no-LTO 减肥组合）

```bash
export CARGO_PROFILE_RELEASE_LTO=false        # 上游 thin：必死
export CARGO_PROFILE_RELEASE_OPT_LEVEL=s      # 体积 -30~40%，治 B26 主力
export CARGO_PROFILE_RELEASE_PANIC=abort      # 砍 unwind 表再 -10~15%
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
export CARGO_PROFILE_RELEASE_DEBUG=0
export RUSTFLAGS="-C link-arg=-fuse-ld=lld"   # lld 有 B26 thunk，bfd 没有
PATH=/opt/rust/1.99.0/bin:$PATH CARGO_HOME=/work/build/cargo-home \
PROTOC=/usr/bin/protoc cargo build --release --bin codex --bin codex-exec-server \
  --bin codex-responses-api-proxy --bin codex-linux-sandbox --bin bwrap -j 64
```

**为什么必须这样（两小时的实测尸检链，别再走）**：
1. 上游默认 thin-LTO：`ld`+liblto_plugin 单线程符号解析 **108 CPU-分钟
   RSS 10GB 零输出**（假死不是死循环，RES 涨到顶就是白烧）
2. 换 lld 保 thin-LTO：`relocation R_LARCH_B26 out of range`（LTO 合并后
   单对象超分支范围）
3. no-LTO 保 opt-level=3：编完了**链接照样 B26**（aws-lc-sys bcm.o 距离
   226MB）——证明这不是 LTO 问题，是 .text 300MB+ 对 ±128MiB(B26=26位×4字节)
   的物理矛盾，**任何链接器布局参数都治不了体积**
4. lld 的 thunk 有盲区（crtbeginS→__cxa_finalize、onig→free 实测不覆盖）
5. **终解=opt-level=s + panic=abort 压 .text 回射程**：11m12s 全量出
   401MB 主二进制，B26 一次清零。实测 opt=3 死透、opt=s 全活。

代价（记已知限制）：panic 不再 unwind、跨模块内联少、体积略大于 opt=3 理想值。

## 6. 打包（canonical 布局，rpm+tar 双出）

上游 `scripts/build_codex_package.py` 的 TARGET_SPECS **不含 loongarch64**，
且 layout.py 强制要 codex-code-mode-host（我们无 v8）——照它规格手搓：

```
codex-package-loongarch64-unknown-linux-gnu/
├── bin/{codex, codex-exec-server, codex-responses-api-proxy, codex-linux-sandbox}  # strip 后
├── codex-resources/bwrap
├── codex-path/rg                    # 取系统 rust-ripgrep 14.1.0（DotSlash 清单无本架构）
└── codex-package.json               # layoutVersion:1, target:loongarch64-unknown-linux-gnu,
                                     # entrypoint:bin/codex, execServer:bin/codex-exec-server
```
- rpm 装 `/opt/codex` 整树 + `/usr/bin` 四软链（layout 靠
  /proc/self/exe 往上找 codex-package.json，bin 不能摊平）
- spec 铁律：`AutoReqProv: no`（纯二进制包最干净，断掉假依赖扫描全家）、
  `%global debug_package %{nil}`（**注意 openEuler rpmspec 对裸
  `%debug_package %{nil}` 行有解析怪癖，用 %global 形式**）、全 ASCII
- tar.gz 放 SOURCES 要在 rpmbuild **同一条命令内**完成（rpmbuild 会清
  SOURCES/，分两条命令=第二次 %prep 找不到 Source0，12-12 实测踩中）

## 7. 验收三件套 + 网关实测

```bash
timeout 30 ./codex --version                       # codex-cli 0.0.0 即对（占位版）
timeout 30 ./codex exec --help >/dev/null          # 打印用法
HOME=/tmp/x ./codex exec "hi" 2>&1 | head -2       # 未登录→不假成功（上游口径）
```
国产网关接法（token-plan/qwen 实测通过）：
`~/.codex/config.toml`：
```toml
model = "qwen3.8-flash"
model_provider = "qwen"
[model_providers.qwen]
base_url = "https://.../compatible-mode/v1"
env_key = "QWEN_API_KEY"
wire_api = "responses"     # ← 必须！v0.177 起 "chat" 已删，配 chat 直接启动报错
```
Model metadata not found 警告无害（回退元数据）。

## 8. 快速产出参数表（照抄）

| 项 | 值 |
|---|---|
| 工具链 | 货架 rust 1.99.0（上游钉 1.99.1 可替） |
| 源码 | openai/codex main@（查 rust-vX 对应 commit） |
| 关键 env | LTO=false OPT=s PANIC=abort CGU=16 RUSTFLAGS=-fuse-ld=lld PROTOC=/usr/bin/protoc |
| 全程用时 | 实测 fetch 20min + 全量 11min + 打包 5min ≈ **40 分钟** |
| 交付物 | codex-package-*.tar.gz（strip 后 ~86M）+ .rpm（~60M） |
| 已知限制 | 无 code-mode-host(JS)、panic=abort 语义、app-server 未独立打包 |