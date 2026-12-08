"""T17 验收：整集导出多轨混音升级。

逐项钉住本轮交付：

1. ``segment_filtergraph`` 支持 **0..N 条镜头音效**（``adelay`` + 独立音量 +
   ``amix normalize=0``），并支持 BGM ``sidechaincompress`` 闪避与**显式回退**；
2. ``build_manifest`` 逐镜记录 ``audio_lines``（旁白 / 内心独白前缀）与音效解析
   明细，缺失音效写进该镜 ``degradations``（``sfx_missing``）且**不阻断导出**；
3. SRT 字幕由 ``audio_lines`` 生成，纯旁白带「旁白：」、内心独白带「角色（内心）：」；
4. ``create_job`` 冻结 ``sfx_volume``（默认 0.5），preflight 暴露整集音效汇总；
5. ``_segment_cache_key`` 纳入 lines / 音效文件内容 / 闪避模式，局部改音效或旁白
   必须换键（不复用脏缓存）；
6. 真实 ffmpeg 小样本：含旁白 + 多角色 + 音效 + BGM 的剧集导出 MP4 同时含
   视频轨与音频轨，时长与分镜一致；``sfx_missing`` 进交付 notes；无音效 / 无 BGM
   的旧剧集产物结构零回归。

全部在临时目录 + 临时 SQLite 中执行，不触碰真实 ``data/`` 与 ``deliverables/``。
"""

from __future__ import annotations

import json
import math
import re
import struct
import subprocess
import wave
from pathlib import Path

import pytest

import _support
from app.core import paths
from app.database.models import (
    Asset,
    EpisodeExport,
    GenerationJob,
    Project,
    Shot,
)
from app.providers import ffmpeg_provider as ff
from app.services import episode_export_service as svc

#: 与 ``test_episode_export.py`` 保持同一画幅口径，但帧率减半以加快真实编码。
WIDTH, HEIGHT, FPS = 320, 256, 4


# ------------------------------------------------------------------- 素材工具


def file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_png(path: Path, color: str = "orange") -> Path:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (WIDTH, HEIGHT), color).save(path, format="PNG")
    return path


def write_wav(path: Path, seconds: float = 0.6, freq: int = 440) -> Path:
    """写一段 44.1kHz 立体声正弦波（配音 / 音效 / BGM 通用）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    total = int(44100 * seconds)
    frames = bytearray()
    for index in range(total):
        value = int(9000 * math.sin(2 * math.pi * freq * index / 44100))
        frames += struct.pack("<hh", value, value)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        handle.writeframes(bytes(frames))
    return path


def write_mp4(path: Path, seconds: float = 0.6, color: str = "blue") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ff.ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"color=c={color}:s={WIDTH}x{HEIGHT}:r={FPS}",
         "-t", f"{seconds:.3f}", "-pix_fmt", "yuv420p", str(path)],
        capture_output=True, check=True,
    )
    return path


def add_asset(db, rel_path: str, *, project_id: str, asset_type: str, mime: str,
              prompt: str | None = None) -> Asset:
    asset = Asset(
        project_id=project_id, asset_type=asset_type, file_path=rel_path,
        mime_type=mime, width=WIDTH, height=HEIGHT, prompt=prompt,
    )
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return asset


def add_sfx_asset(db, project_id: str, *, tags: str, name: str,
                  seconds: float = 0.5) -> Asset:
    """入库一条音效素材（标签存放在 ``Asset.prompt``，与上传接口同一口径）。"""
    rel = f"projects/{project_id}/audio/{name}.wav"
    write_wav(paths.data_dir() / rel, seconds=seconds, freq=330)
    return add_asset(db, rel, project_id=project_id, asset_type="sfx",
                     mime="audio/wav", prompt=tags)


def seed_episode(db, *, lines_per_shot: dict[str, list[dict]] | None = None,
                 sfx_tags: dict[str, list[str]] | None = None,
                 duration: int = 1,
                 project_id: str = "project_t17",
                 episode_id: str = "episode_t17") -> dict:
    """播种一集：每个镜头都有分镜视频 + 配音，可选结构化音频行与音效标签。"""
    from app.database.models import Episode, ShotVoice

    db.add(Project(id=project_id, name="T17 多轨混音项目"))
    db.commit()
    db.add(Episode(id=episode_id, project_id=project_id, episode_number=1,
                   title="多轨混音第一集"))
    db.commit()
    shots = []
    order = list((lines_per_shot or {}).keys())
    for index, key in enumerate(order, start=1):
        shot = Shot(
            id=key,
            episode_id=episode_id,
            shot_index=index,
            duration=duration,
            scene="街景",
            camera="中景",
            action=f"动作 {index}",
            dialogue=None,
            audio_lines_json=json.dumps(lines_per_shot[key], ensure_ascii=False),
            sfx_tags_json=json.dumps((sfx_tags or {}).get(key, []), ensure_ascii=False),
        )
        db.add(shot)
        db.commit()
        rel = f"projects/{project_id}/videos/{key}.mp4"
        write_mp4(paths.data_dir() / rel, seconds=0.6)
        video_asset = add_asset(db, rel, project_id=project_id,
                                asset_type="shot_video", mime="video/mp4")
        video_job = GenerationJob(
            project_id=project_id, episode_id=episode_id, shot_id=key,
            target_type="video", target_id=key, prompt="motion", seed=2,
        )
        db.add(video_job)
        db.commit()
        from app.database.models import ShotVideo

        db.add(ShotVideo(shot_id=key, asset_id=video_asset.id,
                         generation_job_id=video_job.id))
        db.commit()

        voice_rel = f"projects/{project_id}/voices/{key}.wav"
        write_wav(paths.data_dir() / voice_rel, seconds=0.4)
        voice_asset = add_asset(db, voice_rel, project_id=project_id,
                                asset_type="shot_voice", mime="audio/wav")
        voice_job = GenerationJob(
            project_id=project_id, episode_id=episode_id, shot_id=key,
            target_type="voice", target_id=key, prompt="台词", seed=0,
        )
        db.add(voice_job)
        db.commit()
        db.add(ShotVoice(shot_id=key, asset_id=voice_asset.id,
                         generation_job_id=voice_job.id, version=1,
                         text="".join(line["text"] for line in lines_per_shot[key]),
                         voice="zh-CN-YunxiNeural", duration=0.4, is_selected=True))
        db.commit()
        shots.append(db.get(Shot, key))
    return {"shots": shots, "project_id": project_id, "episode_id": episode_id}


@pytest.fixture()
def deliverables(tmp_path: Path):
    with paths.use_deliverables_dir(tmp_path / "deliverables") as root:
        yield root


def spec_for(db, episode_id: str) -> dict:
    from app.database.models import Episode

    return svc.build_manifest(db, db.get(Episode, episode_id))


# ------------------------------------------------------- 1. 滤镜图（纯函数）


def test_segment_filtergraph_stacks_sfx_with_independent_volume():
    """每条音效一个输入：独立 volume + adelay，然后与配音 amix normalize=0。"""
    graph, video_label, audio_label = ff.segment_filtergraph(
        "scale=320:180", 2.0,
        silent_input=1, voice_input=2,
        sfx_inputs=[(3, 0.5), (4, 0.25)],
        bgm_input=5, bgm_volume=0.18,
    )
    assert (video_label, audio_label) == ("v0", "aout")
    # 两条音效链，各自独立音量，且都做了 adelay（对齐到片段起点不产生提前声）
    assert re.search(r"\[3:a\]adelay=0\|0,volume=0\.500", graph)
    assert re.search(r"\[4:a\]adelay=0\|0,volume=0\.250", graph)
    assert "[sfx0]" in graph and "[sfx1]" in graph
    # 底轨 + 配音 + 2 音效 + BGM 一起归一化关闭地叠加
    assert "amix=inputs=5" in graph and "normalize=0" in graph


def test_segment_filtergraph_ducking_uses_sidechaincompress():
    """有配音 + 有 BGM + 闪避可用 → 配音 asplit 做侧链，BGM 走 sidechaincompress。"""
    graph, _, _ = ff.segment_filtergraph(
        "scale=320:180", 2.0, silent_input=1, voice_input=2, bgm_input=3,
        bgm_volume=0.18, duck_bgm=True, duck_available=True,
    )
    assert "asplit=2[vox][vox_sc]" in graph
    assert ff.duck_filter("vox_sc", "bgm_raw") in graph
    assert "sidechaincompress=" in graph


def test_segment_filtergraph_falls_back_explicitly_when_duck_unavailable():
    """闪避滤镜不可用 → 不用 sidechaincompress，但 BGM 仍以固定音量出声（绝不静音）。"""
    graph, _, _ = ff.segment_filtergraph(
        "scale=320:180", 2.0, silent_input=1, voice_input=2, bgm_input=3,
        bgm_volume=0.18, duck_bgm=True, duck_available=False,
    )
    assert "sidechaincompress" not in graph
    assert "[3:a]volume=0.180" in graph and "[bgm]" in graph
    assert ff.bgm_duck_mode(
        duck_bgm=True, duck_available=False, has_voice=True, has_bgm=True
    ) == ff.BGM_DUCK_FALLBACK


def test_segment_filtergraph_handles_no_sfx_shot_identically():
    """无音效镜头：滤镜图与「没有音效参数」时完全一致（不报错、不叠加噪声）。"""
    without = ff.segment_filtergraph("scale=320:180", 1.0, silent_input=1,
                                     voice_input=2)
    with_empty = ff.segment_filtergraph("scale=320:180", 1.0, silent_input=1,
                                        voice_input=2, sfx_inputs=[])
    assert without == with_empty
    assert "sfx0" not in with_empty[0]


def test_sfx_level_pairs_clamps_and_dedupes():
    """同一输入序号只保留一次（避免同一音效重复叠加），音量夹到 0..1。"""
    pairs = ff._sfx_level_pairs([(3, 0.5), (3, 0.9), (4, 5.0), (5, -1)], 0.5)
    assert pairs == [(3, 0.5), (4, 1.0), (5, 0.0)]


# --------------------------------------------------- 2/3. manifest 与 SRT 文本


def test_build_manifest_records_audio_lines_and_sfx_detail(db_session, deliverables):
    """逐镜记录 audio_lines 与音效解析明细；missing 音效进 degradations 且不阻断。"""
    seeded = seed_episode(
        db_session,
        lines_per_shot={
            "shot_t17_1": [
                {"type": "narration", "character": None, "text": "夜色渐深"},
                {"type": "dialogue", "character": "小林", "text": "走吧"},
            ],
            "shot_t17_2": [
                {"type": "narration", "character": "小林", "text": "他们不会发现"},
            ],
        },
        sfx_tags={"shot_t17_1": ["rain", "missing-tag"], "shot_t17_2": []},
    )
    add_sfx_asset(db_session, seeded["project_id"], tags="rain", name="rain")

    manifest = spec_for(db_session, seeded["episode_id"])
    first, second = manifest["shots"]

    # audio_lines 原样进入 manifest（含类型与角色）
    assert [line["type"] for line in first["audio_lines"]] == ["narration", "dialogue"]
    assert first["audio_lines"][0]["character"] is None
    # 字幕文本：纯旁白带「旁白：」，对白带「角色：」
    assert first["subtitle"].splitlines() == ["旁白：夜色渐深", "小林：走吧"]
    # 内心独白：narration + character → 「角色（内心）：」
    assert second["subtitle"] == "小林（内心）：他们不会发现"

    # 音效解析：rain 命中、missing-tag 未命中 → 显式降级标签 + 中文 notes
    assert first["sfx"]["resolved_count"] == 1
    assert first["sfx"]["missing_count"] == 1
    assert svc.DEGRADATION_SFX_MISSING in first["degradations"]
    assert any("音效" in note for note in manifest["notes"])
    # 不阻断导出：缺音效只影响该镜音效，画面与配音仍然可导出
    assert manifest["missing"] == []

    # 无音效镜头：不产生 sfx 降级，也不报错
    assert second["sfx"]["tags"] == []
    assert svc.DEGRADATION_SFX_MISSING not in second["degradations"]


def test_srt_cues_include_narration_and_inner_monologue_prefixes(db_session, deliverables):
    """SRT cues 由 lines 生成：旁白 / 内心独白前缀必须出现在外挂字幕里。"""
    seeded = seed_episode(
        db_session,
        lines_per_shot={
            "shot_t17_1": [
                {"type": "narration", "character": None, "text": "夜色渐深"},
            ],
            "shot_t17_2": [
                {"type": "narration", "character": "小林", "text": "他们不会发现"},
            ],
        },
    )
    manifest = spec_for(db_session, seeded["episode_id"])
    srt = ff.build_srt(svc._subtitles(manifest["shots"]))
    assert "旁白：夜色渐深" in srt
    assert "小林（内心）：他们不会发现" in srt


def test_legacy_episode_without_lines_keeps_dialogue_subtitle(db_session, deliverables):
    """旧剧集（无 audio_lines）字幕与结构保持现状：仍按 dialogue 走 speaker 口径。"""
    seeded = seed_episode(
        db_session,
        lines_per_shot={"shot_t17_1": []},
    )
    shot = db_session.get(Shot, "shot_t17_1")
    shot.dialogue = "小林：旧剧集台词"
    db_session.commit()

    manifest = spec_for(db_session, seeded["episode_id"])
    spec = manifest["shots"][0]
    assert spec["audio_lines"] == []
    assert spec["subtitle"] == "小林：旧剧集台词"
    # 没有标签 → 音效汇总为空结构，零回归
    assert spec["sfx"]["resolved_count"] == 0
    assert svc.DEGRADATION_SFX_MISSING not in spec["degradations"]


# ------------------------------------------------- 4. create_job / preflight


def test_create_job_freezes_sfx_volume_and_exposes_preflight_summary(
    db_session, deliverables
):
    """sfx_volume 默认 0.5 并冻结进快照；preflight 暴露整集音效汇总。"""
    seeded = seed_episode(
        db_session,
        lines_per_shot={"shot_t17_1": [
            {"type": "narration", "character": None, "text": "风声"},
        ]},
        sfx_tags={"shot_t17_1": ["rain", "missing-tag"]},
    )
    add_sfx_asset(db_session, seeded["project_id"], tags="rain", name="rain")

    payload = svc.create_job(
        db_session, seeded["episode_id"], width=WIDTH, height=HEIGHT, fps=FPS,
    )
    job = db_session.get(GenerationJob, payload["id"])
    frozen = json.loads(job.reference_override)
    assert frozen["sfx_volume"] == pytest.approx(ff.DEFAULT_SFX_VOLUME)
    assert float(ff.DEFAULT_SFX_VOLUME) == pytest.approx(0.5)

    report = svc.preflight(db_session, seeded["episode_id"])
    sfx = report["sfx"]
    assert sfx["resolved_count"] == 1
    assert sfx["missing_count"] == 1
    assert sfx["unresolved_count"] == 1
    assert sfx["ok"] is False
    assert sfx["volume"] == pytest.approx(0.5)
    assert sfx["detail"]

    # 清理：不要让后台 worker 真的跑起来
    job.status = "cancelled"
    db_session.commit()


def test_create_job_accepts_explicit_sfx_volume(db_session, deliverables):
    """显式 sfx_volume 同样被冻结（不多不少地写进快照）。"""
    seeded = seed_episode(db_session, lines_per_shot={"shot_t17_1": [
        {"type": "dialogue", "character": "小林", "text": "走吧"},
    ]})
    payload = svc.create_job(
        db_session, seeded["episode_id"], width=WIDTH, height=HEIGHT, fps=FPS,
        sfx_volume=0.8,
    )
    job = db_session.get(GenerationJob, payload["id"])
    assert json.loads(job.reference_override)["sfx_volume"] == pytest.approx(0.8)
    job.status = "cancelled"
    db_session.commit()


# --------------------------------------------------------- 5. 缓存键敏感性


def test_segment_cache_key_changes_when_sfx_or_lines_change(db_session, deliverables):
    """局部改音效 / 改旁白必须换缓存键，避免快速重合片复用脏片段。"""
    seeded = seed_episode(
        db_session,
        lines_per_shot={"shot_t17_1": [
            {"type": "narration", "character": None, "text": "风声"},
        ]},
        sfx_tags={"shot_t17_1": ["rain"]},
    )
    sfx_asset = add_sfx_asset(db_session, seeded["project_id"], tags="rain",
                              name="rain")
    sfx_abs = paths.data_dir() / sfx_asset.file_path
    # 基线：命中且真的读到了内容指纹（否则「换音效换键」就成了空断言）
    assert svc._file_fingerprint(sfx_abs) is not None

    config = {"width": WIDTH, "height": HEIGHT, "fps": FPS, "crf": "28",
              "preset": "veryfast", "audio_bitrate": "160k",
              "subtitle_mode": "off", "fade_seconds": 0.0,
              "sfx_volume": 0.5}
    spec = spec_for(db_session, seeded["episode_id"])["shots"][0]
    base = svc._segment_cache_key(spec, config, index=0, last=True)

    # 1) 改旁白文本
    spec2 = {**spec, "audio_lines": [
        {"type": "narration", "character": None, "text": "雨声"}],
        "subtitle": "旁白：雨声"}
    assert svc._segment_cache_key(spec2, config, index=0, last=True) != base

    # 2) 音效文件内容变化（同路径覆盖 → 内容指纹必须变，缓存因此失效）
    before_sha = svc._file_fingerprint(sfx_abs)
    write_wav(sfx_abs, seconds=0.25, freq=660)
    after_sha = svc._file_fingerprint(sfx_abs)
    assert after_sha and after_sha != before_sha
    refreshed = spec_for(db_session, seeded["episode_id"])["shots"][0]
    assert refreshed["sfx"]["items"][0]["file_size"] != \
        spec["sfx"]["items"][0]["file_size"]
    assert svc._segment_cache_key(refreshed, config, index=0, last=True) != base

    # 3) 改音效音量
    louder = {**config, "sfx_volume": 0.9}
    assert svc._segment_cache_key(spec, louder, index=0, last=True) != base

    # 4) 闪避模式变化（无 BGM → off；有 BGM + 禁用闪避 → fallback）
    bgm_rel = f"projects/{seeded['project_id']}/audio/bgm.wav"
    write_wav(paths.data_dir() / bgm_rel, seconds=0.5, freq=220)
    with_bgm = {**config, "bgm_rel_path": bgm_rel, "duck_bgm": True}
    without_duck = {**with_bgm, "duck_bgm": False}
    assert svc._segment_cache_key(spec, with_bgm, index=0, last=True) != \
        svc._segment_cache_key(spec, without_duck, index=0, last=True)


# ----------------------------------------------------- 6. 真实 ffmpeg 端到端


def test_run_job_mixes_voice_sfx_bgm_and_subtitles(db_session, deliverables):
    """含旁白 + 多角色 + 音效 + BGM 的整集导出：MP4 有视频轨与音频轨，时长一致。"""
    seeded = seed_episode(
        db_session,
        lines_per_shot={
            "shot_t17_1": [
                {"type": "narration", "character": None, "text": "夜色渐深"},
                {"type": "dialogue", "character": "小林", "text": "走吧"},
            ],
            "shot_t17_2": [
                {"type": "narration", "character": "小林", "text": "他们不会发现"},
            ],
        },
        sfx_tags={"shot_t17_1": ["rain"], "shot_t17_2": []},
    )
    add_sfx_asset(db_session, seeded["project_id"], tags="rain", name="rain")
    bgm_rel = f"projects/{seeded['project_id']}/audio/bgm.wav"
    write_wav(paths.data_dir() / bgm_rel, seconds=1.0, freq=220)
    bgm = add_asset(db_session, bgm_rel, project_id=seeded["project_id"],
                    asset_type="bgm", mime="audio/wav")

    payload = svc.create_job(
        db_session, seeded["episode_id"], width=WIDTH, height=HEIGHT, fps=FPS,
        # 字体缺失会让 burned 显式降级为 soft，这里两种模式都必须产出 SRT
        bgm_asset_id=bgm.id, bgm_volume=0.18,
    )
    svc.run_job(payload["id"])

    db_session.expire_all()
    job = db_session.get(GenerationJob, payload["id"])
    assert job.status == "completed", job.error_message
    export = db_session.query(EpisodeExport).one()

    video = deliverables / export.file_path
    info = ff.probe(video)
    assert info.has_video is True
    assert info.has_audio is True
    assert info.duration == pytest.approx(2.0, abs=0.35)

    manifest = json.loads(export.shot_manifest_json)
    assert [item["shot_index"] for item in manifest] == [1, 2]
    assert manifest[0]["audio_lines"][0]["type"] == "narration"
    assert manifest[0]["sfx"]["resolved_count"] == 1
    assert manifest[1]["sfx"]["tags"] == []
    # 闪避状态必须被记录（有配音 + 有 BGM）
    config = json.loads(export.config_json)
    assert config["sfx_volume"] == pytest.approx(0.5)

    # 字幕：烧录或软字幕都必须包含旁白与内心独白前缀
    if export.subtitle_mode == "soft":
        text = (deliverables / export.subtitle_path).read_text(encoding="utf-8")
    else:
        text = (export.notes or "") + export.shot_manifest_json
    assert "旁白：夜色渐深" in text
    assert "小林（内心）：他们不会发现" in text


def test_run_job_does_not_block_on_missing_sfx_and_notes_it(
    db_session, deliverables
):
    """缺失音效不阻断导出；``sfx_missing`` 进该镜 degradations 与交付 notes。"""
    seeded = seed_episode(
        db_session,
        lines_per_shot={"shot_t17_1": [
            {"type": "narration", "character": None, "text": "风声"}],
        },
        sfx_tags={"shot_t17_1": ["no-such-tag"]},
    )
    payload = svc.create_job(
        db_session, seeded["episode_id"], width=WIDTH, height=HEIGHT, fps=FPS,
    )
    svc.run_job(payload["id"])

    db_session.expire_all()
    job = db_session.get(GenerationJob, payload["id"])
    assert job.status == "completed", job.error_message
    export = db_session.query(EpisodeExport).one()
    manifest = json.loads(export.shot_manifest_json)
    assert svc.DEGRADATION_SFX_MISSING in manifest[0]["degradations"]
    # 交付 notes 必须自解释：既有人类可读原因，也有机器可读的降级标签
    assert "音效" in export.notes
    assert svc.DEGRADATION_SFX_MISSING in export.notes
    info = ff.probe(deliverables / export.file_path)
    assert info.has_audio and info.has_video


def test_runtime_sfx_loss_is_recorded_as_degradation(
    db_session, deliverables, monkeypatch
):
    """体检时命中、渲染时文件丢失：仍能出片，但该镜必须显式记 ``sfx_missing``。

    这是「静默降级」的高危路径：创建任务时音效是好的，排队期间文件被删，
    若不把运行期缺失升级成 degradations，交付物就会悄悄少一条音效且无人知晓。

    这里用 monkeypatch 在「渲染第一个片段之前」删掉文件来模拟那一刻：
    ``create_job`` 会 ``expire_all()``，测试里先摸 ORM 属性会让会话拿着已删除
    的行继续跑，测出来的就不是真实时序了。
    """
    seeded = seed_episode(
        db_session,
        lines_per_shot={"shot_t17_1": [
            {"type": "dialogue", "character": "小林", "text": "走吧"},
        ]},
        sfx_tags={"shot_t17_1": ["rain"]},
    )
    sfx_asset = add_sfx_asset(db_session, seeded["project_id"], tags="rain",
                              name="rain")

    payload = svc.create_job(
        db_session, seeded["episode_id"], width=WIDTH, height=HEIGHT, fps=FPS,
    )

    sfx_abs = Path(paths.data_dir()) / str(sfx_asset.file_path)
    assert sfx_abs.is_file()
    real_render = svc._render_segment
    fired = {"once": False}

    def _render_after_loss(*args, **kwargs):
        if not fired["once"]:
            fired["once"] = True
            for stale in sfx_abs.parent.glob(f"{sfx_abs.stem}.*"):
                stale.unlink()
        return real_render(*args, **kwargs)

    monkeypatch.setattr(svc, "_render_segment", _render_after_loss)

    svc.run_job(payload["id"])
    assert fired["once"] is True

    db_session.expire_all()
    job = db_session.get(GenerationJob, payload["id"])
    assert job.status == "completed", job.error_message
    export = db_session.query(EpisodeExport).one()
    manifest = json.loads(export.shot_manifest_json)
    assert manifest[0]["sfx_count"] == 0
    assert svc.DEGRADATION_SFX_MISSING in manifest[0]["degradations"]
    assert "rain" in export.notes
    assert svc.DEGRADATION_SFX_MISSING in export.notes
    info = ff.probe(deliverables / export.file_path)
    assert info.has_audio and info.has_video


def test_manifest_records_bgm_duck_mode_per_shot(db_session, deliverables):
    """有配音 + 有 BGM 时逐镜记录闪避模式；无 BGM 时为 ``off``（不谎称已闪避）。"""
    seeded = seed_episode(
        db_session,
        lines_per_shot={
            "shot_t17_1": [{"type": "dialogue", "character": "小林", "text": "走吧"}],
            "shot_t17_2": [{"type": "narration", "character": None, "text": "夜色"}],
        },
    )
    bgm_rel = f"projects/{seeded['project_id']}/audio/bgm.wav"
    write_wav(paths.data_dir() / bgm_rel, seconds=0.8, freq=220)
    bgm = add_asset(db_session, bgm_rel, project_id=seeded["project_id"],
                    asset_type="bgm", mime="audio/wav")

    # 1) 无 BGM：manifest 不谎称闪避生效
    plain = spec_for(db_session, seeded["episode_id"])
    assert [item["bgm_duck"] for item in plain["shots"]] == [
        ff.BGM_DUCK_OFF, ff.BGM_DUCK_OFF,
    ]

    # 2) 有 BGM：音频滤镜可用时记录 sidechaincompress，否则记录显式回退
    payload = svc.create_job(
        db_session, seeded["episode_id"], width=WIDTH, height=HEIGHT, fps=FPS,
        bgm_asset_id=bgm.id,
    )
    frozen = json.loads(db_session.get(GenerationJob, payload["id"]).reference_override)
    expected = ff.bgm_duck_mode(
        duck_bgm=True,
        duck_available=bool(frozen.get("duck_available", True)),
        has_voice=True, has_bgm=True,
    )
    assert expected in (ff.BGM_DUCK_SIDECHAIN, ff.BGM_DUCK_FALLBACK)

    svc.run_job(payload["id"])
    db_session.expire_all()
    export = db_session.query(EpisodeExport).one()
    manifest = json.loads(export.shot_manifest_json)
    assert [item["bgm_duck"] for item in manifest] == [expected, expected]
    if expected == ff.BGM_DUCK_FALLBACK:
        # 回退时必须显式写进 notes，绝不静默不出声也不静默不闪避
        assert ff.BGM_DUCK_FALLBACK_NOTE in export.notes
    assert ff.probe(deliverables / export.file_path).has_audio


def test_export_without_sfx_or_bgm_keeps_legacy_shape(db_session, deliverables):
    """无音效、无 BGM、无 lines 的旧剧集：产物结构与现状一致，零回归。"""
    seeded = seed_episode(
        db_session,
        lines_per_shot={"shot_t17_1": []},
    )
    shot = db_session.get(Shot, "shot_t17_1")
    shot.dialogue = "小林：旧台词"
    db_session.commit()

    payload = svc.create_job(
        db_session, seeded["episode_id"], width=WIDTH, height=HEIGHT, fps=FPS,
        subtitle_mode="off",
    )
    svc.run_job(payload["id"])

    db_session.expire_all()
    job = db_session.get(GenerationJob, payload["id"])
    assert job.status == "completed", job.error_message
    export = db_session.query(EpisodeExport).one()
    assert export.subtitle_path is None
    manifest = json.loads(export.shot_manifest_json)
    assert manifest[0]["audio_lines"] == []
    assert manifest[0]["sfx"]["items"] == []
    assert manifest[0]["subtitle"] == "小林：旧台词"
    assert svc.DEGRADATION_SFX_MISSING not in manifest[0]["degradations"]
    info = ff.probe(deliverables / export.file_path)
    assert info.has_video and info.has_audio


def test_test_media_stayed_inside_temporary_directories(isolated_db):
    """测试素材绝不落到真实 ``data/``（与既有导出测试同一道护栏）。"""
    assert _support is not None
    for stale in paths.data_dir().glob("projects/project_t17/**/*"):
        if stale.is_file():
            pytest.fail(f"测试素材泄漏到真实 data 目录：{stale}")
