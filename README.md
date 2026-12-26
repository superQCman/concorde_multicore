# Concorde Multicore

用一份工作线程轨迹，比较核数、SMT、队列容量和缓存配置如何改变 CPU 完成时间。C++17 引擎从微操作依赖和资源占用推算每个线程的首尾提交周期，并跟踪私有 L1、共享 L2、跨核行转移和 DRAM 服务。Python 基线用于查看各资源对窗口耗时的约束。

这是基于 [Concorde（ISCA 2025）](https://doi.org/10.1145/3695053.3731037) 思路扩展的独立多核实现。**CPU-L2** 表示这里的时序建模层级，**L2 Cache** 表示芯片内的共享二级缓存。两种引擎都从给定的动态指令流开始，不需要训练权重、gem5 或原项目目录。

## 快速开始

在小端 Linux 上使用支持 C++17 的编译器、CMake 和 Python 3.10+。Python 只用标准库。以下命令在 GCC 11.4、CMake 3.27 和 Python 3.14 下验证。

```bash
git clone https://github.com/superQCman/concorde_multicore.git
cd concorde_multicore
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j 2
ctest --test-dir build --output-on-failure
./build/concorde_team examples/mean4 configs/dual_smt.cfg --cache-stats \
  > build/workers.csv 2> build/cache.csv
cat build/workers.csv build/cache.csv
```

只需要主引擎时，也可以直接执行 `g++ -O3 -std=c++17 src/core.cpp -o concorde_team`，或给 CMake 加 `-DBUILD_TESTING=OFF`。

**第一次运行应该看到什么？** 四个线程的 `first` 均为 131，最晚的 `last` 为 1759。全组耗时为 `1759 − 131 = 1628` 周期，在 2 GHz 下为 814 ns。`memory_requests`、`invalidations`、`remote`、`dram_misses` 和 `merged_reads` 是全组计数，每行重复显示，取一次即可。`--cache-stats` 将取指、加载、存储的缓存明细另写到标准错误流。

## 三个可复现的配置

示例把一个 4 × 128 均值算子分给两个或四个线程。六份 QIR1 文件保存依赖、访存和控制流信息。下面后两行复用同一份四线程轨迹，只切换硬件配置。

```bash
./build/concorde_team examples/mean2 configs/dual_smt.cfg
./build/concorde_team examples/mean4 configs/dual_smt.cfg
./build/concorde_team examples/mean4 configs/quad.cfg
```

| 物理核 × 每核上下文 | 活跃上下文 | C++ 周期 | Python 基线周期 | 历史 gem5 O3 周期 | C++ 绝对相对误差 |
|---|---|---:|---:|---:|---:|
| 2 × 2 | 0、2 | 2127 | 2100 | 2192 | 2.97% |
| 2 × 2 | 0、1、2、3 | 1628 | 1238 | 1873 | 13.08% |
| 4 × 1 | 0、1、2、3 | 1384 | 1255 | 1431 | 3.28% |

C++ 和 Python 两列可在本仓库重算。gem5 列来自相同工作量的历史参考记录，只用于评分。测试逐行比对 [C++ 预期输出](tests/golden/)，同时检查每线程宏指令数、微操作数和物理 PC 指纹。

## 查看轨迹，生成新输入，运行对照

```bash
python3 tools/inspect_qir.py examples/mean4/context_0.ir --start 6 --limit 1
python3 tools/make_example.py build/demo --pattern shared
./build/concorde_team build/demo configs/dual_smt.cfg --cache-stats
python3 -m baseline examples/mean4 configs/dual_smt.cfg --full > build/baseline.json
```

生成器要求输出目录尚不存在，生成后可反复使用。`shared` 演示两个核合并读请求，`private` 将数据隔开一行，`false-sharing` 让两核写入同一行的不同位置。通过修改 [生成器](tools/make_example.py) 可以构造新的微操作序列。

## 文档与代码

| 如果你想了解 | 从这里开始 |
|---|---|
| 从工作区间到 QIR、硬件参数、模拟、外部服务回填和误差核对 | [实现流程与复现指南](docs/IMPLEMENTATION_CN.md) |
| 线程仲裁、乱序发射、SMT 资源分配、分支恢复、ROB 与写队列 | [从一条微操作到多核提交时间](docs/ENGINE_CN.md) |
| 缺失率分母、读合并、所有权转移、脏写回、DDR 和三个对照实验 | [Cache Miss 专章](docs/CACHE_MISS_CN.md) |
| 修改 C++ 主引擎 | [QIR 驱动](src/qir_team_main.hh) · [核内时序](src/core.cpp) · [共享存储](src/team_memory.hh) · [DDR](src/ddr_edges.hh) |
| 分资源基线与回归 | [Python 入口](baseline/__main__.py) · [资源递推](baseline/concorde_resources.py) · [回归测试](tests/test_sim.py) |

## 适用边界

给定轨迹决定了执行路径和线程分工。模型不会自行执行任意 ELF、重新生成分支路径或模拟操作系统调度。缓存采用目录和请求级时间近似，跨线程锁等待需要额外的同步信息。归档回放与独立参考机的精度比较是两件事，具体核验口径见[实现流程](docs/IMPLEMENTATION_CN.md)。

参考文献为 Arash Nasr-Esfahany 等人的 [Concorde: Fast and Accurate CPU Performance Modeling with Compositional Analytical-ML Fusion](https://doi.org/10.1145/3695053.3731037)，ISCA 2025。这里发布的多核扩展采用解析推理，未附带原论文的训练流程。
