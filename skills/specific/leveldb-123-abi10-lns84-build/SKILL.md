---
name: leveldb-123-abi10-lns84-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  LevelDB 1.23 源码构建与 RPM 打包（static+shared 双树）：Loongnix Server 8.4 /
  ABI1.0 / loongarch64 / 系统 GCC 8.3（C++11 足够，无需 devtoolset）。触发词：
  leveldb abi1.0、lns8 leveldb、benchmark cycleclock loongarch、rdtime.d、
  gtest ParseInt32 undefined、leveldbutil 未进包、debugsourcefiles.list empty。
  轻量 C++11 cmake 工程旧世界案例（与 MySQL C++23 极端对照）。
---

> 通用件指针：submodule tarball 取货/benchmark 架构分支见 `generic/abi10-toolchain`；
> cmake 双树/debug_package 见 `generic/rpm-packaging-abi10`（cmake-cpp 主篇新世界专用，本世界勿套）。
> 案源：T-20261216044939-1758D2（success，阶段5=2779s，产物 10 件含 devel/static/util 子包）。

## 关键结论

1. **C++11 老项目反而省事**：系统 gcc 8.3 足够，产物最高只需 GLIBCXX_3.4.21
   （objdump 实证）→ 无需 devtoolset、无需携带 libstdc++。攻略的 C++20 垫片全篇不适用
2. **redhat-rpm-config 在 8.4 源里不存在**（RHEL8 惯例包名），不装也能正常 rpmbuild
3. 双树配方：static 树（-DBUILD_SHARED_LIBS=OFF，编测试全绿）+
   shared 树（ON，-DLEVELDB_BUILD_TESTS=OFF 交付）；.a 归 leveldb-static 子包

## 踩坑速查（7 坑全修）

| 坑 | 症状 | 修法 |
|---|---|---|
| submodule 拉不动 | git submodule update 443 超时（curl github 却 200） | git smart-http 长连接被断，短 HTTPS 可达；codeload tarball 按 **pin 的 commit SHA**（非 tag）还原 third_party |
| tag tarball 404 | curl 落 14 字节 "404: Not Found" 但 rc=0 | 用 commit SHA；**file 一下再解包，别信 curl 退出码** |
| **benchmark 无 loongarch 分支** | cycleclock.h:205 #error You need to define CycleTimer + -Werror 升级 | 插 `#elif defined(__loongarch__)` 分支用 **rdtime.d CSR**（asm volatile("rdtime.d %0, $zero" : "=r"(val.val))），语义同 aarch64 系统计数器；先最小 C++ 用例真机跑通再打补丁（patch 随产物交付） |
| **gtest 链接失败** | shared 树 libgmock.so undefined ParseInt32 | leveldb 的 -fvisibility=hidden 泄漏进 add_subdirectory(googletest)，gtest 1.10 内部符号无 visibility 属性被隐藏；**交付不编测试**（TESTS=OFF），测试只在 static 树编；不改上游 visibility 策略 |
| .a 被误删 | %files File not found libleveldb.a | spec 里多写的 rm -f .a 删了 static 子包文件；先装 static 再装 shared，别 rm |
| debugsource 空 | Empty %files file debugsourcefiles.list | 相对路径构建致 find-debuginfo 收集不到源；`%global debug_package %{nil}`（记入已知限制） |
| **leveldbutil 不进包+RPATH 污染** | util 子包空；objdump RPATH 指向构建目录 | 上游 CMake 从不 install leveldbutil → spec 手工 install -m 0755；configure 加 **-DCMAKE_SKIP_RPATH=ON** |

## 验证口径

rpm 实装（主包+devel+static+util）→ 自写 C++ 链接 -lleveldb 编 put/get 用例 →
leveldbutil dump → ldd 无构建目录 RPATH → 测试树（static）ctest 全绿。