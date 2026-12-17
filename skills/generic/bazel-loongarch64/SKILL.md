---
name: bazel-loongarch64
type: layer1-infra
allowed-tools: [execute, read_file]
description: |
  Bazel 在 loongarch64 上的取货与自举配方（无预编译件现实）。触发词：bazel、
  自举 bazel、bazel-7.7.1、compile.sh、Envoy/tensorflow/任意 bazel 工程开工前。
  覆盖：预编译件检索结论、dist.zip 自举三关（JDK21 / BAZEL_DEV_VERSION_OVERRIDE /
  rules_go loongarch64 补丁）、产物入库纪律。
---

# Bazel on loongarch64（检索结论 + 自举配方）

> 来源：12-17 Envoy v1.38.3 / Kylin V11 单实测（三关全踩通，bazel 7.7.1 自举成功，
> 4h 超时前已推进到 Envoy 依赖攻坚）。凡工程 `.bazelversion` 钉了 bazel 版本都适用本篇。

## 0. 先查货架和源（5 分钟内定性）

```bash
ls /work/cache/bazel* 2>/dev/null          # ① 货架有自举好的件 → 直接用，跳过全篇
# ② 预编译件检索（12-17 全量实测结论，别重复考古）：
#   releases.bazel.build       —— 只有 x86_64/aarch64/darwin/windows，无 loongarch64
#   loongnix-server 23.3 rpm 源 —— 无 bazel 7.x
#   loongnix 25 deb 源          —— 仅 bazel-bootstrap 4.2.3（太老，Envoy 等 7.x 工程不可用）
#   openEuler loongarch64 各镜像站 —— 无可用 7.x
# 结论：bazel ≥7 在 loongarch64 一律走 §1 自举，不要再翻源。
```

## 1. 自举（bazel-{ver}-dist.zip + compile.sh）

```bash
# JDK：bazel 7.x 编译脚本硬性要 21（buildenv.sh: JAVA_VERSION=${JAVA_VERSION:-21}）
dnf -y install java-21-openjdk-devel    # deb 系: openjdk-21-jdk
export JAVA_HOME=/usr/lib/jvm/java-21-openjdk

# dist 包（257MB，含全部源码+依赖镜像）
curl -sLO https://github.com/bazelbuild/bazel/releases/download/{ver}/bazel-{ver}-dist.zip
unzip -q bazel-{ver}-dist.zip && cd bazel-{ver}
```

### 三关必过（每关的报错原文都记下来，看到即知是它）

**关① JDK 版本**
`JDK version (1.17) is lower than 21, please set $JAVA_HOME` → 装 21 并指 JAVA_HOME（上面已做）。

**关② bazel_features 误判 dev 版**
症状：`bazel_features_globals/globals.bzl:4:13: name 'macro' is not defined`
根因：自举跑的是 libblaze.jar，产物无 build-data.properties →
`native.bazel_version=""` → bazel_features 把空版本当"999999.999999 dev"→
注入 Bazel 8 才有的 `macro` 全局符号 → Bazel 7 的 Starlark 没有它 → 加载崩。
**处置（不改一行源码）**：
```bash
export BAZEL_DEV_VERSION_OVERRIDE={ver}   # BlazeVersionInfo.getVersion() 认这个环境变量，专为 bisect/自举留的口子
```

**关③ rules_go 无 loongarch64 平台**
症状：`no such target '@@rules_go~//go/toolchain:loongarch64'`
根因：bazel MODULE.bazel 钉的 rules_go（7.7.1 → 0.39.1）GOOS_GOARCH 表没有 loongarch64；
宿主 arch 经 loongarch64 JVM 探测为 "loongarch64" 写进 exec_compatible_with → 引用未声明 constraint_value。
处置（override，不动 bazel 树）：
```bash
# 取 rules_go 源（bazel 已解压过的在 output 的 external/ 下，或直接下对应版 zip）
# 编辑 go/private/platforms.bzl：GOOS_GOARCH 列表追加 ("linux", "loongarch64")
#   （同时确认该表相关 constraint 生成为 pairs 循环自动带出，0.39.1 实测追加即够）
./compile.sh --override_module=rules_go=/path/to/rules_go-patched
# 产物：output/bazel  → cp 成 /usr/local/bin/bazel-{ver}
```

### 自举成功判据 + 入库（★ 必做，别让下个人重来 2 小时）

```bash
/usr/local/bin/bazel-{ver} --version          # 打出 {ver} 即成
# 立刻备份进可交付位（/usr/local 会随容器死；/work/build 也会死）：
mkdir -p /work/cache_out/bazel
cp -a /usr/local/bin/bazel-{ver} /work/cache_out/bazel/
cp -a /path/to/rules_go-patched.tar.gz /work/cache_out/bazel/ 2>/dev/null  # 补丁树一并留
# 并在 BUILD_NOTES 记一行"bazel 产物已进 cache_out，晋升后可全系统复用"
```

## 2. 用 bazel 建 C++ 大工程前，先扫生态 loong 化需求

bazel 通了 ≠ 工程能编。rules_* 生态按平台白名单放行，loongarch64 常需逐个 override：
已实测清单（12-17 Envoy 单）：

| 规则库 | 坑 | 处置 |
|---|---|---|
| rules_go | 无 loongarch64 平台 | §1 关③ 同款补丁 + `--override_module` |
| rules_rust | rust 平台表无 loong；crates 拉取需内网镜像 | 见 envoy-loongarch64-build；Go 货架件可当 SDK 源 |
| rules_buf / aspect_bazel_lib / platforms / yq | 各含平台枚举或宿主工具下载 | 逐库 `--override_module/--override_repository` 指本地补丁树 |
| rules_java | toolchain type 报错时钉 `--runtime=jdk21` | 分析期错，改动小 |

纪律：**每个打好的补丁树都 tar 进 /work/cache_out/**——这些是比 bazel 更值钱的复用件。

## 3. 快速自检

```bash
# hello 工程验证 bazel 本体（12-17 实测 ~2min 过）
mkdir -p /tmp/hello && cd /tmp/hello
bazel-{ver} --output_base=/tmp/bzout build //:hellocc   # 或先 bazel init 个 cc 目标
```
通过即 bazel 本体 OK，后续报错都归工程依赖层（走对应专篇）。
