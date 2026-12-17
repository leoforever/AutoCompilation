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
Go 工程两条纪律（12-16 fzf-1DAE39 实测）：
- **`go mod download` 不带 `all`**——all 会拉测试/工具链闭包，
  往 go.sum 多写 h1: 行污染源码树（白写 patch 又回退重打包，
  浪费 ~6min）；pristine go.sum 默认 readonly 模式即可构建。
- `GOTOOLCHAIN=local` 显式设——go.mod 要求版本高于本地 go 时，
  默认会自动去下载新工具链，老世界网络下必挂（报错还绕）。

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

## 9. C/C++ 编译器代际

- 8.4 基础镜像无 gcc/g++/make/git/diff/which/rpmbuild，第一步 dnf 普查补装；
  patchelf 全仓无包。redhat-rpm-config 在 8.4 源里不存在，不装也能 rpmbuild
- 系统 gcc 8.3 / devtoolset-10 gcc 10.3 是老世界最高；clang 仅 8.0.1
- 纯 C 与 C++11 老工程系统 gcc 8.3 直接编；C++17/20/23 现代工程走
  generic/gcc10-cpp20-gaps-abi10（垫片+放宽+devtoolset 链接修复+GLIBCXX 部署）
- 自编上游 gcc 12+ 不可行：其 loongarch64 后端产出新世界 ABI2.0 目标码，
  与老世界 glibc 2.28/binutils 2.31 不兼容（代际冲突，非参数可修）；
  ftp gcc 目录只有 gcc8 源码+交叉件
- rpcgen 被 glibc-common-2.28-30.3 删除且全仓无包：从 30.2 旧 rpm
  rpm2cpio 抽 /usr/bin/rpcgen（不降级系统 glibc）

## 10. 内核与网络通用坑

- PAGE_SIZE=16384（16K 页）：内嵌 jemalloc/tcmalloc 的工程先跑 configure
  看 LG_PAGE（运行时探测，通常正常工作），别急着 MALLOC=libc
- git smart-http 长连接被断但短 HTTPS 可达 →
  codeload.github.com/<org>/<repo>/tar.gz/<commit SHA> 取源/submodule
  （用 SHA 非 tag；curl rc=0 不可信，file 一下再解包）

## 11. 项目排错细节去哪查（specific 专篇，勿在本篇展开）

- Rust 专源三坑（install.sh 手工合并/crates 专源 checksum 致 --locked
  必败/pcre2-sys 升级）→ specific/ripgrep-1411-abi10-lns84-build
- jemalloc 16K 页论证、DESTDIR 缺失 → specific/redis-725-abi10-lns84-build
- benchmark rdtime.d 补丁、上游 install 缺陷 → specific/leveldb-123-abi10-lns84-build
- C++23 特性缺口/约束复杂度墙 → generic/gcc10-cpp20-gaps-abi10
- 排错通用定式：先跑不带问题特性的基线确认全链 OK，缩域到单一依赖再动手
