---
name: envoy-loongarch64-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  Envoy（envoyproxy/envoy，bazel 工程）loongarch64 源码构建与交付。触发词：envoy、
  envoy-static、distroless、bazel 编 C++、proxy_wasm、brotli Werror、luajit、
  envoy 打包 rpm。前置：bazel 自举先读 generic/bazel-loongarch64。
  来源 12-17 Kylin V11 单实测（推进 4h 至依赖攻坚尾声被超时击毙，全部错误面已探明）。
---

# Envoy on loongarch64（实测错误集 + 一把过配方）

> 通用件指针：bazel 自举三关见 `generic/bazel-loongarch64`；rpm 打包纪律按系统
> 选 `generic/rpm-packaging` 或 `generic/rpm-packaging-abi10`。

## 0. 开工判定（省时关键，先做）

- **任务名叫 distroless 不要慌**：那是 Envoy 上游镜像发布形态（Dockerfile-envoy 的
  envoy-distroless 阶段）。编译容器里没有 docker，**按"编 envoy-static 二进制 + rpm
  交付"落地**，BUILD_NOTES 里写明该语义解释即可（12-17 实测口径）。
- 工具链路线定死 `--config=gcc`：官方 CI 用 clang+libc++，loongarch64 无上游
  clang/lld 件，别找；gold linker 在部分源（Kylin V11）也没有，链接选项按实测调。
- 这是**小时级工程**（bazel 分析 30min+编译 2h+）：先读 §3 预设全部 flag 再发起
  首轮构建，不要 build1 裸跑撞一个修一个——12-17 单 6 轮构建的错全部在 §2 有记录。

## 1. 环境与 bazel

Kylin V11 裸容器连 tar/patch/which 都没有：一次性 `dnf -y install gcc gcc-c++ make
patch tar gzip xz unzip which file cmake python3 java-21-openjdk-devel rpm-build
ninja-build`（包名是 **ninja-build**，dnf 里没有 `ninja`）。
glibc 2.38 / gcc 12.3 档位足够。bazel 按专篇自举，产物立刻进 /work/cache_out。

## 2. 已探明的依赖错误全集（12-17 build1→6 实录，照方处置）

| 目标 | 症状 | 处置 |
|---|---|---|
| brotli | `Compiling c/enc/encode.c failed: gcc ... cc1: all warnings being treated as errors` | `--copt -Wno-error`（全局限噪，别改 brotli 树） |
| proxy_wasm_cpp_host | `Compiling src/wasm.cc failed` | **`--define wasm=disabled`**（上游 v8/wasm 无 loong 端口，直接关，别修） |
| luajit（foreign_cc Configure） | `Foreign Cc - Configure: Building luajit failed: (Exit 2)` | LuaJIT 无 loongarch64 后端，**修不好**。删 lua 扩展位：改 `extensions_build_config.bzl` 去 `envoy.string_matcher.lua` + `envoy.filters.http.lua` 相关项，或 `--define=//...` 按工程开关裁剪 |
| tcmalloc | （预防）gperftools loong 支持不稳 | `--define tcmalloc=disabled`（用系统 malloc） |
| rules_go / rules_rust / rules_buf / aspect_bazel_lib / platforms / llvm_toolchain / rules_foreign_cc | 平台表无 loongarch64 / 宿主工具下载 404 | 逐库本地补丁 + `--override_repository=<名>=<补丁树>`（12-17 实战用过这 9 个 override 位）。**每个补丁树 tar 进 /work/cache_out** |
| boringssl | 分析期 override 过（未爆错，预防位） | 如遇汇编分支判定，同 override 处理 |

## 3. 推荐首轮命令（把 §2 全预置，一轮到位）

```bash
cd /work/src && setsid nohup bash -c '
/usr/local/bin/bazel-{ver} --output_base=/work/build/ob1 \
  --nosystem_c_bazel=yes build --config=gcc \
  --copt=-Wno-error \
  --define wasm=disabled --define tcmalloc=disabled \
  --override_repository=rules_go=<补丁树> \
  --override_repository=platforms=<补丁树> \
  ...（按 §2 逐个挂）\
  //source/exe:envoy-static \
  >/work/build/envoy_build.log 2>&1; echo $? >/work/build/envoy_build.rc' &
# 轮询用短 sleep 阶梯（30s 起步），别 sleep 300 等满
```

注意 bazel 常驻 server + 沙箱：output_base 放 /work（大盘），别放 /tmp。

## 4. 交付与打包（走到这一步≈成功在望）

1. 产物：`bazel-bin/source/exe/envoy-static`（静态，ldd 应无依赖或极少）；
   `envoy --version` 冒烟 + `objdump -f` 验 loongarch 架构标记。
2. rpm：源码树 git archive 出 tar → spec 里 **不做二次编译**（%build 直接
   拷 bazel-bin 产物，bazel 已在 %prep 外完成），避免 rpm 内再跑 2 小时 bazel；
   %{dist} 按系统（Kylin 看 `rpm --eval %{dist}` 实测值）。
3. **边做边抢救**（12-17 血泪：4h 超时击毙时 bazel+九个补丁树全在容器里陪葬）：
   - bazel 二进制、各 rules 补丁树 tar、envoy-static 一旦产出 → 立刻 cp 到
     `/work/cache_out/<目录>/` 并补 meta.json；
   - 工程超过 1 小时级别时，**每过一个里程碑（bazel 通/分析通/编译过半）就更新
     BUILD_NOTES**——超时击毙时它是平台唯一能抢救走的东西，写给下一个人续跑用。

## 5. 时间预算（给排期和超时配置参考）

自举 bazel ~1h（无货架件时）→ envoy 分析 ~30min → 32 核编译 2-4h → 打包验收
~40min。**全程 4-6h 起**：任务超时上限低于 6h 别接 Envoy，或先让货架有
bazel+补丁树（砍掉前两段，剩 3-4h）。12-17 单死因即 4h 上限（14530s>14400s），
当时距依赖全绿只剩最后 1-2 个扩展裁剪。
