---
name: bazel-loongarch64
type: layer1-infra
allowed-tools: [execute, read_file]
description: |
  Bazel 生态在 loongarch64 的通用构建经验。触发词：bazel、自举 bazel、compile.sh、
  platforms/cpu、override_repository、HOST_CONSTRAINTS、rules_go、rules_java、
  foreign_cc、yq/buf/llvm/cargo-bazel 下载 404、Envoy/tensorflow/grpc 等 bazel 工程开工前。
  覆盖：bazel 自举全流程、宿主 CPU/平台表缺失的通用修法、宿主工具与预编译件断供的
  三类处置、工具链/链接类通用坑、进程与调试纪律。
---

# Bazel 生态 on loongarch64（通用经验合集）

> 来源：12-17 两单完整成功实测（bazel-7.7.1 自举 1h55m / Envoy 3h50m）。
> 本篇只收**任何 bazel 工程都会撞**的通用坑；某工程专属（依赖树、源码修法）归专篇。

## 0. 大前提：loongarch64 = bazel 世界的"未枚举架构"

bazel 及其规则生态按**平台白名单**放行，loongarch64 普遍缺席。所有坑归结为四类，
看到症状先归类再查对应节：

| 类别 | 症状模式 | 通用处置 |
|---|---|---|
| A 架构枚举缺失 | `no such target '@platforms//cpu:loongarch64'`、cpu 被认成 piii/unknown | §1 |
| B 宿主工具断供 | `*_linux_loong64` 下载 404（yq/buf/clang/cargo-bazel/cmake 预编译件上游全不发） | §2 |
| C 预编译 toolchain 断供 | remotejdk/llvm 无本架构件 → toolchain 全拒 | §3 |
| D 构建 flag 与本机工具链不匹配 | gold 不存在、-Werror 排序、fission 注入 bfd 不认的选项 | §4 |

以下全部按从零口径写（取货动作本身平台 prompt 每单已注入，不重复）。

## 1. A 类：宿主 CPU 与平台表（platforms override 配方，逐字）

**现状**：`@platforms`（1.0.0 实测）`cpu/BUILD` 无 loongarch64 constraint_value；
`host/extension.bzl` 的 `_translate_cpu()` 白名单亦无 → 生成的
`HOST_CONSTRAINTS = ['@platforms//os:linux']` **没有 cpu 约束**。bazel 本体
`CPU.java` 枚举同样缺席（`--cpu` 落 piii、输出目录 `bazel-out/unknown-opt`）——
这两项**不修也能正常构建**（实测 C++/Java 产物均为 LoongArch ELF），但任何
`select({"@platforms//cpu:loongarch64": ...})` / `target_compatible_with` 会走空或落 default。

**修法（不改 bazel 本体，override 两个仓库即可）**：

```bash
# platforms：原树 + cpu/BUILD 追加一行
constraint_value(name = "loongarch64", constraint_setting = ":cpu")
# host_platform：手写整树只有 3 个文件
# constraints.bzl 逐字：
HOST_CONSTRAINTS = ['@platforms//os:linux', '@platforms//cpu:loongarch64']
# BUILD.bazel: exports_files(["constraints.bzl"])
# WORKSPACE:   workspace(name = "host_platform")
```
```
--override_repository=platforms=<dir> --override_repository=host_platform=<dir>
```
验证：hello 工程加 `target_compatible_with=["@platforms//cpu:loongarch64"]` → build 通。

**rules_go 平台表**（Go 相关工程必撞）：`go/private/platforms.bzl` 的 GOOS_GOARCH
加 `("linux", "loongarch64")`。注意**版本要跟你工程钉的对上**（bazel 7.7.1 自举链钉
0.39.1，Envoy 钉 0.60.0；0.60.0 另需看 mode.bzl/sdk.bzl 的平台表）。下载 rules_go
源时 releases 页 **tar.gz 404，只发 `.zip`**（`rules_go-v{ver}.zip`）。

## 2. B 类：宿主工具下载断供的三种通用处置

依赖图里凡是 `repository_rule` 按 `uname -m` 拼 URL 下载宿主二进制的（aspect_bazel_lib 的
yq、rules_buf 的 buf、toolchains_llvm 的 clang、rules_rust 的 cargo-bazel、
rules_foreign_cc 的预编译 cmake——实测 **loong64 全部 404**），三选一：

1. **自建喂 override**（工具真需要时）：go 类工具用任一可用的 loong64 go
   （go.dev 官方有 loong64 构建；龙芯 ftp 件按 loongarch64-arch §5 挑轨）直接
   `go build`（yq 实例见 envoy 专篇；纯 Go 无 C 依赖，~5min）。⚠ 钉版可能编不过——
   老版本依赖的 `golang.org/x/sys` 早于 loong64 支持（yq 4.24.4 即此例），
   **升到 x/sys ≥ v0.22 对应的工具版本**即可；
2. **stub 空仓库**（fetch 期被 eager 求值但产物其实不用）：override 成一个空
   repository + 空 register 宏。判别法：先 `--nobuild` 跑分析，看该仓库目标是否
   进入最终依赖图；
3. **改用宿主系统件**：rules_foreign_cc 的 built 工具链从源码编 cmake 会 bootstrap 失败
   （它把 CC=gcc 塞给 C++ 探测）、自带 pkg-config 0.29.2 的 config.guess 是 2015 年的
   （认不出 loongarch64）。处置逐字：
   ```python
   rules_foreign_cc_dependencies(register_built_tools=False,
                                 register_built_pkgconfig_toolchain=False)
   ```
   → 走 preinstalled_toolchains() 用宿主 cmake/ninja/make/pkg-config。

**fetch 期陷阱**：有的仓库规则在 **fetch 阶段就 execute 工具**（如 Envoy 的 @envoy_repo
跑 yq）——这类不修则 WORKSPACE 求值直接崩，走不到编译，优先级最高。

## 3. C 类：JDK toolchain（rules_java 全配方）

loongarch64 无任何 remotejdk 预编译件 →凡 `.bazelrc` 钉 `--java_runtime_version=remotejdk_NN`
的都全拒。通用三 flag（可写进交付包 `/etc/bazel.bazelrc` 让下游开箱可用）：
```
build --java_runtime_version=local_jdk
build --tool_java_runtime_version=local_jdk
build --extra_toolchains=@local_jdk//:all
```
第三条不可省：`java_runtime_version` 只管 runtime，**编译** toolchain 由
`java_language_version` 选，默认配置硬指 remotejdk_NN；`@local_jdk//:all` 为
language level 8..N 各生成宿主 JDK 版 default_java_toolchain。
另 `--java_runtime_version=21` 这种**写数字**也和 local_jdk 生成的 config_setting
（`local_jdk`/`21.0.12`/`local_jdk_21.0.12`）全不等 → 只认 `local_jdk` 字面量。

**rules_java jni 静默坑**：`toolchains/BUILD` 的 `cc_library(jni)` select 只枚举
aarch64/x86_64，loongarch64 落 default **空列表**——不报架构错，编到 C++ 才炸
`jni_md.h: No such file`。override 树给 hdrs/includes 两个 select 各补：
```python
"@bazel_tools//src/conditions:linux": [":jni_md_header-linux"]   # hdrs
"@bazel_tools//src/conditions:linux": ["include/linux"],          # includes
```
（select 最长匹配语义，具体 CPU 分支仍优先。）

## 4. D 类：链接/告警 flag 与本机工具链

- **fission 注入 gold-only 选项（★最隐蔽）**：bazel unix 工具链默认 `--fission` /
  `--features=per_object_debug_info` 会带 `-Wl,--gdb-index`，**只有 gold/lld 认**；
  本架构发行版常只有 ld.bfd → 链接动作全失败，若受害者是 configure 探测式构建
  （autotools/foreign_cc），表现为**所有特性静默判 no**，报错点漂到很远的
  重定义/缺头处。定位法：把它打印的 LDFLAGS 原样在 /tmp 复跑 gcc。处置：
  `--fission=no --features=-per_object_debug_info`（-c opt 本无 debug 收益）。
- **静态 libstdc++ 缺 -lm**：`BAZEL_LINKLIBS=-l%:libstdc++.a` 时 libstdc++.a 引用的
  `floor` 等要手动带 `--action_env=BAZEL_LINKOPTS=-lm`（上游常靠别的 config 顺手带的，
  拆 config 时会丢）。
- **`--copt=-Wno-error` 压不住目标级 -Werror**：GCC 后者胜出，工程若用
  `envoy_copts()` 类宏给每目标追加 `-Wall -Wextra -Werror`，全局 copt 排前面无效。
  对外部依赖可用 `--per_file_copt=.*@-Wno-error`（排最后）——但它改变所有 action key、
  打爆磁盘缓存（万级动作重编 30-40min），**误报只剩一两处时直接改源码更划算**。
- gcc/clang 差异三兄弟（上游 CI 用 clang 不暴露）：`NoDestructor` 花括号重载歧义
  （实参写显式临时量）、`-Wredundant-move`（`return std::move(局部)` 改 `return 局部`）、
  模板丢弃分支里的 `static_assert(false)`（GCC 按标准必须检查，改
  `static_assert(sizeof(T)==0)`）。详见 envoy 专篇逐字例。

## 5. bazel 本体自举（~2h 全流程）

```bash
export JAVA_HOME=/usr/lib/jvm/java-21-openjdk      # bazel 7.x compile.sh 硬要 21
export BAZEL_DEV_VERSION_OVERRIDE={ver}            # 不设：产物无 build-data.properties →
                                                   # bazel_features 误判 dev 版注入 Bazel8 的
                                                   # macro 符号 → 加载崩；--version 也会空
curl -sLO https://github.com/bazelbuild/bazel/releases/download/{ver}/bazel-{ver}-dist.zip
unzip -q bazel-{ver}-dist.zip && cd bazel-{ver}    # dist 包含依赖镜像（repository_cache，
                                                   # rules_go zip 也在里面，可免外拉）
```

**flag 注入唯一正道**：`compile.sh` 不转发命令行参数（无 `"$@"`，多余参数静默丢）——
一切 build 侧参数走 `EXTRA_BAZEL_ARGS`；启动侧走 `BAZEL_DIR_STARTUP_OPTIONS`。

```bash
export EXTRA_BAZEL_ARGS="--override_module=rules_go=<补丁树> \
  --override_repository=rules_java=<补丁树> --java_runtime_version=local_jdk \
  --tool_java_runtime_version=local_jdk"
```

**两阶段调试法（最大时间节省）**：第一阶段 javac（libblaze.jar ~96MB）~9min 且
VERBOSE=no 无输出。把第一阶段单独编到固定 OUTPUT_DIR（自写脚本），之后复用同一
output_base 只重跑分析/后续阶段 → 报错迭代从 21min 降到 1min。**先拆阶段再修错**。

**干净版本号**：dist 包无 `.git` → 默认出 `bazel {ver}- (@non-git)`；复跑时
`EMBED_LABEL={ver}`（上游 release 同款）。以自举二进制作 `BAZEL=` 复跑时注意
compile.sh 的 `--rc_source=/dev/null` 只在第一阶段分支生效 → 用
`BAZEL_DIR_STARTUP_OPTIONS="--noworkspace_rc --nohome_rc --nosystem_rc --output_user_root=<新目录>"`
屏蔽（否则工程 .bazelrc 把 remotejdk 拉进解析即崩，见 §3）。

## 6. 进程纪律：PID1 不 reap → 僵尸 server rc=36

平台容器 PID1 是 `sleep infinity`，bazel server 被杀后留 `Zs <defunct>`，
bazel 判定旧 server 存活 → `FATAL: Attempted to kill stale server ... did not die`
（rc=36）。三条纪律：
1. **绝不前台跑长 bazel**（timeout 杀客户端会连带打死 server 触发本坑）——一律
   `setsid nohup bash -c '...; echo $? > rc'` + rc 文件轮询；
2. 同一 output_base 同时只留一个客户端；
3. 卡死恢复：`rm -rf <output_base>/server <output_base>/lock`——external/ 与
   action_cache 保留，依赖不重编（实测恢复后 5min 回到断点）。
**output_base 全程复用不清**是增量重编（几十分钟级全流程缩到 5-15min/轮）的唯一保障。

## 7. 交付纪律与 rpm 要点

**大工程边做边抢救中间产物**（bazel 二进制、rules 补丁树一旦产出立刻备份到交付/晋升位）
——DD3A21 血泪：超时击毙时容器里 2h 自举产物全部陪葬，平台只带走了 BUILD_NOTES。
本篇 §1-§5 的配方保证任何情况都能从零重造，备份只是省时间。
rpm 要点：Requires 写 `java-21-openjdk-headless`（上游 fedora spec 的 1.8 是 2017 陈旧值；
⚠ loongnix 23.2/23.3 源无此包名——目标系统缺时选件前先核 loongarch64-arch §7 基线表）；
装 `/usr/bin/bazel`（上游 wrapper）+ 版本化真二进制 `bazel-{ver}-linux-loongarch64`；
补全用 `scripts/generate_bash_completion.sh` 以新二进制生成；spec 前缀听上游默认
（/usr/bin、/etc）。验证三件套：rpm 装临时 root / `--version` / cc+java 最小工程各
一次真实 build+run。
