"""push：从已入库的运行生成手机简报，发送记录与新闻文件分开存放。"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import channels
from .brief import Brief, render_briefs
from .config import load_settings
from .console import say, warn
from .errors import PushFailed, UsageError
from .files import read_json, write_text_atomic
from .normalize import from_iso
from .paths import resolve_pool
from .pool import (
    KIND_DAILY,
    MANIFEST_FILE,
    STATUS_FINALIZED,
    Pool,
    load_item,
    news_order,
    open_run,
    pool_of,
)


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("push", help="send a finalized digest to WeChat or iPhone")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--run", help="finalized run directory")
    source.add_argument("--test", action="store_true", help="send one test without reading news")
    p.add_argument("--pool", help="pool directory for --test")
    p.add_argument("--profile", help="use this profile instead of the run's profile")
    p.add_argument("--topic", help="override the public WeChat topic for this push --run")
    p.add_argument("--dry-run", action="store_true", help="preview only, without keys or network")
    p.add_argument(
        "--correction", action="store_true", help="send one revised copy of an accepted digest"
    )
    p.set_defaults(handler=cmd_push)


def cmd_push(args: argparse.Namespace) -> int:
    if args.correction and not args.run:
        raise UsageError("--correction requires push --run")
    if args.topic is not None and not args.run:
        raise UsageError("--topic requires push --run")
    if args.run and args.pool:
        raise UsageError("push --run uses the run's pool; --pool is only for --test")
    if args.test:
        profile = (
            Path(args.profile).expanduser()
            if args.profile
            else Pool(resolve_pool(args.pool)).profile_dir
        )
        settings = load_settings(profile)
        brief = Brief("新闻池 · 推送测试", "如果你能看到这条消息，新闻简报就可以发到这里了。")
        if args.dry_run:
            _preview(settings["push"]["channel"], brief)
        else:
            channels.send(brief, settings)
            say(f"test accepted by {settings['push']['channel']}")
    else:
        run_dir, run = open_run(args.run)
        if run["status"] != STATUS_FINALIZED:
            raise UsageError("push requires a finalized run; check the run with nd.py status")
        profile = args.profile or run.get("profile_dir") or pool_of(run_dir).profile_dir
        settings = load_settings(Path(profile).expanduser())
        topic = args.topic or run.get("push_topic", "")
        _dispatch(run_dir, settings, args.dry_run, topic=topic, correction=args.correction)
    if args.dry_run:
        say("next: review the preview; nothing was sent")
    else:
        say("next: check your phone for any accepted notifications")
    return 0


@dataclass
class _Progress:
    """只计本次实际获受理的消息，多段简报的汇总标记不计数。"""

    accepted: int = 0
    already_sent: bool = False

    def summary(self, error: str = "") -> str:
        if error:
            if self.accepted:
                return f"partial ({self.accepted} accepted; {error})"
            return error
        if self.accepted:
            return f"accepted by serverchan ({self.accepted})"
        if self.already_sent:
            return "skipped (already accepted)"
        return "skipped (no matching items)"


def after_finalize(run_dir: Path, run: dict[str, Any], *, has_items: bool) -> str:
    """入库完成后尝试自动推送，返回本次微信结果。失败不影响阅读器。"""
    if not has_items:
        return "skipped (empty digest)"
    cfg = run["settings"].get("push")
    if not isinstance(cfg, dict) or cfg.get("auto") is not True:
        return "skipped (automatic push disabled)"
    if run["kind"] != KIND_DAILY:
        return "skipped (ad hoc run)"
    if run["window"]["end"] != run["created_at"]:
        return "skipped (historical window)"
    progress = _Progress()
    try:
        # 运行期间可能已关闭推送或切换渠道，不能凭旧快照对外发消息。
        settings = load_settings(Path(run["profile_dir"]))
        if settings["push"] != cfg:
            return "skipped (push profile changed)"
        # 自动推送是可选步骤。缺少微信密钥时不排版、不创建发送记录、不要求补发。
        if cfg["channel"] == "serverchan" and not channels.key_is_set(cfg):
            return f"skipped ({cfg['serverchan_key_env']} missing)"
        _dispatch(run_dir, settings, False, topic=run.get("push_topic", ""), progress=progress)
    except channels.DeliveryUnknown as exc:
        warn(f"push: {exc}; news saved; check delivery before retrying")
        return _wechat_result(cfg, progress, "delivery unknown")
    except (PushFailed, UsageError) as exc:
        warn(f"push: {exc}; news saved; manual command: push --run {run_dir}")
        return _wechat_result(cfg, progress, "failed")
    except Exception as exc:
        warn(f"push: {type(exc).__name__}; news saved; check delivery before retrying")
        return _wechat_result(cfg, progress, "delivery unknown")
    return _wechat_result(cfg, progress)


def _wechat_result(cfg: dict[str, Any], progress: _Progress, error: str = "") -> str:
    if cfg["channel"] != "serverchan":
        return "skipped (Bark selected)"
    return progress.summary(error)


def _messages(
    run_dir: Path, settings: dict[str, Any], *, topic: str, correction: bool = False
) -> list[tuple[str, list[Brief]]]:
    pool = pool_of(run_dir)
    cfg = settings["push"]
    channel = cfg["channel"]
    tags = set(cfg["tags"])
    limit = cfg["top_n"]
    messages: list[tuple[str, list[Brief]]] = []
    digest: list[dict[str, Any]] = []
    try:
        manifest = read_json(run_dir / MANIFEST_FILE)
        if manifest["run_id"] != run_dir.name or not isinstance(manifest["items"], list):
            raise ValueError
        end = from_iso(manifest["window"]["end"])
        chosen = 0
        for entry in sorted(manifest["items"], key=news_order):
            # 旧快讯的回执仍按原清单排名识别。
            rank = int(entry["rank"])
            score = entry["importance"]
            if score < cfg["min_importance"]:
                continue
            if channel == "serverchan" or tags:
                item = load_item(pool, entry)
                if item is None:
                    warn(f"item {rank}: detail unavailable; using manifest only")
                if tags and (not item or not tags.intersection(item.get("tags", []))):
                    continue
                if channel == "serverchan":
                    # 标签只用于本地筛选，排版时只传微信卡片和正文需要的字段。
                    entry = _reader_entry(entry, item)
            chosen += 1
            if cfg["alerts"] and score >= cfg["alert_threshold"]:
                if not correction:
                    alert = render_briefs(channel, [entry], end, topic=topic, alert=True)
                    messages.append((f"alert-{rank}", alert))
            else:
                digest.append(entry)
            if limit is not None and chosen >= limit:
                break
        if digest:
            name = "digest-correction" if correction else "digest"
            briefs = render_briefs(channel, digest, end, topic=topic, correction=correction)
            messages.append((name, briefs))
    except (KeyError, ValueError, TypeError, AttributeError, OSError) as exc:
        raise UsageError(
            f"cannot read the digest in {run_dir}; check manifest.json and items"
        ) from exc
    return messages


def _reader_entry(entry: dict[str, Any], item: dict[str, Any] | None) -> dict[str, Any]:
    fields = ("title_zh", "summary", "importance", "source_name", "published_at", "url")
    row = {key: entry[key] for key in fields}
    row["category"] = entry.get("category", "")
    if item is None:
        return {**row, "missing": True}
    for key in (
        "title",
        "title_zh",
        "summary",
        "synopsis",
        "key_points",
        "why_it_matters",
        "published_at",
        "flags",
        "related",
    ):
        if key in item:
            row[key] = item[key]
    source = item.get("source", {})
    row["source_name"] = source.get("name", row["source_name"])
    row["url"] = source.get("url", row["url"])
    return row


def _dispatch(
    run_dir: Path,
    settings: dict[str, Any],
    dry_run: bool,
    *,
    topic: str,
    correction: bool = False,
    progress: _Progress | None = None,
) -> None:
    progress = progress or _Progress()
    channel = settings["push"]["channel"]
    folder = pool_of(run_dir).root / "push" / run_dir.name / channel
    if correction:
        if not (folder / "digest.sent").is_file():
            raise UsageError("--correction requires an accepted digest on the same channel")
        if any(folder.glob("*.pending")):
            raise PushFailed(f"push pending in {folder}; check delivery before retrying")
    messages = _messages(run_dir, settings, topic=topic, correction=correction)
    if not messages:
        say("push skipped: no matching items")
        return
    for name, briefs in messages:
        if dry_run:
            for brief in briefs:
                _preview(channel, brief)
        else:
            try:
                _send_once(folder, name, briefs, settings, progress)
            except OSError:
                raise channels.DeliveryUnknown(
                    "cannot update push receipts; check permissions and delivery"
                ) from None


def _preview(channel: str, brief: Brief) -> None:
    say(f"preview ({channel}): {brief.title}")
    for line in brief.body.splitlines():
        say(f"  {line}")
    if brief.url:
        say(f"  link: {brief.url}")


def _send_once(
    folder: Path, name: str, briefs: list[Brief], settings: dict[str, Any], progress: _Progress
) -> None:
    # 用排他创建避免两个进程同时发送。若进程中途退出，留 pending 供用户核对。
    sent = folder / f"{name}.sent"
    pending = folder / f"{name}.pending"
    folder.mkdir(parents=True, exist_ok=True)
    try:
        pending.touch(exist_ok=False)
    except FileExistsError:
        raise channels.DeliveryUnknown(
            f"push pending: {pending}; check delivery before retrying"
        ) from None
    if sent.exists():
        progress.already_sent = True
        pending.unlink()
        say(f"push skipped: {name} already accepted by {folder.name}")
        return
    try:
        plan = folder / f"{name}.parts"
        if len(briefs) > 1 or plan.exists():
            _send_parts(folder, name, briefs, settings, plan, progress)
        else:
            channels.send(briefs[0], settings)
            progress.accepted += 1
    except channels.DeliveryUnknown as exc:
        if len(briefs) > 1:
            # 具体分段已保留自己的 pending，不能再把整份简报标成待确认。
            pending.unlink()
            raise
        raise channels.DeliveryUnknown(f"{exc}; pending: {pending}") from None
    except (UsageError, PushFailed):
        pending.unlink()
        raise
    pending.rename(sent)
    say(f"push accepted by {folder.name}: {name}")


def _send_parts(
    folder: Path,
    name: str,
    briefs: list[Brief],
    settings: dict[str, Any],
    plan: Path,
    progress: _Progress,
) -> None:
    # 只保存分段内容的摘要值。部分成功后更改了筛选或排版，不能按旧序号跳过新内容。
    data = json.dumps([(b.title, b.body, b.url) for b in briefs], ensure_ascii=False)
    fingerprint = hashlib.sha256(data.encode()).hexdigest()
    if plan.exists():
        if plan.read_text(encoding="utf-8") != fingerprint:
            raise PushFailed(f"push parts changed: {name}; check delivery before retrying")
    else:
        write_text_atomic(plan, fingerprint)
    for i, brief in enumerate(briefs, start=1):
        _send_once(folder, f"{name}-part-{i}", [brief], settings, progress)
