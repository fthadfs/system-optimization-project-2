# 项目二 · SQLite评分导入与查询的一键复现与逐步复现

本实验用 MovieLens 100K 测量两项优化。应用层把 Python 逐条调用改为批量写入，数据库层为最近评分查询建立复合覆盖索引。写入实验与索引实验采用各自的对照口径。

## 0. 一键复现（推荐）

将正确版本的`u.data`放入项目的`data`目录，安装Python 3.12（建议使用原实验的Python 3.12.10和SQLite 3.49.1）。进入项目根目录后，执行下面一条命令即可自动运行所有实验及检查，不需要手动输入各组参数，也不需要安装额外的Python包。

```powershell
python .\run_all.py
```

总控脚本`run_all.py`以当前Python解释器依次调用`baseline.py`、`verify_write.py`和`benchmark_cumulative.py`。脚本自动核对u.data的SHA-256，运行10对写入对照、4对整轮查询对照及10对累计耗时对照，保持下文所述的正式实验参数、预热设置及交替运行顺序。写入记录逐条比较、整轮查询的结果校验值及查询计划、累计查询的结果一致性及请求序列均自动检查。若某次运行失败或检查未通过，脚本停止并保留已经生成的日志，返回非零退出状态。性能数据可能随系统负载等因素变化，不以是否达到原报告的耗时数字作为正确性验证条件。

每次执行自动创建`data/auto-repro-日期-时间/`新目录，不覆盖正式实验或此前复现的结果。目录内容包括：

| 文件或子目录 | 用途 |
| --- | --- |
| `execution.log` | 实际运行环境、数据及脚本的SHA-256、每条调用命令与运行状态。 |
| `write/` | 20份写入日志、20个数据库及`verification.txt`逐条验证日志。 |
| `query/` | 8份整轮查询日志及8个对应数据库。 |
| `cumulative/01`至`cumulative/10` | 10对累计耗时实验，每对含数据库、`requests.csv`与`summary.txt`；子目录外另有各对运行日志。 |
| `summary.txt` | 本次运行的3项实验汇总：写入中位数及平均值、整轮查询的耗时降幅和索引构建时间及空间增量、累计耗时和持续领先起点等。全部测量与校验通过后才生成。 |

终端显示`PASS: all 24 experiment pairs completed and correctness checks passed.`表示本次全自动复现完成。若需了解每项实验的具体执行参数，也可以按照以下步骤逐项测量。原研究报告仍使用正式实验目录的数据，不使用一键复现的新数据替换原结果。

## 1. 准备环境和数据

- 在 Windows PowerShell 或 PowerShell 中运行。实测环境为 Windows 10（Build 19045）、Intel Core i5-11400H、16 GB 内存、Python 3.12.10、SQLite 3.49.1、PowerShell 7.6.9。
- 脚本使用 Python 标准库中的 `sqlite3`，可选用[DB Browser for SQLite](https://github.com/sqlitebrowser/sqlitebrowser/releases/download/v3.13.1/DB.Browser.for.SQLite-v3.13.1-win64.msi)查看数据库。
- 从[阿里云天池](https://tianchi.aliyun.com/dataset/93214)下载 `movielens-100k-dataset.zip`，解压后把 `ml-100k/u.data` 复制到项目根目录下的 `data/u.data`。天池下载可能需要登录。实验只读评分文件，四列依次为用户 ID、电影 ID、评分和时间戳。
- 在 PowerShell 中进入项目根目录。本机的项目目录是 `D:\系统优化项目二`。换一台电脑复现时，进入存放 `baseline.py` 的对应目录。
- 正式对照尽量在同一台机器、同一个磁盘和相近的系统负载下完成。每次调用脚本都使用新建的 SQLite 文件。

先核对环境版本和输入文件，并创建本次复现的输出目录。保持同一个 PowerShell 窗口执行后续步骤。

```powershell
python -c "import platform, sqlite3; print('Python', platform.python_version()); print('SQLite', sqlite3.sqlite_version)"
$PSVersionTable.PSVersion

$expectedDataHash = '06416e597f82b7342361e41163890c81036900f418ad91315590814211dca490'
$actualDataHash = (Get-FileHash -LiteralPath '.\data\u.data' -Algorithm SHA256 -ErrorAction Stop).Hash
if ($actualDataHash -ne $expectedDataHash) {
    throw 'u.data 与本实验使用的 MovieLens 100K 评分文件不一致。请核对下载版本。'
}

$resultDir = Join-Path '.\data' ('repro-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
New-Item -ItemType Directory -Path $resultDir -ErrorAction Stop | Out-Null
```

## 2. 定义单次测量命令

下面的函数每次只运行一个配置，调用 `baseline.py`，同时把终端输出保存为同名日志。每次测量会在 `$resultDir` 下产生一个 `.sqlite3` 和一个 `.txt` 文件。将以下代码粘贴到同一窗口，后面再按顺序执行每组命令。

```powershell
function Invoke-Measurement {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name,
        [string[]]$Flags = @()
    )

    $dbPath = Join-Path $resultDir "$Name.sqlite3"
    $logPath = Join-Path $resultDir "$Name.txt"
    if ((Test-Path -LiteralPath $dbPath) -or (Test-Path -LiteralPath $logPath)) {
        throw "输出 $Name 已存在。新开一轮时请重新创建输出目录。"
    }

    & python '.\baseline.py' '.\data\u.data' --db $dbPath @Flags 2>&1 |
        Tee-Object -FilePath $logPath -ErrorAction Stop
    if ($LASTEXITCODE -ne 0) {
        throw "测量失败。请查看 $logPath"
    }
}
```

| 开关 | 作用 |
| --- | --- |
| `--batch` | 通过 `executemany()` 批量提交参数。省略时用 `execute()` 逐条写入。两种方式各自在一个事务内完成导入。 |
| `--index` | 导入提交后创建复合覆盖索引 `idx_ratings_user_recent` 并单独计时。省略时保留表的主键索引作为对照。 |
| `--all-users` | 每轮查询全部943个用户，每人取最近20条评分。省略时只查1个用户1次，默认为196，可用`--user`指定。 |

## 3. 实验一 写入对照（逐条写入与批量写入）

每条命令在空库中导入同一份100000行数据，只导入一次。本节的命令都省略`--all-users`，导入后只查一次默认用户。每种写入方式独立运行10次，共进行10对实验，相邻两对交换执行顺序，每种方式各先运行5次，各产生10份日志。10对实验在同一时段连续执行。导入计时包含写入和事务提交，文本读取、解析和建表在计时开始前完成。

```powershell
Invoke-Measurement -Name 'write-row-01'
Invoke-Measurement -Name 'write-batch-01' -Flags @('--batch')

Invoke-Measurement -Name 'write-batch-02' -Flags @('--batch')
Invoke-Measurement -Name 'write-row-02'

Invoke-Measurement -Name 'write-row-03'
Invoke-Measurement -Name 'write-batch-03' -Flags @('--batch')

Invoke-Measurement -Name 'write-batch-04' -Flags @('--batch')
Invoke-Measurement -Name 'write-row-04'

Invoke-Measurement -Name 'write-row-05'
Invoke-Measurement -Name 'write-batch-05' -Flags @('--batch')

Invoke-Measurement -Name 'write-batch-06' -Flags @('--batch')
Invoke-Measurement -Name 'write-row-06'

Invoke-Measurement -Name 'write-row-07'
Invoke-Measurement -Name 'write-batch-07' -Flags @('--batch')

Invoke-Measurement -Name 'write-batch-08' -Flags @('--batch')
Invoke-Measurement -Name 'write-row-08'

Invoke-Measurement -Name 'write-row-09'
Invoke-Measurement -Name 'write-batch-09' -Flags @('--batch')

Invoke-Measurement -Name 'write-batch-10' -Flags @('--batch')
Invoke-Measurement -Name 'write-row-10'
```

从每份日志读取 `Imported 100,000 rows in ... ms`。各用10次导入耗时计算逐条写入和批量写入的中位数（排序后取第5个和第6个值的平均值）及平均值。单用户查询耗时保留在日志里供核查。写入降幅的口径为 `1 - 批量写入中位数 / 逐条写入中位数`。

## 4. 实验二 整轮查询对照

所有组运行相同的查询，按评分时间降序排列，同一时间的评分按电影ID降序排列。每次运行先导入1次。带`--index`的组在导入并提交后只建1次复合索引，后续6轮都复用同一个索引。

本节命令都带`--all-users`，先预热1轮，再记录后5轮。每轮依次查询全部943个用户，共返回18860条评分。每轮计时从发出第1条查询开始，到取回最后一个用户的结果结束。建索引和结果校验的耗时单独处理。

整轮查询对照用于衡量复合索引已经建立时的查询效率。建立复合索引的耗时将在实验三的累计耗时对照中计入总耗时，以分析获得整体时间收益需要处理的查询请求数量。

### 4.1 固定批量写入

```powershell
Invoke-Measurement -Name 'query-no-index-01' -Flags @('--batch', '--all-users')
Invoke-Measurement -Name 'query-with-index-01' -Flags @('--batch', '--all-users', '--index')

Invoke-Measurement -Name 'query-with-index-02' -Flags @('--batch', '--all-users', '--index')
Invoke-Measurement -Name 'query-no-index-02' -Flags @('--batch', '--all-users')
```

### 4.2 固定逐条写入

```powershell
Invoke-Measurement -Name 'query-no-index-03' -Flags @('--all-users')
Invoke-Measurement -Name 'query-with-index-03' -Flags @('--all-users', '--index')

Invoke-Measurement -Name 'query-with-index-04' -Flags @('--all-users', '--index')
Invoke-Measurement -Name 'query-no-index-04' -Flags @('--all-users')
```

每对比较 `Median query round`，同时保留 `Query round times (ms)` 的五个原始值。查询降幅的口径为 `1 - 有复合索引的中位数 / 仅主键索引的中位数`。在有复合索引的组另记 `Built index in ... ms`。如需测空间代价，在同一对中比较两份数据库文件的字节数。

## 5. 实验三 累计耗时对照（计入建索引耗时）

每次配对用两份新数据库，两组都用批量方式导入100000条评分。复合索引组在导入后构建1次索引，对照组保留原主键索引。脚本在`ORDER_SEED`中固定随机种子42。`--passes 5`将943个用户重新打乱后逐个查询，共重复5遍，每组处理4715条请求。各组及各次配对共用同一串请求。`--index-first`只切换两组谁先运行。

正式对照共10对，编号01、03、05、07和09先运行仅主键索引组，编号02、04、06、08和10先运行复合索引组。两种运行顺序各出现5次。两组从第1条查询计时，均无额外预热。导入、建索引和此前的请求会自然影响缓存，交替顺序用于减轻先后运行带来的偏差。

在项目根目录运行下述命令生成一份带时间戳的复测结果。

```powershell
$runRoot = Join-Path '.\data' ('cumulative-repro-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
$indexFirst = @($false, $true, $false, $true, $false, $true, $false, $true, $false, $true)
for ($i = 0; $i -lt $indexFirst.Count; $i++) {
    $pairId = '{0:D2}' -f ($i + 1)
    $folder = Join-Path $runRoot $pairId
    $flags = @()
    if ($indexFirst[$i]) { $flags += '--index-first' }
    python .\benchmark_cumulative.py .\data\u.data --output-dir $folder --passes 5 @flags
    if ($LASTEXITCODE -ne 0) { throw "配对测量失败：$pairId" }
}
```

报告使用`data/cumulative-formal-seed42`下`01`至`10`的实测数据。`cumulative-01`、`cumulative-02`及`cumulative-repeat-01`至`cumulative-repeat-11`属于试跑。每个配对子目录包含以下文件。

| 文件 | 用途 |
| --- | --- |
| `requests.csv` | 每行对应1条请求，记录请求序号、用户ID、结果行数、两组的单条查询耗时、累计耗时和累计差值。耗时单位为纳秒。 |
| `summary.txt` | 记录随机种子、运行顺序、建索引及提交耗时、查询计划和结果一致性，列出各轮末尾的累计耗时、首次领先和持续领先的位置。 |
| `primary-only.sqlite3`、`with-index.sqlite3` | 本次配对使用的两份数据库。 |

`saved_total_ns`为仅主键索引组的累计耗时减去复合索引组的累计耗时。复合索引组的累计值含1次构建及提交耗时，两组均从第1条请求累加查询执行和取回结果的耗时，数据解析、建表、导入和校验在计时区间之外。累计差值为正表示复合索引组更快。反超位置及耗时适用于本次请求序列和运行环境。

## 6. 检查输出

### 6.1 写入对照与整轮查询对照

```powershell
$writeLogs = @(Get-ChildItem -LiteralPath $resultDir -File -Filter 'write-*.txt')
$queryLogs = @(Get-ChildItem -LiteralPath $resultDir -File -Filter 'query-*.txt')
if ($writeLogs.Count -ne 20 -or $queryLogs.Count -ne 8) {
    throw '应有20份写入日志和8份查询日志。'
}

$allLogs = $writeLogs + $queryLogs
$importLines = @(Select-String -LiteralPath $allLogs.FullName -SimpleMatch 'Imported 100,000 rows')
$workloadLines = @(Select-String -LiteralPath $queryLogs.FullName -SimpleMatch 'Each round: 943 user queries, 18860 rows.')
$hashLines = @(Select-String -LiteralPath $queryLogs.FullName -Pattern '^Query result SHA-256: [a-f0-9]{64}$')
$expectedResultLine = 'Query result SHA-256: 4d5098317ada0158eb4e7a33782ce1a413f0ffa689af4fdbe3e77b2cb5375c2c'
if ($importLines.Count -ne 28 -or $workloadLines.Count -ne 8 -or
    $hashLines.Count -ne 8 -or @($hashLines | Where-Object Line -ne $expectedResultLine).Count -ne 0) {
    throw '导入行数、查询负载或结果校验值未通过核对。'
}

Select-String -LiteralPath $queryLogs.FullName -Pattern 'Built index|Median query round|Query result SHA-256|Query plan'
```

两类查询计划分别检查以下内容。

- 仅主键索引的组会出现 `USE TEMP B-TREE FOR ORDER BY`。
- 加复合索引的组应显示 `USING COVERING INDEX idx_ratings_user_recent`，查询计划里不再有额外排序。

写入对照的记录内容可通过`verify_write.py`逐条核对。脚本以只读方式打开20个写入数据库，读取ratings表四列，按用户ID和电影ID排序并与u.data中的记录逐条比较。如有差异，脚本报错并停止。复现后可以使用以下命令验证本次生成的数据库。

```powershell
python .\verify_write.py .\data\u.data --db-dir $resultDir --pairs 10
if ($LASTEXITCODE -ne 0) { throw '写入记录校验失败。' }
```

正式写入数据库的校验命令如下，实际校验输出已保存至`data/write-formal-10/verification.txt`。

```powershell
python .\verify_write.py .\data\u.data --db-dir .\data\write-formal-10 --pairs 10
```

### 6.2 累计耗时对照

`benchmark_cumulative.py`在每对实验结束后逐条比较两组的查询结果及其排列顺序。结果不一致时脚本会报错并停止。检查本次复现的`$runRoot`下是否有01至10共10个配对子目录，每对的`requests.csv`应包含4715条查询请求记录，`summary.txt`应显示`Query results match: yes (94300 rows in order)`，并记录两组的查询计划、首次领先及持续领先的请求序号。

### 6.3 正式实验数据与复现结果

本项目用导入行数、数据库记录逐条比较、查询计划、查询结果校验值及逐请求查询结果比较做实验验证。不同机器上的绝对耗时会波动，可用相同口径重新比较两组的中位数及累计耗时。

10对写入对照的正式数据位于`data/write-formal-10/`，4对整轮查询对照的正式数据位于`data/query-formal/`，10对累计耗时对照的正式数据位于`data/cumulative-formal-seed42/`。三项实验的汇总见`项目二_实验数据汇总.xlsx`。原`data/`根目录中的write-row-01至06和write-batch-01至06属于重测前的记录。逐步复现结果分别保存在`data/repro-…/`和`data/cumulative-repro-…/`，一键复现结果保存在`data/auto-repro-…/`。提交时将正式实验日志、累计耗时对照的`requests.csv`及汇总表纳入交付材料。原始评分文件通过上面的下载页获取。

## 参考资料

- 数据集来源见准备步骤中的阿里云天池下载页。
- MovieLens数据集背景。Harper和Konstan于2015年发表的论文。[The MovieLens Datasets: History and Context](https://doi.org/10.1145/2827872)
- Python标准库中`executemany()`的说明。[Python 3.12的sqlite3文档](https://docs.python.org/3.12/library/sqlite3.html#sqlite3.Connection.executemany)
- 多列索引、覆盖索引与查询排序的说明。[SQLite查询规划文档](https://www.sqlite.org/queryplanner.html)
