import asyncio
import datetime
import json
import os
import re
import traceback
from pathlib import Path

import requests
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.message.message_event_result import MessageChain

DATA_DIR = Path("/root/AstrBot/data/plugin_data/astrbot_plugin_pixiv_tracker")
DATA_FILE = DATA_DIR / "tracker_data.json"

PIXIV_API_BASE = "https://api.cocomi.eu.org/api/pixiv-now/http"
PIXIV_IMG_BASE = "https://pixiv.re"
HEADERS = {
    "User-Agent": "Mozilla/5.0 PixivViewer/1",
    "Origin": "https://localhost",
    "Accept": "application/json"
}

DEFAULT_TEMPLATE = "「作品名字」\n「作品id」"


def load_data():
    if DATA_FILE.exists():
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"check_times": ["12:30"], "artists": [], "custom_template": ""}


def save_data(data):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _sync_get(url, headers=None, timeout=10):
    return requests.get(url, headers=headers or HEADERS, timeout=timeout)


@register("pixiv_tracker", "carbon_egg & 庭雨", "追踪Pixiv画师新作品，定时检查并自动发送到群", "1.1.0")
class PixivTrackerPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data = load_data()
        self._scheduler_task = None
        self._sessions: list = []
        self._admin_session = None
        logger.info("Pixiv追踪插件已初始化")
        logger.info(f"检查时间: {', '.join(self.data.get('check_times', ['12:30']))}")
        logger.info(f"追踪画师数: {len(self.data.get('artists', []))}")

    def get_cfg(self, key: str, default=None):
        return self.config.get(key, default)

    # ──────────────────── 指令 ────────────────────

    @filter.command("时间设定")
    async def set_time(self, event: AstrMessageEvent):
        """设置每天检查时间，格式 /时间设定 HH:MM 或 HH:MM,HH:MM"""
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=1)
        args = parts[1:] if len(parts) > 1 else []
        if not args:
            yield event.plain_result("用法：/时间设定 12:30（单次）/时间设定 08:00,12:30,20:00（多次）")
            return
        time_strs = [t.strip() for t in args[0].split(",") if t.strip()]
        validated = []
        for ts in time_strs:
            try:
                hour, minute = map(int, ts.split(":"))
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    raise ValueError
                validated.append(f"{hour:02d}:{minute:02d}")
            except (ValueError, IndexError):
                yield event.plain_result(f"时间格式错误：{ts}，请使用24小时制，例如 12:30")
                return
        self.data["check_times"] = sorted(set(validated))
        save_data(self.data)
        self._sessions.append(event.session)
        self._admin_session = self._build_admin_session(event)
        yield event.plain_result(f"检查时间已设置为每天 {' | '.join(sorted(set(validated)))}")
        logger.info(f"检查时间已更新为 {validated}")

    @filter.command("发送模板")
    async def set_template(self, event: AstrMessageEvent):
        """自定义发送模板，格式 /发送模板 「作品名字」 - 「作品id」"""
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=1)
        args = parts[1:] if len(parts) > 1 else []
        if not args:
            current = self.data.get("custom_template", "") or "（使用默认模板）"
            yield event.plain_result(f"当前模板：{current}\n用法：/发送模板 你的模板\n可用占位符：「作品名字」 「作品id」")
            return
        template = args[0]
        self.data["custom_template"] = template
        save_data(self.data)
        self._sessions.append(event.session)
        self._admin_session = self._build_admin_session(event)
        yield event.plain_result(f"发送模板已更新为：{template}")

    @filter.command("添加追踪")
    async def add_track(self, event: AstrMessageEvent):
        """添加追踪画师，格式 /添加追踪 画师UID"""
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=1)
        args = parts[1:] if len(parts) > 1 else []
        if not args:
            yield event.plain_result("用法：/添加追踪 画师UID（纯数字）")
            return
        try:
            uid = int(args[0].strip())
            if uid <= 0:
                raise ValueError
        except ValueError:
            yield event.plain_result("UID 必须是正整数！")
            return

        for a in self.data["artists"]:
            if a["uid"] == uid:
                yield event.plain_result(f"该画师（UID: {uid}）已在追踪列表中。")
                return

        yield event.plain_result(f"正在查询画师信息（UID: {uid}）…")

        try:
            def _fetch():
                return _sync_get(f"{PIXIV_API_BASE}/ajax/user/{uid}/profile/top").json()

            data = await asyncio.get_event_loop().run_in_executor(None, _fetch)
            illusts = data.get("illusts", {})
            if not illusts:
                yield event.plain_result(f"UID {uid} 没有公开作品，可能UID有误。")
                return

            current_latest = max(int(iid) for iid in illusts.keys())

            artist_name = f"UID_{uid}"
            try:
                def _fetch_detail():
                    return _sync_get(f"{PIXIV_API_BASE}/ajax/illust/{current_latest}?full=1").json()
                detail = await asyncio.get_event_loop().run_in_executor(None, _fetch_detail)
                artist_name = detail.get("userName", artist_name)
            except Exception:
                pass

            self.data["artists"].append({
                "name": artist_name,
                "uid": uid,
                "last_id": current_latest
            })
            save_data(self.data)
            self._sessions.append(event.session)
            self._admin_session = self._build_admin_session(event)
            yield event.plain_result(f"已添加追踪画师：{artist_name}（UID: {uid}）\n最新作品ID: {current_latest}")
            logger.info(f"新增追踪画师: {artist_name} ({uid})")
        except Exception as e:
            logger.error(f"添加画师失败: {traceback.format_exc()}")
            yield event.plain_result(f"查询画师信息失败：{e}")

    @filter.command("查看追踪名单")
    async def list_track(self, event: AstrMessageEvent):
        """查看所有追踪中的画师"""
        artists = self.data.get("artists", [])
        if not artists:
            yield event.plain_result("当前没有追踪任何画师。\n使用 /添加追踪 画师UID 来添加。")
            return

        check_times = self.data.get("check_times", ["12:30"])
        lines = [
            f"━━ Pixiv追踪列表 ━━",
            f"检查时间：每天 {' | '.join(check_times)}",
            f"追踪画师数：{len(artists)}",
            ""
        ]
        for i, a in enumerate(artists, 1):
            lines.append(f"{i}. {a['name']}（UID: {a['uid']}）")
            lines.append(f"   最新作品ID: {a.get('last_id', '未知')}")
        yield event.plain_result("\n".join(lines))

    @filter.command("移除追踪")
    async def remove_track(self, event: AstrMessageEvent):
        """移除追踪画师，格式 /移除追踪 序号（序号来自 /查看追踪名单）"""
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=1)
        args = parts[1:] if len(parts) > 1 else []
        artists = self.data.get("artists", [])
        if not artists:
            yield event.plain_result("当前没有追踪任何画师。")
            return
        if not args:
            lines = ["请回复画师对应的序号来移除："]
            for i, a in enumerate(artists, 1):
                lines.append(f"{i}. {a['name']}（UID: {a['uid']}）")
            yield event.plain_result("\n".join(lines))
            return
        try:
            idx = int(args[0].strip())
            if idx < 1 or idx > len(artists):
                raise ValueError
        except ValueError:
            yield event.plain_result(f"序号无效！请输入 1 ~ {len(artists)} 之间的数字。")
            return
        removed = artists.pop(idx - 1)
        save_data(self.data)
        self._sessions.append(event.session)
        self._admin_session = self._build_admin_session(event)
        yield event.plain_result(f"已移除追踪画师：{removed['name']}（UID: {removed['uid']}）")
        logger.info(f"移除追踪画师: {removed['name']} ({removed['uid']})")

    @filter.command("pixiv")
    async def pixiv_help(self, event: AstrMessageEvent):
        """显示所有Pixiv追踪插件的可用指令"""
        help_text = (
            "━━ Pixiv追踪插件 指令列表 ━━\n\n"
            "/pixiv - 显示本帮助\n"
            "/时间设定 HH:MM - 设置每天检查时间（支持多个,隔开）\n"
            "/添加追踪 画师UID - 添加要追踪的画师\n"
            "/查看追踪名单 - 查看所有追踪中的画师\n"
            "/移除追踪 序号 - 移除指定序号的画师\n"
            "/发送模板 模板 - 自定义发送格式\n"
            "/手动检查 - 立即检查所有画师新作品\n\n"
            "可用占位符：「作品名字」「作品id」"
        )
        yield event.plain_result(help_text)

    @filter.command("手动检查")
    async def manual_check(self, event: AstrMessageEvent):
        """手动检查所有追踪画师的最新作品并发送"""
        artists = self.data.get("artists", [])
        if not artists:
            yield event.plain_result("当前没有追踪任何画师，无法检查。")
            return

        yield event.plain_result(f"正在检查 {len(artists)} 个画师的最新作品…")
        self._sessions.append(event.session)
        self._admin_session = self._build_admin_session(event)
        works = []
        for artist in artists:
            try:
                result = await self._check_artist(artist)
                works.extend(result)
            except Exception as e:
                logger.error(f"检查 {artist.get('name', artist['uid'])} 失败: {e}")

        save_data(self.data)

        if not works:
            yield event.plain_result("没有发现新作品，将发送各画师目前最新的一张图。")
            for artist in artists:
                try:
                    uid = artist["uid"]
                    def _fetch_latest():
                        return _sync_get(f"{PIXIV_API_BASE}/ajax/user/{uid}/profile/top").json()
                    data = await asyncio.get_event_loop().run_in_executor(None, _fetch_latest)
                    illusts = data.get("illusts", {})
                    if not illusts:
                        continue
                    latest_id = max(int(iid) for iid in illusts.keys())
                    def _fetch_latest_detail(lid=latest_id):
                        return _sync_get(f"{PIXIV_API_BASE}/ajax/illust/{lid}?full=1").json()
                    detail = await asyncio.get_event_loop().run_in_executor(None, _fetch_latest_detail)
                    xr = detail.get("xRestrict", 0)
                    if xr and xr >= 1:
                        yield event.plain_result(f"【{artist.get('name', uid)}】最新图为R18，跳过发送")
                        continue
                    work = {
                        "id": latest_id,
                        "title": detail.get("illustTitle", "untitled"),
                        "artist_name": artist.get("name", f"UID_{uid}"),
                        "artist_uid": uid,
                        "_no_new": True
                    }
                    await self._send_work(work, is_manual_latest=True, event=event)
                except Exception as e:
                    logger.error(f"获取{artist.get('name', uid)}最新图失败: {e}")
                    yield event.plain_result(f"获取{artist.get('name', uid)}最新图失败: {e}")
            return

        yield event.plain_result(f"发现 {len(works)} 个新作品，正在发送…")
        for work in works:
            await self._send_work(work, event=event)

    # ──────────────────── 调度器 ────────────────────

    async def initialize(self):
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())
        logger.info("Pixiv追踪调度器已启动")

    async def _scheduler_loop(self):
        while True:
            try:
                check_times = self.data.get("check_times", ["12:30"])
                now = datetime.datetime.now()
                targets = []
                for ts in check_times:
                    hour, minute = map(int, ts.split(":"))
                    t = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                    if now >= t:
                        t += datetime.timedelta(days=1)
                    targets.append(t)
                next_target = min(targets)
                wait_seconds = (next_target - now).total_seconds()
                logger.info(f"下次Pixiv检查: {next_target.strftime('%Y-%m-%d %H:%M')}（{int(wait_seconds)}秒后）")
                await asyncio.sleep(wait_seconds)
                await self._check_all_artists()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"调度器异常: {e}")
                await asyncio.sleep(60)

    # ──────────────────── 检查逻辑 ────────────────────

    async def _check_all_artists(self):
        artists = self.data.get("artists", [])
        if not artists:
            logger.info("无追踪画师，跳过检查")
            return

        logger.info(f"开始检查 {len(artists)} 个画师")
        new_works = []

        for artist in artists:
            try:
                works = await self._check_artist(artist)
                new_works.extend(works)
            except Exception as e:
                logger.error(f"检查 {artist.get('name', artist['uid'])} 失败: {e}")

        save_data(self.data)

        if not new_works:
            logger.info("检查完毕，无新作品")
            return

        logger.info(f"发现 {len(new_works)} 个新作品，开始发送")
        for work in new_works:
            await self._send_work(work)

    async def _check_artist(self, artist):
        uid = artist["uid"]
        last_id = artist.get("last_id", 0)

        def _fetch():
            return _sync_get(f"{PIXIV_API_BASE}/ajax/user/{uid}/profile/top").json()

        data = await asyncio.get_event_loop().run_in_executor(None, _fetch)
        illusts = data.get("illusts", {})
        if not illusts:
            return []

        current_latest = max(int(iid) for iid in illusts.keys())
        if current_latest <= last_id:
            return []

        works = []
        for iid_str in sorted(illusts.keys(), key=int, reverse=True):
            iid = int(iid_str)
            if iid <= last_id:
                break

            try:
                def _fetch_detail(iid=iid):
                    return _sync_get(f"{PIXIV_API_BASE}/ajax/illust/{iid}?full=1").json()
                detail = await asyncio.get_event_loop().run_in_executor(None, _fetch_detail)
                xr = detail.get("xRestrict", 0)
                if xr and xr >= 1:
                    logger.info(f"跳过R18: {iid}")
                    continue

                title = detail.get("illustTitle", "untitled")
                works.append({
                    "id": iid,
                    "title": title,
                    "artist_name": artist.get("name", f"UID_{uid}"),
                    "artist_uid": uid
                })
            except Exception as e:
                logger.error(f"获取作品{iid}详情失败: {e}")

        artist["last_id"] = current_latest
        return works

    # ──────────────────── 发送 ────────────────────

    async def _send_work(self, work, is_manual_latest=False, event=None):
        whitelist = self.get_cfg("发送白名单", [])
        save_dir = self.get_cfg("存放路径", "")
        auto_clean = self.get_cfg("下载后清除", False)

        pixiv_url = f"{PIXIV_IMG_BASE}/{work['id']}.jpg"

        # 渲染模板文本
        template = self.data.get("custom_template", "") or DEFAULT_TEMPLATE
        text = template.replace("「作品名字」", work["title"])
        text = text.replace("「作品id」", str(work["id"]))
        if is_manual_latest:
            text += "\n（该画师暂无新作品，以上为目前最新一张）"

        # 下载图片（统一先下载到本地再发送，避免URL失效）
        local_path = None
        try:
            if save_dir:
                artist_dir = work["artist_name"].replace("/", "_").replace("\\", "_")
                save_path = Path(save_dir) / artist_dir
                save_path.mkdir(parents=True, exist_ok=True)
                safe_title = re.sub(r'[\\/:*?"<>|]', '_', work["title"])[:50] or "untitled"
                file_path = save_path / f"{work['id']}_{safe_title}.jpg"
            else:
                file_path = Path(f"/tmp/pixiv_tracker_{work['id']}.jpg")

            def _download():
                resp = requests.get(pixiv_url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
                if resp.status_code == 200:
                    with open(file_path, "wb") as f:
                        f.write(resp.content)
                    return True
                return False

            downloaded = await asyncio.get_event_loop().run_in_executor(None, _download)
            if downloaded:
                local_path = str(file_path)
                logger.info(f"下载完成: {file_path}")
            else:
                logger.warning(f"图片下载失败: {pixiv_url}")
        except Exception as e:
            logger.error(f"下载异常: {e}")

        if not local_path:
            logger.warning(f"作品 {work['id']} 无可用图片，跳过发送")
            return

        # 构建消息
        msg_chain = MessageChain(chain=[Image(file=local_path), Plain("\n" + text)])

        # 确定目标会话：手动检查直接用event.session，调度器用self._sessions或白名单
        if event:
            targets = [event.session]
        else:
            if whitelist:
                # 白名单支持完整session("平台:类型:ID")或纯群号，纯群号用已存session补全
                targets = []
                for wl in whitelist:
                    if ':' in wl:
                        targets.append(wl)
                    elif self._sessions:
                        tmpl = self._sessions[0]
                        targets.append(MessageSession(tmpl.platform_name, tmpl.message_type, wl))
                    else:
                        logger.warning(f"白名单项 {wl} 无法解析，跳过")
            else:
                targets = self._sessions
        if not targets:
            logger.warning("无目标会话可发送，跳过")
            return

        # 如果开启私聊回复且未手动检查（调度器模式），也发给管理员私聊
        private_reply = self.get_cfg("是否私聊回复", False)
        if private_reply and not event and self._admin_session:
            targets = list(targets) + [self._admin_session]
            logger.info(f"私聊回复已开启，也将发送到管理员私聊")

        for session_id in targets:
            try:
                await self.context.send_message(session_id, msg_chain)
                logger.info(f"已发送作品 {work['id']} 到 {session_id}")
            except Exception as e:
                logger.error(f"发送到 {session_id} 失败: {e}")

        # 自动清理（临时文件始终清理，持久文件按配置）
        if local_path:
            is_temp = local_path.startswith("/tmp/")
            if is_temp or auto_clean:
                try:
                    os.remove(local_path)
                    logger.info(f"已清理: {local_path}")
                except Exception as e:
                    logger.error(f"清理失败: {e}")

    def _build_admin_session(self, event):
        """从事件中构建管理员的私聊session"""
        try:
            sender_id = None
            try:
                sender_id = event.get_sender_id()
                if not sender_id and hasattr(event, 'message_obj') and event.message_obj:
                    sender_id = getattr(event.message_obj.sender, 'user_id', None)
            except Exception:
                if hasattr(event, 'message_obj') and event.message_obj:
                    sender_id = getattr(event.message_obj.sender, 'user_id', None)
            if not sender_id:
                return event.session
            return MessageSession(event.session.platform_name, "friend", str(sender_id))
        except Exception:
            return event.session
