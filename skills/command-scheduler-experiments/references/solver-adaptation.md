# 求解器适配与执行层边界

## 适配位置

- `build_solver_argv(solver, instance, extra_args, context, command_template)`：默认 `[solver, instance, *extra_args]`。核实帮助/源码后，用 `--command-template` 改顺序，或直接修改函数加入必需的单线程、模式参数或其他特殊处理。附加参数仍由实验脚本最后的一个字符串传入，连字符、等号和大小写保持原样。
- 内部时间参数：默认只使用 harness 的硬时限，不擅自插入求解器选项。比如内部 300 秒、外部 310 秒，应传 `--timeout 310`，在已核实的求解器参数中设置 300。硬时限和 TERM→KILL 的宽限分别记录。
- `parse_solver_result(stdout, stderr, returncode, task_dir)`：默认 `UNPARSED`。可从 stdout/stderr 或 task_dir 中的解/报告文件提取状态和目标值，保留原始返回码。只有完整输出和求解器语义支持时才记 OPTIMUM/UNSAT。超时的 best-known objective 如需保留，应单独扩展字段，不能当作最优值。
- stdin 输入：创建 `CommandTask` 时显式设置 stdin，并修改 argv；注意当前 API 会将 stdin 以及 stdout/stderr 放入内存。压缩算例是否可直接输入要先核实；大文件需要预先解压到独立目录或改执行层，不能默认所有 solver 支持 `.gz`。
- 配置/模型/证明文件：每个任务默认在 `artifacts/<task_id>/` 下运行。固定资源用绝对路径，生成文件使用独立目录。通过 `-o {task_dir}/answer.sol` 或相应 solver 选项传入任务占位符即可避免覆盖；输出位置参数也可直接放进 command-template。不要给所有任务传同一个绝对输出文件名。
- 重复随机种子：用户需要时构造 instance × seed 任务，每个任务独立 ID/目录，并在 metadata、CSV 中记录 seed。种子选项由具体求解器决定，不能只复制运行而未改变求解器 seed。

## 命令模板与路径

`--command-template` 是 argv 模板，不是 shell。必须恰有一个独立的 `{extra_args}` 标记，表示将末尾字符串分词后的整个参数数组插入该位置。可以表达不同的命令形式，例如：

```text
{solver} {instance} {extra_args}
{solver} {extra_args} {instance}
{solver} -i {instance} -o {task_dir}/solution.txt {extra_args}
{solver} {instance} {task_dir}/solution.txt {extra_args}
```

这些只是语法示例，并不表示某求解器接受这些选项。每个模板先 `shlex.split`，再展开已知占位符；尾部字符串也只分词一次，再展开路径。未知的大括号内容保持原样，不用 Python format/eval 解释。插入的路径不会再次分词，也不会递归替换其中的大括号。

可用占位符：`{solver}`、`{instance}`、`{task_id}`、`{instance_stem}`、`{timeout}`、`{run_dir}`、`{log_dir}`、`{task_dir}`、`{work_dir}`。默认 task_dir/work_dir 相同，为该任务的 artifacts 目录。扩展如 `{seed}` 时，应先在 Python 中给 context 加入真实 seed，并记录其值，不捏造默认语义。

日志文件命名在任务构造和完成回调处适配；运行目录命名由 `build_output_dir()` 负责。默认 `--output` 表示父目录，标签来自 `--run-name`，每次新建 `YYYYmmdd_HHMMSS_ffffff_标签/`，可复用父目录但不覆盖已有运行目录。时间采用运行机器本地时区；用户指定时区时用 `zoneinfo.ZoneInfo` 显式设置，并同步元数据。用户指定完整目录或其他布局时直接调整该函数及 CLI 含义，不同时偷偷叠加两套目录规则。

## 定制汇总

用户可分别要求参数适配、输出路径和汇总，不必一次说明所有细节。沿用已确定的要求，其余先使用默认值。

- 默认 `log/<task_id>/` 保存 stdout.log、stderr.log、result.json；`artifacts/<task_id>/` 保存求解器文件。`results.csv`、`results.jsonl`、`tasks.jsonl` 和 `run.json` 均在 log/ 同级。
- `CSV_COLUMNS` 定义列及顺序；`build_summary_row()` 定义每行数据、单位转换和自定义字段。新增解析字段可以由 `parse_solver_result()` 返回，并加入 CSV_COLUMNS；JSONL 和 result.json 仍保存完整 parsed 数据。
- 排序、分组、多个种子统计、单独的 summary.csv/Markdown/Excel 等，按具体要求添加在正常完成后的汇总阶段，或写独立汇总脚本从已有 JSONL/日志生成。用户只改变汇总时，优先复用旧日志，不重新运行求解器。
- 记录统计分母、时限、缺失值和中断状态；不要凭通用模板自定 PAR-2、最优证明标准或把超时数据当成正常终止耗时。对不同求解器按各自输出解析，然后再统一比较字段。

## 已核实的 API

来源：`/home/caiyujie/Maxsat/command_scheduler/{__init__,scheduler,topology}.py`，初始检查为 `__version__ = "0.1.0"`。脚本记录运行时模块校验和，使用前如接口变化请重新核实源码。

```python
from command_scheduler import CommandScheduler, CommandTask, SchedulerConfig

scheduler = CommandScheduler(SchedulerConfig(
    workers=4,
    default_cutoff_sec=310,
    terminate_grace_sec=1,
    numa_policy="none",  # local 使用 numactl，none 使用 taskset
    force_single_thread_env=True,
))
tasks = [CommandTask(
    task_id="unique-id",
    argv=["/absolute/solver", "/absolute/instance"],
    cwd="/absolute/task/work",
    cutoff_sec=310,
    metadata={"instance": "/absolute/instance"},
)]
results = scheduler.run(tasks, on_complete=callback)
```

调度器接收完整任务集合并一次物化；回调按完成顺序串行执行，run 的返回值按输入顺序排列。脚本不实现断点续跑；重复实验可以复用 output 父目录，每次建立新时间戳运行目录，避免混用旧参数的结果。

## 退出和资源

源码通过 `start_new_session=True` 创建进程组，在硬超时和 `run()` 内异常时终止活动进程组，异常路径随后 join 非 daemon 工作线程。模板把 SIGINT/SIGTERM 转为 `BaseException`，触发这条清理路径。

当前库存在明确边界：

- 正常返回 EXITED 时不清理额外后台子进程。solver/wrapper 必须在正常退出前等待并结束自己的工作进程。
- `_run_locked()` 停止事件检查与 `_run_task()` 的 Popen/登记之间没有统一的启动锁；极窄的停止竞态下，新启动的进程可能未被 `_terminate_active()` 的快照覆盖，退出可能等待该任务的外部时限。模板不能声称消除了此执行层竞态；所有任务保留有限硬时限。若用户要求严格立即清理，先在仓库中补强停止/启动登记同步并回归测试，或更换具有相应保证的执行层。
- SIGKILL 无法被 Python 捕获，逃离原进程组的 daemon 也不在库的清理保证内。需要强隔离时另行采用 cgroup 作业管理。

`auto` 只依据 `numactl` 是否存在选择 local；容器可能安装了 numactl 但禁止 NUMA 内存策略。遇到 `set_mempolicy: Operation not permitted` 等错误时明确用 `--numa-policy none`，不要把启动器错误当求解器结果。通用模板保留这种原始输出，适配时可识别它。

每个任务只分配一个物理核，OMP/BLAS 环境变量强制为 1，但不能代替 solver 自己的单线程设置，也不限制峰值内存。线程参数、内存限制和结果正确性仍由实验层负责。

正式长跑前按项目 AGENTS 检查 `nproc`、`free -h`、`lscpu`、cgroup 的 `cpu.max`/`cpuset.cpus.effective`/`memory.max` 和磁盘空间，结合负载及小批次峰值内存选择 jobs。不能仅根据可见 CPU 数认定拥有相同 CPU 配额。

## 输出语义

`run.json` 保存配置、输出路径、命令模板、选核、版本、solver/script/scheduler 的 SHA256、开始/结束状态和完成数；`tasks.jsonl` 保存所有计划任务的实际 argv、cwd、日志目录和硬时限。log/ 中逐任务保存 stdout、stderr、result.json；同级的汇总 CSV/JSONL 只包含回调已经收集到的任务。

中断时活动任务的部分 stdout/stderr 可能未通过回调返回，未完成任务仅存在于任务计划和 `unfinished` 计数中，不捏造逐任务的求解状态。已完成并 flush 的结果仍可用。当前没有逐秒墙钟、峰值 RSS 或独立正确性验证；不能把 wall_sec 当 CPU 时间。
