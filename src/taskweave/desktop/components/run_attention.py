"""Navigation badge and transient alerts for runs requiring user action."""

from functools import partial

from nicegui import ui


class RunAttention:
    def __init__(self, nav, controller, open_run, viewing):
        self.controller, self.open_run, self.viewing = controller, open_run, viewing
        self.rows = {}
        self.alert = None
        with nav:
            self.badge = (ui.badge('0', color='negative')
                          .props('floating role=button tabindex=0 aria-label=查看待处理运行')
                          .classes('tw-run-attention cursor-pointer'))
            self.badge.tooltip('待处理运行')
            with self.badge:
                self.menu = ui.menu().props('no-parent-event').classes('tw-run-attention-menu')
            self.badge.on('click.stop', self.open_menu)
            self.badge.on('keydown.enter.stop.prevent', self.open_menu)
            self.badge.on('keydown.space.stop.prevent', self.open_menu)
        self.badge.set_visibility(False)

    def render_menu(self):
        self.menu.clear()
        with self.menu:
            for row in self.rows.values():
                ui.menu_item(f"{row['name']} · {row['reason']} · {row['id'][:8]}",
                             on_click=partial(self.open_current, row['id']))

    def open_menu(self):
        if self.rows:
            self.render_menu()
            self.menu.open()

    async def open_current(self, run_id):
        row = self.rows.get(run_id)
        self.dismiss()
        if row:
            await self.open_run(row)

    async def update(self, changes):
        initial = ('resync', '') in changes
        ids = {run_id for kind, run_id in changes if kind == 'attention'}
        if not initial and not ids:
            return
        rows = await self.controller.run_attention(None if initial else ids)
        if self.badge.is_deleted:
            return
        previous = self.rows
        self.rows = {} if initial else {key: row for key, row in previous.items() if key not in ids}
        self.rows.update((row['id'], row) for row in rows)
        self.badge.set_text(str(len(self.rows)))
        self.badge.set_visibility(bool(self.rows))
        if self.menu.value:
            if self.rows:
                self.render_menu()
            else:
                self.menu.close()
        if self.alert is not None and self.alert[0] not in self.rows:
            self.dismiss()
        for row in rows:
            if (row['id'] in ids and previous.get(row['id'], {}).get('reason') != row['reason']
                    and not self.viewing(row)):
                self.show(row)
                break

    def dismiss(self):
        if self.alert is not None:
            _, card = self.alert
            self.alert = None
            if not card.is_deleted:
                card.delete()

    def show(self, row):
        self.dismiss()
        with ui.context.client.layout:
            with ui.card().classes('fixed top-16 right-4 z-50 tw-run-alert').props('role=status') as card:
                self.alert = row['id'], card
                ui.label(f"{row['name']} · {row['reason']}")
                with ui.row().classes('items-center'):
                    ui.button('查看', on_click=partial(self.open_current, row['id'])).props('flat dense')
                    ui.button('关闭', on_click=self.dismiss).props('flat dense')
                def expire():
                    if self.alert and self.alert[1] is card:
                        self.dismiss()
                ui.timer(7, expire, once=True)
