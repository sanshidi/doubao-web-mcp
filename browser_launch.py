# -*- coding: utf-8 -*-
"""豆包浏览器统一启动入口（唯一真源）

为什么要有这个文件
------------------
2026-12-14 实测定位：验证码「图片看得见、点不中/拖不动」由**三条一致性错误**造成，
而它们分散在 4+ 个脚本里各写一遍参数，改不干净就必然复发：

1. `navigator.webdriver === true`
   Playwright 默认值。验证码组件（shark_admin）据此禁用拖拽/点选交互。
2. 设备度量被仿真覆盖
   只要传 `viewport=` 就会触发 `Emulation.setDeviceMetricsOverride`，把
   `screen`、`innerHeight`、`devicePixelRatio` 全改成假的。实测出现
   `innerHeight(900) > outerHeight(861)`（物理不可能）、`screen == viewport`、
   Retina 屏 `devicePixelRatio=1`。这三条比 webdriver 更硬。
3. `--no-sandbox`
   macOS 上不需要，且会在页面顶部渲染可见警告条
   「您使用的是不受支持的命令行标记：--no-sandbox」——等于自报自动化。

另一条同样重要：**不要硬编码 UA**。
`login.py` 写死 Chrome/155、`manual_verify.py` 写死 157，而实际浏览器是 159。
UA 自称的版本低于真实版本，比版本旧更可疑。→ 一律让浏览器用原生 UA。

用法
----
    from browser_launch import open_context, sanity_check

    async with async_playwright() as p:
        ctx = await open_context(p, profile_dir, port=9333)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://www.doubao.com/chat/")
        print(sanity_check_result := await sanity_check(page))
"""
import json
import os

# 启动参数
# 🔴 --no-sandbox 是**必需**的，不能删（2026-12-14 实测）：
#   本环境外层有 WorkBuddy 沙箱，Chrome 内建沙箱初始化会直接失败
#   → sandbox initialization failed: Operation not permitted
#   → Network/GPU 进程连续崩溃 → FATAL GPU process isn't usable → 浏览器起不来。
#   代价是 Chrome 顶部会挂一条「不受支持的命令行标记」警告条，但那是**浏览器 UI**，
#   渲染在 web contents 之外，**网页 JS 读不到**，因此不是风控指纹，只是观感问题。
BASE_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--window-size=1440,900",
    "--window-position=60,60",
]

# 清掉残余自动化痕迹
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
window.chrome = window.chrome || { runtime: {} };
"""


# 🔴 从 Playwright 的默认参数里剔掉 --enable-automation（它会让 navigator.webdriver 为 true）。
# 注意：**不要把 --no-sandbox 放进这个列表**——本环境必须带，剔掉浏览器起不来。
IGNORED_DEFAULT_ARGS = [
    "--enable-automation",
]


async def open_context(playwright, profile_dir, port=None, headless=False, **overrides):
    """以「尽量像真实用户」的参数打开持久化上下文。

    Args:
        profile_dir: ~/.doubao-mcp/profiles/<账号名>
        port: 传了就开放 CDP 端口，便于 connect_over_cdp 只读诊断
        overrides: 透传给 launch_persistent_context 的其它参数
    """
    args = list(BASE_ARGS)
    if port:
        args.append(f"--remote-debugging-port={port}")

    kwargs = dict(
        user_data_dir=profile_dir,
        headless=headless,
        channel="chrome",
        args=args,
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        # 🔴 绝对不要传 viewport=：会触发度量仿真，制造假 screen/dpr
        no_viewport=True,
        ignore_default_args=IGNORED_DEFAULT_ARGS,
    )
    kwargs.update(overrides)

    ctx = await playwright.chromium.launch_persistent_context(**kwargs)
    await ctx.add_init_script(STEALTH_JS)
    return ctx


async def sanity_check(page):
    """开窗后自检指纹一致性。任何一项 FAIL 都不该继续让用户去点验证码。"""
    m = await page.evaluate("""() => ({
        webdriver: navigator.webdriver,
        dpr: devicePixelRatio,
        inner: [innerWidth, innerHeight],
        outer: [outerWidth, outerHeight],
        screen: [screen.width, screen.height],
        ua: navigator.userAgent,
    })""")

    checks = []
    checks.append((
        "navigator.webdriver 已隐藏",
        m["webdriver"] is None,
        f'webdriver={m["webdriver"]!r}',
    ))
    checks.append((
        "innerHeight <= outerHeight",
        m["inner"][1] <= m["outer"][1],
        f'inner={m["inner"]} outer={m["outer"]}',
    ))
    checks.append((
        "screen 不等于 viewport",
        tuple(m["screen"]) != tuple(m["inner"]),
        f'screen={m["screen"]} inner={m["inner"]}',
    ))
    # Retina 屏 dpr 应为 2；非 Retina 1 也正常，所以只在明显异常时报
    checks.append((
        "devicePixelRatio 未被子进程改写",
        m["dpr"] in (1, 2, 3),
        f'dpr={m["dpr"]}',
    ))
    checks.append((
        "UA 未硬编码旧版本",
        not any(f"Chrome/{v}.0.0.0" in m["ua"] for v in ("148", "155", "157")),
        m["ua"],
    ))

    failed = [c for c in checks if not c[1]]
    return {
        "ok": not failed,
        "metrics": m,
        "checks": [{"name": n, "pass": ok, "detail": d} for n, ok, d in checks],
        "failed": [n for n, ok, _ in failed],
    }


def fingerprint_of(account: dict) -> dict:
    """校验账号指纹是否完整（device_id/web_id/fp 三者都要有且互不相同）。

    缺失会回退到 DEFAULT_*, 让多个账号共用同一指纹 → 批量自动化画像。
    """
    cookies = account.get("cookies") or {}
    fp = account.get("fp") or cookies.get("s_v_web_id") or ""
    return {
        "name": account.get("name"),
        "device_id": account.get("device_id"),
        "web_id": account.get("web_id"),
        "fp": fp,
        "complete": bool(account.get("device_id") and account.get("web_id") and fp),
    }


def load_accounts(pool_path=None):
    path = pool_path or os.path.expanduser("~/.doubao-mcp/accounts.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


if __name__ == "__main__":
    import asyncio
    import sys
    from playwright.async_api import async_playwright

    name = sys.argv[1] if len(sys.argv) > 1 else "默认账号"
    pd = os.path.expanduser(f"~/.doubao-mcp/profiles/{name}")

    async def _main():
        async with async_playwright() as p:
            ctx = await open_context(p, pd, port=9333)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto("https://www.doubao.com/chat/",
                            wait_until="domcontentloaded", timeout=45000)
            r = await sanity_check(page)
            print(json.dumps(r, ensure_ascii=False, indent=2))
            while True:
                await asyncio.sleep(3600)

    asyncio.run(_main())
