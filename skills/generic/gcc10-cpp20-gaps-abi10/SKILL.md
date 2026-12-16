---
name: gcc10-cpp20-gaps-abi10
type: layer1-infra
allowed-tools: [execute, read_file]
description: |
  GCC 10（devtoolset-10 / 老世界最高可用）编译现代 C++20/23 工程的特性缺口与修复模式。
  触发词：GCC10 C++23、source_location 缺失、bit_cast 缺失、constraint complexity、
  throwing() without object、auto before deduction、lambda noexcept 依赖名、
  unordered_map 异构 find、stringstream view、typename 省写。
  适用：任何要求 GCC≥11 但老世界只有 10.3 的 C++ 项目（MySQL/ClickHouse/LLVM 等）。
---

# GCC 10 编译现代 C++ 的缺口与修复模式

## 0. 判版本

```bash
g++ --version    # 10.3.1 → 本篇适用；12+ → 不需要
g++ -std=c++2b -fsyntax-only -x c++ /dev/null 2>&1  # unrecognized → 最高 c++20
```

## 1. 特性缺口速查表（全部 -fsyntax-only 实测）

| 特性 | GCC10 | 首次可用 | 修复模式 |
|---|---|---|---|
| `<source_location>` | ❌ | GCC11 | __has_include 探测+垫片（__builtin_FILE/LINE/FUNCTION；__builtin_COLUMN 也没有→column 恒 0） |
| `std::bit_cast` | ❌ | GCC11 | memcpy 版+3 条 static_assert（sizeof 相等+两侧 trivially_copyable）；__builtin_bit_cast 函数式写法 GCC10 也不可用 |
| `std::ranges::to` | ❌ | GCC13 | 手写循环 |
| `std::to_underlying` | ❌ | GCC13 | static_cast |
| `unordered_map::find(string_view)` 异构 | ❌ | GCC11 | 换 vendor 的 ankerl::unordered_dense::map（header-only） |
| `stringstream::view()` | ❌ | GCC11 | str() 存局部 const string 再取 view（防悬垂） |
| `typename` 省写（P0848R3） | ❌ | GCC12 | 依赖类型前显式加 typename |
| `-std=c++2b` 拼写 | ❌ | GCC11 | cmake 按编译器版本分流（<11 用 20） |
| `std::atomic_ref` / `std::ssize` / `starts_with` | ✅ | GCC10 | 无需修 |

## 2. 编译器实现上限（不是代码 bug，是 GCC10 硬限制）

### 2a. 约束 subsumption 复杂度墙
症状：`exceeds the maximum constraint complexity`（requires 子句展开后 /\ \/ 链巨大）
根因：GCC10 MAX_CONSTRAINT_DEPTH 硬编码，**无 --param 可调**（g++ -Q --help=params 实测无 constraint 项），GCC11 放宽
修复：把约束模板重载改成**具体类型非模板重载**——精确匹配优先于模板，根本不做 subsumption 比较。
语义等价论证：确认全树只有该具体类型实例化在这组 traits 上。

### 2b. auto 返回类型在 noexcept 子句里先于推导被使用
症状：`use of 'auto& f()' before deduction of 'auto'`
触发：`auto g() noexcept(noexcept(f().h())) { ... }` 且 f() 返回 auto&
修复：f() 的返回类型改显式（不用 auto）

### 2c. lambda noexcept 子句内依赖名 this 绑定丢失（最隐蔽）
症状：`cannot call member function 'f()' without object`（在 concept requires 替换期）
触发四条件齐：①模板类 ②继承基类 ③lambda 的 noexcept(noexcept(...)) 内调成员函数 ④concept requires 探测该成员
根因：GCC10 在模板+concept 替换上下文里对 lambda noexcept 子句做表达式求值时 this 绑定丢失（GCC11 修复）
修复：lambda 外先 `auto &w = this->f();` 局部绑定，lambda 内用 w.h(...)
最小复现：见 MySQL 9.7.4 abi10 篇 N3（t9.cc/t11.cc）

## 3. cmake 硬门放宽原则

- 改版本判断（VERSION_LESS 11→10）+ 降级 WARNING，**不用 FORCE_UNSUPPORTED_COMPILER**
  （那会跳过整段编译器检查含 ADD_DEFINITIONS/编译选项探测，副作用不可控）
- C++ 标准按编译器分流：GNU<11 用 20，否则保持 23
- 放宽后必须逐个 -fsyntax-only 验证实际缺口（§1 表），别假设"放宽就能编"

## 4. devtoolset-10 链接修复（8.4 打包缺陷，必治）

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

## 5. 部署坑：devtoolset 产物 GLIBCXX 版本 > 系统库

症状：`/lib64/libstdc++.so.6: version GLIBCXX_3.4.26 not found`
根因：devtoolset-10 libstdc++.so.6.0.28 提供 3.4.26，系统 gcc8.3 配套只到 3.4.25
修复（三选一；8.4 全仓无 patchelf 包——方案 1 用链接期 -Wl,-rpath，
别指望事后 patchelf）：
1. 随包携带 libstdc++.so.6.0.28 + RPATH=$ORIGIN/../lib/private（链接期 -Wl,-rpath）
2. /etc/ld.so.conf.d/xxx-private.conf 指向私有库目录 + %post ldconfig（patchelf 无包时兜底）
3. 静态链 libstdc++（-static-libstdc++，产物增大但零部署依赖）
验证：LD_LIBRARY_PATH=/opt/rh/devtoolset-10/root/usr/lib 下跑 --version 先确认二进制本身没问题