"""推送只用隔离的新闻池，替换网络边界，禁止发真实通知。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qs

import pytest
from helpers import (
    pin_clock,
    prepared_run,
    read_json_file,
    sample_enriched,
    sample_triage,
    started_run,
    write_enriched,
    write_triage,
)
from viewer_helpers import CREATED, hex_id, item_doc

from newsdigest import brief, channels, cli, net
from newsdigest.files import write_json_atomic
from newsdigest.pool import Pool, build_manifest, commit_run, load_run
from newsviewer import poolread

# 只取协议文档中用来判定受理的字段，不收集含用户标识、readkey 等的真实推送回执。
# https://sct.ftqq.com/docs/integrations/python/ 和 https://doc.max.ft07.com/api/compat/
# https://github.com/Finb/bark-server/blob/master/router.go
WECHAT_OK = net.Response("", 200, "application/json", b'{"code":0,"data":{"errno":0}}')
WECHAT_REJECTED = net.Response("", 200, "application/json", b'{"code":1}')
BARK_OK = net.Response("", 200, "application/json", b'{"code":200}')


@pytest.fixture
def pool(tmp_path: Path) -> Path:
    root = tmp_path / "pool"
    assert cli.main(["init"]) == 0
    return root


@pytest.fixture
def post(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock(return_value=WECHAT_OK)
    monkeypatch.setattr(net, "http_post", mock)
    return mock


def _set_wechat_key(pool: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    key = "SCT" + pool.parent.name
    monkeypatch.setenv("SERVERCHAN_SENDKEY", key)
    return key


def _wechat_messages(post: Mock) -> list[tuple[str, str]]:
    forms = (parse_qs(call.args[1].decode()) for call in post.call_args_list)
    return [(form["title"][0], form["desp"][0]) for form in forms]


def configure(pool: Path, **cfg: Any) -> None:
    path = pool / "profile" / "config.json"
    profile = read_json_file(path)
    profile["push"] = cfg
    write_json_atomic(path, profile)


def ready(pool: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> Path:
    run = prepared_run(pool, monkeypatch, *args)
    write_triage(run, sample_triage(run))
    assert cli.main(["leads", "--run", str(run), "--no-fetch"]) == 0
    write_enriched(run, sample_enriched(run))
    return run


@pytest.fixture
def wechat_run(pool: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """用阅读器测试中的条目构造较长的新闻池，保留默认推送配置。"""
    pin_clock(monkeypatch, datetime.fromisoformat(CREATED))
    run_dir = started_run(pool, "--only", "none", "--hours", "48")
    run = load_run(run_dir)
    docs = [
        item_doc(
            hex_id(n),
            f"语音专题第{n}期",
            run_id=run_dir.name,
            collected_at=run["created_at"],
            source_name=f"来源{n}",
            summary=f"第{n}场实时对话演示。",
            synopsis=f"第{n}组录音。" + "系统在朗读时持续听取用户的纠正，并调整后续操作。" * 5,
            key_points=[f"样本{n}的{point}" for point in ("响应延迟", "打断时机", "任务完成率")],
            why_it_matters=f"场景{n}能检验并发处理能力。",
            tags=[f"标签{n}", "语音交互"],
        )
        for n in range(1, 9)
    ]
    docs[-1]["related"] = [
        {
            "id": hex_id(9),
            "title": "合作方公布对照实验",
            "source_name": "实验室周刊",
            "url": "https://example.com/experiment",
            "published_at": docs[-1]["published_at"],
            "language": "zh",
        }
    ]
    manifest = build_manifest(run, docs, {}, run["created_at"])
    commit_run(Pool(pool), run_dir, run, docs, manifest, [(doc["id"], "kept") for doc in docs])
    _set_wechat_key(pool, monkeypatch)
    return run_dir


@pytest.fixture
def split_run(wechat_run: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(brief, "SERVERCHAN_BODY_BYTES", 2048)
    return wechat_run


def _assert_reader_details(pool: Path, run_dir: Path, text: str) -> None:
    run = poolread.read_finalized_run(run_dir)
    assert run is not None and len(run.entries) > 5
    offset = 0
    for entry in run.entries:
        item = poolread.load_item(pool, entry)
        assert item is not None
        assert text.count(item["source"]["url"]) == 1
        offset = text.index(item["title_zh"], offset) + len(item["title_zh"])
        for value in (
            item["summary"],
            item["synopsis"],
            *item["key_points"],
            item["why_it_matters"],
            item["source"]["name"],
        ):
            assert value in text
        assert item["tags"] and all(tag not in text for tag in item["tags"])
        for related in item["related"]:
            assert all(related[field] in text for field in ("title", "source_name", "url"))


def test_default_wechat_includes_every_story_without_tag_lines(
    pool: Path, wechat_run: Path, post: Mock
) -> None:
    assert cli.main(["push", "--run", str(wechat_run)]) == 0
    [(title, body)] = _wechat_messages(post)
    assert title == "AI｜10月22日 09:00" and "共 8 条" in body
    _assert_reader_details(pool, wechat_run, body)


def test_long_wechat_retries_only_unaccepted_parts(pool: Path, split_run: Path, post: Mock) -> None:
    command = ["push", "--run", str(split_run)]
    post.side_effect = [WECHAT_OK, WECHAT_REJECTED]
    assert cli.main(command) == 6
    assert post.call_count == 2
    post.side_effect = None
    assert cli.main(command) == 0
    bodies = [body for _, body in _wechat_messages(post)]
    assert len(bodies) >= 4 and bodies[1] == bodies[2]
    assert all(len(body.encode()) <= brief.SERVERCHAN_BODY_BYTES for body in bodies)
    _assert_reader_details(pool, split_run, "\n".join([bodies[0], *bodies[2:]]))
    assert cli.main(command) == 0
    assert post.call_count == len(bodies)


def test_long_wechat_unknown_part_blocks_retry_and_changes(
    split_run: Path, pool: Path, post: Mock
) -> None:
    post.side_effect = [WECHAT_OK, TimeoutError()]
    command = ["push", "--run", str(split_run)]
    assert cli.main(command) == 6
    assert cli.main(command) == 6
    configure(pool, top_n=1)
    assert cli.main(command) == 6
    assert post.call_count == 2
    folder = pool / "push" / split_run.name / "serverchan"
    assert (folder / "digest-part-1.sent").is_file()
    assert (folder / "digest-part-2.pending").is_file()
    assert not (folder / "digest.sent").exists()


@pytest.mark.parametrize(("receipt", "status"), [("digest.sent", 0), ("digest.pending", 6)])
def test_existing_whole_digest_receipt_blocks_all_parts(
    pool: Path, split_run: Path, post: Mock, receipt: str, status: int
) -> None:
    marker = pool / "push" / split_run.name / "serverchan" / receipt
    marker.parent.mkdir(parents=True)
    marker.touch()
    assert cli.main(["push", "--run", str(split_run)]) == status
    post.assert_not_called()
    assert marker.exists()


def test_preview_needs_no_key_and_hides_search_criteria(
    pool: Path, monkeypatch: pytest.MonkeyPatch, post: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    run = ready(pool, monkeypatch, "--focus", "内部筛选规则", "--query", "内部检索词")
    command = ["push", "--run", str(run)]
    assert cli.main([*command, "--dry-run"]) == 1
    assert cli.main(["finalize", "--run", str(run)]) == 0
    capsys.readouterr()
    assert cli.main([*command, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "preview (serverchan): 新闻简报｜10月20日" in out
    assert "内部筛选规则" not in out and "内部检索词" not in out
    assert "Anthropic" in out and "原文" in out
    assert not (pool / "push").exists()
    assert cli.main(command) == 1
    assert "SERVERCHAN_SENDKEY" in capsys.readouterr().err
    post.assert_not_called()


def test_auto_wechat_and_manual_retry_are_idempotent(
    pool: Path, monkeypatch: pytest.MonkeyPatch, post: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(pool, auto=True, top_n=2)
    key = _set_wechat_key(pool, monkeypatch)
    run = ready(pool, monkeypatch, "--push-topic", "Voice AI")
    assert cli.main(["finalize", "--run", str(run)]) == 0
    out = capsys.readouterr().out
    assert "wechat push: accepted by serverchan (1)" in out
    assert out.splitlines()[-1].endswith(f"nv.py up --run {run.name}")
    before = {p: p.read_bytes() for p in run.rglob("*") if p.is_file()}
    assert cli.main(["push", "--run", str(run)]) == 0
    assert cli.main(["finalize", "--run", str(run)]) == 0
    assert before == {p: p.read_bytes() for p in run.rglob("*") if p.is_file()}
    post.assert_called_once()
    url, body, content_type, _ = post.call_args.args
    assert url == f"https://sctapi.ftqq.com/{key}.send"
    assert content_type == "application/x-www-form-urlencoded"
    fields = parse_qs(body.decode())
    assert fields.keys() == {"channel", "title", "desp"} and fields["channel"] == ["9"]
    assert fields["title"] == ["Voice AI｜10月20日"]
    text = fields["desp"][0]
    assert text.index("OpenAI") < text.index("Anthropic")
    assert "英伟达" not in text and "reuters.com" in text and "127.0.0.1" not in text
    assert (pool / "push" / run.name / "serverchan" / "digest.sent").exists()
    assert key not in out + capsys.readouterr().out
    assert not any(key.encode() in p.read_bytes() for p in pool.rglob("*") if p.is_file())


def test_adhoc_push_uses_current_tag_filter_without_showing_tags(
    pool: Path, monkeypatch: pytest.MonkeyPatch, post: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(pool, auto=True)
    _set_wechat_key(pool, monkeypatch)
    run = ready(pool, monkeypatch, "--focus", "内部筛选规则")
    assert cli.main(["finalize", "--run", str(run)]) == 0
    assert "wechat push: skipped (ad hoc run)" in capsys.readouterr().out
    post.assert_not_called()

    # 原运行包含 AI 和半导体，筛选后只剩 AI。
    configure(pool, tags=["推理优化"])
    assert cli.main(["push", "--run", str(run)]) == 0
    [(title, text)] = _wechat_messages(post)
    assert title == "AI｜10月20日"
    assert "OpenAI" in text and text.count("[原文](") == 1
    assert "推理优化" not in text and "标签" not in text


@pytest.mark.parametrize(
    ("enabled_at_start", "reason"),
    [(False, "automatic push disabled"), (True, "push profile changed")],
)
def test_disabled_push_skips_even_with_a_key(
    pool: Path,
    monkeypatch: pytest.MonkeyPatch,
    post: Mock,
    capsys: pytest.CaptureFixture[str],
    enabled_at_start: bool,
    reason: str,
) -> None:
    _set_wechat_key(pool, monkeypatch)
    configure(pool, auto=enabled_at_start)
    run = ready(pool, monkeypatch)
    configure(pool, auto=False)
    assert cli.main(["finalize", "--run", str(run)]) == 0
    assert f"wechat push: skipped ({reason})" in capsys.readouterr().out
    post.assert_not_called()


def test_empty_or_filtered_digest_skips_auto_and_manual_push(
    pool: Path, monkeypatch: pytest.MonkeyPatch, post: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(pool, auto=True, min_importance=0.9)
    _set_wechat_key(pool, monkeypatch)
    run = ready(pool, monkeypatch)
    assert cli.main(["finalize", "--run", str(run)]) == 0
    assert "wechat push: skipped (no matching items)" in capsys.readouterr().out
    monkeypatch.delenv("SERVERCHAN_SENDKEY")
    assert cli.main(["push", "--run", str(run)]) == 0
    repeat = prepared_run(pool, monkeypatch)
    assert "wechat push: skipped (empty digest)" in capsys.readouterr().out
    assert cli.main(["push", "--run", str(repeat)]) == 0
    post.assert_not_called()
    assert not (pool / "push").exists()


def test_retry_and_correction_do_not_repeat_accepted_alerts(
    pool: Path, monkeypatch: pytest.MonkeyPatch, post: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(pool, auto=True, alerts=True, alert_threshold=0.8, min_importance=0.7)
    run = ready(pool, monkeypatch)
    key = _set_wechat_key(pool, monkeypatch)
    post.side_effect = [WECHAT_OK, WECHAT_REJECTED, WECHAT_OK, WECHAT_OK]
    assert cli.main(["finalize", "--run", str(run)]) == 0
    out = capsys.readouterr().out
    assert "news saved" in out and key not in out and "next: open the viewer" in out
    assert "wechat push: partial (1 accepted; failed)" in out
    command = ["push", "--run", str(run)]
    assert cli.main(command) == 0
    assert cli.main([*command, "--correction"]) == 0
    alert, digest, retry, correction = [body for _, body in _wechat_messages(post)]
    assert "OpenAI" in alert and "Anthropic" not in alert
    assert "Anthropic" in digest and "OpenAI" not in digest and "英伟达" not in digest
    assert digest == retry
    assert "Anthropic" in correction and "OpenAI" not in correction


def test_timeout_does_not_cause_duplicate_push(
    pool: Path, monkeypatch: pytest.MonkeyPatch, post: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(pool, auto=True)
    key = _set_wechat_key(pool, monkeypatch)
    post.side_effect = TimeoutError(key)
    run = ready(pool, monkeypatch)
    assert cli.main(["finalize", "--run", str(run)]) == 0
    out = capsys.readouterr().out
    assert "wechat push: delivery unknown" in out and key not in out
    assert "next: open the viewer" in out
    assert cli.main(["push", "--run", str(run)]) == 6
    post.assert_called_once()
    assert "digest.pending" in capsys.readouterr().err
    assert (pool / "push" / run.name / "serverchan" / "digest.pending").exists()


def test_historical_daily_run_requires_manual_push(
    pool: Path, monkeypatch: pytest.MonkeyPatch, post: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(pool, auto=True)
    _set_wechat_key(pool, monkeypatch)
    run = ready(pool, monkeypatch, "--until", "2026-10-20T23:59:00+08:00", "--push-topic", "技术")
    assert cli.main(["finalize", "--run", str(run)]) == 0
    assert "wechat push: skipped (historical window)" in capsys.readouterr().out
    post.assert_not_called()
    command = ["push", "--run", str(run)]
    override = [*command, "--topic", "Voice AI"]
    assert cli.main([*override, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert cli.main(override) == 0
    [(title, body)] = _wechat_messages(post)
    assert title == "Voice AI｜10月20日 23:59" and title in preview
    assert "2026-10-20" in body
    assert cli.main([*command, "--dry-run"]) == 0
    assert "preview (serverchan): 技术｜10月20日 23:59" in capsys.readouterr().out
    post.assert_called_once()


def test_cannot_forward_wechat_key_to_bark(
    pool: Path, monkeypatch: pytest.MonkeyPatch, post: Mock
) -> None:
    configure(pool, channel="bark")
    monkeypatch.setenv("BARK_DEVICE_KEY", "SCT" + pool.parent.name)
    assert cli.main(["push", "--test"]) == 1
    post.assert_not_called()


def test_bark_test_and_auto_digest_never_report_wechat_delivery(
    pool: Path, monkeypatch: pytest.MonkeyPatch, post: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(pool, auto=True, channel="bark", bark_key_env="BARK_OTHER_KEY")
    assert cli.main(["push", "--test", "--dry-run"]) == 0
    monkeypatch.setenv("BARK_OTHER_KEY", pool.parent.name)
    post.return_value = BARK_OK
    assert cli.main(["push", "--test", "--topic", "Voice AI"]) == 1
    assert cli.main(["push", "--test", "--correction"]) == 1
    post.assert_not_called()
    assert cli.main(["push", "--test"]) == 0
    url, data, content_type, _ = post.call_args.args
    assert url == "https://api.day.app/push"
    assert content_type == "application/json"
    assert json.loads(data)["device_key"] == pool.parent.name
    assert not list((pool / "runs").iterdir())

    capsys.readouterr()
    run = ready(pool, monkeypatch)
    assert cli.main(["finalize", "--run", str(run)]) == 0
    out = capsys.readouterr().out
    assert "push accepted by bark" in out and "wechat push: skipped (Bark selected)" in out
    assert post.call_count == 2
    assert "reuters.com" in json.loads(post.call_args.args[1])["url"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"{}", None),
        (b"[]", None),
        (b'{"code":false}', None),
        (b'{"code":1}', False),
        (b'{"code":0,"data":{"errno":1}}', False),
    ],
)
def test_unknown_receipt_is_distinct_from_rejection(body: bytes, expected: bool | None) -> None:
    response = net.Response("", 200, "", body)
    for channel in ("serverchan", "bark"):
        assert channels._accepted(response, channel) is expected


def test_no_service_error_or_credential_in_output_or_on_disk(
    pool: Path, post: Mock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    key = _set_wechat_key(pool, monkeypatch)
    post.side_effect = [
        net.Response("", 200, "", key.encode()),
        net.Response("", 403, "", key.encode()),
        ValueError(key),
    ]
    for _ in range(3):
        assert cli.main(["push", "--test"]) == 6
        output = capsys.readouterr()
        assert key not in output.out + output.err
    assert not list(pool.rglob("nd-error.log"))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SERVERCHAN_SENDKEY", None),
        ("SERVERCHAN_SENDKEY", ""),
        ("SERVERCHAN_SENDKEY", "  \t "),
        ("NEWS_SERVERCHAN_KEY", None),
    ],
)
def test_missing_key_skips_before_rendering_or_recording(
    pool: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    post: Mock,
    name: str,
    value: str | None,
) -> None:
    configure(pool, auto=True, serverchan_key_env=name)
    if name != "SERVERCHAN_SENDKEY":
        _set_wechat_key(pool, monkeypatch)
    if value is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)
    run = ready(pool, monkeypatch)
    render = Mock()
    monkeypatch.setattr("newsdigest.push.render_briefs", render)
    capsys.readouterr()
    assert cli.main(["finalize", "--run", str(run)]) == 0
    out = capsys.readouterr().out
    assert f"wechat push: skipped ({name} missing)" in out and "next: open the viewer" in out
    assert "warning: push" not in out and "manual command" not in out
    assert load_run(run)["status"] == "finalized"
    assert not (pool / "push").exists()
    post.assert_not_called()
    render.assert_not_called()


def test_status_reports_key_presence_only(
    pool: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(pool, auto=True)
    assert cli.main(["status"]) == 0
    assert "SERVERCHAN_SENDKEY missing" in capsys.readouterr().out
    key = _set_wechat_key(pool, monkeypatch)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "SERVERCHAN_SENDKEY set" in out and key not in out


def test_explicit_correction_keeps_original_receipt_and_sends_only_once(
    wechat_run: Path, pool: Path, post: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    original = ["push", "--run", str(wechat_run)]
    correction = [*original, "--correction"]
    assert cli.main(correction) == 1
    post.assert_not_called()
    configure(pool, top_n=5)
    assert cli.main(original) == 0
    folder = pool / "push" / wechat_run.name / "serverchan"
    sent = folder / "digest.sent"
    original_stat = sent.stat()
    configure(pool, top_n=None)
    assert cli.main(original) == 0
    post.assert_called_once()
    pending = folder / "digest.pending"
    pending.touch()
    assert cli.main(correction) == 6
    pending.unlink()
    capsys.readouterr()
    assert cli.main([*correction, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert not list(folder.glob("digest-correction*"))
    post.assert_called_once()
    assert cli.main(correction) == 0
    assert cli.main(correction) == 0
    assert cli.main(original) == 0
    assert post.call_count == 2
    assert sent.stat() == original_stat
    assert (folder / "digest-correction.sent").is_file()
    title, body = _wechat_messages(post)[-1]
    assert title == "AI 修正版｜10月22日 09:00" and title in preview
    assert "共 8 条" in body and body.count("为什么重要") == 8


def test_wechat_missing_detail_like_viewer_and_unsafe_path_rejected(
    wechat_run: Path, pool: Path, post: Mock
) -> None:
    manifest = wechat_run / "manifest.json"
    data = read_json_file(manifest)
    first = data["items"][0]
    (pool / "items" / first["file"]).unlink()
    first.pop("category")
    write_json_atomic(manifest, data)
    command = ["push", "--run", str(wechat_run)]
    assert cli.main(command) == 0
    [(title, text)] = _wechat_messages(post)
    assert title == "新闻简报｜10月22日 09:00"
    assert first["summary"] in text and "条目文件缺失" in text
    assert "为什么重要" in text
    first["file"] = "../profile/config.json"
    write_json_atomic(manifest, data)
    assert cli.main([*command, "--dry-run"]) == 1
    post.assert_called_once()


def test_legacy_tie_breaks_match_reader_without_changing_alert_ranks(
    wechat_run: Path, pool: Path, post: Mock
) -> None:
    manifest = wechat_run / "manifest.json"
    data = read_json_file(manifest)
    entries = data["items"]
    entries.reverse()
    for rank, entry in enumerate(entries, 1):
        entry["rank"] = rank
        # 2.0 的清单没有 file 字段。
        (pool / "items" / entry.pop("file")).rename(pool / "items" / f"{entry['id']}.json")
    write_json_atomic(manifest, data)
    configure(pool, alerts=True, alert_threshold=0.5, top_n=1)
    assert cli.main(["push", "--run", str(wechat_run)]) == 0
    [(_, text)] = _wechat_messages(post)
    assert "第1组录音" in text and "第8组录音" not in text
    assert (pool / "push" / wechat_run.name / "serverchan" / "alert-8.sent").exists()
