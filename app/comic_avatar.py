"""Real-time comic/manga advisor image generator & preset fallback for sim-trading.

Generates 16:9 anime/manga visual-novel CG illustrations on demand:
- Registration page calls `generate_comic_avatar(...)` in real time when opening AI interactive mode.
- Users can ask Evelyn ("幫我換一張圖" / "換個賽博朋克漫畫風" / "換個男顧問") via the
  `change_advisor_avatar` AI / MCP tool, or click the "🎨 換圖" button.
- Primary live generator: Pollinations.ai (no API key needed) or optional SiliconFlow/OpenAI Images API.
- Instant fallback: curated 16:9 local anime/manhua VIP counter illustrations in `static/images/advisor/`
  so the UI never breaks or stalls if free upstream image APIs are slow or rate-limited.
"""
from __future__ import annotations

import logging
import os
import secrets
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

log = logging.getLogger("sim-trading")

ROOT = Path(__file__).resolve().parent.parent
ADVISOR_DIR = ROOT / "static" / "images" / "advisor"

# Built-in 16:9 comic/manga presets (instant fallback + style cycling)
COMIC_PRESETS = [
    {
        "id": "comic_default",
        "url": "/static/images/advisor/comic_default.jpg",
        "label": "日系視覺小說・維港女顧問",
        "keywords": ("女", "默認", "預設", "日系", "清新", "溫柔", "evelyn", "anime"),
    },
    {
        "id": "comic_hk",
        "url": "/static/images/advisor/comic_hk.jpg",
        "label": "活力港漫・馬尾理財導師",
        "keywords": ("港漫", "熱血", "馬尾", "少年", "活力", "漫畫", "comic", "manhua"),
    },
    {
        "id": "comic_male",
        "url": "/static/images/advisor/comic_male.jpg",
        "label": "日系動漫・陽光男顧問",
        "keywords": ("男", "帥哥", "小哥哥", "男生", "西裝男", "male", "boy", "guy"),
    },
]

# In-memory LRU cache of generated images: token -> (bytes, content_type, style_label)
_AVATAR_CACHE: OrderedDict[str, tuple[bytes, str, str]] = OrderedDict()
_MAX_CACHE = 24


def _cache_put(token: str, data: bytes, ctype: str, label: str) -> None:
    _AVATAR_CACHE[token] = (data, ctype, label)
    _AVATAR_CACHE.move_to_end(token)
    while len(_AVATAR_CACHE) > _MAX_CACHE:
        _AVATAR_CACHE.popitem(last=False)


def get_cached_avatar(token: str) -> tuple[bytes, str] | None:
    item = _AVATAR_CACHE.get(token)
    if not item:
        return None
    _AVATAR_CACHE.move_to_end(token)
    return item[0], item[1]


def _pick_preset(style_prompt: str, exclude_url: str = "") -> dict[str, Any]:
    low = (style_prompt or "").lower()
    if any(k in low for k in ("寫實", "写实", "真人", "照片", "realistic")):
        return {"id": "realistic", "url": "/static/images/advisor/idle.jpg", "label": "寫實風格・維港專櫃"}
    for preset in COMIC_PRESETS:
        if any(k in low for k in preset["keywords"]):
            if preset["url"] != exclude_url:
                return preset
    candidates = [p for p in COMIC_PRESETS if p["url"] != exclude_url] or COMIC_PRESETS
    return candidates[secrets.randbelow(len(candidates))]


def _build_comic_prompt(style_prompt: str) -> str:
    base = (style_prompt or "").strip()
    if not base:
        base = "young energetic Hong Kong female financial advisor in navy blazer smiling warmly at VIP desk with Victoria Harbour skyline"
    return (
        f"Japanese anime manga webtoon visual novel CG illustration, vibrant cel-shaded comic art style, "
        f"clean ink lineart, 16:9 widescreen first-person perspective across a modern Hong Kong VIP banking desk, "
        f"{base}, expressive anime eyes, warm cinematic lighting, no text, no speech bubbles, no watermark"
    )


def _try_live_image_gen(prompt: str, seed: int) -> tuple[bytes, str] | None:
    """Attempt real-time comic image generation via SiliconFlow (if key set) or Pollinations.ai."""
    # 1. Optional SiliconFlow FLUX/Kolors API if user sets SILICONFLOW_API_KEY
    sf_key = (os.environ.get("SILICONFLOW_API_KEY") or "").strip()
    if sf_key:
        try:
            r = requests.post(
                "https://api.siliconflow.cn/v1/images/generations",
                headers={"Authorization": f"Bearer {sf_key}", "Content-Type": "application/json"},
                json={
                    "model": os.environ.get("SILICONFLOW_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell"),
                    "prompt": prompt,
                    "image_size": "1024x576",
                },
                timeout=15,
            )
            if r.status_code == 200:
                img_url = ((r.json().get("images") or [{}])[0]).get("url")
                if img_url:
                    img_r = requests.get(img_url, timeout=10)
                    if img_r.status_code == 200 and len(img_r.content) > 5000:
                        return img_r.content, img_r.headers.get("content-type", "image/jpeg").split(";")[0]
        except Exception as exc:
            log.warning("SiliconFlow image gen failed: %s", exc)

    # 2. Free Pollinations.ai real-time comic image generator (turbo/flux, fast timeout)
    if os.environ.get("DISABLE_LIVE_IMAGE_GEN", "0") == "1":
        return None
    model = (os.environ.get("POLLINATIONS_MODEL") or "turbo").strip()
    encoded = quote(prompt[:420], safe="")
    url = f"https://image.pollinations.ai/prompt/{encoded}?width=1024&height=576&model={model}&nologo=true&seed={seed}"
    try:
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
        if resp.status_code == 200 and ctype.startswith("image/") and len(resp.content) > 8000:
            return resp.content, ctype
    except Exception as exc:
        log.info("Live Pollinations image gen skipped/timed out: %s", exc)
    return None


def generate_comic_avatar(style_prompt: str = "", exclude_url: str = "") -> dict[str, Any]:
    """Generate a real-time 16:9 comic advisor image (with instant curated manga preset fallback)."""
    seed = secrets.randbelow(999_999) + 1
    full_prompt = _build_comic_prompt(style_prompt)
    live = _try_live_image_gen(full_prompt, seed)
    if live:
        img_bytes, ctype = live
        token = f"c{secrets.token_hex(8)}"
        label = (style_prompt or "即時生成漫畫風格").strip()[:28]
        _cache_put(token, img_bytes, ctype, label)
        return {
            "ok": True,
            "avatar_url": f"/api/ai/avatar-image/{token}",
            "source": "live-ai",
            "style_label": f"即時漫畫生成・{label}",
            "seed": seed,
        }

    preset = _pick_preset(style_prompt, exclude_url=exclude_url)
    return {
        "ok": True,
        "avatar_url": preset["url"],
        "source": "preset-comic",
        "style_label": preset["label"],
        "seed": seed,
    }
