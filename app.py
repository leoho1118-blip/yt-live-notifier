import asyncio
from contextlib import asynccontextmanager
from html import unescape
import json
import os
import re
from typing import Any
import xml.etree.ElementTree as ET

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
import httpx

CONFIG_PATH = "config.json"
FIREBASE_DB_URL = os.environ.get("FIREBASE_DB_URL", "").strip().rstrip("/")
FIREBASE_NODE = os.environ.get("FIREBASE_NODE", "yt_live_notifier").strip("/")

DEFAULT_GAS_RELAY_URL = (
    "https://script.google.com/macros/s/"
    "AKfycbzVnE2cohy5415O3lMhCpmSL7iogxzh6BrKg70CTHI8uws2ZO9ebjElIv7GtUDTQL-i/exec"
)
GAS_RELAY_URL = os.environ.get("GAS_RELAY_URL", DEFAULT_GAS_RELAY_URL).strip()
GAS_RELAY_SECRET = os.environ.get(
    "GAS_RELAY_SECRET", "change_this_to_your_secret_key"
).strip()

DEFAULT_CONFIG: dict[str, Any] = {
    "poll_interval": 30,
    "template": {
        "content": "@everyone **{channel}** 開台啦！",
        "embed_title": "",
        "embed_description": "平台：{platform}\n[前往直播間]({url})",
        "embed_color": 15158332,
        "show_thumbnail": True,
    },
    "channels": [
        {
            "name": "KE",
            "target_id": "UCO2kJ9Ac3wM4xqnsumiV__Q",
            "webhook_url": (
                "https://discord.com/api/webhooks/1579443989931757648/"
                "ZyYGZlLl-I2mCbqzvofq1YNVB94KLYDsJIBnPUS73_IHmVAhfutjzegVYD0_491T_bl3"
            ),
            "last_notified_id": "",
        }
    ],
}

config_lock = asyncio.Lock()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cookie": "CONSENT=YES+cb.20210328-17-p0.en+FX+999; SOCS=CAI",
}


def safe_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def merge_with_default(data: Any) -> dict[str, Any]:
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    if not isinstance(data, dict):
        return merged
    merged.update({k: v for k, v in data.items() if k in merged})
    if isinstance(data.get("template"), dict):
        merged["template"].update(data["template"])
    if isinstance(data.get("channels"), list):
        merged["channels"] = data["channels"]
    return merged


def read_local_config() -> dict[str, Any] | None:
    if not os.path.exists(CONFIG_PATH):
        return None
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return merge_with_default(json.load(f))


def write_local_config(data: dict[str, Any]) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def firebase_url() -> str:
    if not FIREBASE_DB_URL:
        return ""
    return f"{FIREBASE_DB_URL}/{FIREBASE_NODE}.json"


async def load_config() -> dict[str, Any]:
    url = firebase_url()
    if url:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url)
                if resp.status_code == 200 and resp.text and resp.text != "null":
                    cfg = merge_with_default(resp.json())
                    write_local_config(cfg)
                    return cfg
        except Exception as e:
            print(f"[Firebase 讀取失敗，改用本地設定] {e}")

    local_cfg = read_local_config()
    if local_cfg is not None:
        return local_cfg

    default_copy = json.loads(json.dumps(DEFAULT_CONFIG))
    write_local_config(default_copy)
    return default_copy


async def save_config(data: dict[str, Any]) -> None:
    normalized = merge_with_default(data)
    write_local_config(normalized)

    url = firebase_url()
    if url:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.put(url, json=normalized)
                if resp.status_code not in (200, 204):
                    print(f"[Firebase 寫入狀態異常] {resp.status_code}")
        except Exception as e:
            print(f"[Firebase 寫入失敗] {e}")


def render_template(text: str, ctx: dict[str, str]) -> str:
    result = text
    for key, val in ctx.items():
        result = result.replace(f"{{{key}}}", val or "")
    return result


def normalize_channel_base_url(raw_input: str) -> str:
    val = raw_input.strip()
    if not val:
        return ""
    if re.fullmatch(r"UC[\w-]{20,}", val):
        return f"https://www.youtube.com/channel/{val}"
    if val.startswith("http://") or val.startswith("https://"):
        return val.rstrip("/")
    if val.startswith("/"):
        return f"https://www.youtube.com{val.rstrip('/')}"
    handle = val.lstrip("@")
    return f"https://www.youtube.com/@{handle}"


def decode_escaped_str(raw: str) -> str:
    try:
        return json.loads(f'"{raw}"')
    except Exception:
        return unescape(raw)


async def resolve_channel_id(
    client: httpx.AsyncClient, raw_input: str
) -> str:
    val = raw_input.strip()
    if not val:
        return ""
    if re.fullmatch(r"UC[\w-]{20,}", val):
        return val

    base_url = normalize_channel_base_url(val)
    if not base_url:
        return ""

    resp = await client.get(base_url, headers=HEADERS)
    if resp.status_code != 200:
        return ""

    for pattern in [
        r'"channelId":"(UC[\w-]{20,})"',
        r'"externalId":"(UC[\w-]{20,})"',
        r'https://www\.youtube\.com/channel/(UC[\w-]{20,})',
    ]:
        m = re.search(pattern, resp.text)
        if m:
            return m.group(1)
    return ""


def page_matches_channel(html: str, expected_channel_id: str) -> bool:
    if not expected_channel_id:
        return True
    return (
        f'"channelId":"{expected_channel_id}"' in html
        or f'"externalId":"{expected_channel_id}"' in html
        or expected_channel_id in html
    )


def is_watch_live_html(html: str) -> bool:
    if '"isUpcoming":true' in html:
        return False
    if '"isLive":true' in html or '"isLiveNow":true' in html:
        return True
    if '"isLiveContent":true' in html and '"endTimestamp"' not in html:
        return True
    return False


def extract_strict_video_id(html: str, final_url: str) -> str:
    m_url = re.search(r"[?&]v=([\w-]{11})", final_url)
    if m_url:
        return m_url.group(1)

    for pattern in [
        r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=([\w-]{11})"',
        r'"videoDetails":\{"videoId":"([\w-]{11})"',
    ]:
        m = re.search(pattern, html)
        if m:
            return m.group(1)
    return ""


def find_live_id_near_watching(html: str) -> str:
    marker = "正在觀看"
    pos = 0
    while True:
        idx = html.find(marker, pos)
        if idx == -1:
            break

        start = max(0, idx - 12000)
        end = min(len(html), idx + 4000)
        chunk = html[start:end]

        is_upcoming = (
            '"upcomingEventData"' in chunk
            or "即將推出" in chunk
            or "首播時間" in chunk
        )
        if not is_upcoming:
            marker_in_chunk = idx - start
            candidates: list[tuple[int, str]] = []
            for pat in [
                r'"videoId"\s*:\s*"([\w-]{11})"',
                r"watch\?v=([\w-]{11})",
                r"\\/watch\\/?\?v=([\w-]{11})",
            ]:
                for m in re.finditer(pat, chunk):
                    candidates.append((m.start(), m.group(1)))

            before = [vid for p, vid in candidates if p < marker_in_chunk]
            if before:
                return before[-1]
            if candidates:
                return candidates[0][1]

        pos = idx + len(marker)
    return ""


def build_live_payload(video_id: str, channel_name: str) -> dict[str, str]:
    return {
        "live_id": video_id,
        "channel": channel_name,
        "title": "",
        "game": "YouTube Live",
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "platform": "YouTube",
        "thumbnail": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
    }


async def check_youtube_live_via_pages(
    client: httpx.AsyncClient, raw_channel_input: str, expected_channel_id: str
) -> dict[str, str] | None:
    base_url = normalize_channel_base_url(raw_channel_input)
    if not base_url:
        return None

    candidate_urls = [
        f"{base_url}/live",
        f"{base_url}/streams",
        base_url,
    ]

    for url in candidate_urls:
        resp = await client.get(url, headers=HEADERS)
        if resp.status_code != 200:
            continue

        html = resp.text
        if not page_matches_channel(html, expected_channel_id):
            continue

        author_match = re.search(r'"ownerChannelName":"((?:\\.|[^"\\])+)"', html)
        channel_name = (
            decode_escaped_str(author_match.group(1))
            if author_match
            else raw_channel_input.strip()
        )

        # 情況 A：已導向 watch 播放器頁面
        if is_watch_live_html(html):
            video_id = extract_strict_video_id(html, str(resp.url))
            if video_id:
                return build_live_payload(video_id, channel_name)

        # 情況 B：停留在頻道首頁或 /streams 分頁，從「正在觀看」卡片抓直播 ID
        card_vid = find_live_id_near_watching(html)
        if card_vid:
            return build_live_payload(card_vid, channel_name)

    return None


async def check_youtube_live_via_rss(
    client: httpx.AsyncClient, channel_id: str
) -> dict[str, str] | None:
    if not channel_id:
        return None

    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    resp = await client.get(rss_url, headers=HEADERS)
    if resp.status_code != 200:
        return None

    root = ET.fromstring(resp.text)
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
    }

    for entry in root.findall("atom:entry", ns)[:5]:
        vid_el = entry.find("yt:videoId", ns)
        author_el = entry.find("atom:author/atom:name", ns)
        if vid_el is None or not vid_el.text:
            continue

        video_id = vid_el.text.strip()
        watch_url = f"https://www.youtube.com/watch?v={video_id}"
        watch_resp = await client.get(watch_url, headers=HEADERS)
        if watch_resp.status_code != 200:
            continue

        html = watch_resp.text
        if page_matches_channel(html, channel_id) and is_watch_live_html(html):
            ch_name = (
                author_el.text
                if author_el is not None and author_el.text
                else channel_id
            )
            return build_live_payload(video_id, ch_name)

    return None


async def check_youtube_live(
    client: httpx.AsyncClient, raw_channel_input: str
) -> dict[str, str] | None:
    channel_id = await resolve_channel_id(client, raw_channel_input)
    live_info = await check_youtube_live_via_pages(
        client, raw_channel_input, channel_id
    )
    if live_info:
        return live_info
    return await check_youtube_live_via_rss(client, channel_id)


def parse_retry_after(resp: httpx.Response) -> float:
    retry_header = resp.headers.get("Retry-After")
    if retry_header:
        try:
            return max(1.0, min(30.0, float(retry_header)))
        except ValueError:
            pass
    try:
        data = resp.json()
        if isinstance(data, dict) and "retry_after" in data:
            return max(1.0, min(30.0, float(data["retry_after"])))
    except Exception:
        pass
    return 5.0


async def send_discord_webhook(
    webhook_url: str, tpl: dict[str, Any], ctx: dict[str, str]
) -> bool:
    clean_url = webhook_url.strip()
    if not clean_url:
        return False

    embed: dict[str, Any] = {
        "color": safe_int(tpl.get("embed_color", 15158332), 15158332),
    }
    raw_desc = render_template(tpl.get("embed_description", ""), ctx).strip()
    if raw_desc:
        embed["description"] = raw_desc

    if tpl.get("show_thumbnail", True) and ctx.get("thumbnail"):
        embed["thumbnail"] = {"url": ctx["thumbnail"]}

    payload: dict[str, Any] = {}
    raw_content = render_template(tpl.get("content", ""), ctx).strip()
    if raw_content:
        payload["content"] = raw_content
    if "description" in embed or "thumbnail" in embed:
        payload["embeds"] = [embed]

    if not payload:
        payload["content"] = f"**{ctx.get('channel') or '頻道'}** 開台啦！"

    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        if GAS_RELAY_URL:
            relay_body = {
                "secret": GAS_RELAY_SECRET,
                "webhook_url": clean_url,
                "payload": payload,
            }
            resp = await client.post(GAS_RELAY_URL, json=relay_body)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    if data.get("ok"):
                        return True
                    print(f"[GAS 轉發失敗] {data}")
                    return False
                except Exception as e:
                    print(f"[GAS 回應解析失敗] {e}: {resp.text}")
                    return False
            print(f"[GAS 轉發 HTTP 錯誤] {resp.status_code}: {resp.text}")
            return False

        for attempt in range(2):
            resp = await client.post(clean_url, json=payload)
            if resp.status_code in (200, 204):
                return True
            if resp.status_code == 429 and attempt == 0:
                wait_sec = parse_retry_after(resp)
                print(f"[Discord Webhook 429 限流] {wait_sec} 秒後重試...")
                await asyncio.sleep(wait_sec)
                continue
            print(f"[Discord Webhook 錯誤] HTTP {resp.status_code}: {resp.text}")
            return False
    return False


async def run_check_once(
    channels: list[dict[str, Any]], tpl: dict[str, Any]
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    changed = False
    logs: list[str] = []

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for ch in channels:
            target_id = ch.get("target_id", "").strip()
            webhook_url = ch.get("webhook_url", "").strip()
            name = ch.get("name") or target_id or "未命名頻道"
            if not target_id or not webhook_url:
                msg = f"[略過] {name}：缺少頻道 ID/網址或 Webhook URL"
                logs.append(msg)
                continue

            try:
                info = await check_youtube_live(client, target_id)
            except Exception as e:
                msg = f"[檢查失敗] {name}: {e}"
                print(msg)
                logs.append(msg)
                continue

            if not info:
                msg = f"[未開台] {name}"
                print(msg)
                logs.append(msg)
                continue

            if info["live_id"] != ch.get("last_notified_id"):
                ctx = {
                    "channel": ch.get("name") or info["channel"],
                    "title": "",
                    "game": info["game"],
                    "url": info["url"],
                    "platform": info["platform"],
                    "thumbnail": info["thumbnail"],
                }
                ok = await send_discord_webhook(webhook_url, tpl, ctx)
                if ok:
                    ch["last_notified_id"] = info["live_id"]
                    changed = True
                    msg = f"[已自動通知] {name} ({info['live_id']})"
                    print(msg)
                    logs.append(msg)
                else:
                    msg = f"[Webhook 發送失敗] {name}"
                    print(msg)
                    logs.append(msg)
            else:
                msg = f"[直播中，已通知過] {name} ({info['live_id']})"
                print(msg)
                logs.append(msg)

    return channels, changed, logs


async def poll_loop() -> None:
    while True:
        async with config_lock:
            cfg = await load_config()
            interval = max(15, safe_int(cfg.get("poll_interval", 30), 30))
            tpl = dict(cfg.get("template", {}))
            channels = list(cfg.get("channels", []))

        updated_channels, changed, _ = await run_check_once(channels, tpl)

        if changed:
            async with config_lock:
                latest = await load_config()
                latest["channels"] = updated_channels
                await save_config(latest)

        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(poll_loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)
templates = Jinja2Templates(directory="templates")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={},
    )


@app.get("/api/config")
async def get_config():
    async with config_lock:
        cfg = await load_config()
    return JSONResponse(cfg)


@app.post("/api/config")
async def update_config(request: Request):
    body = await request.json()
    async with config_lock:
        current = await load_config()
        current["poll_interval"] = max(
            15, safe_int(body.get("poll_interval", current["poll_interval"]), 30)
        )
        current["template"].update(body.get("template", {}))
        current["template"]["embed_color"] = safe_int(
            current["template"].get("embed_color", 15158332), 15158332
        )
        current["template"]["show_thumbnail"] = bool(
            current["template"].get("show_thumbnail", True)
        )
        if "channels" in body and isinstance(body["channels"], list):
            current["channels"] = body["channels"]
        await save_config(current)
    return JSONResponse({"ok": True})


@app.post("/api/check-now")
async def check_now():
    async with config_lock:
        cfg = await load_config()
        tpl = dict(cfg.get("template", {}))
        channels = list(cfg.get("channels", []))

    updated_channels, changed, logs = await run_check_once(channels, tpl)
    if changed:
        async with config_lock:
            latest = await load_config()
            latest["channels"] = updated_channels
            await save_config(latest)

    return JSONResponse({"ok": True, "changed": changed, "logs": logs})


@app.post("/api/test")
async def test_webhook(request: Request):
    body = await request.json()
    webhook_url = body.get("webhook_url", "").strip()
    tpl = body.get("template", {})
    sample_ctx = {
        "channel": body.get("channel_name") or "KE",
        "title": "",
        "game": "YouTube Live",
        "url": "https://www.youtube.com",
        "platform": "YouTube",
        "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
    }
    ok = await send_discord_webhook(webhook_url, tpl, sample_ctx)
    return JSONResponse({"ok": ok})


if __name__ == "__main__":
    import uvicorn

    port = safe_int(os.environ.get("PORT", "8000"), 8000)
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)