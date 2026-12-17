---
name: python-abi10
type: layer1-infra
description: |
  ABI1.0 老世界（lns8.4/loongnix20.7/anolisos glibc2.28）的 Python ≥3.9 取货与
  打包纪律。触发词：python3.9、python3.11、老世界没有 python3、Cython、pip
  装不上、_distutils_hack、AssertionError import pip、shebang 依赖、
  %{?python}。系统只有 3.6 而项目钉 ≥3.9 时先读本篇再动手。
allowed-tools: [execute, read_file]
---

# Python ≥3.9 on ABI1.0 老世界（取货优先，自举免谈）

> 来源：12-17 uvloop-abi1 单实测（2h12m 里 55min 花在自举 CPython——本篇的使命
> 是让下一个人 0 分钟跳过去）。glibc≥2.34 新世界用系统 python3 即可，勿用本篇。

## 1. 先取货，不要重演侦察-自举全程

```bash
# ① 货架（首选）：lns8 编好的成套件
ls /work/cache/python3.11/ 2>/dev/null   # rpm + portable tar.gz 双形态，meta 钉 glibc 2.28
# 装 rpm：rpm -ivh python3.11-3.11.9-1.lns8.loongarch64.rpm
# 免装即用：tar 解到 /usr/local 直接拿 python3.11
```

已实测的**死路清单**（12-17 单花 20 分钟逐条验证，别再走）：
- lns8 `dnf` 源：**无任何 python3.9-3.13 包**（只有 3.6/2.7）；
- pypi.loongnix.cn：无 loongarch64 的 Cython 及多数需编译轮子；
- ftp.loongnix.cn toolchain 各目录：无 python 预编译件。

→ 货架无件才考虑从 python.org 源码自举（configure/make 在 32 核约 25-35 分钟，
编完**务必把 rpm+portable tar 打进 `/work/cache_out/`**，下个人就不用再编）。

## 2. 自举/改造 CPython 树的两个必修坑（打 python rpm 前不修，验收必挂）

**坑A：`_distutils_hack` AssertionError**
症状：删了 stdlib `distutils/` 的树里 `python3.11 -c "import pip, setuptools"`
（**pip 在 setuptools 之前**）报 AssertionError。
根因：setuptools 的 `distutils-precedence.pth`/`_distutils_hack` 仍指望接管
distutils，目标已不在。
处置：删 distutils 时**连带删** `site-packages/distutils-precedence.pth` 与
`_distutils_hack/`；验收用例必须含"pip 先于 setuptools 导入"（本单是 venv
实测偶然抓到的，照抄此用例即可必测必中）。

**坑B：rpm Requires 被 shebang 绝对路径污染**
症状：rpm 的 Requires 里出现 `/work/build/py311/...` 这类构建树路径依赖，装机必冲突。
根因：树内脚本 shebang 指向构建路径，rpm 的 shebang 依赖生成器照抄进元数据。
处置（spec 顶部）：
```spec
%global __requires_exclude ^/work/
```
（或打包前 `grep -rl '^#!.*python' | sed` 把 shebang 规范成 `/usr/bin/env python3.11`
——本单两手都做了，前者是兜底必修。）

## 3. uvloop/Cython 类扩展轮子速记

- Cython 用 pip 从源码装即可（`pip install "Cython>=3.1"`，走 https 到 pypi.org
  或 goproxy 同源网络，老世界能通）；
- `pip wheel uvloop` / `python3.11 -m pip wheel .` 出的 cp311-manylinux 轮子在
  lns8 直接可用（本单产物 `uvloop-0.24.0-cp311-cp311-linux_loongarch64.whl`）；
- uvloop 依赖的 libuv 上游 setup.py 会走 GitHub 拉子模块，慢/断时预下载
  libuv tar 放 `deps/libuv` 指过去。

## 4. 打包交付形态建议（照抄）

老世界 python 大件按本单三件套交付最通用：
1. **rpm**（有包管理的装机场景）；
2. **portable tar.gz**（无 root/容器即解即用，路径前缀 `/usr/local/python3.11`）；
3. meta.json `toolchain` 字段务必写全 `{python,gcc,glibc,openssl}`——
   老系统 openssl 1.1.1 是硬约束（本件绑 libcrypto.so.1.1，新系统件不可混）。
