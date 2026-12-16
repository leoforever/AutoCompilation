---
name: abi10-toolchain
type: layer1-infra
allowed-tools: [execute, read_file]
description: |
  LoongArch ABI1.0 老世界（4.19 内核 / Loongnix-Server 8.4 / glibc 2.28）
  工具链取货与安装。触发词：4.19、abi1.0、loongnix-server-8.4、lns8、
  老世界、manylinux_2_28。新世界（openEuler/loongnix23+）勿用本篇源。
---

# ABI1.0 老世界工具链（4.19 / lns8.4 / glibc 2.28）

## 0. 判家系

```bash
uname -r                          # 4.19.x → 老世界
objdump -T /usr/lib64/libc.so.6 | grep -oE 'GLIBC_[0-9.]+' | sort -t_ -k2 -V | tail -1
                                  # 2.28 → 本篇适用；2.36+ → 新世界，本篇不适用
```
轮子标签：`manylinux_2_28_loongarch64` / `linux_loongarch64`(cp36~310)
可用；`manylinux_2_38+` 拒载。新世界的源（lpypi/5873/unofficial-builds）
在本世界不可用。

## 1. Node.js

```bash
dnf -y install libatomic          # 必装，缺 libatomic.so.1 node 起不来
V=v26.13.1                        # 或 v24.22.3
curl -sO https://ftp.loongnix.cn/nodejs/LoongArch/dist/$V/node-$V-linux-loong64.tar.xz
tar -xJf node-$V-linux-loong64.tar.xz -C /usr/local --strip-components=1
node -v
```
版本列表：curl 目录页 grep node-v.*loong64.tar.xz。
npm 原生件（sharp 等）逐件 objdump 验家系，勿照搬新世界取货表。

## 2. Go

```bash
curl -sO https://ftp.loongnix.cn/toolchain/golang/go-1.27/abi1.0/go1.27.1.linux-loong64.tar.gz
tar -xzf go1.27.1.linux-loong64.tar.gz -C /usr/local   # 1.26/abi1.0/go1.26.4 同法
/usr/local/go/bin/go version
```
URL 必须走 `abi1.0/` 分支——同版本号取错分支=新世界件。
GOPROXY=https://goproxy.cn,direct。

## 3. Rust

```bash
curl -sO https://ftp.loongnix.cn/toolchain/rust/rust-1.99/2026-10-09/abi1.0/rust-1.99.0-loongarch64-unknown-linux-gnu.tar.xz
mkdir rt && tar -xJf rust-1.99.0-*.tar.xz -C rt --strip-components=1
# 组件散装，拼进 rustc 根才可用：
cp -a rt/rust-std-loongarch64-unknown-linux-gnu/lib/rustlib/* rt/rustc/lib/rustlib/
cp -a rt/cargo/bin/* rt/rustc/bin/
dnf -y install gcc                # rustc 链接要 cc，8.4 默认无
rt/rustc/bin/rustc --version && rt/rustc/bin/cargo --version
```
同目录有 musl 静态版；URL 走 abi1.0/ 分支。

## 4. PyPI（devpi，前缀必须对）

```bash
pip install -i https://pypi.loongnix.cn/loongson/pypi/+simple/ \
    --trusted-host pypi.loongnix.cn <pkg>
# 纯 py 包兜底（pypi.org 全镜像）：/loongson/mirror/+simple/
```
- root/pypi 是空索引、/simple 是 404——别误判站点挂了。
- loong 轮世代 cp36~cp310；要哪版查 +simple/<pkg>/ 页现列。
- python 世代：8.4 默认无 python3 命令（仅 platform-python 3.6.8）。
  `dnf install python38 python38-pip`（3.8.6，新 pip 吃 manylinux_2_28
  轮）；python3(3.6.8)+pip9 只吃 linux_loongarch64 旧标签。优先 python38。
- numpy 等科学轮运行库：`dnf install openblas libgfortran`
  （import 报缺谁装谁，全官方源）。

## 5. npm 专源（4873，与新世界 5873 是两套服务）

```bash
npm install <pkg> --registry=https://registry.loongnix.cn:4873
```
sharp 原生件加载三步：
1. `npm install @img/sharp-linux-loong64 @img/sharp-libvips-linux-loong64`
   （libvips 件不自动带，须显式装）
2. libvips 件 soname 是 libvips-cpp.so.8.18.3，sharp NEEDED .so.42：
   `ln -sf libvips-cpp.so.8.18.3 libvips-cpp.so.42`（其 lib 目录内）
3. LD_LIBRARY_PATH 指向该 lib 目录。
系统 jbigkit 只有 libjbig.so.2.1，勿软链冒充 .0（ABI 不同代），
libvips 自带族已覆盖。

## 6. Electron（lsx 产物线）

```bash
curl -sO https://ftp.loongnix.cn/electron/LoongArch/electron-lsx/v31.7.7/electron-v31.7.7-linux-loong64.zip
unzip -q electron-v31.7.7-linux-loong64.zip -d ele31
```
GLIBC_2.28 家系。同目录有 ffmpeg/libcxx-objects/test-env 件。
与新世界 unofficial-builds 产物线不混用。

## 7. LLVM/Clang：无 loongarch64 预编译件

ftp llvm13~22 目录只有 src.tar.gz 和 amd64 debian 包（amd64 件勿下）。
1. 首选 `dnf install clang llvm-toolset`（8.4 源自带，家系必对）；
2. 要新版=src 自编（数小时级，后台化）。

## 8. 找其他软件

www.loongnix.cn/zh/proj/ = 项目导航（browser/java/dotnet/electron/
QtWebEngine/python 等专页）→ 进对应 ftp 目录验证。

## 环境速查（8.4 基础面）

| 项 | 值 |
|---|---|
| glibc | 2.28（家系锚点） |
| tar/xz/curl | 1.30 / 5.2.4 / 7.61.1 |
| 内核 4.19 | 无 fchmodat2 syscall，无 tar EPERM 坑 |
| 必装小件 | libatomic(node)、gcc(rust)、openblas+libgfortran(numpy)、python38 |

## C/C++ 编译器代际（12-15 夜 MySQL 9.7.4 复编实证补充）

本篇原覆盖 node/go/rust/pypi/npm/electron/llvm，**未覆盖 C/C++ 编译器代际问题**：
- 8.4 基础镜像**连 /usr/bin/gcc 都没有**（只带 libgcc），任何 C++ 任务第一步 `dnf -y install gcc gcc-c++`
- 系统 gcc 8.3 / devtoolset-10 gcc 10.3 是老世界最高；要求 GCC≥11 的现代 C++23 工程
  （MySQL 9.7.4 等）需走 `generic/gcc10-cpp20-gaps-abi10` 篇的垫片+放宽路线
- 自带 clang 仅 8.0.1，对要求 clang≥14 的工程不可用
- **自编上游 gcc 12+ 不可行**：上游 loongarch64 后端产出新世界 ABI2.0 目标码，
  与老世界 glibc 2.28 / binutils 2.31 的 relocations/ELF flags 不兼容（代际冲突，非参数可修）
- ftp.loongnix.cn/toolchain/gcc/release/loongarch/ 只有 gcc8 源码包+交叉件，无本机新二进制

### devtoolset-10 链接修复（8.4 打包缺陷，必治）
症状：scl enable 后仍 `cannot find -lstdc++` + `cannot find /lib/libgcc_s.so.1 inside /`
根因：①devtoolset-10-gcc-c++ 只带 header，libstdc++.so 软链指向运行时包（默认没装）→悬空
②libgcc_s.so ld script 硬编码 /lib/libgcc_s.so.1，本系统只在 /usr/lib64/
处置：
```bash
dnf -y install devtoolset-10-libstdc++ devtoolset-10-libstdc++-static devtoolset-10-libgcc
D=/opt/rh/devtoolset-10/root/usr/lib/gcc/loongarch64-linux-gnu/10.3.1
printf 'OUTPUT_FORMAT(elf64-loongarch)\nGROUP ( /usr/lib64/libgcc_s.so.1 %s/libgcc.a )\n' "$D" > /work/build/libfix/libgcc_s.so
# 包装脚本 /work/build/cc/{gcc,g++,cc,c++}：exec devtoolset-10 真身 -L/work/build/libfix "$@"
# PATH 前置，不动 /usr/bin，可随时弃用
```

### rpcgen 缺失（group_replication 需要）
8.4 的 glibc-common-2.28-30.3 删了 /usr/bin/rpcgen，全仓无 rpcgen/rpcsvc-proto 包。
不降级系统 glibc，从旧版 rpm 抽文件：
```bash
curl -sL -o gc.rpm http://pkg.loongnix.cn/loongnix-server/8.4/BaseOS/loongarch64/release/Packages/glibc-common-2.28-30.2.lns8.loongarch64.rpm
rpm2cpio gc.rpm | cpio -idm; cp usr/bin/rpcgen /work/build/cc/rpcgen
```

### 打包工具也要普查
8.4 基础镜像无 rpmbuild（rpm-build 需另装）、无 patchelf（全仓无包）。
环境普查清单除编译器/cmake/make 外，**打包工具（rpmbuild/dpkg-deb/patchelf）也要查**。

### devtoolset 产物部署坑（GLIBCXX 版本）
devtoolset-10 编的 C++ 产物依赖 GLIBCXX_3.4.26，系统 libstdc++ 只到 3.4.25 → 裸跑挂。
必须随包携带 libstdc++.so.6.0.28 + RPATH 或 ld.so.conf.d。详见 gcc10-cpp20-gaps-abi10 §4。

## 12-16 四经典项目实证增补（redis/nginx/leveldb/ripgrep 全 success）

### 环境速查补项
- **PAGE_SIZE=16384**（16K 页内核）：内嵌 jemalloc/tcmalloc/mimalloc 的工程必撞
  "分配器页假设 vs 内核页"。jemalloc 5.3.0 configure grep loongarch=0 **不是不支持**——
  通用分支 LG_SIZEOF_PTR=3→LG_VADDR=64 + 运行时 getconf PAGE_SIZE→LG_PAGE=14 正常工作
  （redis --test-memory 实证）。**先跑 configure 看 LG_PAGE，别急着 MALLOC=libc**
- 基础镜像缺失清单再扩：gcc/g++/make/rpmbuild/git/**diff(diffutils)**/which/python3 全无，
  第一步 dnf 普查补装；ripgrep build.rs 靠 git rev-parse 注入版本 hash，无 git 静默跳过
- **redhat-rpm-config 在 8.4 源里不存在**（RHEL8 惯例包名），不装也能 rpmbuild
- 纯 C 工程（redis/nginx）系统 gcc 8.3 直接编，产物不链 libstdc++ → 本篇 devtoolset/
  GLIBCXX 节全不适用；C++11 老项目（leveldb）产物最高 GLIBCXX_3.4.21 也无需 devtoolset。
  **只有 C++17/20/23 现代工程才需要 devtoolset-10+垫片路线**（见 gcc10-cpp20-gaps-abi10）

### 网络取货定式（四单一致实证）
- git smart-http 长连接被断（submodule/clone 443 超时）但短 HTTPS 可达 →
  **codeload.github.com/<org>/<repo>/tar.gz/<commit SHA>** 还原 submodule；
  用 pin 的 SHA 非 tag（tag 形式易 404）；curl rc=0 不可信，**file 一下再解包**
- nginx 的 git 镜像根级 configure 落在 auto/（字节一致），根级 html/man/LICENSE 缺失 →
  构建树=仓库+cp auto/configure+上游 tarball 补缺；先 diff -rq 证明同源再补

### Rust 专源三大坑（ripgrep 首案，全 Rust 项目适用）
1. abi1.0 rust 发行包 install.sh 缺 components 索引必失败 → 手工 cp -a 三层合并
2. **crates.loongnix.cn 专源与 crates.io 同版本不同内容**（libc 0.2.158 的 loongarch64
   ABI1.0 对齐被龙芯重打）→ 上游 Cargo.lock checksum 对不上，**--locked 必失败**；
   去 --locked 后 diff -u 核对 lock 无版本漂移，diff 随产物交付
3. 货架同名 rust 件跨家系（同版本号不同 ABI）→ 用前必 cat meta/INDEX 的 glibc 要求

### C 依赖架构分支缺口定式（leveldb/benchmark 案）
- google/benchmark cycleclock.h 无 loongarch 分支 #error → 插 `#elif defined(__loongarch__)`
  用 **rdtime.d CSR**（asm volatile("rdtime.d %0, $zero" : "=r"(val.val))），语义同
  aarch64 系统计数器；先最小用例真机跑通再打补丁，patch 随产物交付
- pcre2-sys 0.2.9（PCRE2 10.43）sljit 架构表漏 LOONGARCH → cargo update -p pcre2-sys
  --precise 0.2.10（10.46 已补）；别手补宏（目录布局跨版不同）
- **排错定式：先跑不带问题特性的基线确认全链路 OK，把问题域缩到单一依赖再动手**
