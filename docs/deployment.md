# 运行与打包

## 从源码启动

先按[开发指南](development.md)准备需要的extras。主命令的全局--home放在子命令之前：

```bash
uv run taskweave --home /path/to/workspace workbench
uv run taskweave --home /path/to/workspace workbench --browser
uv run taskweave --home /path/to/workspace workbench --port 8090
```

workbench默认原生窗口，--browser用于浏览器开发检查。具体入口见[__main__.py](../src/taskweave/__main__.py)。

## 工作空间与资源

显式--home优先，其后TASKWEAVE_HOME，最后平台默认位置（存在有效位置标记时使用标记）：

| 平台 | 默认目录 |
| --- | --- |
| Windows | `D:\taskweave\workspace` |
| macOS | `~/Library/Application Support/TaskWeave` |
| Linux | `$XDG_DATA_HOME/taskweave`，未设置时`~/.local/share/taskweave` |

程序、包内浏览器/模型与用户工作空间分开。数据布局见[存储](modules/storage.md)，工作空间位置迁移使用正式设置用例；数据库结构维护使用下面的独立脚本。备份数据库时考虑活动连接和SQLite附属文件，不在运行期间用目录覆盖代替迁移。

源码浏览器能力需要匹配Chromium；原生窗口还依赖目标系统的WebView运行条件。插件被发现/启用不表示外部Node、HBuilderX、微信工具、SSH或数据库目标已经准备。

## 配置迁移包

退出源工作空间的 TaskWeave 后，执行 `uv run python scripts/export_configuration.py`，按当前工作目录配置读取源目录，在桌面生成带时间的 ZIP 和 SHA256 文件。可用 `--source /path/to/workspace`、`--output /path/to/output` 显式指定。脚本拒绝仍有协调进程占用的工作空间，不修改原数据库或配置，不覆盖旧包。

迁移包包含任务、步骤、组合、环境、分类、任务采集上下文及现有 plugins.json、workbench.json、model.json；不包含执行历史、结果附件、单独导出文件、日志、备份和工作目录位置标记。任务和环境内的路径保持原样，系统环境变量需另行配置。原数据库若不符合当前结构，先使用显式维护流程，不在导出时自动转换。

目标程序退出后，先备份原工作目录，再将包内 workspace 放到目标位置；Windows 默认对应 `D:\taskweave\workspace`。若已有位置标记指向其他目录，通过软件设置选择目标目录。使用与数据库结构匹配的程序版本；配置包可能含账号和连接信息，按本地配置材料保存和传输。

## 数据库结构维护

TaskWeave v0.0.1 启动时按控制库与任务库各自的 DDL 初始化并校验结构。预发布数据需要转换时，使用离线维护工具。停止使用该工作空间的程序后，使用[维护脚本](../scripts/maintain_current_schema.py)为每个待维护数据库指定新目标文件；目标父目录须已存在，目标文件须不存在：

```bash
uv run python scripts/maintain_current_schema.py /path/to/source/taskweave.db /path/to/review/taskweave.db --kind control
uv run python scripts/maintain_current_schema.py /path/to/source/data.db /path/to/review/data.db --kind task-data
```

源数据库通过只读连接取得一致快照，转换和校验在独立目标中完成。脚本处理已知历史流程、冻结定义与插件表登记，保留业务数据；未知结构或不满足离线维护条件的运行状态会拒绝处理。结构、外键和完整性检查通过后才发布目标，已存在的文件不覆盖。流程结构转换后仍须通过现行结构及引用校验。

该命令只生成指定数据库，不替换源文件、不切换工作空间，也不复制任务文件、规划材料和配置。审核维护结果后，再按明确的目标与范围安排替换或工作空间切换；详细边界见[存储模块](modules/storage.md)。

## 本地API及插件管理

```bash
uv run taskweave --home /path/to/workspace serve --port 8765
uv run taskweave request /path/to/request.json
uv run taskweave --home /path/to/workspace plugins list
uv run taskweave --home /path/to/workspace plugins enable utility
```

服务仅绑定回环地址，启动输出地址与令牌；request客户端从TASKWEAVE_API_TOKEN读取令牌，不把真实令牌写入文档或共享脚本。请求与大小限制见[操作契约](contracts/operations.md)。显式启用只适用于已安装插件，不下载/安装插件包。

## 工作空间整体数据维护

[scripts/maintain_workspace.py](../scripts/maintain_workspace.py) 一次准备控制库及全部任务库，持有工作空间独占锁；默认仅备份和验证候选，显式 `--apply` 才写回原数据库路径。配置、素材和旧备份不移动。全部候选通过结构、外键、完整性及记录数量校验后应用，失败逐库恢复；备份与报告保留在工作空间 backups 下的新目录。

```bash
uv run python scripts/maintain_workspace.py /absolute/workspace
uv run python scripts/maintain_workspace.py /absolute/workspace --apply
```

组合执行画布直接使用现行流程结构和路径记录。旧组合快照、历史游标和分支判定通过此工具离线维护。活跃运行、未知结构或不安全恢复状态会阻止维护，源库保持原样。正常启动不包含历史升级链。

转换流程后仅对能够证明定义等价的运行与组合任务更新校验 hash，原本已过期的运行继续保持过期。若之前已转换结构，需要以转换前控制库备份作为证据补正 hash，可增加 `--definition-evidence /absolute/backup/taskweave.db`；工具另行备份证据，逐项记录旧新 hash，并拒绝矛盾的冻结快照。该参数不会恢复旧业务配置或覆盖维护后的业务修改。

## macOS arm64

[build_macos.py](../scripts/build_macos.py)要求macOS arm64和uv，在build/macos/venv建立独立Python3.12构建环境，同步全部extras与build组；收集第一方插件、Chromium及OCR资源，构建后完整复制浏览器树并执行本地ad-hoc签名。

```bash
uv run python scripts/build_macos.py
uv run python scripts/verify_macos_bundle.py --app dist/macos/TaskWeave.app
```

产物为dist/macos/TaskWeave.app、ZIP、SHA256及release.json。冻结入口先分流worker/日志子进程，再启动UI；bundle模块定位Resources及浏览器。构建脚本不等同于自动安装或Developer ID签名/公证，已有工作空间插件配置保持自身启用选择。

## Windows x64

[build_windows.ps1](../scripts/build_windows.ps1)及[spec](../packaging/windows/taskweave.spec)构建便携目录/ZIP，脚本当前选择gui、browser、ocr、database、redis、utility、nacos、xxl_job、files、pdf、dataset、excel。macOS 配方包含全部第一方插件。

Windows 默认工作空间要求 D 盘存在且目录可写；可用 `--home` 或 `TASKWEAVE_HOME` 显式指定其他目录。启动失败和重复启动通过原生提示框显示，诊断写入可写工作空间的日志。固定 WebView2 的路径通过 NiceGUI 原生窗口配置传入 Windows 子进程，避免回退到不支持 ES modules 的旧内核。独立实时日志窗口也显式接收同一后端及运行时设置，并在创建窗口前应用；异常退出记录退出码，不记录授权 URL，关闭与重开串行处理。

Windows EXE 使用 [TaskWeave.ico](../packaging/windows/TaskWeave.ico)，由现有 macOS 应用图标转换，保持应用与窗口图标一致。

```powershell
powershell -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -WebView2Runtime C:\path\to\WebView2FixedRuntime
```

构建默认要求明确提供固定WebView2运行目录，也可使用-WebView2Cab提供官方x64 CAB；-SkipWebView2明确跳过收集。目标机的WebView、离线浏览器/OCR资源、worker和外部工具需分别验证。分发脚本和资源测试存在，不代表任意目标平台的发布包已通过实机验收。测试范围见[测试指南](testing.md)。

增量发布以实际构建差异为准：未变化的浏览器、WebView2 和第三方依赖可复用；应用 EXE、变化的包资源及构建信息需要一起覆盖。关闭程序后在同一便携目录更新，保留独立工作空间；新增、删除或变更依赖时重新核对完整目录，不能一概只替换 EXE。

PDF 插件通过 pypdfium2 / PDFium 与随包中文字体生成文本 PDF；两平台 spec 收集 PDFium 原生库、字体与字符度量、许可和插件 metadata。字体约 9.9 MiB（未压缩），实际分发增量须以目标平台构建为准；Windows EXE 仍需 Windows 构建机实测。配置与范围见 [PDF 插件](../plugins/pdf/README.md)。

内部数据集与 Excel 通过 dataset/excel extras 安装；已有工作空间先启用 dataset 再启用 excel，并配置 excel_root。两平台 spec 收集两插件、openpyxl、et_xmlfile、defusedxml 与 metadata。使用范围见[数据集](../plugins/dataset/README.md)与[Excel](../plugins/excel/README.md)。
