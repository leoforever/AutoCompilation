---
name: mysql-974-abi10-lns84-loongarch64-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  MySQL 9.7.4 源码构建与 RPM 打包：Loongnix Server 8.4 / ABI1.0 老世界 /
  loongarch64 / GCC 10.3 devtoolset。触发词：mysql 9.7.4 abi1.0、lns8 mysql、
  老世界 mysql、GCC10 编 mysql、source_location 垫片、bit_cast 缺失、
  constraint complexity、throwing() without object、GLIBCXX_3.4.26。
  新世界（lns23/glibc2.38/GCC12）见 specific/mysql-974-loongnix-server-232 篇。
---

> 通用件指针：工具链取货/链接修复/rpcgen 见 `generic/abi10-toolchain`；
> GCC10 C++20 缺口见 `generic/gcc10-cpp20-gaps-abi10`；rpm 语法/布局见 `generic/rpm-packaging-abi10`。
> 本篇只留 MySQL 9.7.4 特有的补丁清单、cmake 参数、打包布局。

## 简要场景

- 软件：MySQL 9.7.4（git tag mysql-9.7.4 / codeload tarball 428MB）
- 系统：Loongnix Server 8.4，内核 4.19，glibc 2.28，ABI1.0 老世界
- 编译器：devtoolset-10 GCC 10.3.1（系统 gcc 8.3 不够，cmake 硬门 GCC≥11）
- 结果：**success**（ABI1.0 真机复编，2026-12-15 夜，人工照 A4C61B 攻略+8 新坑修复）
- 产物：mysql-9.7.4-1.lns8.loongarch64.rpm（84.9MB），三件套验证全过
  （initialize-insecure → daemonize → DDL/DML/用户权限 → 干净关停）
- 耗时：编译 ~40min（make -j30，32 核），打包 ~5min

## 与新世界篇（lns23）的根本差异

| 项 | 新世界 lns23 | 老世界 lns8.4（本篇） |
|---|---|---|
| GCC | 12.3 系统自带，C++23 原生 | 10.3 devtoolset，C++20+垫片 |
| cmake 门 | GCC≥11 满足 | 需放宽到≥10 + C++23→20 分流 |
| 补丁 | 0（或极少） | **13 处**（见下） |
| libstdc++ | 系统 3.4.30 够用 | 需携带 devtoolset 3.4.26（N5） |
| rpcgen | dnf 有包 | 无包，从 glibc-common-2.28-30.2 rpm 抽 |
| INSTALL_LAYOUT | RPM（lib64/mysql/） | TARGZ（lib/，lib/plugin/，lib/private/） |

## 源码补丁清单（13 处，全部已验证）

### cmake 层（2 处）
1. `CMakeLists.txt:521` C++23→按编译器分流：GNU<11 用 20，否则 23
2. `cmake/os/Linux.cmake:70` GCC≥11 硬门→≥10 + WARNING（不用 FORCE_UNSUPPORTED_COMPILER，副作用不可控）

### C++23→20 垫片（6 处）
3. `include/loongarch_abi10/source_location` 新增垫片头（__builtin_FILE/LINE/FUNCTION，column 恒 0）
4. `libs/mysql/strconv/conv/text_source_location.h` #include <source_location>→__has_include 探测+垫片回退
5. `router/src/harness/include/secure_memory_pool.h` Buckets::const_iterator 前加 typename（P0848R3 省写 GCC10 不行）
6. `strings/collations_internal.h` sv_hash_map 的 std::unordered_map→ankerl::unordered_dense::map（异构 find GCC11 才有）+ CMakeLists 全局 INCLUDE_DIRECTORIES(SYSTEM extra/unordered_dense/.../include)
7. `router/src/mysql_rest_service/src/mrs/database/helper/object_checksum.cc` std::bit_cast→本地 memcpy 版 abi10_bit_cast（3 条 static_assert；注意路径含 mysql_rest_service 层）
8. `sql/auth/sql_authorization.cc` 3 处 stringstream::view()→str()（防悬垂：先存局部 const std::string 再取 view；user.view().empty()→user.str().empty()）

### GCC10 编译器实现上限（3 处，本轮新发现 N3）
9. `libs/mysql/gtids/strconv/gtid_text_format.h` 约束模板重载→具体类型非模板重载
   `inline auto get_default_format(const Text_format &, const mysql::gtids::Gtid_set &)`
   （GCC10 MAX_CONSTRAINT_DEPTH 不可调，subsumption 比较爆栈；非模板精确匹配优先，语义等价：全树仅 Gtid_set 实例化在该 traits）
10. `libs/mysql/sets/nonthrowing_boundary_container_adaptor.h` throwing() 的 auto&→显式 Throwing_boundary_container_t&（auto 返回类型在 noexcept 子句里先于推导被使用，GCC10 独立限制）
11. 同文件 3 个模板方法（inplace_union/subtract/intersect(Input_set_t&&)）内先 `auto &w = throwing();` 局部绑定，lambda noexcept 子句内改用 w.f(...)（GCC10 concept 替换期 lambda-noexcept 内依赖名 this 绑定丢失）

### 构建系统（2 处）
12. `CMakeLists.txt` INFO_BIN 从 ALL 摘掉（MY_ADD_CUSTOM_TARGET(INFO_BIN ALL→去 ALL）：它在 make 期调 mysqld --help，GLIBCXX 版本不够会卡死 make install）
13. rpcgen 从 glibc-common-2.28-30.2 rpm 抽文件放 /work/build/cc/rpcgen（不降级系统 glibc）

## cmake 参数（已验证）

```bash
export PATH=/work/build/cc:/usr/bin:/bin   # 包装工具链前置
export CC=/work/build/cc/gcc CXX=/work/build/cc/g++
cmake /work/src \
  -DCMAKE_BUILD_TYPE=Release \
  -DWITH_BOOST=/work/src/extra/boost/boost_1_87_0 \
  -DWITH_UNIT_TESTS=OFF -DWITH_ROUTER=ON -DDOWNLOAD_BOOST=0 \
  -DCMAKE_INSTALL_PREFIX=/usr -DMYSQL_DATADIR=/var/lib/mysql \
  -DWITH_SSL=system -DWITH_ZLIB=bundled -DWITH_LZ4=bundled \
  -DWITH_ZSTD=bundled -DWITH_PROTOBUF=bundled -DWITH_ICU=bundled \
  -DWITH_CURL=bundled -DWITH_NUMA=ON
make -k -j30    # -k 容错首轮盘点所有缺口，补丁打完再增量
```

## 打包要点（上单 A4C61B 死因+本轮 4 轮 rpmbuild 教训）

1. **%files 必核 staged 实际布局**：默认 TARGZ 布局（lib/ 非 lib64/，plugin 在 lib/plugin/，
   private 在 lib/private/，无 systemd unit）——先 ls staged 再写 %files，别按 RPM 布局猜
2. **携带 devtoolset libstdc++.so.6.0.28**→lib/private/ + /etc/ld.so.conf.d/mysql-private.conf
   （系统只到 GLIBCXX_3.4.25，产物需 3.4.26；patchelf 8.4 无包，ld.so.conf.d 兜底）
3. **%post install -d 幂等掰正属主**（11-23 定案）：/var/lib/mysql、/var/lib/mysql-files、
   /var/run/mysqld 全 -o mysql -g mysql（rpm 对已存在目录不重置属主）
4. spec 注释里不写 %install/%build 等段名（rpm 4.14 仍识别为段头）；
   BuildRequires 无依赖时整行注释掉（中文值"无"被当包名）；%changelog 星期要对
5. systemd unit staged 无则手写最小版（Type=notify + User=mysql + RuntimeDirectory=mysqld）
6. build-id 与 devtoolset-libstdc++ 包冲突→rpm -ivh --replacefiles（或 spec 排除 .build-id）
7. AutoReqProv: no + 手工 Requires（旧世界 rpm 4.14 自动依赖探测不可靠）

## 验证（三件套，全过）

```bash
rpm -ivh --replacefiles mysql-9.7.4-1.lns8.loongarch64.rpm
/usr/bin/mysqld --version    # Ver 9.7.4 for Linux on loongarch64 (Source distribution)
ldconfig && ldd /usr/bin/mysqld | grep stdc   # → lib/private/libstdc++.so.6 ✓
mysqld --initialize-insecure --user=mysql --datadir=/var/lib/mysql
mysqld --user=mysql --port=13306 --socket=/tmp/mysql-test.sock --daemonize
mysql --socket=/tmp/mysql-test.sock -u root -e "CREATE DATABASE test; ..."
# DDL/DML/用户权限/干净关停 全过
```

## 已知限制

- INFO_BIN/INFO_SRC 文档未生成（摘了 ALL，不影响二进制功能）
- mysql-test 套件未跑（WITH_UNIT_TESTS=OFF，staged 含 mysql-test 目录但 spec 排除）
- CYCLE timer 不可用（4.19 内核老世界，performance_schema WAIT 事件不计时，Warning 非 Error）
- 单线程/多线程性能未测（本单目标是编译+打包+功能验证）