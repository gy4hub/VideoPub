"""视频号扫码登录 Page Object。"""

import asyncio

from loguru import logger


class WeChatLoginPage:
    """微信视频号登录流程。"""

    SELECTORS = {
        "login_url": "https://channels.weixin.qq.com",
        "create_url": "https://channels.weixin.qq.com/platform/post/create",
        "logged_in_indicators": [
            "text=发表动态",
            "input[type='file']",
        ],
        "login_page_indicators": [
            "text=登录视频号助手",
            "text=微信快捷登录",
            "img[src*='qrcode']",
        ],
    }

    def __init__(self, page):
        self.page = page

    async def is_logged_in(self) -> bool:
        """检查当前页面是否已登录。

        以创作页为准：未登录会显示登录弹层/快捷登录按钮，已登录会出现文件上传控件。
        """
        await self.page.goto(self.SELECTORS["create_url"], wait_until="domcontentloaded")
        await self.page.wait_for_timeout(5000)

        current_url = self.page.url
        if "login" in current_url or "passport" in current_url:
            return False

        for selector in self.SELECTORS["login_page_indicators"]:
            locator = self.page.locator(selector).first
            try:
                if await locator.count() > 0 and await locator.is_visible():
                    return False
            except Exception:
                pass

        file_input = self.page.locator("input[type='file']").first
        if await file_input.count() > 0:
            return True
        return False

    async def wait_for_qrcode_scan(self, timeout: int = 120) -> bool:
        """等待用户扫码登录。

        扫码成功后 channels.weixin.qq.com 会从登录页跳转到平台页
        （URL 不再含 login/passport）。以此为主判定，避免死等创作页
        才出现的「发表动态」/ file input 导致登录成功却检测不到。

        2026-10-13 修正：登录页**默认不显示二维码**，而是一个「登录视频号助手」
        弹层 + 绿色「微信快捷登录」按钮（还会直接显示已记住的账号头像）。
        旧实现只是 `goto` 然后干等，用户面对一个没有码的页面无从下手，
        15 分钟等到超时。现在会主动把二维码唤出来。
        """
        # 直接进登录页并给足渲染时间：先等 12s 让二维码 iframe 自然加载完，
        # 再决定要不要「点重试」。先点后等会把 iframe 打回白屏（2026-12-06 实测）。
        await self.page.goto("https://channels.weixin.qq.com/platform/login", wait_until="domcontentloaded")
        await self.page.wait_for_timeout(12000)

        await self._summon_login()

        logger.info("\n" + "=" * 50)
        logger.info("请在浏览器中使用微信扫描二维码登录视频号")
        logger.info(f"超时时间: {timeout} 秒")
        logger.info("=" * 50)

        elapsed = 0
        poll_interval = 2
        nudged = 0

        while elapsed < timeout:
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

            current_url = self.page.url
            if "login" in current_url or "passport" in current_url:
                # 每 30s 再推一把：二维码有时效，且弹层可能被误关
                if elapsed % 30 < poll_interval and nudged < 8:
                    nudged += 1
                    await self._summon_login(quiet=True)
                continue

            # URL 已离开登录页 → 视为登录成功
            logger.info(f"登录成功! (URL={current_url})")
            # 跳转创作页确认文件上传控件可用；失败不阻塞登录判定
            try:
                await self.page.goto(
                    self.SELECTORS["create_url"], wait_until="domcontentloaded"
                )
                await self.page.wait_for_timeout(3000)
                for selector in self.SELECTORS["logged_in_indicators"]:
                    locator = self.page.locator(selector)
                    if await locator.count() > 0:
                        logger.info("创作页就绪")
                        break
            except Exception:
                pass
            return True

        logger.warning("登录超时，请重试")
        return False

    # 唤起登录二维码要点的按钮，按优先级
    LOGIN_TRIGGERS = ("微信快捷登录", "使用其他头像、昵称或账号", "扫码登录")
    # 登录组件加载失败时的重试按钮（实测会出现「加载失败，点击重试」）
    RETRY_TEXTS = ("加载失败，点击重试", "点击重试", "重试")

    async def _summon_login(self, timeout: int = 45, quiet: bool = False) -> bool:
        """把二维码唤出来（轮询版）。

        两个实测坑（2026-10-13）：
        1. 登录页**默认不显示二维码**，只有一个「登录视频号助手」弹层 + 绿色
           「微信快捷登录」按钮（有时还直接显示已记住账号的头像）。
        2. 该弹层加载慢且**会失败**，失败时显示「加载失败，点击重试」。
           只查一次必然落空 —— 必须在 timeout 内轮询，并主动点重试。
        """
        deadline = 0
        while deadline < timeout:
            # 二维码 iframe 已经渲染出来后绝不能再点「加载失败，点击重试」——
            # 那个文案在二维码正常显示后仍留在 DOM 里，点了会让 iframe 反复 reload，
            # 用户看到的就是永久白框转圈（2026-12-06 实测，技能记录 2026-10-28 同款）。
            try:
                if await self.page.locator('iframe[src*="qrconnect"]').count() > 0:
                    if not quiet:
                        logger.info("二维码 iframe 已就绪，停止点重试")
                    return True
            except Exception:
                pass

            # 先尝试把加载失败的弹层救回来
            for text in self.RETRY_TEXTS:
                locator = self.page.get_by_text(text, exact=True).first
                try:
                    if await locator.count() > 0 and await locator.is_visible():
                        await locator.click(timeout=4000)
                        await self.page.wait_for_timeout(2000)
                        if not quiet:
                            logger.info("检测到登录组件加载失败，已点击重试")
                        break
                except Exception:
                    pass

            for label in self.LOGIN_TRIGGERS:
                locator = self.page.get_by_text(label, exact=True).first
                try:
                    if await locator.count() == 0:
                        continue
                    if not await locator.is_visible():
                        continue
                    await locator.click(timeout=5000)
                    await self.page.wait_for_timeout(2500)
                    if not quiet:
                        logger.info(f"已点击「{label}」唤起登录二维码")
                    return True
                except Exception:
                    continue

            await asyncio.sleep(3)
            deadline += 3

        if not quiet:
            logger.warning(f"未找到登录按钮（已轮询 {timeout}s）")
        return False
