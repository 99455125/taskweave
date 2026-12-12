"""Installed plugin list and selected capability detail."""

import asyncio
import json
from nicegui import ui
from taskweave.desktop.pages.base import Page


def _document_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _schema_rows(schema):
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    required = schema.get("required", []) if isinstance(schema, dict) else []
    return [
        [key, spec.get("type", "见约束"), "是" if key in required else "否",
         _document_text(spec["default"]) if "default" in spec else "未声明",
         spec.get("description") or _document_text({k: v for k, v in spec.items() if k not in {"type", "default", "description"}}) or "未提供文字说明"]
        for key, spec in properties.items()
    ]


from taskweave.presentation.plugins import PluginSelection, filter_plugins


class PluginsPage(Page):
    def __init__(self, controller, button, repaint):
        self.controller, self.button, self.repaint = controller, button, repaint
        self.selection = PluginSelection()
        self._generation = 0

    @property
    def selected_plugin_id(self): return self.selection.selected_plugin_id
    @selected_plugin_id.setter
    def selected_plugin_id(self, value): self.selection.selected_plugin_id = value
    @property
    def search_query(self): return self.selection.search_query
    @search_query.setter
    def search_query(self, value): self.selection.search_query = value
    @property
    def status_filter(self): return self.selection.status_filter
    @status_filter.setter
    def status_filter(self, value): self.selection.status_filter = value

    async def render(self):
        self._generation += 1
        generation = self._generation
        catalog = await self.controller.call("capabilities")
        installed = await self.controller.call("plugin.list")
        if generation != self._generation:
            return
        installed = sorted(
            installed,
            key=lambda item: (not item["enabled"], item["id"]),
        )
        self.selection.load(installed)

        with ui.row().classes("tw-master-layout tw-secondary-layout"):
            with ui.column().classes("tw-panel tw-list-sidebar gap-3"):
                ui.label("插件").classes("font-medium")
                search = ui.input("搜索插件", value=self.search_query, placeholder="搜索插件名称").props(
                    "clearable debounce=200 prepend-icon=search"
                ).classes("w-full")
                status = ui.select(
                    {"all": "全部插件", "enabled": "已启用", "disabled": "未启用"},
                    value=self.status_filter, label="启用状态",
                ).classes("w-full")
                plugin_list = ui.column().classes("w-full gap-2")

            detail = ui.column().classes("tw-content tw-plugin-detail min-w-0 gap-3")

        rows = {}
        mutation_lock = asyncio.Lock()
        shown_plugin_id = object()
        with plugin_list:
            empty = ui.label().classes("text-sm text-gray-500")

        def current():
            return generation == self._generation and not detail.is_deleted

        def render_plugin_list():
            visible = self.selection.visible()
            visible_ids = {plugin['id'] for plugin in visible}
            ids = {plugin['id'] for plugin in installed}
            for plugin_id in list(rows):
                if plugin_id not in ids:
                    rows.pop(plugin_id)[0].delete()
            empty.text = "没有匹配的插件" if installed else "没有发现已安装的插件"
            empty.set_visibility(not visible)
            for index, plugin in enumerate(installed):
                plugin_id = plugin['id']
                if plugin_id not in rows:
                    with plugin_list:
                        with ui.column().classes("w-full rounded-lg border border-gray-200 p-2 gap-1") as row:
                            self.button(plugin_id, lambda key=plugin_id: self.select_plugin(key), flat=True).classes("w-full justify-start text-left")
                            state = ui.label().classes("text-xs text-gray-500")
                    rows[plugin_id] = row, state
                row, state = rows[plugin_id]
                row.classes(add='tw-selected' if plugin_id == self.selected_plugin_id else '',
                            remove='tw-selected' if plugin_id != self.selected_plugin_id else '')
                row.set_visibility(plugin_id in visible_ids)
                state.text = ("已启用 · " if plugin['enabled'] else "未启用 · ") + plugin_id
                if plugin_list.default_slot.children.index(row) != index + 1:
                    row.move(plugin_list, index + 1)

        def render_selected_plugin():
            detail.clear()
            selected = next((plugin for plugin in installed if plugin["id"] == self.selected_plugin_id), None)
            with detail:
                if selected is None:
                    return
                name = selected["id"]
                with ui.row().classes("tw-plugin-detail-heading w-full items-center justify-between gap-3 flex-wrap"):
                    with ui.row().classes("items-center gap-3 min-w-0"):
                        ui.icon("extension").classes("tw-plugin-heading-icon")
                        with ui.column().classes("gap-1 min-w-0"):
                            ui.label(name).classes("text-2xl font-semibold")
                            version = catalog["versions"].get(name)
                            version_label = f"版本 {version}" if version else "版本未加载"
                            status_label = "已启用" if selected["enabled"] else "未启用"
                            ui.label(f"{version_label} · {status_label}").classes("text-sm text-gray-500")

                    async def toggle(plugin=selected):
                        nonlocal catalog, installed
                        async with mutation_lock:
                            latest = next((item for item in installed if item['id'] == plugin['id']), None)
                            if (not current() or self.selected_plugin_id != plugin['id']
                                    or latest is None or latest['enabled'] != plugin['enabled']):
                                return
                            await self.controller.call("plugin.configure", plugin_id=plugin["id"], enabled=not plugin["enabled"])
                            refreshed_catalog = await self.controller.call("capabilities")
                            refreshed_installed = await self.controller.call("plugin.list")
                            if not current():
                                return
                            catalog = refreshed_catalog
                            installed = sorted(
                                refreshed_installed,
                                key=lambda item: (not item['enabled'], item['id']),
                            )
                            self.selection.load(installed)
                            render(force_detail=self.selected_plugin_id == plugin['id'])

                    self.button("停用" if selected["enabled"] else "启用", toggle, primary=not selected["enabled"])
                error = selected.get("error") or catalog["load_errors"].get(name)
                if error:
                    ui.label("加载错误：" + str(error)).classes("text-red-700")
                manifest = catalog["manifests"].get(name)

                actions = [item for item in catalog["actions"] if item["id"].startswith(name + ".")]
                tools = [item for item in catalog["tools"] if item["id"].startswith(name + ".")]
                capabilities = actions + tools
                with ui.card().classes("tw-plugin-section w-full"):
                    ui.label("能力与动作").classes("text-lg font-semibold")
                    if capabilities:
                        for index, spec in enumerate(capabilities):
                            with ui.expansion(spec["id"], icon="code", value=index == 0).classes("tw-plugin-capability-card w-full"):
                                with ui.row().classes("gap-2 items-center flex-wrap"):
                                    ui.badge("写入能力" if spec["effect"] == "WRITE" else "读取能力")
                                    ui.label(f'超时 {spec["timeout_ms"]} ms')
                                    ui.label("可安全重试" if spec["retry_safe"] else "不保证可重试")
                                    if spec.get("resource_ids"):
                                        ui.label("资源：" + "、".join(spec["resource_ids"]))
                                ui.label("用途说明").classes("font-medium mt-2")
                                ui.label(spec.get("description") or "插件未提供文字用途说明；以下 schema 是完整动作契约。").classes("whitespace-pre-wrap")
                                ui.label("输入参数").classes("font-medium mt-3")
                                rows = _schema_rows(spec.get("input_schema", {}))
                                if rows:
                                    ui.table(columns=[{"name": key, "label": label, "field": key, "align": "left"} for key, label in [("name", "参数"), ("type", "类型"), ("required", "必填"), ("default", "默认值"), ("description", "说明")]], rows=[dict(zip(("name", "type", "required", "default", "description"), row)) for row in rows]).classes("w-full tw-plugin-config-table")
                                else:
                                    ui.label("无输入参数")
                                ui.code(_document_text(spec.get("input_schema", {})), language="json").classes("w-full")
                                ui.label("返回结果").classes("font-medium mt-3")
                                output = spec.get("output_schema", {})
                                ui.label("返回空值，无结构化结果。" if output.get("type") == "null" else "返回值符合以下 schema 约束。")
                                ui.code(_document_text(output), language="json").classes("w-full")
                                ui.label("调用示例").classes("font-medium mt-3")
                                example = {key: f"<填写 {key}>" for key in spec.get("input_schema", {}).get("required", [])}
                                ui.code("result = await ctx.call(" + repr(spec["id"]) + ", " + repr(example) + ")", language="python").classes("w-full")
                    else:
                        ui.label("插件未加载，暂无动作和工具契约。启用后可查看完整说明。").classes("text-sm text-gray-500")
                    requests = (manifest or {}).get("context_requests", {})
                    if requests:
                        ui.label("采集能力").classes("font-medium mt-4")
                        for provider, schema in requests.items():
                            with ui.expansion(provider, icon="collections_bookmark").classes("tw-plugin-capability-card w-full"):
                                ui.code(_document_text(schema), language="json").classes("w-full")

                variables = (manifest or {}).get("config_variables", [])
                with ui.card().classes("tw-plugin-section w-full"):
                    ui.label("配置变量").classes("text-lg font-semibold")
                    if variables:
                        rows = [[v["key"], v.get("type", "未知"), "是" if v.get("required") else "否", _document_text(v["default"]) if "default" in v else "未声明", v.get("description", "")] for v in variables]
                        ui.table(columns=[{"name": key, "label": label, "field": key, "align": "left"} for key, label in [("key", "变量"), ("type", "类型"), ("required", "必填"), ("default", "默认值"), ("description", "说明")]], rows=[dict(zip(("key", "type", "required", "default", "description"), row)) for row in rows]).classes("w-full tw-plugin-config-table")
                    elif manifest:
                        ui.label("插件未声明配置变量。")
                    else:
                        ui.label("插件未加载，配置变量不可用。")
                handlers = [identifier for identifier in catalog.get("result_handlers", []) if identifier.startswith(name + ".")]
                providers = [identifier for identifier in catalog.get("resource_providers", []) if identifier.startswith(name + ".")]
                views = {identifier: descriptor for identifier, descriptor in catalog.get("result_views", {}).items() if identifier.startswith(name + ".")}
                ui.label("结果处理器：" + ("、".join(handlers) or "无"))
                ui.label("资源提供器：" + ("、".join(providers) or "无"))
                if views:
                    with ui.expansion("结果视图"):
                        ui.code(_document_text(views), language="json")
                with ui.card().classes("tw-plugin-section tw-plugin-contributions w-full"):
                    ui.label("编写上下文与示例").classes("text-lg font-semibold")
                    try:
                        contribution = self.controller.plugin_contributions([spec["id"] for spec in capabilities])
                    except Exception as exc:
                        contribution = []
                        ui.label("能力上下文暂不可读取：" + str(exc)).classes("text-amber-800")
                    for item in contribution:
                        if item.instructions:
                            ui.label("使用约束").classes("font-medium")
                            ui.label(item.instructions).classes("whitespace-pre-wrap")
                        if item.constraints:
                            ui.label("生成约束").classes("font-medium")
                            ui.code(_document_text(item.constraints), language="json")
                        if item.channel_overrides:
                            ui.label("渠道专用约束").classes("font-medium")
                            ui.code(_document_text(item.channel_overrides), language="json")
                        if item.examples:
                            ui.label("示例").classes("font-medium")
                            for example in item.examples:
                                ui.code(example, language="python")
                    if not contribution or not any(item.examples for item in contribution):
                        ui.label("插件未提供代码示例。").classes("text-sm text-gray-500")
                with ui.card().classes("tw-plugin-load-state w-full"):
                    ui.label("加载状态").classes("text-lg font-semibold")
                    ui.badge("正常加载" if manifest and not error else "未加载" if not manifest else "加载错误").props("color=green" if manifest and not error else "color=red" if error else "color=grey")
                    if error:
                        ui.label("加载错误：" + str(error)).classes("text-red-700 whitespace-pre-wrap")

        def render(*, force_detail=False):
            nonlocal shown_plugin_id
            if not current():
                return
            render_plugin_list()
            if force_detail or shown_plugin_id != self.selected_plugin_id:
                shown_plugin_id = self.selected_plugin_id
                render_selected_plugin()

        self._render = render
        def search_changed(event):
            self.search_query = event.value or ''
            render()
        def status_changed(event):
            self.status_filter = event.value
            render()
        search.on_value_change(search_changed)
        status.on_value_change(status_changed)
        render()

    async def select_plugin(self, plugin_id):
        self.selected_plugin_id = plugin_id
        if getattr(self, "_render", None):
            self._render()

    def dispose(self):
        self._generation += 1
        self._render = None
