---
name: ripgrep-1411-abi10-lns84-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  ripgrep 14.1.1 源码构建（Rust/cargo）：Loongnix Server 8.4 / ABI1.0 /
  loongarch64 / rust 1.99 龙芯专源件。触发词：ripgrep abi1.0、lns8 rust、
  cargo --locked 失败、crates.loongnix.cn checksum、pcre2 sljit LOONGARCH、
  rust install.sh components 缺失、libc 0.2.158 专源。
  旧世界 Rust 构建首个完整案例（语言覆盖面与 C/C++ 系互补）。
---

> 通用件指针：rust 取货/专源配置见 `generic/abi10-toolchain` §3；
> rpm %license/debug_package 见 `generic/rpm-packaging-abi10`。本篇只留 ripgrep 特有配方。
> 案源：T-20261216044939-24CA23（success，阶段5=3238s，rg 二进制+rpm+Cargo.lock.patch 8 件）。

## 关键结论（旧世界 Rust 三大通用坑，全项目适用）

1. **rust 发行包 install.sh 不可用**：abi1.0 件只铺组件目录无 components 索引 →
   install.sh 报 "unable to find installation components"。正解=手工 cp -a 三层合并
   （rustc/cargo/rust-std 拼进同一根），rustc -V/cargo -V 立即正常。
   货架 INDEX 备注的 ./install.sh 路线在这件上直接失败
2. **loongnix crates 专源与 crates.io 同版本不同内容**：libc 0.2.158 官方 sha256
   d8adc4bb… vs 专源 a25d8b23…（loongarch64 ABI1.0 结构体对齐被龙芯重打，4 文件差异）。
   → 上游 Cargo.lock 的官方 checksum 对不上，**cargo fetch --locked 必失败**。
   处置：去掉 --locked（专源件才是本家系正确件），事后 diff -u 核对 lock 变更
   确认无版本漂移，diff 导出随产物交付。cargo 1.99 内置默认源替换 crates-io-loongnix
   （strings bin/cargo 实证），首次 fetch 克隆整份索引 ~400MB 约 6min 属正常
3. **货架同名 rust 件跨家系陷阱**：/work/cache 的 rust-1.99.0 与 ftp abi1.0 的
   rust-1.99.0 同版本号不同 ABI，只有构建上下文列的 glibc 要求能区分；用前必 cat meta/INDEX

## ripgrep 特有坑

| 坑 | 症状 | 修法 |
|---|---|---|
| **pcre2 sljit 架构表缺口** | --features pcre2 时 sljitConfigInternal.h:403 #error float conversion not defined | pcre2-sys 0.2.9 内置 PCRE2 10.43：sljit 已有 LOONGARCH 后端文件但 SLJIT_CONV_*_FLOAT 架构分支表漏列（10.45/10.46 才补）。**cargo update -p pcre2-sys --precise 0.2.10**（内置 10.46）即愈；别只补 3 行宏（0.2.9/0.2.10 目录布局不同有后端不匹配风险）；别用系统 pcre2 10.32（sljit 完全无 LA 后端）。副作用：rg --pcre2-version 显示 10.45（bindings.rs 预生成常量陈旧，功能无碍） |
| 基线先行 | 先 cargo build --release 不带 pcre2 确认全链路 OK（1m08s），把问题域缩到 pcre2-sys 一处再动手 | 排错定式：先缩域再选修法 |
| rpm %license 一行多文件 | More than one file on a line | rpm 4.14 每个 %license 单独一行 |
| %doc 整目录与 %license 重叠 | File listed twice COPYING | %files 逐文件列，不整目录 |
| debugsource 空 | Empty %files file debugsourcefiles.list | rg 已 strip；%global debug_package %{nil} |
| **镜像无 diff/git** | diff: command not found；build.rs 靠 git rev-parse 注入 hash 静默跳过 | dnf install diffutils git；rg --version 少 (rev …) 行功能无影响（记 RUN.md，装 git 重编可补） |

## 验证口径

rg --version → 基线搜索/正则 → --pcre2 前后顾断言 → JIT 生效确认 →
rpm 实装复测 → objdump 架构断言（awk -F'[:,]' 切尾逗号）。