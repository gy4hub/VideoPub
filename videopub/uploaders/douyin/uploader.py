"""抖音 Playwright 上传器。"""

import asyncio
import os

from pathlib import Path

from loguru import logger

from videopub.core.config_loader import load_platform_config
from videopub.core.cover_utils import (
    ensure_douyin_landscape_cover,
    ensure_douyin_portrait_cover,
)
from videopub.core.models import Platform, PlatformTask, UploadResult
from videopub.uploaders.base import BaseUploader
from videopub.uploaders.browser_base import BrowserManager

# 抖音「作品标题」输入框硬上限（2026-09-16 实测：35 字标题被截到 30 字，
# 尾部「靠不靠谱？」直接丢失，线上不会报错）。
DOUYIN_TITLE_LIMIT = 30
# 抖音话题上限：实测第 6 个起会被写坏成乱码（`#硬#核#精#健#用添爸用药安全…`），
# 不是被丢弃、不是被忽略，所以必须在发送前截掉。
DOUYIN_TAG_LIMIT = 5


def clip_title(title: str, limit: int = DOUYIN_TITLE_LIMIT) -> str:
    """按平台上限截断标题；超长时打 error 日志（平台会静默截断，等于丢内容）。"""
    if len(title) <= limit:
        return title
    logger.error(
        f"[douyin] 标题 {len(title)} 字超过平台上限 {limit} 字，已按上限截断。"
        f"发出标题={title[:limit]!r}；被丢弃的尾部={title[limit:]!r}"
    )
    return title[:limit]


def clip_tags(tags: list[str], limit: int = DOUYIN_TAG_LIMIT) -> list[str]:
    """按平台上限截断话题；超出的必须在发送前丢掉，否则会被平台写坏成乱码。"""
    if len(tags) <= limit:
        return tags
    logger.error(
        f"[douyin] 话题 {len(tags)} 个超过上限 {limit} 个，已截断"
        f"（超出的会被平台写坏成乱码）。丢弃={tags[limit:]!r}"
    )
    return tags[:limit]


async def _face_verify_blocking(page) -> bool:
    """是否被「手机刷脸验证」风控弹窗挡住。

    该弹窗不消，创作者中心首页就不会暴露发布入口；而 `is_logged_in()` 会因为
    弹窗背后的页面仍有可匹配文本而**误判为已登录**，所以必须单独挡一道。
    """
    try:
        locator = page.get_by_text("手机刷脸验证")
        if await locator.count() == 0:
            return False
        return await locator.first.is_visible()
    except Exception:
        return False


class DouyinUploader(BaseUploader):
    def __init__(self):
        self.config = load_platform_config("douyin")
        cookie_path = self.config.get("cookie_path", "~/.videopub/douyin_cookie.json")
        profile_dir = None
        if self.config.get("use_persistent_profile", True):
            profile_dir = self.config.get(
                "persistent_profile_dir", "~/.videopub/douyin_profile"
            )
        self.browser = BrowserManager(
            cookie_path,
            engine="patchright",
            channel="chrome",
            persistent_profile_dir=profile_dir,
        )
        # 扫码窗口必须够长：抖音可能叠一层「手机刷脸验证」，需在 App 里再扫一次。
        # 旧实现硬编码 120s（无 env 覆盖），实战偏紧。
        self._login_timeout = int(
            os.getenv("VIDEOPUB_DOUYIN_LOGIN_TIMEOUT")
            or self.config.get("login_timeout", 300)
        )

    async def check_session(self) -> bool:
        """检查抖音 Cookie 是否有效。"""
        if not self.browser.cookie_path.exists() and not self.browser.uses_persistent_profile:
            return False

        try:
            await self.browser.launch(headless=False)
            from videopub.uploaders.douyin.pages.login_page import DouyinLoginPage

            login_page = DouyinLoginPage(self.browser.page)
            valid = await login_page.is_logged_in()
            if valid:
                await self.browser.save_cookies()
            return valid
        except Exception:
            return False
        finally:
            await self.browser.close()

    async def login(self) -> bool:
        """执行抖音登录。"""
        try:
            await self.browser.close()
            await self.browser.launch(headless=False)

            from videopub.uploaders.douyin.pages.login_page import DouyinLoginPage

            login_page = DouyinLoginPage(self.browser.page)
            success = await login_page.wait_for_qrcode_scan(timeout=self._login_timeout)

            if success:
                await self.browser.save_cookies()
            return success
        except Exception:
            return False
        finally:
            await self.browser.close()

    async def upload(self, task: PlatformTask) -> UploadResult:
        """上传视频到抖音。"""
        try:
            await self.browser.launch(headless=False)

            from videopub.uploaders.douyin.pages.login_page import DouyinLoginPage
            from videopub.uploaders.douyin.pages.upload_page import DouyinUploadPage

            # 上传前先确认登录态。旧实现在未登录时直接 navigate()，会在登录页上
            # 找「发布高清视频」入口，硬等 30s 后抛出一个与真因无关的
            # Locator.click 超时，把人往「选择器坏了」的错误方向引（2026-10-13 事故）。
            login_page = DouyinLoginPage(self.browser.page)
            if not await login_page.is_logged_in():
                raise RuntimeError(
                    "抖音登录态无效：首页未渲染出登录迹象，且创作者中心接口返回未登录。"
                    "请先执行 `videopub login douyin` 完成扫码后重跑。"
                    "已启用持久化 profile 时，扫码只需一次，之后长期复用。"
                )
            if await _face_verify_blocking(self.browser.page):
                raise RuntimeError(
                    "抖音要求二次验证：请在可见窗口里用抖音 App 扫码完成"
                    "「手机刷脸验证」后重跑。该弹窗不消，首页不会暴露发布入口。"
                )

            upload_page = DouyinUploadPage(self.browser.page)
            meta = task.meta

            await upload_page.navigate()
            await upload_page.upload_video(str(task.video_path))
            await upload_page.fill_title(clip_title(meta.title))

            if meta.description:
                await upload_page.fill_description(meta.description)
            tags = clip_tags(meta.tags)
            if tags:
                await upload_page.add_tags(tags)
            collection_name = meta.collection or meta.category
            if collection_name:
                await upload_page.fill_collection(collection_name)
            if task.cover_path.exists():
                portrait_cover_path = await asyncio.to_thread(
                    ensure_douyin_portrait_cover, task.cover_path
                )
                # 原生横版优先：派生版（竖图居中 + 两侧模糊）会被抖音判「封面边框面积过大」。
                # 按次指定：VIDEOPUB_DOUYIN_LANDSCAPE_COVER=/abs/path/-image2横屏.png
                landscape_env = os.getenv("VIDEOPUB_DOUYIN_LANDSCAPE_COVER")
                native_landscape = (
                    Path(landscape_env).expanduser() if landscape_env else None
                )
                if native_landscape and native_landscape.exists():
                    landscape_cover_path = native_landscape
                    logger.info(f"[douyin] 横封面=原生横版 {native_landscape.name}")
                else:
                    landscape_cover_path = await asyncio.to_thread(
                        ensure_douyin_landscape_cover, task.cover_path
                    )
                await upload_page.upload_cover(
                    str(portrait_cover_path),
                    landscape_cover_path=str(landscape_cover_path),
                )
            if meta.scheduled_time:
                await upload_page.set_schedule(meta.scheduled_time)

            await upload_page.click_publish()
            await self.browser.save_cookies()

            return UploadResult(
                platform=Platform.DOUYIN,
                success=True,
            )
        except Exception as exc:
            screenshot = await self.browser.take_screenshot("douyin_error")
            await self.browser.save_page_html("douyin_error")
            return UploadResult(
                platform=Platform.DOUYIN,
                success=False,
                error=str(exc),
                screenshot_path=screenshot,
            )
        finally:
            await self.browser.close()

    async def post_comment(self, video_id: str, comment: str) -> bool:
        """在视频下发布首评。"""
        return False
