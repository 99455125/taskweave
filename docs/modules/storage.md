# 存储、环境与设置

## 持久化布局

工作空间由CLI --home、TASKWEAVE_HOME或平台默认位置选择；默认路径见[运行指南](../deployment.md)。

| 路径 | 数据归属 |
| --- | --- |
| `taskweave.db` | 控制库：任务/步骤、环境、运行/尝试、任务组合定义/运行/节点、引用/事件/回执/租约、规划/采集/生成、分类收藏 |
| `tasks/<task_id>/data.db` | 任务业务数据、输出与结果回执、插件表登记 |
| `tasks/<task_id>/` | 该任务的文件结果及相关本地文件 |
| `plans/` | 规划请求、回复与冻结材料等本地文件 |
| `plugins.json` | 当前工作空间显式启用的插件 |
| `workbench.json` | 工作台、模型请求预算、默认环境、隐私及执行容量等设置 |
| `model.json` | 桌面模型连接配置 |
| `exports/` | 用户显式导出的任务包和规划提示 |

数据库名/路径由[SQLiteStorage](../../src/taskweave/infrastructure/sqlite_storage.py)及对应结果/规划实现确定。[control.sql](../../src/taskweave/infrastructure/sql/control.sql)与[task-data.sql](../../src/taskweave/infrastructure/sql/task-data.sql)分别定义完整现行结构，新库直接按DDL初始化。运行时校验已有表、索引等结构，差异报告 `SCHEMA_MAINTENANCE_REQUIRED`，不执行历史版本迁移。控制库保存组合流程、游标、执行实例、路径命令队列及外部AI回执；定义写入与回执共用控制库UoW。

同一工作空间通过操作系统锁限制为一个协调进程；Windows 在获取字节锁之前不读取锁定区间，重复启动统一报告 `INSTANCE_RUNNING`，进程退出后由操作系统释放锁。

TaskWeave v0.0.1 以这两份 DDL 为初版数据库基线。工作空间数据库以实际结构为校验依据。

## 边界与一致性

SQLiteStorage提供连接、结构初始化/校验、路径及SQLiteUnitOfWork，不构造领域仓储。build_sqlite_repositories装配十一个语义仓储；同一UoW事务中的组合操作共享连接。跨控制库、任务库与文件不能假定全局原子性，必须保留回执、引用、恢复和文件清理规则。组合清理意图保存在控制库，未清理完的子运行仍保留归属保护。

控制库的写连接用临时触发器记录本次事务变更的运行编号和类别。外层提交成功后，工作单元向进程内订阅方发送去重后的通知。嵌套保存点与事务回滚会同步撤销相应通知。应用可复用一个已初始化的空闲写连接，关闭工作空间时释放。

应用用例直接依赖任务、步骤、运行、结果及规划等语义仓储。`revision`用于并发冲突检测，`content_hash`及确认哈希用于判断内容与验收的一致性，均保留其业务作用。

历史数据通过[显式维护脚本](../../scripts/maintain_current_schema.py)在新目标库收敛为现行结构，源库只读，目标已存在时拒绝覆盖。控制库维护转换已知历史流程与冻结定义；未知字段、无法确定的转换或不满足离线维护条件的运行状态均报错。任务库维护保留已知业务表、数据及索引，遇到业务列差异时要求单独审核。脚本校验结构、外键与完整性后才发布目标文件；它不切换工作空间，也不复制任务文件、规划材料或配置。命令与适用范围见[运行指南](../deployment.md#数据库结构维护)。

插件表登记只保存表名，供结果及运行清理使用。handler声明当前列与索引，宿主校验并建表；已有列与声明不符时报告 `TABLE_SCHEMA_MISMATCH`，数据转换须显式维护。插件API和包版本仍按[插件契约](../contracts/plugins.md)检查。

## 内部数据集

内部数据集由宿主 [Datasets](../../src/taskweave/infrastructure/datasets.py) 暂存，步骤成功时与普通输出及回执同事务提交。每个数据集使用独立 `p_dataset_` 表，列名/类型/行序元数据归属于同一 attempt；既有表结构登记用于运行清理。结果读取/删除复用结果仓储，数据集删除同时清理表与元数据。这些动态业务表使用任务库的现行登记机制。

数据集引用只在同任务/运行内流转；前序引用必须来自已解析步骤输入且来源仍有效成功。SQL通过 [dataset_sql.py](../../src/taskweave/infrastructure/dataset_sql.py) 在仅装载明确输入的内存库中执行，操作产生新快照；不把任务数据库连接交给插件。对外数据库连接仍由 TiDB 等插件负责。用户操作见[内部数据集](../../plugins/dataset/README.md)。

## 环境与设置

EnvironmentUseCases管理公共配置、`env:NAME`秘密引用及变量说明；秘密在本机解析。保存入口不保证普通字符串秘密自动加密，隐私脱敏与本地存储是不同机制。失败运行保留实例时允许修改环境，修改后通过新建调试或执行使用新配置，无需重启工作台；旧运行仍保留原环境哈希及失败记录，继续旧运行会报告 `ENVIRONMENT_CHANGED`。其他占用运行继续限制保存。

删除环境前须更换当前任务组合节点的执行环境，并结束相关的未结束运行和资源会话。已成功或已取消的组合运行保留快照和子任务结果，运行资源释放后即可删除环境。组合节点的引用检查和环境删除在同一存储事务内完成。

ApplicationSettings管理默认环境、模型、隐私、执行容量和工作空间迁移；迁移校验目标并遵守实例占用条件。工作空间位置切换与源数据移除有既定顺序，不能用复制文件代替正式用例。桌面环境/设置草稿分别由EnvironmentSession和SettingsSession拥有，平台窗口/文件动作仍在desktop。

## 代码与验证

[装配](../../src/taskweave/infrastructure/repositories/__init__.py)、[UoW](../../src/taskweave/infrastructure/unit_of_work.py)、[环境](../../src/taskweave/application/environments.py)、[设置](../../src/taskweave/application/settings.py)。

测试映射见[模块导航](../maintenance.md)与[测试指南](../testing.md)。配置字段见[配置契约](../contracts/configuration.md)。
