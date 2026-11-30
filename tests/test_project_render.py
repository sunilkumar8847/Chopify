"""Exercise retry and cache behavior at the real project/render boundary."""
import json
import subprocess
from pathlib import Path

import pytest
import projects


def ready_project(tmp_path):
    source = tmp_path / "video.mp4"
    source.write_bytes(b"video")
    state = projects.create_project(tmp_path / "projects", str(source), {"min_len": 1})
    path = projects.project_path(tmp_path / "projects", state["id"])
    projects.atomic_json(path / "transcript.json", {"video": str(source), "duration": 20,
        "words": [{"word": "Hello.", "start": 0, "end": 1}]})
    projects.atomic_json(path / "segments.json", [
        {"start": 0, "end": 5, "hook": "same", "overall": 7},
        {"start": 6, "end": 10, "hook": "same", "overall": 8}])
    return path


def fake_render(segment, *args, **kwargs):
    out = kwargs["out_dir"] / f"{segment['id']}.mp4"
    for ext in (".mp4", ".srt", ".png", ".meta.json"):
        out.with_suffix(ext).write_text("rendered")
    return out


def test_failed_job_retains_successful_clips_for_retry(tmp_path, monkeypatch):
    path = ready_project(tmp_path)
    monkeypatch.setattr(projects.render_clips, "ffprobe_dims", lambda p: (640,360))
    calls = []
    def fail_second(segment, *args, **kwargs):
        calls.append(segment["start"])
        if segment["start"] == 6:
            raise subprocess.CalledProcessError(1, "ffmpeg")
        return fake_render(segment, *args, **kwargs)
    monkeypatch.setattr(projects.render_clips, "render", fail_second)
    with pytest.raises(subprocess.CalledProcessError):
        projects.run_project(path, action="render")
    assert projects.read_project(path)["status"] == "failed"
    assert len(projects.read_project(path)["renders"]) == 1
    def succeed(segment, *args, **kwargs):
        calls.append(segment["start"])
        return fake_render(segment, *args, **kwargs)
    monkeypatch.setattr(projects.render_clips, "render", succeed)
    state = projects.run_project(path, action="render")
    assert calls == [0, 6, 6]
    assert state["status"] == "complete"
    assert len(set(state["last_outputs"])) == 2


def test_style_variants_never_overwrite_cached_outputs(tmp_path, monkeypatch):
    path = ready_project(tmp_path)
    monkeypatch.setattr(projects.render_clips, "ffprobe_dims", lambda p: (640,360))
    monkeypatch.setattr(projects.render_clips, "render", fake_render)
    state = projects.run_project(path, action="render")
    original = state["last_outputs"]
    state["options"]["style"] = "podcast"
    projects.save_project(path, state)
    changed = projects.run_project(path, action="render")["last_outputs"]
    assert not set(original) & set(changed)
    state = projects.read_project(path)
    state["options"]["style"] = "default"
    projects.save_project(path, state)
    assert projects.run_project(path, action="render")["last_outputs"] == original


def test_render_rejects_source_changed_since_transcription(tmp_path, monkeypatch):
    path = ready_project(tmp_path)
    state = projects.read_project(path)
    source = Path(projects.read_json(path / "transcript.json")["video"])
    state["source_identity"] = projects.file_identity(source)
    projects.save_project(path, state)
    source.write_bytes(b"changed video")
    monkeypatch.setattr(projects.render_clips, "ffprobe_dims", lambda p: (640,360))
    monkeypatch.setattr(projects.render_clips, "render", fake_render)
    with pytest.raises(ValueError, match="changed"):
        projects.run_project(path, action="render")


def ready_long_project(tmp_path, segments=None, duration=600):
    source_url = "https://example.com/long"
    audio = tmp_path / "discovery.m4a"
    audio.write_bytes(b"audio")
    state = projects.create_project(tmp_path / "projects", source_url, {"min_len": 1})
    path = projects.project_path(tmp_path / "projects", state["id"])
    projects.atomic_json(path / "transcript.json", {
        "video": str(audio), "duration": duration, "render_from_sections": True,
        "words": [{"word": "Hello.", "start": 0, "end": 1}]})
    projects.atomic_json(path / "segments.json", segments or [
        {"start": 100, "end": 140, "hook": "sectioned", "overall": 9}])
    return path


def fake_section_render(segment, *args, **kwargs):
    out = kwargs["out_dir"] / f"{segment['id']}.mp4"
    for ext in (".mp4", ".srt", ".png", ".meta.json"):
        out.with_suffix(ext).write_text("rendered")
    return out


def test_long_project_renders_from_section_offsets(tmp_path, monkeypatch):
    path = ready_long_project(tmp_path)
    section = path / "sections" / "section001.mp4"
    section.parent.mkdir()
    section.write_bytes(b"section")
    calls = []
    monkeypatch.setattr(
        projects.sections, "ensure_section",
        lambda url, workdir, index, start, end: (
            calls.append((url, index, start, end)) or section))
    monkeypatch.setattr(projects.render_clips, "ffprobe_dims",
                        lambda p: (640, 360))
    seen = []

    def render(segment, words, source, W, H, workdir, *args, **kwargs):
        seen.append((Path(source), kwargs["source_offset"]))
        return fake_section_render(segment, *args, **kwargs)

    monkeypatch.setattr(projects.render_clips, "render", render)
    state = projects.run_project(path, action="render")
    assert calls == [("https://example.com/long", 1, 90.0, 150.0)]
    assert seen == [(section, 90.0)]
    assert state["render_errors"] == []
    assert state["status"] == "complete"
    assert not section.exists()


def test_section_stall_falls_back_to_full_source(tmp_path, monkeypatch):
    path = ready_long_project(tmp_path)
    full = tmp_path / "full.mp4"
    full.write_bytes(b"full source")
    monkeypatch.setattr(
        projects.sections, "ensure_section",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            projects.ingest.SectionDownloadTimeout("stalled")))
    monkeypatch.setattr(projects.sections, "ensure_full_source",
                        lambda *args, **kwargs: full)
    monkeypatch.setattr(projects.ingest, "full_download_problem", lambda *a: None)
    monkeypatch.setattr(projects.render_clips, "ffprobe_dims",
                        lambda p: (640, 360))
    seen = []

    def render(segment, words, source, W, H, workdir, *args, **kwargs):
        seen.append((Path(source), kwargs["source_offset"]))
        return fake_section_render(segment, *args, **kwargs)

    monkeypatch.setattr(projects.render_clips, "render", render)
    state = projects.run_project(path, action="render")
    assert seen == [(full, 0.0)]
    assert state["status"] == "complete"
    assert state["render_errors"] == []


def test_no_whole_video_fallback_without_disk_space(tmp_path, monkeypatch):
    path = ready_long_project(tmp_path)
    monkeypatch.setattr(
        projects.sections, "ensure_section",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            projects.ingest.SectionDownloadTimeout("stalled")))
    downloads = []
    monkeypatch.setattr(projects.sections, "ensure_full_source",
                        lambda *args, **kwargs: downloads.append(1))
    monkeypatch.setattr(projects.ingest, "full_download_problem",
                        lambda *a: "the full video needs about 80.0 GB")
    with pytest.raises(ValueError, match="failed"):
        projects.run_project(path, action="render")
    state = projects.read_project(path)
    assert downloads == [], "never started the multi-hour download"
    assert "Not falling back to the whole video" in state["render_errors"][0]["error"]


def test_section_timeout_grows_with_the_section():
    assert projects.ingest.section_timeout(0, 30) >= 180
    assert projects.ingest.section_timeout(1106, 1418) > 312 * 1.3 + 60


def test_section_failure_records_error_and_keeps_successes(tmp_path, monkeypatch):
    path = ready_long_project(tmp_path, segments=[
        {"start": 100, "end": 140, "hook": "one", "overall": 9},
        {"start": 400, "end": 440, "hook": "two", "overall": 9}])

    def fail(*args, **kwargs):
        raise RuntimeError("404")

    monkeypatch.setattr(projects.sections, "ensure_section", fail)
    with pytest.raises(ValueError, match="failed"):
        projects.run_project(path, action="render")
    state = projects.read_project(path)
    assert state["status"] == "failed"
    assert [item["clip"] for item in state["render_errors"]] == ["001", "002"]


def test_partial_section_failure_keeps_outputs_for_retry(tmp_path, monkeypatch):
    path = ready_long_project(tmp_path, segments=[
        {"start": 100, "end": 140, "hook": "one", "overall": 9},
        {"start": 400, "end": 440, "hook": "two", "overall": 9}])
    section = path / "sections" / "section001.mp4"
    section.parent.mkdir()
    section.write_bytes(b"section")

    def ensure(url, workdir, index, start, end):
        if index == 1:
            return section
        raise RuntimeError("404")

    monkeypatch.setattr(projects.sections, "ensure_section", ensure)
    monkeypatch.setattr(projects.render_clips, "ffprobe_dims",
                        lambda p: (640, 360))
    monkeypatch.setattr(projects.render_clips, "render", fake_section_render)
    state = projects.run_project(path, action="render")
    assert state["status"] == "failed"
    assert len(state["last_outputs"]) == 1
    assert len(state["render_errors"]) == 1
    assert section.exists()

    seen = []
    monkeypatch.setattr(
        projects.sections, "ensure_section",
        lambda url, workdir, index, start, end: (
            seen.append(index) or section))
    state = projects.run_project(path, action="render")
    assert seen == [2]
    assert sorted(state["last_outputs"]) == sorted(set(state["last_outputs"]))
    assert len(set(state["last_outputs"])) == 2
    assert state["status"] == "complete"
    assert state["render_errors"] == []
    assert not section.exists()


def _sentence(start, end, step=0.5):
    words, t = [], start
    while t + step < end:
        words.append({"word": "and", "start": round(t, 3), "end": round(t + step - 0.05, 3)})
        t += step
    words.append({"word": "done.", "start": round(t, 3), "end": round(end, 3)})
    return words


def test_story_render_uses_whole_sentence_boundaries_inside_75_120_s(tmp_path, monkeypatch):
    # Real project/render path for a 75-120 s story project: each clip reaches
    # render on whole words and sentences; one with no valid boundary and one
    # whose encoded file misses the minimum are kept for review, not exported.
    source = tmp_path / "video.mp4"
    source.write_bytes(b"video")
    root = tmp_path / "projects"
    state = projects.create_project(root, str(source), {
        "clip_mode": "story", "min_len": 75, "max_len": 120, "aspect": "9:16"})
    path = projects.project_path(root, state["id"])
    words = (_sentence(0.0, 30.0) + _sentence(30.5, 82.0)          # clip 1: cut at 80
             + _sentence(200.0, 260.0) + _sentence(260.5, 340.0)   # clip 2: no fit
             + _sentence(400.0, 476.0) + _sentence(480.0, 490.0))  # clip 3: encoded short
    projects.atomic_json(path / "transcript.json", {"video": str(source), "duration": 600,
                                                    "words": words})
    projects.atomic_json(path / "segments.json", [
        {"start": 0.0, "end": 80.0, "hook": "one", "overall": 9},
        {"start": 200.0, "end": 300.0, "hook": "two", "overall": 8},
        {"start": 400.0, "end": 476.2, "hook": "three", "overall": 7}])
    monkeypatch.setattr(projects.render_clips, "ffprobe_dims", lambda p: (1920, 1080))
    seen = []

    def render(segment, *args, **kwargs):
        seen.append((segment["start"], segment["end"], kwargs["duration_limits"]))
        if segment["start"] >= 400:
            raise projects.render_clips.DurationError(
                "Rendered story clip is 74.98s, under the 75s minimum; not exported, "
                "needs review.")
        return fake_render(segment, *args, **kwargs)

    monkeypatch.setattr(projects.render_clips, "render", render)
    state = projects.run_project(path, action="render")
    assert seen[0] == (0.0, 82.2, (75.0, 120.0)), "sentence finished, not cut at 80 s"
    assert [s[0] for s in seen] == [0.0, 400.0], "the clip with no valid boundary never renders"
    assert 75 <= seen[1][1] - seen[1][0] <= 120
    errors = {e["clip"]: e for e in state["render_errors"]}
    assert len(state["last_outputs"]) == 1 and len(errors) == 2
    assert all(e["needs_review"] for e in errors.values())
    assert any("No complete-sentence ending fits 75-120 s" in e["error"]
               for e in errors.values())
    assert any("under the 75s minimum" in e["error"] for e in errors.values())
