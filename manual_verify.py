# -*- coding: utf-8 -*-
"""
手动人机验证辅助脚本（用户本人操作，脚本不替点任何按钮）

流程：
  1. 用系统 Chrome + 指定账号的持久化 profile 开有窗口浏览器，打开豆包网页。
  2. 用户在窗口里自己完成人机验证（滑块 / 发一条触发风控的消息等）。
  3. 用户操作完后，在本机任意方式touch信号文件 /tmp/doubao_verify_done。
  4. 脚本检测到信号 → 从 profile 提取最新 cookie → 校验 → 写回 accounts.json 对应账号。

用法：
  ~/doubao-mcp/.venv/bin/python manual_verify.py --name ipone [--timeout 600]
  ~/doubao-mcp/.venv/bin/python manual_verify.py --name ipone --extract-only

--extract-only 用于「验证已完成但窗口被提前关闭、脚本收尾崩溃」的补救：
  不再打开页面，直接以 headless 方式加载持久化 profile，读取已落盘 cookie，
  做身份校验后写回账号池。不会触发新的验证，也不需要用户再操作。
"""
import argparse
import asyncio
import json
import os
import time

from playwright.async_api import async_playwright

BASE = os.path.expanduser("~/.doubao-mcp")
PROFILE_ROOT = os.path.join(BASE, "profiles")
ACCOUNTS = os.path.join(BASE, "accounts.json")
DONE_FLAG = "/tmp/doubao_verify_done"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36")


def load_pool():
    with open(ACCOUNTS, encoding="utf-8") as f:
        return json.load(f)


def save_pool(pool):
    tmp = ACCOUNTS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(pool, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ACCOUNTS)


def cookie_list_to_dict(cookies):
    return {c["name"]: c["value"] for c in cookies}


def diff_cookies(old: dict, new: dict):
    added = sorted(set(new) - set(old))
    changed = sorted(k for k in (set(old) & set(new)) if old[k] != new[k])
    removed = sorted(set(old) - set(new))
    return added, changed, removed


def find_account(pool, name):
    return next((a for a in pool["accounts"] if a["name"] == name), None)


def open_context_kwargs(pd, headless):
    return dict(
        user_data_dir=pd,
        headless=headless,
        channel="chrome",
        args=["--no-sandbox", "--disable-dev-shm-usage"],
        user_agent=UA, locale="zh-CN", timezone_id="Asia/Shanghai",
        viewport={"width": 1280, "height": 900},
    )


async def commit_cookies(pool, acc, old_cookies, new_cookies):
    """对比 → 身份校验 → 写回账号池。返回是否写回成功。"""
    added, changed, removed = diff_cookies(old_cookies, new_cookies)
    print("\n=== cookie 变化（仅列名，不打印值）===")
    print("新增:", added)
    print("变化:", changed)
    print("移除:", removed)
    print("sessionid 存在:", bool(new_cookies.get("sessionid")))

    if not new_cookies.get("sessionid"):
        print("✗ 未拿到 sessionid，不写回。")
        return False

    # 校验：身份接口确认会话有效
    import aiohttp
    headers = {"User-Agent": UA, "Referer": "https://www.doubao.com/chat"}
    ok = False
    identity = "https://www.doubao.com/passport/account/info/"
    try:
        async with aiohttp.ClientSession(cookies=new_cookies, headers=headers) as s:
            async with s.get(identity, timeout=20) as r:
                d = await r.json()
        data = (d or {}).get("data") or {}
        uid = data.get("user_id_str") or data.get("user_id")
        print("身份校验:", "通过" if uid else "未取到 user_id")
        ok = bool(uid)
    except Exception as e:
        print("身份校验异常:", str(e)[:200])

    if not ok:
        print("✗ 会话校验不过，不写回账号池。")
        return False

    acc["cookies"] = new_cookies
    save_pool(pool)
    print(f"✓ 已把「{acc['name']}」的最新 cookie 写回 {ACCOUNTS}")
    print("提示：MCP 服务有 300 秒 cookie 缓存，若仍被拦需等待缓存过期或重启 MCP 服务。")
    return True


async def extract_only(name):
    """窗口已关闭时的补救：仅从持久化 profile 读 cookie 写回，不导航、不联网验证页。"""
    pd = os.path.join(PROFILE_ROOT, name)
    if not os.path.isdir(pd):
        print(f"✗ 无 profile 目录：{pd}")
        return
    pool = load_pool()
    acc = find_account(pool, name)
    if not acc:
        print(f"✗ 账号池中无「{name}」")
        return
    old_cookies = dict(acc.get("cookies") or {})
    print(f"→ 补救提取：账号「{name}」，profile={pd}")
    print("→ headless 加载 profile，不打开任何页面，不触发新验证。")
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            **open_context_kwargs(pd, headless=True)
        )
        raw = await ctx.cookies()
        await ctx.close()
    print(f"→ 从 profile 读到 {len(raw)} 个 cookie")
    await commit_cookies(pool, acc, old_cookies, cookie_list_to_dict(raw))


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True, help="账号名，对应 profile 目录与账号池条目")
    ap.add_argument("--timeout", type=int, default=600, help="等待用户完成的最长秒数")
    ap.add_argument("--headless", action="store_true", help="调试用，默认有窗口")
    ap.add_argument("--extract-only", action="store_true",
                    help="窗口已关时，仅从已落盘的 profile 提取 cookie 写回")
    ap.add_argument("--inject", action="store_true",
                    help="强制把账号池里的 cookie 注入已有 profile（profile 已登出但池里 cookie 仍有效时用）")
    ap.add_argument("--auto", action="store_true",
                    help="自动收尾：每 3 秒扫一次浏览器 cookie，出现新的 verify_* 凭证就自动提取写回，"
                         "不需要用户再 touch 信号文件（推荐）")
    args = ap.parse_args()

    if args.extract_only:
        await extract_only(args.name)
        return

    name = args.name
    pd = os.path.join(PROFILE_ROOT, name)
    pool = load_pool()
    acc = find_account(pool, name)
    if not acc:
        print(f"✗ 账号池中无「{name}」")
        return
    old_cookies = dict(acc.get("cookies") or {})
    need_inject = args.inject or not os.path.isdir(pd)
    if need_inject:
        os.makedirs(pd, exist_ok=True)
        if args.inject:
            print(f"→ --inject：将强制把账号池的 {len(old_cookies)} 个 cookie 灌进已有 profile")
        else:
            print(f"→ 账号「{name}」无现成 profile，将用账号池静态 cookie 新建一个")

    if os.path.exists(DONE_FLAG):
        os.remove(DONE_FLAG)

    print(f"→ 打开有窗口浏览器：账号「{name}」，profile={pd}")
    print("→ 请在窗口里【自己】完成人机验证，全程脚本不会替你点击任何按钮。")
    if args.auto:
        print("→ auto 模式：你过完验证后什么都不用做，脚本检测到新凭证会自动收尾。")
    else:
        print(f"→ 完成后，在终端执行： touch {DONE_FLAG}")
    print(f"→ 最长等待 {args.timeout} 秒。\n")

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            **open_context_kwargs(pd, headless=args.headless)
        )
        # 新 profile：先把账号池的静态 cookie 注入进去，避免加载成未登录页
        if need_inject:
            # 逐条注入：__Secure- / __Host- 前缀的 cookie 被 Chrome 强制要求
            # Secure 属性，整批添加会因为一条不合规而全部失败。
            ok = skip = 0
            for k, v in old_cookies.items():
                if not v:
                    continue
                base = {"name": k, "value": str(v)}
                if k.startswith("__Host-"):
                    attempts = [{**base, "url": "https://www.doubao.com/", "secure": True}]
                elif k.startswith("__Secure-"):
                    attempts = [{**base, "domain": ".doubao.com", "path": "/", "secure": True}]
                else:
                    attempts = [
                        {**base, "domain": ".doubao.com", "path": "/"},
                        {**base, "url": "https://www.doubao.com/"},
                    ]
                for ck in attempts:
                    try:
                        await ctx.add_cookies([ck])
                        ok += 1
                        break
                    except Exception:
                        continue
                else:
                    skip += 1
                    print(f"   ! cookie 注入失败（已跳过）：{k}")
            print(f"→ 已向新 profile 注入 {ok} 个静态 cookie，跳过 {skip} 个")

        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            await page.goto("https://www.doubao.com/chat/",
                            wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            print("打开页面异常（可继续在窗口里手动处理）:", str(e)[:200])

        start = time.time()
        done = False
        old_names = set(old_cookies)
        while time.time() - start < args.timeout:
            if os.path.exists(DONE_FLAG):
                done = True
                break
            if args.auto:
                # 轮询浏览器实时 cookie：出现账号池里没有的 verify_* 就是验证通过了
                try:
                    live = {c["name"] for c in await ctx.cookies()}
                except Exception:
                    live = set()
                fresh = {n for n in live - old_names if str(n).startswith("verify_")}
                if fresh:
                    print(f"✓ 检测到新验证凭证 {sorted(fresh)}，自动收尾。")
                    done = True
                    break
                await asyncio.sleep(3)
            else:
                await asyncio.sleep(2)

        # 给浏览器时间把 cookie 落盘；窗口被提前关掉时不再抛异常崩溃
        try:
            await page.wait_for_timeout(1500)
        except Exception as e:
            print("窗口已关闭，跳过落盘等待:", str(e)[:120])
        try:
            raw = await ctx.cookies()
        except Exception as e:
            print("✗ 浏览器已关闭，无法直接读 cookie；请用 --extract-only 从 profile 补救。",
                  str(e)[:120])
            raw = []
        try:
            await ctx.close()
        except Exception:
            pass

    if not done:
        print("✗ 超时，未检测到完成信号；未改动账号池。")
        return

    if not raw:
        print("✗ 未读到 cookie；未改动账号池。请用 --extract-only 从 profile 补救。")
        return

    await commit_cookies(pool, acc, old_cookies, cookie_list_to_dict(raw))


if __name__ == "__main__":
    asyncio.run(main())
