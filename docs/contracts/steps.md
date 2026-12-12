# 步骤内容与输入绑定

## 定义

现行content_format为`python-async-v1`。规范步骤包含name、step_description、step_notes、step_content、input_schema、output_schema、bindings、capabilities、plugin_requirements、timeout_ms及delay_after_previous_seconds。normalize_step补默认值；超时范围1–3600000毫秒，步骤间隔0–86400秒。

```python
async def run(ctx, inputs):
    return ctx.result(data={"value": inputs["value"]})
```

入口和允许语法由[content_tree](../../src/taskweave/core/validation.py)检查。外部操作经`await ctx.call("声明的动作ID", {...})`，静态action_id须属于capabilities；输出用ctx.result/ctx.output，日志与取消经ctx.log/ctx.cancelled。受限执行不是任意代码的完整安全沙箱，不应将未知来源内容视为自动可信。

## Schema与JSON

JSON使用严格序列化，不接受NaN等非JSON值。Schema采用JSON Schema 2020-12，只允许本地引用，禁止远端$ref/$dynamicRef。输入输出校验和插件能力校验分开。新步骤的 input_schema 默认为 {"type":"object"}，output_schema 默认为 {}；这些是基础定义，具体字段由已有步骤、导入定义或编辑配置提供。输出 Schema 校验 ctx.result(data=...) 的业务数据；其中 default 是 Schema 描述信息，不由运行时据此自动补输出。输入字段 default 则参与既有自动输入合并。

## 绑定与优先级

绑定项为`{"literal": value}`或`{"ref": {...}}`。ref.source取task、step、environment，pointer是JSON Pointer；step引用必须指向同一任务中按流程先执行的步骤，可用output指定输出名，默认data。运行时读取同一运行的有效输出。结构化流程还支持`loop`来源的`item`、`index`、`state`和`branch`来源的公开输出，引用受所在循环和分支作用域约束。

同一步骤位于列表遍历或条件循环内时，每轮产生独立执行实例。循环外读取该步骤默认得到按轮次排列的列表；未执行的分支轮次占位为`null`。循环内读取当前轮结果。`step`引用可用`loop_node_id`和`item_pointer`显式取某个循环的逐项投影；既有`pointer`仍作用于完整结果。列表遍历的`item`与`index`可供当前轮步骤绑定，循环`state`由初始值和每轮更新映射组成。

同名输入采用“手动填写优先于默认值”：任务和步骤都手填时，步骤手填优先；都未手填时，步骤默认优先于任务默认。环境与默认值的既有顺序保持为环境→任务默认→步骤默认，其上依次应用任务手填、步骤手填；显式绑定仍按原有来源解析，并受禁止手填覆盖绑定的校验约束。运行请求以 initial_inputs、provided_task_inputs 记录任务手填来源，以 step_inputs/instance_inputs 记录步骤手填来源；合并后的 inputs_json 不用于猜测值是否手填。单步调试提交合并后的手填值，流程调试和正式执行分别提交两级手填值。界面仅显示或刷新默认值不会产生手填记录；用户明确选择与默认值相同的值仍属于手填。false、0及 Schema 允许的显式空字符串均保留；必录项为空等业务校验保持。

## 并发和确认

保存用expected_hash核对现存版本；confirmation/validation_state归持久化定义。普通草稿保留原基线，冲突不自动覆盖他人修改。TypedDict记录见[core/data_contracts.py](../../src/taskweave/core/data_contracts.py)，精确版本算法与保存规则见[步骤仓储](../../src/taskweave/infrastructure/repositories/steps.py)。

## 条件组与路径

任务与任务组合的条件分支、列表遍历和条件循环节点，以及每个条件出口和默认出口，都需要 `name`（至少含一个非空白字符的字符串）。`description` 是可选字符串，允许空字符串。名称与说明随流程定义保存，分支匹配、输出映射和执行身份仍由条件和 ID 决定。

条件节点 kind=if，以 cases（每项有 id、name、condition、body）、default（有 id、name、body）和可选布尔 parallel 表达。省略 parallel 等同关闭，字符串或数字不作为布尔值接受。关闭时首个匹配，开启时冻结全部命中分支并执行；默认只在零命中时执行。分支 ID 在组内唯一且稳定，body 为顺序容器；输出映射须覆盖全部出口。

并行路径不允许读取兄弟路径结果，后续通过 branch 公共输出读取按分支 ID 区分的值。控制决定和公共输出记录在实例 payload，恢复不重新判定；映射缺失或求值失败阻止汇合。步骤内容不改变，实际尝试仍归属同一 run_id，以 execution_path 区分分支及循环出现；重试精确定位原实例。完整结构及校验以 [task_flow.py](../../src/taskweave/core/task_flow.py) 为准。
