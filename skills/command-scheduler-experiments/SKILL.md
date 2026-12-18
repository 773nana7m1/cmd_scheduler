---
name: command-scheduler-experiments
description: 基于本机 command_scheduler 为 SAT、MaxSAT、PB、MIP、图优化等命令行求解器生成和适配 Python 批量实验脚本，统一必需参数、末尾引号内的求解器附加参数、逐实例日志与退出清理。用于编写或调整实验脚本；仅要求生成脚本时不启动正式实验。
---

# 组合优化实验脚本

使用 `/home/caiyujie/Maxsat/command_scheduler` 作为执行层。每个求解器生成一个可独立修改的 Python 脚本，复用调度、绑核、外部超时和结果落盘；求解器的新开关通常通过末尾附加参数扩展。

## 按本次实验要求适配

模板是默认起点，用户可以分别指定或后续修改以下要求，不要求一次提供全部信息：

- 求解器命令：`-x`、`--x`、`key=value`、位置参数、选项顺序、配置文件和输入方式。保留真实拼写及顺序，不自动增删连字符，不把所有求解器强行映射到同一组 flags。
- 产生的文件：解、模型、证明、轨迹等文件的选项及命名。按任务生成独立路径；同名文件可在不同任务目录内共存。
- 输出布局：默认时间戳前缀运行目录，内部有 `log/`，汇总文件与它并列。目录标签、日志命名、时区和其他子目录均可按用户要求调整。
- 汇总：文件格式、文件名、列、单位、状态解析、排序、分组和统计口径均可单独提出。默认 CSV/JSONL 只是起点；按要求修改 `CSV_COLUMNS`、`build_summary_row()` 和汇总输出逻辑，原始日志仍保留。

用户已说明的要求优先于模板，未说明部分采用默认值。能从求解器源码和现有脚本确定的内容直接核实；只有影响实验语义且无法推断的缺失项才询问。

## 生成与适配

1. 读目标项目的 `AGENTS.md`、已有实验脚本和求解器 CLI 源码/帮助。确定算例格式、输入位置、内部时限、单线程选项、状态和返回码。以本地源码为准，不猜测 `--seed`、`--threads` 或时间限制的拼法。
2. 运行本 skill 的生成器（把 `SKILL_DIR` 替换为本文件所在目录）：

   ```bash
   python3 SKILL_DIR/scripts/create_experiment.py \
     --name solver-name --output /absolute/project/experiments/run_solver_name.py
   ```

   默认使用上述调度器路径；需要另一份 checkout 时给生成器加 `--scheduler-root /path/to/command_scheduler`。脚本也保留同名运行时选项。生成器不覆盖已有脚本。
3. 依据实际需求设置 `--command-template`，或修改 `build_solver_argv()`、`parse_solver_result()` 和汇总逻辑；stdin/env 由 `CommandTask` 适配。默认命令是 `[solver, instance, *extra_args]`，实际顺序可以不同，保持实验脚本的附加参数仍在最后。涉及输出文件、不同命令语法或汇总时，读 [适配说明](references/solver-adaptation.md)。
4. 用 `--dry-run --limit 4` 检查实际 argv、算例选择、时限和 CPU 分配；它不启动求解器，也不创建输出目录。模板或退出逻辑改动后，运行 `python3 SKILL_DIR/scripts/smoke_test.py --scheduler-root /path/to/command_scheduler`，用虚拟求解器验证传参、并行、超时和信号清理。用户授权运行实验时，先跑 4–8 个小算例，再按当前资源决定是否扩大。
5. 交付脚本路径、完整调用示例、已验证内容和仍未解析的求解器语义。创建脚本不等于已经完成真实算例验证。

## 统一命令行

必需参数：

| 参数 | 含义 |
| --- | --- |
| `--solver PATH` | 可执行求解器的路径；解释器脚本需要 shebang 和执行权限，或在适配函数中显式加入解释器 |
| `--instances PATH` | 单个算例文件，或算例目录 |
| `--output DIR` | 输出父目录，可已存在；每次在其下新建时间戳前缀运行目录 |
| `--timeout SECONDS` | 每个算例的外部墙钟硬时限，包含读取、求解和输出 |

可选参数包括 `--run-name`（时间戳后的实验标签）、`--command-template`、`--jobs`（默认 4）、可重复的 `--pattern`、`--recursive`、`--limit`、`--numa-policy auto/local/none`、`--terminate-grace`、`--scheduler-root`、`--dry-run`。目录未给 pattern 时选全部普通文件，因此生成具体调用时应按算例格式显式指定 pattern，并将结果放到算例目录之外。

所有 harness 选项放在前面。最后用 `--` 结束 harness 选项，后接**一个用引号包住的字符串**：

```bash
python3 experiments/run_solver_name.py \
  --solver /absolute/bin/solver \
  --instances /absolute/data \
  --output /absolute/results --run-name solver-setting-a \
  --timeout 310 --jobs 4 --pattern '*.wcnf' --recursive \
  -- '--seed 1 --some-option value'
```

上面的求解器选项仅展示传参形式，实际选项要核实。无附加参数时可省略 `-- '...'`。参数值含空格时保留内层引号，例如 `-- '--config "/path/with spaces/config.set"'`。脚本用 `shlex.split()` 对字符串分词，再用 argv 数组调用；不使用 `shell=True`、`eval`，不展开变量、通配符、管道或重定向。无需为每个新求解器开关增加 harness 参数。多种设置分别运行到不同输出目录。

实际命令顺序可用模板表达，尾部可通过任务占位符指定独立输出文件。例如下面展示一种假设的 CLI 形式：

```bash
python3 experiments/run_solver_name.py \
  --solver /absolute/bin/solver --instances /absolute/data \
  --output /absolute/results --run-name setting-b --timeout 310 \
  --command-template '{solver} {extra_args} -i {instance}' \
  -- '-seed=1 -o "{task_dir}/answer file.sol"'
```

模板中的 `{extra_args}` 是一个独立标记，可放在求解器要求的位置。模板和尾部参数分别先分词，再展开 `{solver}`、`{instance}`、`{task_dir}`、`{work_dir}`、`{log_dir}`、`{run_dir}`、`{task_id}`、`{instance_stem}`、`{timeout}`；因此展开后的路径含空格时仍是单个 argv 元素。普通参数的单/双连字符不会被改写。复杂语法可直接适配 Python 函数，无需塞进模板表达式。

默认目录布局（命名中的时间戳采用运行机器本地时区，并记录在 run.json）：

```text
results/20261218_153012_123456_setting-b/
├── log/<task_id>/stdout.log, stderr.log, result.json
├── artifacts/<task_id>/          # 各任务 cwd；解、证明等文件可放在这里
├── results.csv
├── results.jsonl
├── tasks.jsonl
└── run.json
```

`--dry-run` 会显示预计路径；实际运行会打印新目录，后续汇总均从该目录读取。需要不同日志结构、单独的统计表或指定完整目录时，修改路径构造/汇总函数，保留任务之间的文件隔离即可。

## 必须保留的行为

- 使用 `CommandScheduler`，不要另起一个重复的线程池/队列系统。调度器 checkout 本身是 Python 包，加入 `sys.path`/`PYTHONPATH` 的应是它的**父目录**。
- `SIGINT`、`SIGTERM` 转为主线程异常，让调度器停止派发、终止已登记的活动进程组并 join 工作线程。清理过程中忽略重复停止信号。不要吞掉异常后继续派发。
- 硬超时由调度器向整个进程组发 TERM，再按 `--terminate-grace` 升级为 KILL。求解器正常返回也必须结束其工作子进程。现有库不会在正常 EXITED 后扫除遗留后台进程；禁止用 `&`/daemon/`setsid` 启动脱管求解器，不承诺 SIGKILL 或机器掉电后的清理。当前实现的启动登记竞态见适配说明，需要严格保证时先补强执行层。
- 每次创建新的时间戳前缀目录，每个任务使用唯一 task_id、工作目录和日志路径。默认在 `log/` 保存 stdout、stderr、result.json，在同级追加并 flush 汇总文件；可按用户要求更改结构/格式。中断后保留已完成结果和运行状态，未完成任务不能记成已求解。
- 区分调度状态 `EXITED/TIMEOUT/SPAWN_ERROR`、原始返回码、求解器状态和目标值。未适配时保留 `UNPARSED`，不要把非零返回码统一当失败，或把返回 0 当最优证明。
- 脚本返回 0 只表示整批进程结果已收集，可能包含 TIMEOUT 或未解析返回码；SPAWN_ERROR 返回 1，INT/TERM 返回 130/143。自动汇总必须查看结果表和求解器语义。
- 当前调度器每个任务绑一个物理核，并强制常见 OMP/BLAS 线程数为 1。优先按实例并行，不能通过尾部参数声称支持正常的多核单任务实验；需要多核时先调整执行层的核分配。
- 不固定全机并行数。长跑前检查有效 cpuset、cgroup CPU/内存限制、负载和可用内存；从小规模试跑测量后再扩展。stdout/stderr 目前先由调度器完整保存在内存中，再落盘；高日志量实验先降日志或改执行层。
