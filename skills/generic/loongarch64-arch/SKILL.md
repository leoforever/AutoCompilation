---
name: loongarch64-arch
type: layer1-infra
allowed-tools: [execute, read_file]
description: |
  LoongArch64 架构移植底账（语言无关）。触发词：loongarch 移植、Unknown target CPU、
  __loongarch_sx、lp64d、EM_LOONGARCH、LSX/LASX、mcmodel、config.guess 认不出、
  任何项目在龙芯上报"架构不认识/按宏开 SIMD 就崩"。覆盖：ABI/ELF/宏体系速查、
  寄存器与 SIMD 规格、"未枚举架构"移植四件套方法论、龙芯 ftp 双轨仓库学、
  移植完成度评估法、龙芯系发行版基线表。
---

# LoongArch64 架构底账（移植通用知识）

> 来源：12-17~18 Envoy(brotli/boringssl)、bazel(platforms)、JDK(loongson/jdk21u port 树
> 源码研究)、龙芯 ftp 实测多案提炼。凡新项目在 loongarch64 遇"上游不认识这个架构"
> 类问题，先按本篇归类再动手——**别把"未枚举"当"不支持"，多数只差登记**。

## 1. ABI / ELF / 宏体系速查

| 事实 | 值 | 用在哪 |
|---|---|---|
| ELF 机器码 | `EM_LOONGARCH = 258` | 解 ELF 头/调试器/打包校验按此判架构 |
| ABI | **LP64D**（硬浮点，双字对齐） | 加载器 `/lib64/ld-linux-loongarch-lp64d.so.1`；找 `/lib64/ld.so.1` 这类老别名的 abi1.0 时代件在新世界会"cannot execute: required file not found" |
| 架构宏 | `__loongarch__`（总）/ `__loongarch_lp64`（LP64 判定）恒定义；`__loongarch_sx`（LSX 128b）/ `__loongarch_asx`（LASX 256b）随 `-mlsx=/-mlasx=` 定义——**是否默认开随发行版翻转**：新世界 23.3/Kylin 的 gcc 12.3 默认开（libpng 案根因），abi1.0 8.4 的 Loongson vec-fork gcc 8.3 默认关（12-18 双世界 `-dM -E` 实测） | 上游凡"有宏即开 SIMD/特化"的代码在新世界默认工具链下会误开（见 §3 第④件）；老世界反过来默认不开——**同一份代码两个世界的 SIMD 行为不一致**，别按本地默认推断 |
| 代码模型 | `-mcmodel` 合法值：`extreme large medium normal tiny tiny-static`；**没有 x86 的 small/large** | loong gcc **支持** `model` 属性本身——按"GCC 有此属性就发 `model("small")`"探测的库（如 brotli）必炸 `invalid argument of 'model' attribute`，正确处置是加 `&& !defined(__loongarch__)` 关特化而非关属性 |
| C 侧 64 位判定惯用法 | `defined(__loongarch_lp64)` → 定义 64-bit/指针 8 字节一族宏 | boringssl `target.h` 类"架构枚举表"照此补一支即可走可移植 C（龙芯无该库 asm 时功能完整、无加速） |

## 2. 寄存器与 SIMD 规格

- **32 个通用寄存器** R0-R31：R0 恒零、R1 固定栈指针（LP64D ABI，不同于 x86/ARM 约定——看任何移植的 prologue/帧布局先认这条）；参数 R4-R11，返回 R4。
- **32 个 FP 寄存器同时作向量寄存器**：LSX 用其 128bit（16B = 4×32，槽数 4）、LASX 用其 256bit（32B = 8×32，槽数 8）。
- ⚠ **编译宏 ≠ 运行期支持**：`__loongarch_sx/_asx` 反映的是**编译时指令集配置**
  （且默认值随发行版 gcc 翻转，§1 宏表），不代表目标机真有该硬件——老龙芯
  （3A4000/3A5000 等）无 LSX/LASX，按宏直接开 SIMD 的产物在真机上可能 SIGILL。
  通用纪律：开加速前加运行期判定 **`getauxval(AT_HWCAP)` 查位**（⚠ 龙芯全在
  AT_HWCAP，**没有 HWCAP2**——别套 ARM 习惯；glibc-2.38/内核 uapi 双方言"must
  match the kernel's"；abi1.0 8.4 老内核同样发布，实测可读 0x1ffe），或维持
  "宁关不错"默认（龙芯 JDK 后端 `UseLSX=false`、libpng/brotli 关特化都是这个逻辑的产物）。
- **AT_HWCAP 位表**（内核 `arch/loongarch/include/uapi/asm/hwcap.h`，判特性按此查）：
  `CPUCFG(0) LAM(1) UAL(2) FPU(3) LSX(4) LASX(5) CRC32(6) COMPLEX(7) CRYPTO(8)
  LVZ(9) LBT_X86(10) LBT_ARM(11) LBT_MIPS(12) PTW(13) LSPW(14)`——LBT_* 即二进制
  翻译扩展位（3A6000 系）。用户态速览入口：`/proc/cpuinfo` 的 `ISA:`（la64…）、
  `PRID`/`Model Name`/`CPU Revision`/`FPU Revision`（与 QEMU la464 建模同一套编码）。
- 移植树里 `slots_per_lsx_register=4 / lasx=8` 这类换算出现在任何管向量/浮点 spill 的代码（JIT、GC 帧、varargs），读到即知是 SIMD 宽度差异而非 bug。

## 3. "未枚举架构"移植四件套（方法论，语言无关）

上游按架构白名单放行的项目，缺 loongarch64 时改动基本落在这四类——**先定位缺哪件，不要整库重抄**：

1. **平台识别层**：configure/autoconf 的 `config.guess`/`config.sub`、autoconf `platform.m4` 的 VAR_CPU 表、cmake 的 CompilerABI 判定——症状：`unknown build type`/`unsupported platform`。太老的 config.guess（2015 年前）必缺龙芯，**优先换宿主系统新版或直接喂 canonical 三元组**（如 `loongarch64-unknown-linux-gnu`），别手改 guess 脚本。
2. **架构宏→内部枚举登记**：C 的 `#error "Unknown target CPU"` 表、Java/C++ 的 CPU 枚举（bazel CPU.java、JDK Architecture.java、boringssl target.h）——症状：预处理/加载期就报不认识。补一支 `__loongarch_lp64` 判定即通。
3. **能力判定分支**：64 位认定、字节序、`__SIZEOF_POINTER__==8`、uint128 可用（龙芯 gcc 支持含除法，BoringSSL 类依赖 BORINGSSL_HAS_UINT128 的库可直接放行可移植 C 路径）。
4. **SIMD 宏误开——"关加速，别补源"**：`#if defined(__loongarch_sx)` 就启用 LSX 而源树是裁剪版（无 loongarch 的 .c/.S）→ 链接 `undefined reference to png_init_filter_functions_lsx` 类。龙芯官方 JDK port 的标准处置（与上游 ppc VSX 分支同构）：
   ```
   -DPNG_LOONGARCH_LSX_OPT=0  -DPNG_LOONGARCH_LSX_IMPLEMENTATION=0
   ```
   通用式 = 找该库"按架构宏定义 *_OPT"的开关，编译期显式置 0，代价是无 SIMD 加速、功能正确。**别去找 loongarch 汇编补进去**——上游 vendored 源没有就是没有。
   ⚠ 全仓 `grep -rn "__loongarch" src/` 先把所有"按宏自动开"的点一次找完（JDK 树实测仅此 1 处），确认补丁完备再重编，别边编边发现。

## 4. 移植完成度评估法（拿到任何 port 树先做）

- **改动位置预估（登记点盘点法）**：接到陌生的大 C 工程要加 loongarch 支持时，先
  `grep -rln riscv --include=*.{c,h,build,txt} | 按目录聚类`——**已支持同代架构（riscv 最贴）
  的分布 = 本项目需要动的位置全集**（实测样本：QEMU 约 14 处：target/、linux-user/、
  tcg/、hw/、include/elf.h、meson/Kconfig；JDK 6 处：cpu/、os_cpu/、share 散点、
  autoconf、SA、foreign/abi）。先盘点再动工，别编到哪算哪；
- `git show --stat <initial-port-commit>`：改动面地图——理想分布 = 新增后端目录 + share 层**少量** `#ifdef` 接入 + 构建接线 2-3 文件 + 测试配套；share 层改动大=维护性差；
- 数规模对照成熟后端：`.ad` instruct 数、stubGenerator intrinsics 数（JDK loongarch ≈603/4 vs aarch64 ≈636/3、riscv 0——同代全量移植）；
- `grep` 已知坑名（config.guess 时间戳、目标架构 .S 源文件、平台枚举表）确认哪些已修——**port 树修过的坑，切源码即消失，别再打旧补丁**；
- merge 记录看上游同步新鲜度（月度 merge=活跃；年久失修的 port 树切版本会连环爆）。

## 5. 龙芯官方 ftp 双轨仓库学

`https://ftp.loongnix.cn/Java/<版本线>/`（其他语言目录同惯例）：

- **无后缀 = abi1.0 老世界构建**（glibc≤2.28 时代；要 `ld.so.1` 别名与 GLIBC_2.27 符号节点）——**新世界（glibc≥2.34）装不上**：`cannot execute: required file not found` 或 `GLIBC_2.27 not found`；
- **`-glibc2.34` 后缀 = 新世界构建**（解释器为 `ld-linux-loongarch-lp64d.so.1` 标准名）——loongnix 23.2/23.3/25.x、openEuler、Kylin V11 用这个；
- 直觉陷阱：**无后缀 ≠ 更通用**，它是老基线。验法：`readelf -l <bin> | grep interpreter`（看加载器名）+ `objdump -T <bin> | grep -oE "GLIBC_[0-9.]+" | sort -V | tail -1`（看需求上限）；
- 下载后与 `.md5sum` 配对核验（该 ftp 每个产物都提供）。

## 6. 工具链版本 → loongarch64 支持度锚点（12-18 源码实测）

| 组件 | 全功能下限 | 判据 |
|---|---|---|
| binutils | **≥2.41** | 2.41 树内 `include/elf/loongarch.h`、`bfd/elf64-loongarch.c`、`gas tc-loongarch.c`、ld 全建制；更早版本 loongarch ELF 重定位/属性有洞 |
| gcc | **≥13.2**（最低 12.3） | 13.2 有完整 `config/loongarch`（loongarch.cc/-cpu.cc/-arch、la464.md、larchintrin.h 内建、`-march=la64/la464 -mtune -mfpu= -mlsx/-mlasx`）；12.3（23.3/Kylin 实况）可编但 la 系列选项/新 intrinsics 缺；abi1.0 8.4=Loongson vec-fork 8.3（有 -mlsx 无 -march=la64，12-18 实测） |
| glibc | **≥2.38** | 2.38 起 loongarch sysdeps 成建制（hwcap/cpu-features/lp64） |
| linux | ≥5.19（loongarch 并入主线） | hwcap uapi/proc ISA 自述在此之后 |

> 用法：老系统（如 abi1.0 系 gcc 8）编 loongarch 相关新代码前对表；工具链报"不认识
> 指令/属性/重定位类型"先核版本档位，再决定升级工具链（devtoolset/货架件）还是降级代码。
> 发行版实况：23.3=12.3.0+2.41、Kylin V11=12.3.1+2.41（构建实测），均为各家现行基线。

## 7. 龙芯系发行版基线速查（12-17 容器实测）

| 系统 | glibc | 包系 | 语言生态缺口备注 |
|---|---|---|---|
| loongnix-server 23.3 / 23.2 | 2.38 | rpm | **dnf JDK 封顶 17**（无 java-21-*包名）；bazel/JDK21 需外带 |
| loongnix 25.x | 2.41 | deb | deb 打包链（dpkg-dev/debhelper）裸图缺，已烘 |
| openEuler 24.03 SP2/SP4 | 2.38 | rpm | 源有 BiSheng java-21-openjdk（**Server VM**）；裸图缺 libstdc++-devel（bazel cc 链接 `cannot find -lstdc++`，装 gcc 全家或 devel 包） |
| Kylin V11 | 2.38 | rpm | BiSheng 21 预装（Server VM）；`%{dist}=.ky11` |
| abi1.0 系（8.4/20.7/anolisos 8.10/kylin v10sp3） | 2.28 | rpm/deb | 新世界 glibc≥2.34 产物一律不可用（基线闸拦截） |

> 本表只记"实测核过"的格子；新系统进池补测后更新。
