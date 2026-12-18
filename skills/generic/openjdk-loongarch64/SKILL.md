---
name: openjdk-loongarch64
type: layer1-infra
allowed-tools: [execute, read_file]
description: |
  OpenJDK 在 loongarch64 的构建选型与配方。触发词：JDK、openjdk、java 编译、
  zero VM、HotSpot loongarch、loongson jdk21u、boot jdk、JVM 变体。
  覆盖：zero vs server 选型判据、loongson 移植仓用法、上游 zero 路线全配方、
  Boot JDK 取货、JVM 能力矩阵、性能实测基线。架构底账见 generic/loongarch64-arch。
---

# OpenJDK on loongarch64（选型 + 双路线配方）

> 来源：12-18 E7DCB2 单（上游 jdk21u zero 路线编译成功，65min）+ 同日容器实测对比
> + loongson/jdk21u port 树源码研究。ABI/宏/ftp 仓库学等通用事实见
> `generic/loongarch64-arch`，本篇只写 JDK 本体。

## 0. 先选型（决定整条路线，开工前必答）

**上游 openjdk/jdk21u 无 loongarch64 HotSpot 后端**（`src/hotspot/cpu/` 只有
aarch64/arm/ppc/riscv/s390/x86/zero，master 同）→ 两条路：

| 路线 | 源码 | 产物 | 适用 |
|---|---|---|---|
| **A. server（首选）** | `loongson/jdk21u` 分支 `loongarch-port`（真 HotSpot：92 文件后端 + 603 instruct，完成度≈riscv 同代） | **Server VM**：JIT mixed mode、G1/ZGC/Parallel 全量、SA/Panama 可用 | 运行时 JDK、构建链 Boot JDK、任何要性能的场合 |
| B. zero（应急/探路） | 上游 `openjdk/jdk21u` | **Zero VM**（纯 C++ 解释器）：interpreted mode、无 ZGC/JFR/compiler1/2 | 只要 `java -version`/jshell/类路径探查；**禁止用于跑编译链** |

**B 的性能实测锚点（12-18 容器）**：20M 次 sqrt 循环——loongson server run2=347ms
（JIT 热身后），zero **180s 一轮没跑完**（>250 倍）；zero 版 javac 拖垮 bazel java
工程构建（400s 超时中断）。Boot JDK 门槛：上游 `version-numbers.conf` 要 20/21 →
零路线也要先有能跑的 21（取龙芯官方包，§2）。

## 1. 路线 A：loongson 移植仓

```
仓:  https://gitee.com/loongson/jdk21u.git      （github 同名镜像；主干版 loongson/jdk）
分支: loongarch-port
tag:  jdk-21.0.9+10-ls-ga 形态——-ls-N=开发标/-ls-ga=发布标，与 ftp 二进制版本
      一一对应（21.9.21 ↔ jdk-21.0.9+10-ls-ga）；⚠ tag 名含 "+"，clone/传参转义
      上游同步≈月度 Merge（21.0.13 已并入），port 基线落后 ftp 发布版约 4 个小版本正常
```

构建：§2 配方**删 `--with-jvm-variants=zero`**（默认 server）；libpng LSX 坑 port 树
已自带处置（Awt2dLibraries.gmk `-DPNG_LOONGARCH_LSX_OPT=0`），**别再打旧补丁**
（3BDE1B 实测：路线 A 全程 37min，比 zero 单还快——耗时取决于核数/缓存，别背时间包袱）。

## 2. 路线 B：上游 zero 全配方（E7DCB2 实录）

```bash
# Boot JDK：龙芯官方包（ftp 双轨选择法见 loongarch64-arch §5——新世界必须 -glibc2.34 版）
bash ./configure --with-boot-jdk=<boot21> \
  --with-jvm-variants=zero --disable-warnings-as-errors \
  --with-native-debug-symbols=none --with-conf-name=linux-loongarch64-zero-release
make images CONF=linux-loongarch64-zero-release
```

坑录（照抄免踩）：
- **configure 无执行位**（rc=126）→ `bash ./configure`；
- **X11 头不全** configure 停 → dnf 补 `libXt-devel libXrandr-devel mesa-libGL-devel`
  （别用 `--enable-headless-only` 绕：完整 JDK 才暴露真问题）；
- **ccache 源无包** → 不加 `--with-ccache`，32 核直接全量；
- **libsplashscreen 链接败**（唯一源码级坑）：vendored libpng 是裁剪版无 loongarch 源，
  `pngpriv.h` 见 `__loongarch_sx` 恒开 `PNG_LOONGARCH_LSX_OPT` → undefined
  `png_init_filter_functions_lsx`。补丁（Awt2dLibraries.gmk，紧随 ppc 分支同构）：
  ```make
  ifeq ($(call isTargetCpuArch, loongarch), true)
    LIBSPLASHSCREEN_CFLAGS += -DPNG_LOONGARCH_LSX_OPT=0 \
                              -DPNG_LOONGARCH_LSX_IMPLEMENTATION=0
  endif
  ```
  ⚠ `isTargetCpuArch` 比对 `OPENJDK_TARGET_CPU_ARCH`=`loongarch`（**短名**，非
  loongarch64）。全仓 `grep -rn "__loongarch" src/` 确认仅此一处按宏开 SIMD（补丁完备）；
- **java.base.jmod 单进程 ~5min 无输出属正常**（6000+ class，ps 见 jmod 99% CPU），别当卡死；
- 版本号 `21.0.14-internal-adhoc.root.src`：未设 `--with-vendor-version-string` 所致，
  要干净串加该参数。

## 3. JVM 能力矩阵（按变体速查）

| 能力 | server(loongson port) | zero(上游) | 备注 |
|---|---|---|---|
| JIT | ✅ C1+C2 mixed mode | ❌ interpreted only | 性能差 >250 倍（实测锚点 §0） |
| G1/Serial/Parallel GC | ✅ | ✅ | 都实测 OK |
| ZGC | ✅（port 有 zSyscall/zBarrier 后端） | ❌ not supported |  |
| Epsilon | ✅（需 UnlockExperimental） | 同左 | |
| JFR | server 可用 | ❌ 未编入 | jvm-features.m4 zero 裁的 |
| CDS | ✅（生成 classes.jsa） | ✅ | |
| SA/jhsdb | ✅ port 22 文件全移植 | ❌ 未验证 | core dump 分析按 port 版才可信 |
| Panama FFI | ✅ loongarch64 CallArranger 真 ABI | 仅 fallback+libffi | 结构体返回按 port 版验证过语义 |
| SIMD | UseLSX/UseLASX **默认 false**，开改变寄存器分配/spill | n/a | 宏体系见 loongarch64-arch §2 |
| PNG 解码(splashscreen) | 无 LSX 加速（port 也关） | 同 | 功能正常 |

## 4. 打包与交付

- spec 装 `/usr/lib/jvm/<name-含版本>/` 布局 + `%post` 软链（龙芯官方包同款），
  **`Provides: java-21-openjdk-headless`（别名）**——这是本家系 rpm 的高价值动作：
  loongnix 23.3/23.2 源封顶 17，bazel 等按 `java-21-openjdk-headless` 声明依赖的外来
  rpm 靠该 Provides 才能正常 `rpm -ivh`（12-18 实测，比 `--nodeps` 干净）；
- `AutoReqProv: no`（不自动解析，RUN.md 列最小集 zlib/libstdc++/libgcc/glibc/libffi——
  libffi 未 bundled，是运行期硬依赖）；
- 双形态交付：rpm（系统包）+ 全树 tar.gz（prefix 无关解压即用）；
- 验收三件套参照 E7DCB2：干净装+软链 / `-version`+`--list-modules`(65 模块) /
  javac 编译+jar+`jlink` 裁 JDK 各跑一次。

## 5. 选型之外的一条横向纪律

编**任何** JDK 版本（25/26…）：loongson 移植线跟进主干（`loongson/jdk`），先查该仓
有无对应 release branch/tag 再谈自建——上游自建=只有 zero=只能应急，这从 jdk21u
到 jdk 主干是同一事实（port 树 `src/hotspot/cpu/` 有无 loongarch 目录一验便知）。
