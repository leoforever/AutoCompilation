---
name: envoy-loongarch64-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  Envoy（envoyproxy/envoy，bazel 工程）loongarch64 源码构建与交付（从零全流程，
  不依赖任何预置件）。触发词：envoy、envoy-static、distroless、proxy_wasm、
  boringssl target.h、brotli model attribute、extensions_build_config、envoy 打包 rpm。
  通用 bazel 生态坑先读 generic/bazel-loongarch64；架构事实见 generic/loongarch64-arch。
  来源：12-17 C476AA 单编译成功实测（3h50m，envoy-static 72MB+rpm，TLS/转发全验）。
---

# Envoy on loongarch64（1.38.3 实测全程）

> 本篇=Envoy 工程自身的完整构建过程经验。通用类坑（platforms override、JDK toolchain、
> foreign_cc、yq 自建方法、rc=36、两阶段调试）**只指路不重复**，看
> `generic/bazel-loongarch64` §1-§6；此处只记 Envoy 特有的依赖树、源码修法与配方原件。
> 以下即从零口径。

## 0. 开工判定

- **任务名叫 distroless 不要慌**：那是上游镜像发布形态（Dockerfile-envoy 的
  envoy-distroless 阶段）。编译容器无 docker，按"envoy-static 二进制 + rpm 交付"落地，
  BUILD_NOTES 写明语义解释。
- **这是小时级工程**（无预置件全程 5-6h 级）：先照 §2/§3 把全部补丁/flag 预置完再发起
  首轮，不要裸跑 build1 撞一个修一个——12-17 前单（DD3A21）裸跑 6 轮被 4h 超时击毙，
  所有错误本轮已在 §3 全集记录。
- 版本耦合：本篇实测基线 **Envoy 1.38.3 + bazel 7.7.1 + rules_go 0.60.0 + platforms 1.0.0**。
  换 Envoy 版本先 `grep bazel/repository_locations.bzl` 核对 rules_go/rules_java 钉版，
  再按 §3 各项重查对应文件（尤其 rules_go 的 platforms.bzl/mode.bzl/sdk.bzl 三处）。
- 工具链路线**不是** `--config=gcc`（旧稿错误，实测证伪）：该 config 含
  `-fuse-ld=gold`（Kylin V11 无 gold）且 rbe host_platform 钉死 x86_64 路径——它是
  RBE/Docker x86_64 专用。正确路线：bazel 自动探测的 @local_config_cc + 只借 libstdc++。

## 1. 前置（从零）

```bash
# ① bazel 7.7.1：按 generic §5 自举（~2h）。JDK21——Kylin V11 烘焙镜像已预装
#    （BiSheng 21.0.12）；裸系统 dnf -y install java-21-openjdk-devel
# ② dnf -y install libstdc++-static jq   # Envoy 实测的两个增量依赖：
#    libstdc++.a 供 --config=libstdc++ 静态链；jq 是构建脚本运行要
# ③ yq 宿主件：按 loongarch64-arch §5 取 loong64 go（go.dev 官方构建亦可），
#    自建配方见 §2 yq 条（钉版 4.24.4 编不过，换 4.44.3）
```
glibc 2.38 / gcc 12.3.1 / 32 核 / 254G 内存实测档位；`ld` 仅 ld.bfd（链接峰值
RSS ~48GB，小内存机 OOM）。

## 2. user.bazelrc 配方原件（首轮即挂齐；照抄可用）

```
build:loong --config=libstdc++
build:loong --repo_env=CC=gcc --repo_env=CXX=g++
build:loong --action_env=BAZEL_LINKOPTS=-lm
build:loong --action_env=BAZEL_HOST_LINKOPTS=-lm
build:loong --fission=no --features=-per_object_debug_info
build:loong --define wasm=disabled --define tcmalloc=disabled
build:loong --override_repository=platforms=/work/build/deps/platforms-loongarch
build:loong --override_repository=host_platform=/work/build/deps/host_platform-loongarch
build:loong --override_repository=io_bazel_rules_go=/work/build/deps/rules_go-0.60.0-loong
build:loong --override_repository=yq=/work/build/deps/yq-local
build:loong --override_repository=envoy_rust_crate_index=/work/build/deps/stub-rust
build:loong --override_repository=base_pip3=/work/build/deps/stub-pip
build:loong --override_repository=dev_pip3=/work/build/deps/stub-pip
build:loong --override_repository=fuzzing_pip3=/work/build/deps/stub-pip
build:loong --override_repository=llvm_toolchain=/work/build/deps/stub-llvm
build:loong --override_repository=remotejdk21_linux_toolchain_config_repo=/work/build/deps/jdk21-local
common --output_base=/work/build/ob1
```
override 树内容物与配方：
- **platforms / host_platform**：逐字见 generic §1；
- **io_bazel_rules_go**：0.60.0 树，`go/private/platforms.bzl` GOOS_GOARCH 加
  `("linux","loongarch64")`，另 `mode.bzl`/`sdk.bzl` 的平台 dict 各补 loong 条目
  （0.60.0 与自举链的 0.39.1 **不同版，别拿错树**）；
- **yq**：目录=`yq` 二进制 + BUILD.bazel
  `filegroup(name="yq", srcs=["yq"], visibility=["//visibility:public"])`。
  二进制用 go 自建：`git clone --branch v4.44.3 https://github.com/mikefarah/yq &&
  go build -o yq ./cmd`（~16MB，纯 Go 无 C 依赖）。⚠ **勿用 Envoy 钉版 v4.24.4**——
  其依赖 `golang.org/x/sys` 早于 loong64 支持（`undefined: Timespec`），
  需 x/sys ≥ v0.22 对应的新版；fetch 期 @envoy_repo 直接 execute yq，缺它 WORKSPACE 即崩；
- **stub-rust/pip/llvm**：空 `WORKSPACE`/`MODULE.bazel` + 一个空 `repository_rule` 宏——
  只为让 eager 求值通过（`bazel/dependency_imports_extra.bzl` 第一行就 load
  `@envoy_rust_crate_index//:defs.bzl`；toolchains_llvm 注册即拒 loong）；
  rust/pip 目标 envoy-static 主链不构建，stub 安全；
- **jdk21-local**：指宿主 BiSheng 21 的 java_runtime 仓库（绕 `.bazelrc` 全局钉的
  `--java_runtime_version=remotejdk_11`；generic §3 的三 flag 是等效替代）。

## 3. 源码改动全集（7 处，逐字）

`bazel/dependency_imports.bzl`：
- 注释 `rules_buf_toolchains(...)`（buf 仅 API lint 用，envoy-static 不需要；
  它 fetch 期即报 `Unsupported operating system or cpu architecture`）；
- `rules_foreign_cc_dependencies(register_built_tools=False,
  register_built_pkgconfig_toolchain=False)`（generic §2-3）。

`bazel/repositories.bzl`：`_brotli()`/`_boringssl()` 各挂
`patch_args=["-p1"], patches=["@envoy//bazel:<name>-loongarch64.patch"]`。

两个 patch 原件：

**bazel/brotli-loongarch64.patch**（根因：loong gcc 支持 model 属性但只认 LP64 取值，
x86 的 `small` 直接报错——通用事实见 loongarch64-arch §1）：
```diff
--- a/c/common/platform.h
+++ b/c/common/platform.h
@@ -665,7 +665,7 @@
-#if BROTLI_GNUC_HAS_ATTRIBUTE(model, 3, 0, 3)
+#if BROTLI_GNUC_HAS_ATTRIBUTE(model, 3, 0, 3) && !defined(__loongarch__)
 #define BROTLI_MODEL(M) __attribute__((model(M)))
```

**bazel/boringssl-loongarch64.patch**（target.h 架构枚举表缺 loong →
`#error "Unknown target CPU"`，移植四件套第②件的标准补法见 loongarch64-arch §3；
BoringSSL 无 loong asm → 走可移植 C，实测 `__uint128_t` 含除法可用）：
```diff
--- a/include/openssl/target.h
+++ b/include/openssl/target.h
@@ -45,6 +45,11 @@
 #elif defined(__riscv) && __SIZEOF_POINTER__ == 4
 #define OPENSSL_32_BIT
+#elif defined(__loongarch_lp64)
+#define OPENSSL_64_BIT
+#define OPENSSL_LOONGARCH64
```

`source/extensions/extensions_build_config.bzl` 删 **26 项**（上游无 loong 端口，
修不了只能裁；原文件先备份）：
- wasm(9)：access_loggers.wasm / bootstrap.wasm / filters.http.wasm /
  filters.network.wasm / stat_sinks.wasm / wasm.runtime.{null,v8,wamr,wasmtime}
- lua(3)：string_matcher.lua / filters.http.lua / router.cluster_specifier_plugin.lua
- dynamic_modules(13)：access_loggers / clusters / bootstrap / matching.matchers /
  matching.inputs / filters.listener / filters.udp_listener / filters.network /
  filters.http / tracers / upstreams.http / tls.cert_validator / load_balancing_policies
- dns(1)：network.dns_resolver.hickory
（LuaJIT 无 loong 后端；v8/wamr/wasmtime 无本架构件；dynamic_modules 依赖 Go/Rust SDK。）

三处 C++ 源码修（都是 clang 不报、gcc12 报，generic §4 三兄弟的 Envoy 实例）：
1. `source/extensions/filters/http/mcp_json_rest_bridge/mcp_json_rest_bridge_filter.cc`：
   `NoDestructor<flat_hash_set<...>>({...})` 歧义 → 实参改显式临时量
   `NoDestructor<...>(absl::flat_hash_set<absl::string_view>{...})`（全仓 NoDestructor
   仅 3 处，此 1 处中招）；
2. `source/common/config/datasource.h:252`：`return std::move(ret);` → `return ret;`
   （-Werror=redundant-move；ret 是局部变量同类型，隐式 move+拷贝消除，语义等价）；
3. `source/server/admin/prometheus_stats.cc:149`：if constexpr 丢弃分支里
   `static_assert(false, ...)` → `static_assert(sizeof(StatType) == 0, ...)`
   （GCC 按标准必须检查丢弃分支；全仓 static_assert(false 仅 1 处）。
⚠ 这三处**不能用 --copt -Wno-error 顶替**——envoy_copts() 给每目标追加 -Werror 排在
全局 copt 之后（实测 -s 命令行第 33 位 vs 第 237 位），GCC 后者胜出（generic §4）。

## 4. 构建节奏（14 轮实录，用于排错对照）

```bash
cd /work/src && setsid nohup bash -c '
bazel-7.7.1 build --config=loong //source/exe:envoy-static \
  > /work/build/r.log 2>&1; echo $? > /work/build/r.rc' &
```
纪律（generic §6）：不前台跑；同 output_base 单客户端；卡死删 ob1/server+ob1/lock。

轮次实录：r1-r4 `--nobuild` 过 fetch+分析（每轮修一类：rules_buf→llvm stub→jdk
override→全绿 1209 packages/58,120 targets）；r5-r10 编译逐个点亮
（brotli patch→boringssl patch→pkgconfig→**liburing 探测全 no=fission 坑**→
cel-cpp 缺 -lm→cmake bootstrap）；r11 首破 14,180/15,530（36.9min）后三轮各修
一处 C++（§3 的 1/2/3）；**r14 成功 32.2min**（851 actions 增量；最后
`Linking source/exe/envoy-static` 单步 ~9min，ld.bfd 造 loongarch thunk）。
每轮 bazel 自身报错时间 5-40min，增量靠 ob1 不清。

## 5. 交付与验收（实测口径）

1. **strip 必做**：Envoy 对 opt 注入 `-ggdb3`，未 strip 5.1GB → strip 后 72MB
   （原件另存）；
2. 三件套+：`file`/`objdump -f` LoongArch 标记；`--version`（串含 commit+1.38.3+
   BoringSSL）；`--mode validate`；**真实起服务**——HTTP 转发 `curl` 后查 `/stats`
   的 downstream_rq_2xx 计数吻合；TLS 用 `openssl s_client` 验 **TLS1.3 握手**
   （同时证明 boringssl patch 可用）；`/ready` LIVE；
3. 反向验证：裁掉的 Lua 扩展塞进配置 → validate 报 INVALID_ARGUMENT（证明裁干净）；
4. rpm：spec `%build` 为空（bazel 在包外完成，勿在包内重编）拷 strip 产物；
   `AutoReqProv: no`（静态 libstdc++ 会触发无意义强依赖探测）；rpm2cpio 解包后
   **用 rpm 内件再跑一遍起服务**；
5. 全量 ldd 扫描：对 output+rpm 解包树所有可执行/.so 跑 `ldd|grep "not found"`
   要求为空（非抽样）；
6. 已知限制照录 BUILD_NOTES：glibc≥2.38 动态依赖（非完全静态）、无本架构 asm 加速、
   tcmalloc disabled、26 扩展裁除、未跑上游测试套件（数小时级且大量用例依赖被裁扩展）。

## 6. 时间预算

无预置件全程 ≈ **5-6h**（bazel 自举 2h + 预检造 override ~1h + fetch/分析含修错 ~1.2h
+ 编译循环 ~1.5h + 打包验收 ~20min）。有 bazel/树现货 ≈ 4h（C476AA 实测 3h50m，
14065s 距 14400s 死亡线只差 335s）。**超时上限 <6h 别接本单**。
