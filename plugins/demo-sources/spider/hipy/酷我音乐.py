#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""酷我音乐 · py 源（drpy-node spider 契约，单文件零额外依赖）

@header({
  searchable: 1,
  quickSearch: 0,
  filterable: 0,
  title: '酷我音乐',
  类型: '音乐',
  lang: 'hipy'
})

把原网页版（榜单 + 搜索 + 播放）改成壳内可直接加载的 py 源：
    首页 / 分类 → 酷我热歌榜 / 飙升榜 / 新歌榜 / 短视频热歌榜（30 首一页）
    搜索       → 酷我全站单曲
    详情       → 整页列表铺成选集（点哪首就从哪首开始，播完自动下一首）
    播放       → convert_url_with_sign 取 320k mp3 直链 + LRC 歌词 + 封面

安装：本文件放进 /sdcard/dsplayer/spider/hipy/ → 壳里扫描本地源即可。
上面的 @header 已声明「类型=音乐 + 可搜索」，扫描后自动带音乐播放器接管、
歌词与封面；若壳版本不识别文件头，手动把该源类型改成「音乐」即可。

接口均为酷我自家 Web/App 端点，只依赖 base.spider 的 fetch（requests）：
    wapi.kuwo.cn      榜单 musicList
    search.kuwo.cn    单曲搜索（r.s，返回单引号宽松 JSON）
    nmobi.kuwo.cn     convert_url_with_sign 取播放直链（anti.s 兜底）
    m.kuwo.cn         单曲信息 + 逐行歌词
"""

import json
import random
import re
import time

from base.spider import Spider as BaseSpider

try:  # 壳内预装了 json5（宽松 JSON）；没有就退回正则/引号替换
    import json5 as _json5
except ImportError:  # pragma: no cover - 仅环境差异
    _json5 = None

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

BANG_URLS = (
    "https://wapi.kuwo.cn/api/www/bang/bang/musicList",
    "http://wapi.kuwo.cn/api/www/bang/bang/musicList",
)
SEARCH_URLS = (
    "https://search.kuwo.cn/r.s",
    "http://search.kuwo.cn/r.s",
)
PLAY_URLS = (
    "https://nmobi.kuwo.cn/mobi.s",
    "http://nmobi.kuwo.cn/mobi.s",
)
# 取流兜底：anti.s 直接回纯文本直链
ANTI_URLS = (
    "https://antiserver.kuwo.cn/anti.s",
    "http://antiserver.kuwo.cn/anti.s",
)
# 歌词/单曲信息只走 https 单地址：该端点后端抖动需重试，多一个 http 兜底
# 会把「重试 × 候选地址」的请求数翻倍，容易顶穿播放入口超时
SONGINFO_URLS = ("https://m.kuwo.cn/newh5/singles/songinfoandlrc",)

PIC_PREFIX = "https://img1.kuwo.cn/star/albumcover/"

# 与原页面 BANGS 一一对应（bangId 是酷我榜单 ID）
BANGS = (
    ("16", "酷我热歌榜"),
    ("93", "酷我飙升榜"),
    ("17", "酷我新歌榜"),
    ("158", "酷我短视频热歌榜"),
)

PAGE_SIZE = 30
TIMEOUT = 5
SONGINFO_TRIES = 5
SONGINFO_BUDGET = 4.0
PLAY_CACHE_TTL = 600
LRC_CACHE_TTL = 3600
MAX_REMEMBERED = 300
# 队列上下文缓存：列表卡片把「整页列表 + 起始位置」编进 vod_id，
# 详情页据此把整页歌曲铺成选集（音乐播放器按选集连播）
LIST_CACHE_MAX = 8
QUEUE_SEP = "~"

UA_WEB = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
UA_APP = "Mozilla/5.0 (Linux; Android 10; Pixel 3) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"

HEADERS_WEB = {
    "User-Agent": UA_WEB,
    "Referer": "http://www.kuwo.cn/",
    "Accept": "application/json, text/plain, */*",
}
HEADERS_APP = {
    "User-Agent": UA_APP,
    "Referer": "https://www.kuwo.cn/",
    "Accept": "application/json, text/plain, */*",
}

# 播放直链出站头（壳会把 header 带给内核；收藏后离线重播也靠它）
HEADERS_PLAY = {
    "User-Agent": UA_APP,
    "Referer": "https://www.kuwo.cn/",
}


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------

def _loads(text):
    """宽松 JSON：标准 → json5 → 单引号替换；全失败返回 None。"""
    body = str(text or "").strip()
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        pass
    if _json5 is not None:
        try:
            return _json5.loads(body)
        except Exception:
            pass
    try:
        return json.loads(body.replace("'", '"'))
    except ValueError:
        return None


def _pick(mapping, *keys):
    """取首个非空字段（酷我各端点字段名大小写/别名不统一）。"""
    if not isinstance(mapping, dict):
        return ""
    for key in keys:
        value = mapping.get(key)
        if value is not None and str(value).strip():
            return value
    return ""


def _new_token():
    """酷我 m.kuwo.cn 单曲/歌词接口要求带 kw_token（任意 11 位即可）。"""
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    return "".join(random.choice(alphabet) for _ in range(11))


def _safe_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _duration_seconds(value):
    """搜索接口时长可能是秒数，也可能是 "03:35" / "1:02:03"。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0, int(value))
    text = str(value or "").strip()
    if not text:
        return 0
    if ":" in text:
        total = 0
        for part in text.split(":"):
            total = total * 60 + _safe_int(part)
        return max(0, total)
    return max(0, _safe_int(text))


def _duration_text(seconds):
    seconds = _safe_int(seconds)
    if seconds <= 0:
        return ""
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return "%d:%02d:%02d" % (hours, minutes, secs)
    return "%02d:%02d" % (minutes, secs)


def _normalize_pic(value):
    url = str(value or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http"):
        return url
    return PIC_PREFIX + url.lstrip("/")


def _clean_rid(value):
    """MUSIC_228908 / "228908" / 228908 → "228908"（接口 rid 形态不统一）。"""
    text = str(value or "").strip()
    if text.upper().startswith("MUSIC_"):
        text = text[6:]
    if text.isdigit():
        return text
    found = re.search(r"\d{3,}", text)
    return found.group(0) if found else ""


def _safe_label(value):
    """选集名会以 `名$地址` 形态拼进 vod_play_url，分隔符要转义掉。"""
    return str(value or "").replace("$", "＄").replace("#", "＃").strip()


def _page_number(pg):
    try:
        return max(1, int(pg))
    except (TypeError, ValueError):
        return 1


def _queue_id_bang(bang_id, page, index, rid):
    """榜单卡片的 vod_id：`b~榜单id~页~页内序号~rid`（末位 rid 供列表拉取失败时退化单曲）。"""
    return QUEUE_SEP.join(("b", str(bang_id), str(page), str(index), str(rid)))


def _queue_id_search(keyword, page, index, rid):
    """搜索卡片的 vod_id：`s~页~页内序号~rid~关键词`（关键词放最后，允许自带 ~）。"""
    return QUEUE_SEP.join(("s", str(page), str(index), str(rid), str(keyword)))


def _parse_queue_id(value):
    """解析列表卡片的队列上下文；普通 rid（历史/收藏里的旧 id）返回 {}。"""
    parts = str(value or "").strip().split(QUEUE_SEP, 4)
    if len(parts) != 5:
        return {}
    kind, first, second, third, rest = parts
    try:
        if kind == "b":
            page = _page_number(second)
            return {
                "kind": "b",
                "bang_id": first,
                "page": page,
                "index": max(0, int(third)),
                "rid": _clean_rid(rest),
                "key": QUEUE_SEP.join(("b", first, str(page))),
            }
        if kind == "s":
            page = _page_number(first)
            return {
                "kind": "s",
                "keyword": rest,
                "page": page,
                "index": max(0, int(second)),
                "rid": _clean_rid(third),
                "key": QUEUE_SEP.join(("s", str(page), rest)),
            }
    except ValueError:
        return {}
    return {}


def _lrc_text(lines):
    """lrclist [{time: "12.34", lineLyric: "..."}] → LRC 原文。"""
    out = []
    for line in lines or []:
        if not isinstance(line, dict):
            continue
        text = str(line.get("lineLyric") or "").strip()
        try:
            seconds = float(str(line.get("time") or "0").strip())
        except ValueError:
            seconds = 0.0
        minutes, sec = divmod(max(0.0, seconds), 60)
        out.append("[%02d:%05.2f]%s" % (int(minutes), sec, text))
    return "\n".join(out)


def _url_in(text):
    """取流响应可能是 {"data":{"url":..}}、纯文本直链或 HTML 片段。"""
    body = str(text or "").strip()
    if not body:
        return ""
    if body.startswith("http"):
        return body.split()[0].strip("\"'")
    data = _loads(body)
    if isinstance(data, dict):
        for key in ("url", "play_url"):
            value = data.get(key)
            if isinstance(value, str) and value.startswith("http"):
                return value
        block = data.get("data")
        if isinstance(block, dict):
            for key in ("url", "play_url"):
                value = block.get(key)
                if isinstance(value, str) and value.startswith("http"):
                    return value
        elif isinstance(block, str) and block.startswith("http"):
            return block
    found = re.search(r"https?://[^\s\"'<>]+", body)
    return found.group(0) if found else ""


# ---------------------------------------------------------------------------
# 爬虫
# ---------------------------------------------------------------------------

class Spider(BaseSpider):

    def init(self, extend=""):
        if isinstance(extend, dict):
            options = extend
        elif extend:
            parsed = _loads(extend)
            options = parsed if isinstance(parsed, dict) else {}
        else:
            options = {}
        self.options = options
        self._songs = {}
        self._lists = {}
        self._last_error = ""
        self._csrf = _new_token()
        self._log("init 完成，榜单 %d 个" % len(BANGS))

    def getName(self):
        return "酷我音乐"

    # -- 首页 / 分类 --------------------------------------------------------

    def homeContent(self, filter):
        del filter
        return {
            "class": [
                {"type_id": bang_id, "type_name": name}
                for bang_id, name in BANGS
            ]
        }

    def homeVideoContent(self):
        """首页默认铺热歌榜第一页（对齐原页面自动加载热歌榜）。"""
        bang_id, name = BANGS[0]
        songs, _total = self._robust(
            "首页热歌榜", lambda: self._bang_songs(bang_id, 1), ([], 0)
        )
        self._log("首页 %s -> %d 首" % (name, len(songs)))
        return {"list": self._bang_cards(bang_id, 1, songs)}

    def categoryContent(self, tid, pg, filter, extend):
        del filter, extend
        page = _page_number(pg)
        bang_id = str(tid or "").strip()
        if bang_id not in {item[0] for item in BANGS}:
            # 空/未知 tid（旧站点条目/手改配置）回落热歌榜，不留白屏
            bang_id = BANGS[0][0]
        songs, total = self._robust(
            "榜单 %s 第 %d 页" % (bang_id, page),
            lambda: self._bang_songs(bang_id, page),
            ([], 0),
        )
        result = self._page(self._bang_cards(bang_id, page, songs), page, total)
        self._log("榜单 %s 第 %d 页 -> %d 首 (total=%s pagecount=%s)"
                  % (bang_id, page, len(result["list"]), total, result["pagecount"]))
        return result

    # -- 搜索 ---------------------------------------------------------------

    def searchContent(self, key, quick, pg=1):
        del quick
        keyword = str(key or "").strip()
        page = _page_number(pg)
        if not keyword:
            return self._page([], page, 0)
        songs, total = self._robust(
            "搜索「%s」第 %d 页" % (keyword, page),
            lambda: self._search_songs(keyword, page),
            ([], 0),
        )
        result = self._page(self._search_cards(keyword, page, songs), page, total)
        self._log("搜索 kw=%s 第 %d 页 -> %d 首 (total=%s pagecount=%s)"
                  % (keyword, page, len(result["list"]), total, result["pagecount"]))
        return result

    # -- 详情 ---------------------------------------------------------------

    def detailContent(self, ids):
        raw = ids[0] if isinstance(ids, (list, tuple)) and ids else ids
        # 列表卡片的 vod_id 带「整页列表 + 起始位置」：详情铺成整页选集，
        # 起播即入队，音乐播放器播完自动下一首（连播）
        ctx = _parse_queue_id(raw)
        if ctx:
            songs = self._queue_songs(ctx)
            if len(songs) > 1:
                queued = self._queue_vod(raw, ctx, songs)
                if queued:
                    return {"list": [queued]}
        # 旧 id（历史/收藏里的裸 rid）或列表拉取失败/仅一首 → 单曲
        rid = (ctx.get("rid") if ctx else "") or _clean_rid(raw)
        if not rid:
            return {"list": [], "msg": "无效的歌曲 ID"}

        song = self._recall(rid)
        if not song:
            song = self._songinfo(rid)  # 内部已带重试，不再套 _robust 叠加请求
        if not song:
            return {"list": [], "msg": "读取歌曲信息失败，请稍后重试"}

        name = str(song.get("name") or "").strip() or ("酷我歌曲 " + rid)
        artist = str(song.get("artist") or "").strip()
        album = str(song.get("album") or "").strip()
        pic = str(song.get("pic") or "").strip()
        duration = _duration_text(song.get("duration"))

        item = {
            "vod_id": str(raw or rid),
            "vod_name": name,
            "vod_pic": pic,
            "vod_remarks": " · ".join([p for p in (artist, duration) if p]) or "单曲",
            "vod_content": self._content_of(song, "收录：单曲"),
            "vod_actor": artist,
            "vod_play_from": "酷我音乐",
            "vod_play_url": "%s$%s" % (_safe_label(name), rid),
        }
        self._log("详情 rid=%s name=%s artist=%s" % (rid, name[:20], artist[:20]))
        return {"list": [item]}

    # -- 播放 ---------------------------------------------------------------

    def playerContent(self, flag, id, vipFlags):
        del flag, vipFlags
        rid = _clean_rid(id)
        if not rid:
            return {"parse": 0, "msg": "无效的歌曲 ID"}

        try:
            url = self._play_url(rid)
        except Exception as error:
            self._note_error("取流 %s" % rid, error)
            return {"parse": 0, "msg": "获取播放地址失败（可能受版权或地区限制）"}
        if not url:
            return {"parse": 0, "msg": "该歌曲暂无可用播放地址（可能受版权限制）"}

        lrc = ""
        try:
            lrc = self._lyric(rid)
        except Exception as error:
            # 歌词缺失不影响听歌：静默降级
            self._note_error("歌词 %s" % rid, error)
        song = self._recall(rid) or self._songinfo(rid)

        result = {
            "parse": 0,
            "jx": 0,
            "url": url,
            "header": dict(HEADERS_PLAY),
            "format": "audio/mpeg",
        }
        if lrc:
            result["lrc"] = lrc
        pic = str(song.get("pic") or "").strip()
        if pic:
            result["pic"] = pic
        self._log("取流 rid=%s lrc=%d 行 pic=%s"
                  % (rid, lrc.count("\n") + 1 if lrc else 0, "有" if pic else "无"))
        return result

    # -- 内部：请求 ---------------------------------------------------------

    def _log(self, message):
        log = getattr(self, "log", None)
        if callable(log):
            try:
                log("[酷我音乐] " + str(message))
            except Exception:
                pass

    def _csrf_token(self):
        token = getattr(self, "_csrf", "")
        if not token:
            token = self._csrf = _new_token()
        return token

    def _note_error(self, stage, error):
        detail = str(error).strip() or type(error).__name__
        self._last_error = ("%s / %s: %s" % (stage, type(error).__name__, detail))[:240]
        self._log("错误 " + self._last_error)

    def _robust(self, stage, func, default):
        """网络逻辑失败重试一次；仍失败记错误并回默认值（首页/列表不崩）。"""
        try:
            return func()
        except Exception as error:
            self._note_error(stage, error)
        try:
            return func()
        except Exception as error:
            self._note_error(stage + "/重试", error)
        return default

    def _get_text(self, urls, params=None, headers=None):
        """按候选地址（https → http 兜底）逐个尝试，单地址只试一次。"""
        last_error = None
        request_headers = dict(headers or HEADERS_WEB)
        request_headers.setdefault("Cookie", "kw_token=" + self._csrf_token())
        for url in urls:
            try:
                response = self.fetch(
                    url,
                    params=params,
                    headers=request_headers,
                    timeout=TIMEOUT,
                    verify=False,
                )
                status = getattr(response, "status_code", 200)
                if status >= 400:
                    raise RuntimeError("HTTP %s" % status)
                text = response.text or ""
                if text.strip():
                    return text
                raise RuntimeError("空响应")
            except Exception as error:
                last_error = error
        if last_error is not None:
            raise last_error
        raise RuntimeError("请求失败")

    # -- 内部：榜单与搜索 ---------------------------------------------------

    def _bang_songs(self, bang_id, page):
        params = {
            "bangId": bang_id,
            "pn": page,
            "rn": PAGE_SIZE,
            "httpsStatus": 1,
        }
        text = self._get_text(BANG_URLS, params=params, headers=HEADERS_WEB)
        data = _loads(text)
        if not isinstance(data, dict):
            raise RuntimeError("榜单回应不是 JSON")
        block = data.get("data")
        if not isinstance(block, dict):
            raise RuntimeError("榜单回应缺少 data（code=%s）" % data.get("code"))
        items = block.get("musicList")
        if not isinstance(items, list):
            raise RuntimeError("榜单回应缺少 musicList")

        songs = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            rid = _clean_rid(_pick(entry, "rid", "musicrid", "MUSICRID"))
            if not rid:
                continue
            song = {
                "rid": rid,
                "name": str(_pick(entry, "name", "songname", "SONGNAME")).strip(),
                "artist": str(_pick(entry, "artist", "ARTIST")).strip(),
                "album": str(_pick(entry, "album", "ALBUM")).strip(),
                "pic": _normalize_pic(_pick(entry, "pic", "albumpic", "hts_PICPATH")),
                "duration": _duration_seconds(_pick(entry, "duration", "DURATION")),
            }
            self._remember(song)
            songs.append(song)
        return songs, _safe_int(_pick(block, "total", "num", "TOTAL"))

    def _search_songs(self, keyword, page):
        # 酷我搜索 pn 从 0 开始（原页面首屏也是 pn=0）
        params = {
            "client": "kt",
            "pn": max(0, page - 1),
            "rn": PAGE_SIZE,
            "all": keyword,
            "vipver": 1,
            "ft": "music",
            "encoding": "utf8",
            "rformat": "json",
            "mobi": 1,
        }
        text = self._get_text(SEARCH_URLS, params=params, headers=HEADERS_WEB)
        data = _loads(text)
        if not isinstance(data, dict):
            raise RuntimeError("搜索回应不是 JSON")
        items = data.get("abslist")
        if not isinstance(items, list):
            items = []

        songs = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            rid = _clean_rid(_pick(entry, "MUSICRID", "musicrid", "rid"))
            if not rid:
                continue
            song = {
                "rid": rid,
                "name": str(_pick(entry, "SONGNAME", "name")).strip(),
                "artist": str(_pick(entry, "ARTIST", "artist")).strip(),
                "album": str(_pick(entry, "ALBUM", "album")).strip(),
                "pic": _normalize_pic(
                    _pick(entry, "web_albumpic_short", "hts_PICPATH", "pic")
                ),
                "duration": _duration_seconds(_pick(entry, "DURATION", "duration")),
            }
            self._remember(song)
            songs.append(song)
        return songs, _safe_int(_pick(data, "TOTAL", "total"))

    # -- 内部：单曲信息 / 歌词 / 直链 ---------------------------------------

    def _songinfo(self, rid):
        """单曲元数据 + 歌词（同一端点，取到即缓存歌词省一次请求）。

        该端点后端多节点，同一请求会随机回「音乐查询失败」（实测成功率
        不到一半），故按次数 + 时间预算重试；歌词/封面属可选件，最终失败
        返回 {}，不拖累播放。
        """
        params = {"musicId": rid, "httpsStatus": 1}
        last_error = None
        attempt = 0
        deadline = time.monotonic() + SONGINFO_BUDGET
        while True:
            attempt += 1
            try:
                text = self._get_text(SONGINFO_URLS, params=params, headers=HEADERS_WEB)
            except Exception as error:
                last_error = error
                text = ""
            data = _loads(text)
            block = data.get("data") if isinstance(data, dict) else None
            if isinstance(block, dict):
                info = block.get("songinfo")
                info = info if isinstance(info, dict) else {}
                # 列表卡片的封面是 500px，songinfo 只给 240px：已有就用列表的
                known_pic = str((self._recall(rid) or {}).get("pic") or "")
                song = {
                    "rid": rid,
                    "name": str(_pick(info, "songName", "name")).strip(),
                    "artist": str(_pick(info, "artist", "artistName")).strip(),
                    "album": str(_pick(info, "album", "albumName")).strip(),
                    "pic": known_pic or _normalize_pic(_pick(info, "pic", "albumpic")),
                    "duration": _duration_seconds(_pick(info, "duration")),
                }
                lrc = _lrc_text(block.get("lrclist") or [])
                self.setCache("lrc:" + rid, lrc, expire=LRC_CACHE_TTL)
                if song["name"]:
                    self._remember(song)
                return song
            if attempt >= SONGINFO_TRIES or time.monotonic() >= deadline:
                break
            time.sleep(0.25 * attempt)
        if last_error is not None:
            self._note_error("单曲信息 %s" % rid, last_error)
        return {}

    def _lyric(self, rid):
        cached = self.getCache("lrc:" + rid)
        if isinstance(cached, str):
            return cached
        self._songinfo(rid)  # 内部会把 lrclist 转成 LRC 写入缓存
        cached = self.getCache("lrc:" + rid)
        return cached if isinstance(cached, str) else ""

    def _play_url(self, rid):
        cached = self.getCache("url:" + rid)
        if isinstance(cached, str) and cached.startswith("http"):
            return cached

        params = {
            "f": "web",
            "user": "0",
            "source": "kwplayer_ar_4.4.2.7_B_nuoweida_vh.apk",
            "type": "convert_url_with_sign",
            "rid": rid,
            "bitrate": "320",
            "format": "mp3",
            "httpsStatus": 1,
        }
        url = ""
        try:
            url = _url_in(self._get_text(PLAY_URLS, params=params, headers=HEADERS_APP))
        except Exception as error:
            self._note_error("convert_url %s" % rid, error)
        if not url:
            # 兜底：anti.s 直接回纯文本直链
            anti = {
                "type": "convert_url",
                "format": "mp3",
                "response": "url",
                "rid": "MUSIC_" + rid,
            }
            url = _url_in(self._get_text(ANTI_URLS, params=anti, headers=HEADERS_APP))
        if url:
            self.setCache("url:" + rid, url, expire=PLAY_CACHE_TTL)
        return url

    # -- 内部：卡片 / 分页 / 元数据记忆 -------------------------------------

    def _bang_cards(self, bang_id, page, songs):
        """榜单卡片：vod_id 带整页队列上下文，点任意一首即整页入队连播。"""
        self._remember_list(QUEUE_SEP.join(("b", str(bang_id), str(page))), songs)
        return [
            self._card(song, _queue_id_bang(bang_id, page, index, song.get("rid")))
            for index, song in enumerate(songs)
        ]

    def _search_cards(self, keyword, page, songs):
        self._remember_list(QUEUE_SEP.join(("s", str(page), str(keyword))), songs)
        return [
            self._card(song, _queue_id_search(keyword, page, index, song.get("rid")))
            for index, song in enumerate(songs)
        ]

    def _remember_list(self, key, songs):
        if not key or not songs:
            return
        self._lists.pop(key, None)  # 重新插入到末尾，LRU 顺序按最近使用
        self._lists[key] = list(songs)
        while len(self._lists) > LIST_CACHE_MAX:
            self._lists.pop(next(iter(self._lists)), None)

    def _queue_songs(self, ctx):
        """取队列上下文对应的整页歌曲：优先内存缓存，缺失则重拉该页。"""
        key = str(ctx.get("key") or "")
        cached = self._lists.get(key)
        if cached:
            return list(cached)
        try:
            if ctx.get("kind") == "b":
                songs, _total = self._bang_songs(
                    ctx.get("bang_id", ""), _page_number(ctx.get("page")))
            else:
                songs, _total = self._search_songs(
                    str(ctx.get("keyword") or ""), _page_number(ctx.get("page")))
        except Exception as error:
            self._note_error("连播列表 %s" % key, error)
            return []
        if songs:
            self._remember_list(key, songs)
        return songs

    def _queue_vod(self, raw_id, ctx, songs):
        """整页列表 → 单线路选集，并把被点的那首旋到首位（起播就从这首开始）。"""
        index = max(0, min(_safe_int(ctx.get("index")), len(songs) - 1))
        ordered = songs[index:] + songs[:index]
        episodes = []
        for song in ordered:
            rid = str(song.get("rid") or "").strip()
            if not rid:
                continue
            label = str(song.get("name") or "").strip() or ("酷我歌曲 " + rid)
            episodes.append("%s$%s" % (_safe_label(label), rid))
        if not episodes:
            return {}

        start = ordered[0]
        name = str(start.get("name") or "").strip() or "酷我音乐"
        list_name = ("榜单「%s」" % dict(BANGS).get(str(ctx.get("bang_id")), ctx.get("bang_id"))
                     if ctx.get("kind") == "b"
                     else "搜索「%s」" % ctx.get("keyword"))
        self._log("连播 %s 第%d首起 -> %d 首" % (list_name, index + 1, len(episodes)))
        return {
            "vod_id": str(raw_id),
            "vod_name": name,
            "vod_pic": str(start.get("pic") or ""),
            "vod_remarks": "连播 %d 首 · 从第 %d 首开始" % (len(episodes), index + 1),
            "vod_content": self._content_of(
                start, "播放列表：%s 共 %d 首，播完自动下一首" % (list_name, len(episodes))),
            "vod_actor": str(start.get("artist") or ""),
            "vod_play_from": "酷我音乐",
            "vod_play_url": "#".join(episodes),
        }

    @staticmethod
    def _content_of(song, extra=""):
        lines = []
        artist = str(song.get("artist") or "").strip()
        album = str(song.get("album") or "").strip()
        duration = _duration_text(song.get("duration"))
        if artist:
            lines.append("歌手：" + artist)
        if album:
            lines.append("专辑：" + album)
        if duration:
            lines.append("时长：" + duration)
        if extra:
            lines.append(str(extra))
        lines.append("来源：酷我音乐")
        return "\n".join(lines)

    def _remember(self, song):
        """列表/详情见到的元数据留内存：详情与播放就不必再请求一次。"""
        rid = str(song.get("rid") or "")
        if not rid:
            return
        if len(self._songs) >= MAX_REMEMBERED:
            for oldest in list(self._songs)[:50]:
                self._songs.pop(oldest, None)
        merged = dict(self._songs.get(rid) or {})
        for key, value in song.items():
            if value not in (None, "", 0):
                merged[key] = value
        self._songs[rid] = merged

    def _recall(self, rid):
        cached = self._songs.get(str(rid))
        return dict(cached) if cached else {}

    @staticmethod
    def _card(song, vod_id=""):
        remarks = " · ".join(
            part for part in (
                str(song.get("artist") or "").strip(),
                _duration_text(song.get("duration")),
            ) if part
        )
        return {
            "vod_id": str(vod_id or song.get("rid", "")),
            "vod_name": str(song.get("name") or "").strip() or ("酷我歌曲 " + str(song.get("rid") or "")),
            "vod_pic": str(song.get("pic") or ""),
            "vod_remarks": remarks,
            "vod_actor": str(song.get("artist") or ""),
        }

    @staticmethod
    def _page(items, page, total=0):
        total = max(0, _safe_int(total))
        if total:
            pagecount = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        elif len(items) >= PAGE_SIZE:
            pagecount = page + 1
        else:
            pagecount = page
        if not items and page > 1:
            pagecount = page
        if total == 0:
            total = (page - 1) * PAGE_SIZE + len(items) if items else 0
        return {
            "list": items,
            "page": page,
            "pagecount": max(1, pagecount),
            "limit": PAGE_SIZE,
            "total": total,
        }
