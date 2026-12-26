# Cache Miss 如何影响多核耗时

两颗核分别读同一块冷数据，可能发生两次 L1 缺失、一次共享 L2 缺失，最终只向 DRAM 发出一次读请求。第二个核仍要等数据到达。这个例子说明必须分开看**标签命中、访问权限和数据就绪时间**。

本章只讲 C++ 主引擎。这里的 L2 指共享二级缓存。CPU-L2 是仿真精度层级，两者名称相似，用途不同。

## 1. 跟踪一次访问

入口依次为 [核内时序](../src/core.cpp) 的 `NativeConcorde::visit`、[多核缓存](../src/team_memory.hh) 的 `TeamPort` 和 `TeamMemory::access`。每次运行从空标签、空目录和关闭的 DRAM 行开始。

```mermaid
flowchart TD
  A["取指换行 / 未旁路的数据请求"] --> B{"本核标签命中且权限足够？"}
  B -->|是| C["等待本地延迟和已有回包"]
  B -->|否| D{"可合并到已有读请求？"}
  D -->|是| E["共享回包时间"]
  D -->|否| F{"共享 L2 标签命中？"}
  F -->|否| G["分配 L2 行并请求 DDR"]
  F -->|是| H["远端所有者 / 写升级 / L2 数据"]
  E --> I["更新目录、私有标签和返回时间"]
  G --> I
  H --> I
  G --> J["如有 victim，撤销私有副本并按需写回"]
```

**指令。** 只有宏指令开头会检查取指。每个线程保留最近一次取指的行号，行号不变时跳过探测。跨行指令依次等待各行的返回。分支重新定向后若仍在前一行，也不会额外探测。这影响取指缺失率的分母。

**数据。** 先检查本线程尚在途的写。完全覆盖的写可以直接转发给加载，部分重叠会让加载等待。进入缓存后，用 `addr // line` 到 `(addr + bytes - 1) // line` 的闭区间拆行。例如 64 B 行中偏移 60 的 8 B 读要探测两行，等待较晚的回包。写在提交后发出，其可见时间决定 SQ 槽位何时能复用。

## 2. 如何判断命中、失效和替换

`SetTags` 的组数为 `capacity_bytes / (ways × line)`。配置必须整除。组号为 `line_number % sets`，在该组内查完整行号。成功访问时更新递增时间戳，分配时优先选空槽，否则淘汰最久未使用的槽。以 `dual_smt.cfg` 为例，L1D 为 32 KiB、8 路、64 B 行，共 64 组。相隔 4096 B 的两个地址落到同一 L1D 组。共享 L2 为 512 KiB、8 路，共 1024 组。

`TeamPort::request` 把数据访存拆成覆盖的物理行，各行使用相同的请求起点，取最晚回包时间。每次访问都进入 `TeamMemory::access`。标签由 `src/stream_core/ordered_memory.hh` 的 `SetTags` 管理，按行号取模选组，使用访问顺序淘汰组内最久未用的标签。共享 L2 淘汰行时，同步删除各核对应的 L1I 和 L1D 标签，对标记为脏的行安排 DDR 写回。

目录 `Line` 保存共享者位图 `sharers`、所有者 `owner`、上次服务时间 `ready`、读请求起点 `readStart` 和脏位 `dirty`。表中按判断优先级列出主要服务路径。令 `t` 为请求周期，`s = max(t, ready)`。表中给出 CPU 可见的返回周期，最后的 `+1` 对应 CPU 采样回包的下一个时钟沿。

| 路径 | 条件 | 返回周期 |
| --- | --- | --- |
| 本核命中 | 标签命中，读或本核独占写 | `max(t + local, ready) + 1` |
| 读合并 | 读未命中私有标签，命中在途读窗口 | `ready + 1` |
| L2 未命中 | L2 未找到标签 | `DDR.read(t + dir_out) + dir_in + 1` |
| 远端所有者 | 另一核拥有该行 | `s + remote + 1` |
| 写升级 | 写请求且还有其他共享者 | `s + upgrade + 1` |
| 共享缓存命中 | 其余 L2 命中 | `s + l2 + 1` |

进入目录写授权路径时，其他共享核上的标签会失效，当前核成为唯一所有者并设置脏位。读共享会更新位图，必要时撤销独占所有权。这些状态足以近似常见 MESI 路径，但不包含完整协议瞬态及逐条失效确认。私有行淘汰后可保留保守的共享者记录，独占行本地写命中的快速返回路径也不会单独更新脏位。因此失效数和写回流量应按当前实现解释。

## 3. 两个读请求何时能合并

```text
atL2   = t + local + l1_request_latency + network_leg
l2Data = ready - to_l1_latency - network_leg
可合并 = 读请求且私有标签未命中，且 0 ≤ readStart ≤ atL2 < l2Data
```

读缺失在 L2 分配行时记录 `readStart`。若另一核的读到达时数据仍在途中，它可以共享该回包。举例说，首个读的 `readStart = 7`，估算的 `l2Data = 45`。第二个读在第 44 拍到达 L2 时可以合并，第 45 拍到达则不满足条件。这条规则也涵盖取指请求。

实现用配置的网络延迟估算到达时间，不重放逐跳排队。经过目录的写请求会关闭读合并窗口。连续读服务会更新 `ready`，上界由当前 `ready` 反推，因此该窗口是近似值。比较两套放置方案时，建议把 `merged_reads`、`remote` 和 `dram_misses` 放在一起看。

## 4. DDR 的时钟域

`DdrEdges::request` 把缓存行映射到通道，再去掉通道交织位，得到通道内部的局部行号。令 `S = dram_interleave_lines`、`C = dram_channels`，`lineNo` 是全局缓存行号。

```text
channel = (lineNo // S) % C
local   = (lineNo // S // C) * S + lineNo % S
stripe  = local // (devices_per_rank * device_rowbuffer_size // line)
bank    = stripe % banks_per_rank
rank    = (stripe // banks_per_rank) % ranks_per_channel
row     = stripe // banks_per_rank // ranks_per_channel
```

1. 以 `arrival * period + static_frontend_latency` 把 CPU 周期转换成控制器 tick。
2. 命中打开的行时可直接申请列命令。换行时检查预充电、最小激活间隔和四次激活窗口，加入 `tRP`、`tRRD`、`tXAW`、`tRCD` 等适用约束。已打开的行由 `tRAS`、读写恢复时序及 `max_accesses_per_row` 约束。
3. 同通道列命令共享总线。切换 rank 或读写方向会引入相应的转换时间，传输占用 `tBURST`。
4. 读使用 `tCL`，写使用 `tCWL`，再计突发长度和 `static_backend_latency`，最后除以 `period` 向上取整回到 CPU 周期。

该路径根据已经处理的请求在线预约时序。它不会预见未来的行命中，也没有完整控制器的刷新、有限读写队列和 FR-FCFS 重排。修改 DRAM 参数时应首先检查单位，尤其避免把以 tick 表示的 `tCL` 直接当作 CPU 周期。

## 5. 可以直接复现的三个实验

在仓库根目录完成编译后运行。生成器只创建新目录，重复实验可直接重用已生成的目录。

```bash
for pattern in shared private false-sharing
do
  python3 tools/make_example.py "build/$pattern" --pattern "$pattern"
  ./build/concorde_team "build/$pattern" configs/dual_smt.cfg --cache-stats \
    > "build/$pattern.csv" 2> "build/$pattern.cache.csv"
  cat "build/$pattern.csv" "build/$pattern.cache.csv"
done
```

生成器把两个线程放在上下文 0 和 2，各自从同一个指令行取指。每个线程有四条宏指令，第二条加载，第三条依赖加载结果，第四条在伪共享实验中改为写。前两组只改变第二个线程的数据地址。

| 实验 | 两个数据首地址 | 加载 L1 标签缺失 | 加载 L2 缺失 | 加载合并 | 写权限缺失 | 失效数 | 提交区间 |
|---|---|---:|---:|---:|---:|---:|---:|
| shared | 8192、8192 | 2 | 1 | 1 | 0 | 0 | 100 周期 |
| private | 8192、8256 | 2 | 2 | 0 | 0 | 0 | 127 周期 |
| false-sharing | 8192、8200 | 2 | 1 | 1 | 1 | 2 | 100 周期 |

- `shared` 中，两个核分别冷读同一行。第二次加载在窗口内到达，复用第一笔回包。两个线程还共享一次指令行填充，主 CSV 的 `merged_reads` 因而为 2。
- `private` 中，第二个数据地址跨到下一行，多一次真实的 L2 缺失。这里总耗时增加 27 周期。它与取指、依赖、DRAM 行状态和并发相关，不能用它代表固定的每次缺失惩罚。
- `false-sharing` 中，两个 8 B 字互不重叠，却位于同一行。一个写走权限升级，另一个写需要远端所有者转移。两次失效没有拉长这段提交区间，因为写在末条提交后继续完成。可以增加后续依赖或缩小 SQ 来观察写路径的影响。

## 6. 读懂计数器和缺失率

默认 stdout 是每线程提交记录。加上 `--cache-stats` 会在成功运行时向 stderr 写出另一张 CSV，按 `ifetch`、`load`、`store` 各占一行。先检查退出码，出错时 stderr 是诊断消息。

| 字段 | 累计条件 |
|---|---|
| `probes` | 每次调用 `access` 计一次，包括跨行拆分后的各行 |
| `l1_tag_misses` | 当前核对应的私有标签不存在 |
| `permission_misses` | 有本核标签，写仍需目录授权 |
| `l2_probes` | 上两项之和，包含可合并的读 |
| `l2_misses` | L2 新分配并发起 DRAM 读，包含写分配 |
| `merged_reads` | 私有标签缺失后共享已有的读回包 |
| `remote`、`upgrades` | 分别走远端所有者、共享写升级路径的次数 |
| `l2_evictions`、`dirty_writebacks` | 本次需求导致的 L2 淘汰及脏写回，按触发请求类型归类 |

按需选择一行或先把相关行的分子、分母分别相加。若分母为零，报告无样本。

```text
L1 标签缺失率          = l1_tag_misses / probes
需共享层服务的比例     = l2_probes / probes
L2 局部缺失率          = l2_misses / l2_probes
全路径 L2 缺失比例     = l2_misses / probes
```

以 `examples/mean4` 和 `configs/dual_smt.cfg` 为例，三条路径的探测次数依次为 16、552、8。全组 576 次探测中，48 次进入 L2，42 次分配新行，4 次合并。L2 局部缺失率为 42/48 = 87.50%，全路径的 L2 缺失比例为 42/576 ≈ 7.29%。仅看加载时，L1D 标签缺失率为 36/552 ≈ 6.52%。

主 CSV 的 `dram_misses` 等于三行 `l2_misses` 之和。该值不含脏写回，也不能表示 DRAM 行缓冲缺失次数。`invalidations` 统计目录写授权时被撤销的其他共享核数量，L2 淘汰时清除私有标签的动作不计入此列。对同一进程只取一次全组计数，避免按工作线程重复求和。

## 7. 怎么判断缓存改动是否有收益

先固定 QIR、核数、线程放置与频率，再分别扫描容量和相联度。观察私有标签缺失、共享层访问、L2 缺失和提交区间是否同向变化。小工作集若只有首次访问缺失，扩大容量可能没有效果。合并、旁路、乱序执行和多个通道也会掩盖一部分延迟。需要验证某次写回时，可读 [回归测试](../tests/test_sim.py) 中的 `test_split_line_and_writeback`，它专门构造了一行容量的 L2 和一笔跨行写。

[返回实现流程](IMPLEMENTATION_CN.md) · [核内时序](ENGINE_CN.md) · [返回首页](../README.md)
