---
name: rpm-packaging-abi10
type: layer1-infra
description: |
  ABI1.0 老世界（Loongnix Server 8.4 / 4.19 内核 / rpm 4.14）rpm 打包特有坑与验收。
  触发词：abi1.0 rpm、lns8 rpmbuild、rpm 4.14、spec 注释宏展开、%%PREFIX%% 转义、
  %license 一行多文件、debugsourcefiles.list empty、build-id devtoolset 冲突、
  openssl1-libs 包名、无 DESTDIR 上游。新世界（lns23/openEuler，rpm 4.19+）勿套本篇，
  读 generic/rpm-packaging 主篇。
---

# ABI1.0 / rpm 4.14 打包特有坑（lns8 实测，新世界勿套）

> 跨版本通用坑主篇 `generic/rpm-packaging` 只适用新世界（openEuler/loongnix23+），
> 本世界（lns8.4/ABI1.0）任务读不到它，故通用条目抄录在 §3 使本篇自足。
> 案源：MySQL A4C61B/CBEDC8（12-15/16）+ redis/nginx/leveldb/ripgrep 四经典（12-16）。

## 1. spec 语法（rpm 4.14 严格，新世界 4.19 未验勿反推）

### 注释里的宏名被真展开（两案实证，比段头坑更隐蔽）
- `%install` 出现在注释 → "error: line 33: second %install"（段头不豁免注释）
- `%configure` 出现在注释 → 被展开成整套 GNU 安装参数注入 shell；nginx 手写
  configure 对未知选项 exit 1 直接炸（GNU configure 会忽略，故新世界症状不同）
- **定式：spec 注释中绝对不写任何 %宏名**，用"install 段/configure 宏"纯文字

### %% 转义与占位符（nginx man 页静默错）
源码占位符 `%%PREFIX%%` 在 spec 里要写 **`%%%%PREFIX%%%%`**（%% 是 RPM 转义%）；
写 %%PREFIX%% 展开成单 %PREFIX% 与源码不匹配 → sed 静默不替换，打包"成功"但 man 残留。
复核：rpm2cpio 解包 zcat grep %% 零残留。

### %license / %doc 规矩
- %license 一行一文件（一行多文件报 More than one file on a line）
- %doc 整目录与逐条 %license 重叠报 File listed twice → 逐文件列不整目录

### BuildRequires 占位值
`BuildRequires: 无` 被当包名查依赖 → 无构建依赖时整行注释掉，别写任何占位值。

### %changelog 星期校验
日期与星期不符报 bogus date（2026-12-15 是周二非周一）。

## 2. lns8 环境特有

### brp-compress 压 man 页
%files 精确名 nginx.8 必 File not found（%install 却 rc=0）→ 通配 nginx.8*

### debugsourcefiles.list 空（leveldb/ripgrep 两案同坑）
已 strip 产物或相对路径构建 → find-debuginfo 收集不到源 → Empty %files file 报错。
`%global debug_package %{nil}`（代价：无 debuginfo 子包，记已知限制）。

### build-id 与 devtoolset 包冲突（12-16 fzf-1DAE39 实测更正）
rpm -ivh 报 file /usr/lib/.build-id/... conflicts with devtoolset-10-libstdc++。
**正解=spec 顶部 `%global _build_id_links none`**（源码级关注入，实测包内
build-id 条目归 0）。⚠ %exclude /usr/lib/.build-id 与 %install 里 rm -rf
都【无效】——rpm 4.14 的 build-id 链接不是 buildroot 产物，是 librpmbuild
在 Processing files 阶段按 `%_build_id_links compat` 直接注入 payload 的
（strings librpmbuild.so 见 /usr/lib/.build-id 常量实证），exclude/删
buildroot 碰不到它。别在这上面烧考古时间。应急兜底才用 rpm -ivh
--replacefiles（把冲突留给用户）。新世界无 devtoolset 无此坑。

### redhat-rpm-config 不存在
RHEL8 惯例包名在 8.4 源里没有，不装也能正常 rpmbuild。

### Requires 包名跨发行版张冠李戴
openssl1-libs 是 fedora/rhel9 命名；lns8 的 1.1.1g 由 **openssl-libs** 提供。
**Requires 写前 rpm -qf 实际 .so 反查包名**，别凭 RHEL 习惯写。

### 基础镜像缺 rpmbuild
8.4 只带 rpm 查询工具 → dnf -y install rpm-build。环境普查清单含打包工具。

## 3. 跨版本通用条目抄录（主篇仅新世界可见，本世界自足）

### %files 必核 staged 实际布局
cmake INSTALL_LAYOUT 默认 TARGZ（lib/ 非 lib64/）时按 RPM 布局假设写全落空。
**先 ls staged 实际目录再写 %files**；systemd unit staged 无则手写最小版。

### 无 DESTDIR 的上游（redis 案）
make install DESTDIR=... rc=0 但目录空（上游只认 PREFIX）→
spec 用 make install PREFIX=%{buildroot}%{prefix}（无运行时路径依赖的工程安全）。

### 上游 install 缺陷两型（leveldb 案）
从不 install 的工具（leveldbutil）→ spec 手工 install -m 0755；
cmake 构建目录 RPATH 污染 → -DCMAKE_SKIP_RPATH=ON，objdump 复核。

### 验证夹具三坑（非产品缺陷，各修一次纪律）
- rpm -ivh --test 已装包报 already installed ≠ 依赖失败 → rpm -qp --requires 反查
- rpm -q --whatprovides 不解析带版本约束的依赖串 → 自写 name op ver 拆解+sort -V
- objdump -f 架构名带尾逗号（Loongarch64,）→ awk -F'[:,]' 切分