"""Real-time comic/manga advisor, dynamic scene generator, and 4-panel educational comic strip engine.

Features:
1. `generate_comic_avatar(style_prompt, exclude_url)`: generates/swaps 16:9 comic advisor + detects gender (`female`/`male`).
2. `generate_comic_scene(scene_prompt, gender, style_hint)`: generates a dynamic 16:9 comic scene per dialogue turn
   (varying pose, props such as holding a glowing tablet showing stock charts, and background location).
3. `generate_comic_strip_panels(panels, gender)`: generates 4 distinct comic panels in parallel for the
   interactive FinTech Educational Comic Strip based on user trades + chat logs.
"""
from __future__ import annotations

import logging
import os
import secrets
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

log = logging.getLogger("sim-trading")

ROOT = Path(__file__).resolve().parent.parent
ADVISOR_DIR = ROOT / "static" / "images" / "advisor"

# Built-in 16:9 female comic/manga presets (instant fallback only when live API unavailable)
COMIC_PRESETS = [
    {
        "id": "comic_default",
        "url": "/static/images/advisor/comic_default.jpg",
        "label": "新海誠風・維港女顧問",
        "gender": "female",
        "keywords": ("女", "默認", "預設", "日系", "清新", "溫柔", "evelyn", "anime"),
    },
    {
        "id": "comic_hk",
        "url": "/static/images/advisor/comic_hk.jpg",
        "label": "活力港漫・馬尾女導師",
        "gender": "female",
        "keywords": ("港漫", "熱血", "馬尾", "少年", "活力", "漫畫", "comic", "manhua"),
    },
]

# In-memory LRU cache of generated images: token -> (bytes, content_type, style_label)
_AVATAR_CACHE: OrderedDict[str, tuple[bytes, str, str]] = OrderedDict()
_MAX_CACHE = 48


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


def detect_gender(text: str, default: str = "female") -> str:
    """Always generate female advisor characters."""
    return "female"


def _pick_preset(style_prompt: str, exclude_url: str = "", gender_hint: str = "") -> dict[str, Any]:
    low = (style_prompt or "").lower()
    if any(k in low for k in ("寫實", "写实", "真人", "照片", "realistic")):
        return {"id": "realistic", "url": "/static/images/advisor/idle.jpg", "label": "寫實風格・維港專櫃", "gender": "female"}
    for preset in COMIC_PRESETS:
        if any(k in low for k in preset["keywords"]):
            if preset["url"] != exclude_url:
                return preset
    pool = COMIC_PRESETS
    if gender_hint in ("male", "female"):
        gender_pool = [p for p in COMIC_PRESETS if p["gender"] == gender_hint]
        if gender_pool:
            pool = gender_pool
    candidates = [p for p in pool if p["url"] != exclude_url] or pool
    return candidates[secrets.randbelow(len(candidates))]


def _build_comic_prompt(style_prompt: str, gender: str = "female") -> str:
    base = (style_prompt or "").strip()
    char_desc = "young energetic Hong Kong female financial expert mentor in smart tailored navy blazer and white blouse"
    if not base:
        base = f"{char_desc}, smiling warmly across a sunlit Hong Kong desk overlooking Victoria Harbour and radiant clouds"
    else:
        base = f"{char_desc}, {base}"
    return (
        f"Makoto Shinkai anime film art style, Your Name and Suzume aesthetic, breathtaking luminous clouds and golden-hour sunlight, "
        f"warm volumetric sunbeams streaming through floor-to-ceiling windows, intricate painted anime background, subtle cinematic lens flare, "
        f"16:9 widescreen anime frame, {base}, expressive anime eyes, vibrant emotional atmosphere, no text, no watermark"
    )


def _build_shinkai_classroom_prompt(scene_prompt: str, gender: str = "female") -> str:
    mentor_desc = "warm energetic young female financial expert mentor in smart navy blazer"
    return (
        f"Makoto Shinkai anime film art style, Your Name and Weathering With You aesthetic, "
        f"sunlit Hong Kong university classroom with towering golden-hour clouds outside large windows, "
        f"warm volumetric sunbeams, floating dust motes, intricate painted anime classroom interior, "
        f"{mentor_desc} teaching a university student in casual campus attire, {scene_prompt}, "
        f"16:9 widescreen cinematic anime frame, vivid colors, gentle lens flare, no text, no speech bubbles, no watermark"
    )


def _try_live_image_gen(prompt: str, seed: int, width: int = 896, height: int = 512, timeout: int = 15) -> tuple[bytes, str] | None:
    """Real-time ~3s Makoto Shinkai comic generation via SiliconFlow Tongyi-MAI/Z-Image-Turbo."""
    if os.environ.get("DISABLE_LIVE_IMAGE_GEN", "0") == "1":
        return None
    sf_key = (os.environ.get("SILICONFLOW_API_KEY") or "").strip()
    if sf_key:
        base_url = (os.environ.get("SILICONFLOW_BASE_URL") or "https://api.siliconflow.cn").strip().rstrip("/")
        model = (os.environ.get("SILICONFLOW_IMAGE_MODEL") or "Tongyi-MAI/Z-Image-Turbo").strip()
        if model == "black-forest-labs/FLUX.1-schnell":
            model = "Tongyi-MAI/Z-Image-Turbo"
        try:
            r = requests.post(
                f"{base_url}/v1/images/generations",
                headers={"Authorization": f"Bearer {sf_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "prompt": prompt,
                    "image_size": f"{width}x{height}",
                    "num_inference_steps": 4,
                    "seed": seed,
                },
                timeout=timeout,
            )
            if r.status_code == 200:
                img_url = ((r.json().get("images") or [{}])[0]).get("url")
                if img_url:
                    img_r = requests.get(img_url, timeout=10)
                    if img_r.status_code == 200 and len(img_r.content) > 5000:
                        return img_r.content, img_r.headers.get("content-type", "image/jpeg").split(";")[0]
            else:
                log.warning("SiliconFlow image HTTP %s: %s", r.status_code, (r.text or "")[:200])
        except Exception as exc:
            log.warning("SiliconFlow image gen failed: %s", exc)
    return None


def generate_comic_avatar(style_prompt: str = "", exclude_url: str = "") -> dict[str, Any]:
    """Generate a real-time 16:9 female Makoto Shinkai comic advisor image."""
    seed = secrets.randbelow(999_999) + 1
    gender = "female"
    full_prompt = _build_comic_prompt(style_prompt, gender=gender)
    live = _try_live_image_gen(full_prompt, seed)
    if live:
        img_bytes, ctype = live
        token = f"c{secrets.token_hex(8)}"
        label = (style_prompt or "新海誠風・維港女顧問").strip()[:28]
        _cache_put(token, img_bytes, ctype, label)
        return {
            "ok": True,
            "avatar_url": f"/api/ai/avatar-image/{token}",
            "source": "live-ai",
            "style_label": f"即時漫畫・{label}",
            "gender": "female",
            "seed": seed,
        }

    preset = _pick_preset(style_prompt, exclude_url=exclude_url, gender_hint="female")
    return {
        "ok": True,
        "avatar_url": preset["url"],
        "source": "preset-comic",
        "style_label": preset["label"],
        "gender": "female",
        "seed": seed,
    }


def generate_comic_scene(scene_prompt: str, gender: str = "female", exclude_url: str = "") -> dict[str, Any]:
    """Generate a dynamic story-driven comic scene matching the current conversation plot/action/location."""
    seed = secrets.randbelow(999_999) + 1
    clean_scene = (scene_prompt or "").strip()
    if not clean_scene:
        clean_scene = "leaning forward enthusiastically at a Hong Kong trading desk holding a glowing financial tablet"
    full_prompt = _build_comic_prompt(clean_scene, gender=gender)
    live = _try_live_image_gen(full_prompt, seed, width=1024, height=576, timeout=12)
    if live:
        img_bytes, ctype = live
        token = f"s{secrets.token_hex(8)}"
        _cache_put(token, img_bytes, ctype, "動態劇情漫畫")
        return {
            "ok": True,
            "image_url": f"/api/ai/avatar-image/{token}",
            "source": "live-ai",
            "gender": gender,
            "scene_prompt": clean_scene,
        }
    preset = _pick_preset(clean_scene, exclude_url=exclude_url, gender_hint=gender)
    return {
        "ok": True,
        "image_url": preset["url"],
        "source": "preset-comic",
        "gender": preset["gender"],
        "scene_prompt": clean_scene,
    }


def generate_comic_beats(beats: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Generate 2-3 sequential female Makoto Shinkai comic cutscene frames in parallel (~3-4s total)."""
    sliced = beats[:3]
    if not sliced:
        return []

    def _gen_beat(idx: int, item: dict[str, str]) -> dict[str, Any]:
        scene = str(item.get("scene_prompt") or "").strip()
        if not scene:
            fallbacks = [
                "tilting head thoughtfully looking at a glowing tablet in a sunlit Hong Kong financial lounge",
                "holding a glowing tablet toward viewer with a warm confident smile overlooking Victoria Harbour",
                "leaning forward enthusiastically with bright eyes beside golden-hour clouds outside large windows",
            ]
            scene = fallbacks[idx % len(fallbacks)]
        res = generate_comic_scene(scene, gender="female")
        return {
            "index": idx + 1,
            "text": str(item.get("text") or "").strip(),
            "image_url": res["image_url"],
            "source": res["source"],
            "scene_prompt": scene,
        }

    with ThreadPoolExecutor(max_workers=len(sliced)) as pool:
        futs = [pool.submit(_gen_beat, i, b) for i, b in enumerate(sliced)]
        return [f.result() for f in futs]


def generate_comic_strip_images(panels: list[dict[str, Any]], gender: str = "female") -> list[dict[str, Any]]:
    """Generate 4 Makoto Shinkai university-classroom comic panel illustrations in parallel."""
    def _gen_one(idx: int, panel: dict[str, Any]) -> dict[str, Any]:
        visual = str(panel.get("visual_prompt") or panel.get("caption") or "teaching stock portfolio strategy at classroom podium")
        seed = secrets.randbelow(999_999) + 1
        full_prompt = _build_shinkai_classroom_prompt(visual, gender=gender)
        live = _try_live_image_gen(full_prompt, seed, width=1024, height=576, timeout=14)
        if live:
            img_bytes, ctype = live
            token = f"k{secrets.token_hex(8)}"
            _cache_put(token, img_bytes, ctype, f"新海誠課堂漫畫第{idx + 1}格")
            img_url = f"/api/ai/avatar-image/{token}"
            src = "live-ai"
        else:
            preset = _pick_preset(visual, gender_hint=gender)
            img_url = preset["url"]
            src = "preset-comic"
        return {
            "panel": idx + 1,
            "title": str(panel.get("title") or f"第 {idx + 1} 格"),
            "caption": str(panel.get("caption") or ""),
            "dialogue": str(panel.get("dialogue") or ""),
            "image_url": img_url,
            "source": src,
        }

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_gen_one, i, p) for i, p in enumerate(panels[:4])]
        return [f.result() for f in futs]
