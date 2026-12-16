---
name: redis-725-abi10-lns84-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  Redis 7.2.5 源码构建与 RPM 打包：Loongnix Server 8.4 / ABI1.0 / loongarch64 /
  系统 GCC 8.3（无需 devtoolset）。触发词：redis abi1.0、lns8 redis、
  redis jemalloc loongarch、redis DESTDIR、hiredis ssl 缺头、deps 静态库缺失。
  纯 C + Makefile 系旧世界基线案例（与 MySQL C++23 极端对照）。
---

> 通用件指针：环境普查/工具缺失见 `generic/abi10-toolchain`；
> rpm 语法/依赖包名见 `generic/rpm-packaging-abi10`。本篇只留 redis 特有配方。
> 案源：T-20261216044939-20FA81（success，阶段5=2051s，产物 rpm+tar.gz 7 件）。

## 关键结论（先读）

1. **系统 gcc 8.3 直接编，无需 devtoolset/垫片**——纯 C 工程是旧世界最省事分支
2. **jemalloc"无 loongarch 支持"是误判**：configure grep loongarch=0 但通用分支
   （LG_SIZEOF_PTR=3→LG_VADDR=64 + 运行时 getconf PAGE_SIZE→LG_PAGE=14）正常工作。
   **16K 页内核被运行时 detect 正确匹配**，--test-memory 通过，INFO memory 确认
   mem_allocator:jemalloc。别急着退化 MALLOC=libc（本次第一反应就踩了）
3. 编译参数：`make MALLOC=jemalloc BUILD_TLS=yes -j$(nproc)`

## 踩坑速查（6 坑全修）

| 坑 | 症状 | 修法 |
|---|---|---|
| TLS 缺头 | ssl.c/tls.c fatal error: openssl/ssl.h | dnf install openssl-devel（8.4 只有运行库无 -devel） |
| **deps 不补建** | 二轮 make 报 libhiredis.a 不存在（.o 在 .a 无） | src/Makefile 只在 CFLAGS 变化时重建 deps；**deps 失败后必须 make distclean 或手工 cd deps && make hiredis USE_SSL=1**，别指望重跑自愈 |
| **无 DESTDIR** | make install DESTDIR=... rc=0 但目录空，二进制直写 /usr/local | redis 上游 install 只认 PREFIX；spec 用 `make install PREFIX=%{buildroot}%{prefix_dir}`（redis 无运行时路径依赖，安全） |
| 依赖包名 | Requires: openssl1-libs 无法满足 | 那是 fedora/rhel9 命名；lns8 的 1.1.1g 由 **openssl-libs** 提供（rpm -qf /lib64/libssl.so.1.1 实证） |
| 验证夹具 | rpm -ivh --test 已装包报 already installed 被误判 | 改 rpm -qp --requires 逐条反查；--whatprovides 不解析带版本约束的依赖串，需自写 name op ver 拆解+sort -V |
| objdump 尾逗号 | architecture: Loongarch64, 断言不等 | awk -F'[:,]' 切分+去空格+小写 |

## 验证口径

redis-server --version（malloc=jemalloc-5.3.0）→ --test-memory 1 →
rpm 实装 → 起服务 SET/GET → INFO memory 确认 jemalloc → 干净关停。