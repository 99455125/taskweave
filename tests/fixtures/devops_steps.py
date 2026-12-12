"""Step inputs for the worker tests with local protocol doubles."""

SITE_CAPABILITIES = [
    "bt_panel.create_site", "bt_panel.create_database", "ssh.upload",
    "wordpress.core_download", "wordpress.config_create", "wordpress.core_install",
    "wordpress.create_post", "playwright.page_open", "playwright.page_assert_text",
    "playwright.page_screenshot", "wordpress.backup", "bt_panel.create_backup",
    "wordpress.file", "wordpress.json", "playwright.image",
]

SITE_STEP = """\
async def run(ctx, inputs):
    site = await ctx.call("bt_panel.create_site", inputs["site"])
    await ctx.call("bt_panel.create_database", inputs["database"])
    await ctx.call("ssh.upload", inputs["transfer"])
    await ctx.call("wordpress.core_download", inputs["core"])
    await ctx.call("wordpress.config_create", inputs["configuration"])
    await ctx.call("wordpress.core_install", inputs["install"])
    await ctx.call("wordpress.create_post", inputs["content"])
    await ctx.call("playwright.page_open", {"url": inputs["page_url"]})
    assertion = inputs["page_assertion"]
    page = await ctx.call("playwright.page_assert_text", assertion)
    image = await ctx.call("playwright.page_screenshot", {})
    backup = await ctx.call("wordpress.backup", inputs["backup"])
    await ctx.call("bt_panel.create_backup", {"kind": "site", "target_id": site["site_id"]})
    report = {"passed": page["matched"], "site_id": site["site_id"], "backup": backup["result"]}
    return ctx.result(data=report, outputs=[
        ctx.output("wordpress.json", "deployment_report", report),
        ctx.output("wordpress.file", "site_backup", backup["artifact"]),
        ctx.output("playwright.image", "site_screenshot", image),
    ])
"""

SIMULATOR_CAPABILITIES = [
    "uniapp.inspect", "uniapp.build", "uniapp.check_artifact",
    "uniapp.run_tests", "uniapp.collect_report", "miniprogram.check_environment",
    "miniprogram.connect", "miniprogram.assert_page", "miniprogram.assert_element",
    "miniprogram.screenshot", "miniprogram.read_logs", "miniprogram.disconnect",
    "uniapp.file", "uniapp.json", "miniprogram.image", "miniprogram.json",
]

_BUILD_AND_VERIFY = """\
async def run(ctx, inputs):
    await ctx.call("uniapp.inspect", {})
    build = await ctx.call("uniapp.build", {"platform": "mp-weixin", "environment": "production"})
    artifact = await ctx.call("uniapp.check_artifact", {
        "build_id": build["build_id"], "started_at": build["started_at"], "platform": "mp-weixin",
    })
    suite = await ctx.call("uniapp.run_tests", inputs["test_suite"])
    files = await ctx.call("uniapp.collect_report", {
        "paths": [suite["report_path"]], "test_run_id": suite["test_run_id"],
    })
    environment = await ctx.call("miniprogram.check_environment", {})
    assert environment["result"]["expected_project_root"] == artifact["output_path"]
    connection = await ctx.call("miniprogram.connect", {})
    verified = connection["result"]["root_verified"]
    assert verified or inputs["allow_unverified_simulator_root"] is True, "runtime project root is unverified"
    await ctx.call("miniprogram.assert_page", {"path": inputs["expected_page"]})
    await ctx.call("miniprogram.assert_element", inputs["element_assertion"])
    image = await ctx.call("miniprogram.screenshot", {})
    logs = await ctx.call("miniprogram.read_logs", {"limit": 100})
    await ctx.call("miniprogram.disconnect", {})
    report = {"passed": suite["passed"], "suite": suite, "connection": connection}
    outputs = [
        ctx.output("uniapp.file", "suite_report", files["artifacts"][0]),
        ctx.output("uniapp.json", "selftest_report", report),
        ctx.output("miniprogram.image", "simulator_screenshot", image["result"]["artifact"]),
        ctx.output("miniprogram.json", "simulator_logs", logs),
    ]
"""

SIMULATOR_STEP = _BUILD_AND_VERIFY + """\
    return ctx.result(data=report, outputs=outputs)
"""

PREVIEW_CAPABILITIES = SIMULATOR_CAPABILITIES + ["miniprogram.preview", "miniprogram.upload"]

PREVIEW_STEP = _BUILD_AND_VERIFY + """\
    release = {
        "project_path": artifact["output_path"],
        "expected_artifacts": {
            name: {"sha256": item["sha256"], "size": item["size"]}
            for name, item in artifact["artifacts"].items()
        },
    }
    preview = await ctx.call("miniprogram.preview", {**inputs["preview"], **release})
    upload = await ctx.call("miniprogram.upload", {**release, "version": inputs["upload_version"]})
    receipt = {"preview": preview, "upload": upload}
    outputs.append(ctx.output("miniprogram.image", "preview_qr", preview["artifact"]))
    outputs.append(ctx.output("miniprogram.json", "release_report", receipt))
    return ctx.result(data={**report, **receipt}, outputs=outputs)
"""
