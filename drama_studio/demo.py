"""端到端可运行反转带货 Demo 工程生成器（用于开箱体验与真实 FFmpeg 渲染回归测试）。"""

from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from drama_studio.models import AssetItem, RenderSettings, Shot, StoryboardProject
from drama_studio.sfx_gen import SAMPLE_RATE, ensure_builtin_audio_library
from drama_studio.storage import (
    attach_candidate_clip,
    attach_shot_audio,
    attach_shot_image,
    ensure_project_dirs,
    load_project,
    project_dir,
    save_project,
)


def _make_card_image(path: Path, bg: tuple[int, int, int], accent: tuple[int, int, int], title: str, subtitle: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = 720, 1280
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    # 渐变感色块
    for y in range(0, h, 8):
        alpha = y / h
        r = int(bg[0] * (1 - alpha * 0.45) + accent[0] * (alpha * 0.45))
        g = int(bg[1] * (1 - alpha * 0.45) + accent[1] * (alpha * 0.45))
        b = int(bg[2] * (1 - alpha * 0.45) + accent[2] * (alpha * 0.45))
        draw.rectangle([0, y, w, y + 8], fill=(r, g, b))
    draw.rounded_rectangle([54, 180, w - 54, h - 220], radius=32, outline=accent, width=6)
    draw.text((96, 260), title, fill=(255, 255, 255))
    draw.text((96, 320), subtitle, fill=(230, 235, 245))
    img.save(path, quality=92)


def _make_demo_clip(path: Path, color_hex: str, width: int, height: int, duration: float, fps: int) -> None:
    """用 FFmpeg 快速合成带柔和动态渐变与光影变化的测试片段，模拟不同模型尺寸/帧率差异。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color_hex}:s={width}x{height}:d={duration:.2f}:r={fps}",
        "-vf",
        "hue=H=25*sin(2*PI*t/3):s=1.15,drawbox=x='mod(t*180,iw)':y=ih*0.35:w=180:h=180:color=white@0.12:t=fill",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def _make_demo_voice_wav(path: Path, duration: float, base_freq: float) -> None:
    """合成带自然语音包络起伏的测试人声占位音频（确保验证人声闪避 BGM 生效）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.linspace(0, duration, int(SAMPLE_RATE * duration), endpoint=False)
    # 模拟说话音节起伏包络
    syllable_env = 0.5 + 0.5 * np.sin(2 * np.pi * 4.2 * t)
    fade = np.minimum(1.0, np.minimum(t / 0.05, (duration - t) / 0.05))
    sig = (
        0.38 * np.sin(2 * np.pi * base_freq * t)
        + 0.18 * np.sin(2 * np.pi * (base_freq * 2.0) * t)
        + 0.08 * np.sin(2 * np.pi * (base_freq * 3.0) * t)
    ) * syllable_env * np.clip(fade, 0.0, 1.0)
    pcm = (np.clip(sig, -0.9, 0.9) * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(np.column_stack((pcm, pcm)).ravel().tobytes())


def create_demo_project(project_id: str = "demo_coffee_twist", overwrite: bool = True) -> StoryboardProject:
    """创建一个完整的 4 镜反转带货短剧 Demo，含资产图、首帧图、多尺寸模拟视频片段与配音。"""
    ensure_builtin_audio_library()
    root = project_dir(project_id)
    if overwrite and root.exists():
        shutil.rmtree(root)
    ensure_project_dirs(project_id)

    # 1. 创建基础资产图
    char_img = root / "assets" / "hero_worker.png"
    prod_img = root / "assets" / "prod_coldbrew.png"
    _make_card_image(char_img, (24, 30, 52), (245, 165, 36), "ASSET: HERO", "28yo exhausted office guy, dark hoodie")
    _make_card_image(prod_img, (28, 42, 34), (72, 210, 140), "ASSET: PRODUCT", "0-Sugar Coconut Cold Brew Bottle")

    project = StoryboardProject(
        project_id=project_id,
        title="示例：老板让我3天清空库存，我反手把咖啡卖爆了（反转梗）",
        mode="original",
        aspect_ratio="9:16",
        fps=30,
        product_brief="产品：0糖冷萃生椰咖啡（便携瓶）；人群：熬夜打工人/轻创业副业人群；卖点：3秒冷水冲泡、成本不到2块、复购率高。",
        hook_strategy="前3秒职场被裁反差钩子 + 第2镜玩梗反杀 + 第3镜神反转切入产品 + 第4镜轻创业丝滑CTA",
        compliance_notes="已规避“最/第一/包赚/稳赚”等违禁词，改用真实场景与体验表达。",
        assets=[
            AssetItem(
                id="char_lin",
                name="主角小林（社畜逆袭）",
                asset_type="character",
                description="26岁东亚青年，黑框眼镜，微乱短发，深灰卫衣，表情反差感极强",
                prompt_tags="26yo East Asian young man, black-rimmed glasses, messy short black hair, dark grey hoodie, cinematic lighting",
                image_path="assets/hero_worker.png",
            ),
            AssetItem(
                id="prod_coffee",
                name="零糖生椰冷萃小瓶（核心货品）",
                asset_type="product",
                description="磨砂琥珀色迷你冷萃咖啡瓶，清爽绿白极简标签，带水珠质感",
                prompt_tags="frosted amber mini cold brew coffee bottle, minimalist green-white label, fresh condensation droplets, studio macro lighting",
                image_path="assets/prod_coldbrew.png",
            ),
        ],
        render_settings=RenderSettings(
            top_banner_enabled=True,
            top_banner_text="老板让我3天清空库存，结果我反手…",
            subtitle_enabled=True,
            bgm_path="builtin_upbeat_loop.wav",
            bgm_volume=0.22,
            bgm_ducking=True,
            sfx_volume=0.80,
            default_transition="cut",
            tts_provider="none",
        ),
        shots=[
            Shot(
                shot_id="S01",
                order=1,
                beat="hook",
                shot_type="ai_clip",
                duration_sec=2.6,
                camera_scale="特写",
                camera_movement="快速急推镜",
                visual_description="深夜办公室荧光灯闪烁，老板拍桌怒吼，小林一脸生无可恋却眼神闪过一丝狡黠",
                dialogue="老板放话：【三天卖不空】这批货，直接让我卷铺盖走人！",
                speaker="小林",
                emotion="震惊",
                asset_refs=["char_lin"],
                first_frame_prompt="9:16 vertical cinematic still, late night dim office, 26yo East Asian man in black-rimmed glasses and dark grey hoodie looking shocked in foreground, angry blurred boss slamming desk behind, dramatic cool-warm contrast lighting, 8k film grain",
                i2v_prompt="镜头从面部中景极速推近到眼神特写，背景老板手掌重重拍在桌上纸张飞起，主角先震惊瞪眼随后嘴角微微上扬，电影级浅景深，自然呼吸感。",
                t2v_prompt="深夜办公室，穿深灰卫衣戴黑框眼镜的26岁中国男生被老板拍桌训斥，镜头快速推近男生特写，他眼神从震惊瞬间变成狡黠自信，9:16竖屏，写实短剧光影。",
                transition_out="flash_white",
                transition_duration_sec=0.25,
                sfx_name="auto",
                status="prompt_ready",
            ),
            Shot(
                shot_id="S02",
                order=2,
                beat="meme",
                shot_type="ai_clip",
                duration_sec=2.6,
                camera_scale="中景",
                camera_movement="手持轻微晃动",
                visual_description="小林淡定掏出折叠小推车，在写字楼电梯口挂出一块魔性手写纸牌：续命水专治周一",
                dialogue="我二话不说，反手在电梯口支个摊，写着【专治周一想辞职】！",
                speaker="小林",
                emotion="阴阳怪气",
                asset_refs=["char_lin"],
                first_frame_prompt="9:16 vertical comedic shot, young Asian man in dark grey hoodie calmly standing beside a foldable mini cart outside a modern office elevator holding a funny cardboard sign, bright daylight, crisp candid photography",
                i2v_prompt="手持轻微跟拍晃动，主角一脸正经地举起手写纸牌晃了晃，旁边路过的打工人纷纷停下脚步回头张望露出好奇表情。",
                t2v_prompt="现代写字楼电梯口，穿深灰卫衣戴黑框眼镜的中国男生推着折叠小车支摊，举着搞笑纸牌，路过上班族纷纷驻足围观，轻喜剧网感短剧风格，9:16竖屏。",
                transition_out="cut",
                sfx_name="auto",
                status="prompt_ready",
            ),
            Shot(
                shot_id="S03",
                order=3,
                beat="twist",
                shot_type="ai_clip",
                duration_sec=2.8,
                camera_scale="微距特写",
                camera_movement="高速环绕推近",
                visual_description="神反转！冷萃咖啡液高速倒入冰块椰乳中炸开丝滑云雾，产品小瓶高光定格",
                dialogue="结果老板自己偷偷来买【十瓶】，因为冷水三秒就能冲出门店同款！",
                speaker="小林",
                emotion="反转",
                asset_refs=["prod_coffee"],
                first_frame_prompt="9:16 vertical commercial macro shot, frosted amber mini cold brew bottle with water droplets pouring rich coffee swirls into iced coconut milk glass, explosive creamy texture, dramatic golden rim light, ultra sharp",
                i2v_prompt="升格慢动作特写，浓郁冷萃液倾泻进冰块椰乳中翻涌出大理石般奶泡纹理，镜头围绕带着冷冽水珠的咖啡瓶顺时针微距推近，光影通透高级。",
                t2v_prompt="高端商业广告微距慢动作，迷你琥珀色冷萃咖啡倒入装满冰块和椰乳的透明杯中，瞬间融合出绵密拉花质感，9:16竖屏广告级打光。",
                transition_out="fade",
                transition_duration_sec=0.25,
                sfx_name="auto",
                status="prompt_ready",
            ),
            Shot(
                shot_id="S04",
                order=4,
                beat="soft_pitch",
                shot_type="real_asset",
                duration_sec=2.6,
                camera_scale="近景",
                camera_movement="缓慢推近",
                visual_description="实拍/产品图高质感展示，搭配软性轻创业与尝鲜引导",
                dialogue="一杯不到【两块钱】，想自己尝鲜或者找【轻创业副业】的，左下角看看同款！",
                speaker="小林",
                emotion="激动安利",
                asset_refs=["prod_coffee"],
                first_frame_prompt="9:16 clean studio showcase of frosted amber mini cold brew coffee bottles neatly arranged on bright marble table with ice cubes and coconut slices, vibrant commercial look",
                i2v_prompt="镜头平稳缓慢推近桌面上的冷萃小瓶阵列，光斑在瓶身水珠上轻轻流动，氛围清爽治愈。",
                t2v_prompt="清新明亮的大理石桌面摆放一排冷萃咖啡便携小瓶与冰块，镜头缓缓推进展示产品质感，9:16竖屏。",
                transition_out="cut",
                sfx_name="cta_pop.wav",
                status="prompt_ready",
            ),
        ],
    )
    save_project(project)

    # 2. 为前 3 镜生成不同分辨率/帧率的模拟视频片段，第 4 镜挂靠静态产品图（验证动静混剪 + 规格归一化！）
    tmp_assets = root / "_demo_seed"
    tmp_assets.mkdir(exist_ok=True)
    clip_specs = [
        ("S01", "#1e293b", 720, 1280, 2.4, 24, 2.4, 210.0),   # 故意 24fps + 略短，测自动倍速对齐
        ("S02", "#312e81", 1280, 720, 3.8, 30, 2.4, 245.0),   # 故意 16:9 横屏 + 偏长，测等比裁切竖屏 + 截断/加速
        ("S03", "#4c1d95", 1080, 1920, 2.6, 25, 2.6, 195.0),  # 25fps 竖屏
    ]
    for shot_id, color, w, h, clip_dur, fps, voice_dur, freq in clip_specs:
        ff = tmp_assets / f"{shot_id}_first.png"
        _make_card_image(ff, (22, 26, 40), (245, 190, 60), f"FIRST FRAME {shot_id}", "Demo Keyframe")
        attach_shot_image(project_id, shot_id, ff, kind="first_frame")

        vid = tmp_assets / f"{shot_id}_clip.mp4"
        _make_demo_clip(vid, color, w, h, clip_dur, fps)
        attach_candidate_clip(project_id, shot_id, vid, label=f"模拟生成 {w}x{h}@{fps}fps")

        aud = tmp_assets / f"{shot_id}_voice.wav"
        _make_demo_voice_wav(aud, voice_dur, freq)
        attach_shot_audio(project_id, shot_id, aud)

    # 第 4 镜用静态产品图作为 real_asset + 配音（验证静态图 Ken Burns 动效！）
    attach_shot_image(project_id, "S04", prod_img, kind="first_frame")
    attach_candidate_clip(project_id, "S04", prod_img, label="真实产品静图（自动推镜）")
    aud4 = tmp_assets / "S04_voice.wav"
    _make_demo_voice_wav(aud4, 2.5, 260.0)
    attach_shot_audio(project_id, "S04", aud4)

    shutil.rmtree(tmp_assets, ignore_errors=True)
    return load_project(project_id)
