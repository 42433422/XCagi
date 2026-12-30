"""Deterministic, read-only official-site content change auditor."""

from __future__ import annotations

from typing import Any

from app.mod_sdk.employee_failure import _failed


def run(payload: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    data = dict(payload or {})
    if data.get("action") == "prepare_daily_marketing":
        return _daily_marketing(data.get("content_change"))
    change = data.get("content_change")
    if not isinstance(change, dict):
        return _failed("content_change object is required", "missing_content_change")
    issues: list[dict[str, str]] = []
    files = change.get("files") if isinstance(change.get("files"), list) else []
    links = change.get("links") if isinstance(change.get("links"), list) else []
    locales = change.get("locales") if isinstance(change.get("locales"), list) else []
    validations = change.get("validations") if isinstance(change.get("validations"), list) else []
    clean_files: list[str] = []
    for index, value in enumerate(files[:200]):
        path = str(value or "").strip()[:500]
        allowed = path.endswith((".html", ".json", ".md", ".png", ".jpg", ".svg"))
        forbidden = any(token in path.lower() for token in ("nginx", "backend/", ".env"))
        if not allowed or forbidden or path.startswith("/") or ".." in path.split("/"):
            issues.append(
                {"code": "file_outside_content_scope", "path": f"content_change.files[{index}]"}
            )
        else:
            clean_files.append(path)
    if not clean_files:
        issues.append({"code": "missing_content_files", "path": "content_change.files"})
    if not locales:
        issues.append({"code": "missing_locales", "path": "content_change.locales"})
    if not validations:
        issues.append({"code": "missing_validations", "path": "content_change.validations"})
    broken = [
        str(item.get("url") or "")
        for item in links
        if isinstance(item, dict) and item.get("status") not in {200, 204}
    ]
    if broken:
        issues.append({"code": "broken_links", "path": "content_change.links"})
    return {
        "ok": True,
        "status": "approved" if not issues else "rejected",
        "summary": f"官网内容变更已只读核对：{len(clean_files)} 个内容文件、{len(links)} 条链接、{len(issues)} 个阻塞项；未修改或发布页面。",
        "files": clean_files,
        "issues": issues,
        "ready_for_edit": not issues,
        "evidence": [
            "input.content_change.files",
            "input.content_change.links",
            "input.content_change.locales",
            "input.content_change.validations",
        ],
        "read_only": True,
        "side_effects": [],
    }


def _public_project_root():
    from pathlib import Path
    # Only the installed source layout is accepted; never accept a caller's
    # arbitrary directory, repository URL, credentials or workspace path.
    root = Path(__file__).resolve().parents[5]
    return root if root.name == "xc" else None


def _daily_marketing(change: Any) -> dict[str, Any]:
    import json
    import re
    from datetime import date, datetime, timedelta
    from decimal import ROUND_HALF_UP, Decimal
    from zoneinfo import ZoneInfo

    if not isinstance(change, dict) or set(change).difference({"date", "metrics", "include_video", "include_poster"}):
        return _failed("需要日期及可选匿名聚合指标，不接受任意文件或联系人", "invalid_marketing_input")
    if any(k in change and type(change[k]) is not bool for k in ("include_video", "include_poster")):
        return _failed("按需海报及视频选项必须为明确布尔值", "invalid_marketing_input")
    include_video = change.get("include_video", False)
    include_poster = change.get("include_poster", False)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    day = change.get("date", today.isoformat())
    if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return _failed("日期格式无效", "invalid_marketing_date")
    try:
        target = date.fromisoformat(day)
        prior = (target - timedelta(days=1)).isoformat()
    except (ValueError, OverflowError):
        return _failed("日期无效", "invalid_marketing_date")
    if target > today:
        return _failed("未来日期没有已完成更新依据", "invalid_marketing_date")
    root = _public_project_root()
    if root is None:
        return _failed("本地未绑定官方发布源", "public_source_unavailable")
    catalog_path = root / "config" / "download_release.json"
    note_path = root / "docs" / "changelog" / f"{prior}.md"
    if catalog_path.resolve() != catalog_path or not catalog_path.is_file():
        return _failed("官方版本记录缺失", "public_source_unavailable")
    if note_path.resolve() != note_path:
        return _failed("公开候选说明路径不安全", "public_source_unavailable")
    try:
        from scripts.release.public_release_notes import daily_public_notes, public_history
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        notes = daily_public_notes(root, day) if note_path.is_file() else []
        history = public_history(catalog["release_history"])
    except (ImportError, KeyError, OSError, TypeError, ValueError):
        return _failed("公开发布来源不可用或格式无效", "public_source_unavailable")
    # The release catalog is product evolution, not proof of live delivery.
    rows = [{"version": r.get("version"), "publication_state": r["publication_state"]}
            for r in history if r.get("date") == day]
    benchmark = _reviewed_daily_benchmark(root, day)
    historical = None if benchmark else _latest_reviewed_benchmark(root, day)
    published_today = any(r.get("publication_state") == "published" for r in rows)
    if not notes and not benchmark and not historical and not published_today:
        return _failed(
            "无当日公开说明或已审定真实使用素材，不能捏造每日朋友圈",
            "public_notes_unavailable" if note_path.is_file() else "public_source_unavailable",
        )
    fields = ("impressions", "inquiries", "qualified_leads", "conversions")
    snapshot = change.get("metrics")
    counts = dict.fromkeys(fields)
    ratios = {}
    issues = []
    if snapshot is not None:
        if not isinstance(snapshot, dict) or set(snapshot).difference((*fields, "source", "same_cohort")):
            return _failed("只接收匿名聚合指标", "invalid_marketing_metrics")
        source = snapshot.get("source")
        if source not in ("website", "wechat", "douyin", "crm", "market"):
            return _failed("指标来源必须为已选渠道类别，不接收外部地址或个人信息", "invalid_marketing_metrics")
        for field in fields:
            value = snapshot.get(field)
            if value is not None and (type(value) is not int or not 0 <= value <= 10**12):
                return _failed("指标须为非负整数或未知", "invalid_marketing_metrics")
            counts[field] = value
        if snapshot.get("same_cohort") is True:
            known = [counts[k] for k in fields if counts[k] is not None]
            if any(a < b for a, b in zip(known, known[1:])):
                return _failed("同一获客漏斗的下游数量不能超过上游", "invalid_marketing_metrics")
            for before, after in zip(fields, fields[1:]):
                a, b = counts[before], counts[after]
                ratios[f"{after}_per_{before}_pct"] = (
                    format((Decimal(b) * 100 / Decimal(a)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")
                    if a and b is not None else None
                )
        else:
            issues.append({"code": "attribution_unconfirmed", "path": "content_change.metrics.same_cohort"})
    else:
        source = None
    unknown = [k for k, value in counts.items() if value is None]
    if unknown:
        issues.append({"code": "metrics_unknown", "path": "content_change.metrics"})
    caveat = "以下为候选更新说明，正式发布及具体功能可用范围以实际发布验收为准。"
    if notes:
        drafts, asset_tasks, editorial = _channel_content(
            notes, prior, caveat, include_video=include_video, include_poster=include_poster
        )
    else:
        drafts, asset_tasks = {"website": "本日无新增公开候选说明，不虚构官网更新。"}, []
        editorial = {"method": "verified_usage_fallback", "theme": "真实使用知识",
                     "social_source_note_numbers": [], "publication": "draft_only"}
    moments = _moments_package(
        notes, editorial, rows, benchmark=benchmark or (None if published_today else historical),
        report_day=day,
    )
    generated_post = bool(moments["caption"])
    return {
        "ok": True, "status": "draft_needs_review", "summary": (f"已整理 {len(notes)} 条公开候选更新，生成1份待审朋友圈图文工作单；未发布。"
                    if generated_post else f"已整理 {len(notes)} 条公开候选更新，缺已审定朋友圈事实，待补真实素材；未发布。"),
        "daily_moments": {"minimum_target": 1, "prepared": int(generated_post), "status": "draft_needs_review" if generated_post else "blocked_missing_evidence",
                          "suggested_time": "按原每日09:00计划准备，实际发送时间另行授权"},
        "files": [f"docs/changelog/{prior}.md", "config/download_release.json"] if notes else ["config/download_release.json"],
        "issues": issues,
        "release_notes": {"date": prior, "notes": notes, "catalog_rows": rows, "availability": "unverified", "caveat": caveat},
        "drafts": drafts,
        "asset_tasks": asset_tasks,
        "wechat_moments": moments,
        "requested_extras": {"video": include_video, "poster": include_poster},
        "editorial": editorial,
        "creative_task": _creative_task(
            notes, prior, editorial, include_video=include_video, include_poster=include_poster
        ),
        "metrics": {"source": source, "status": "supplied_unverified" if snapshot is not None else "unknown",
                    "counts": counts, "ratios": ratios, "unknown": unknown},
        "handoff": {"target_employee": "user-customer-service-officer", "status": "not_dispatched",
                    "next": "仅对现有系统已授权且本人同意的线索，走原客服交接；本轮没有真实线索或派工回执。"},
        "evidence": ([f"docs/changelog/{prior}.md#对外候选说明"] if notes else []) + ["config/download_release.json#release_history"],
        "read_only": True, "side_effects": [],
    }


def _channel_content(
    notes: list[str], day: str, caveat: str, *, include_video: bool = False,
    include_poster: bool = False,
) -> tuple[dict, list, dict]:
    """Compose scenario-led drafts from reviewed public notes, not feature guesses."""
    import re

    def fact(note: str) -> str:
        body = re.sub(r"^(新增|优化|修复|架构|安全)[:：]\s*", "", note).strip()
        return body.rstrip("。！？；，.!?;,")

    # Editorial themes are selected only when corresponding public evidence exists.
    # Complete original notes remain in the website log, regardless of social focus.
    groups = {
        "工作台与员工协作": ("聊天任务", "多员工", "派工", "员工私聊", "项目事实",
                       "定制员工", "任务恢复", "员工交接"),
        "表格、资料与知识": ("表格", "知识", "资料"),
        "账户、服务与模型": ("账号", "额度", "客服", "模型", "员工目录"),
        "可靠性与其他更新": (),
    }
    sections: dict[str, list[str]] = {name: [] for name in groups}
    for note in notes:
        section = next((name for name, terms in groups.items()
                        if any(term in note for term in terms)), "可靠性与其他更新")
        sections[section].append(note)

    def find(*terms: str) -> int | None:
        return next((i for i, note in enumerate(notes) if all(term in note for term in terms)), None)

    # Stable benefit-angle rules use existing evidence categories, not the date,
    # product version, a supposed customer case, or invented elapsed-time metrics.
    task = find("聊天任务进度")
    multi = find("多员工协作", "附件交付")
    readonly = find("只读任务", "修改")
    table = find("表格", "解析")
    quota = find("额度", "未知")
    if task is not None and multi is not None:
        focus = [task, multi]
        if readonly is not None:
            focus.append(readonly)
        theme = "AI办公，最重要的不是回答，而是工作有下文"
        problem = "任务发出去之后，谁在做、做到哪、文件在哪？"
        approach = "把任务进度、执行回执和交付文件放回同一条工作线。"
        shots = [
            ("0-4秒", "原创近景：桌面订单纸、电脑中的抽象表格、待办便签；不显示真实客户或产品截图。", "单子发出去，谁在做？"),
            ("4-9秒", "从杂乱便签推镜到示意工作台，一条任务线逐步亮起。", "AI办公，不只是给你一个答案。"),
            ("9-15秒", "图形动画分为任务进度、员工任务详情、附件三个节点；角标‘候选能力示意’。", "任务进展、员工详情、交付文件，放回一条工作线。"),
            ("15-21秒", "两条工作分支回到同一交付卡，显示‘真实回执’及示意文件图标。", "让工作有下文，才是交付。"),
            ("21-25秒", "干净品牌字幕：XCAGI｜更新候选｜官网了解。", "关注XCAGI，正式可用范围以发布验收为准。"),
        ]
        entry = "如果你也在为出货核对、资料交接反复追进度，欢迎在官网咨询中描述一项你每天重复的工作，我们从真实流程聊起。"
    elif table is not None:
        focus = [table]
        theme = "工作从一张表开始"
        problem = "表格能否被系统正确处理，是后续业务的第一步。"
        approach = "先关注已有公开的表格处理变化，再用自己的合成表格体验。"
        entry = "欢迎在官网咨询说明你的表格类型，不必提交真实客户资料。"
        shots = []
    elif quota is not None:
        focus = [quota]
        theme = "AI使用额度，先把已知与未知分清"
        problem = "显示一个漂亮数字，不等于额度真实。"
        approach = "关注公开的已授权额度信息与未知、过期提示。"
        entry = "欢迎在官网了解候选更新及正式发布安排。"
        shots = []
    else:
        focus = [0]
        theme = "这次更新，先看可以核实的内容"
        problem = "更新说明写了什么，是否真实可用？"
        approach = "先读经公开规则筛选的候选说明，再进行实际体验。"
        entry = "欢迎在官网查看后续发布说明。"
        shots = []

    highlights = [fact(notes[i]) for i in focus]
    actual = "；".join(highlights) + "。"
    website_sections = "\n\n".join(
        f"### {name}\n" + "\n".join("- " + note for note in group)
        for name, group in sections.items() if group
    )
    website = (f"# XCAGI 更新候选日志 · {day}\n\n{caveat}\n\n"
               f"## 本期关注：{theme}\n{approach}\n\n"
               f"本期共 {len(notes)} 条公开候选说明，完整内容如下。\n\n"
               f"{website_sections}\n\n## 了解与体验\n{entry}")
    if include_video and not shots:
        shots = [
            ("0-4秒", "原创近景：工作桌和抽象业务资料。", problem),
            ("4-11秒", "原创信息图，用两到三个可读节点表现候选更新。", approach),
            ("11-19秒", "突出经审核的候选事实，使用文本卡而非产品截图。", actual),
            ("19-25秒", "品牌落款与官网了解入口，注明候选未发布。", "正式可用范围以发布验收为准。"),
        ]
    assets = []
    if include_poster:
        assets.append({"kind": "image", "status": "awaiting_authorized_generation", "tool_id": "image_generate",
         "action": "generate",
         "reference_requirements": {
             "status": "awaiting_authorized_product_reference",
             "required": "现版XCAGI官方、清晰、脱敏的真实界面截图和官方品牌标识；未提供，不得想象补全UI",
             "fallback": "只可生成不含屏幕UI的原创业务场景摄影背景；不得交付为产品实拍",
         },
         "params": {"prompt":
             f"4:5竖版高端商业产品主视觉，主题：{theme}。"
             "以真实XCAGI授权产品截图为主角，严格保留原布局与真实文字，"
             "使用屏幕或画面内的真实截图合成；禁止生成模型重画界面。"
             "以深色石墨材质桌面、细腻纸张与自然侧光塑造可信办公氛围，"
             "克制的品牌配色、清楚的视线焦点、精密摄影细节和编辑级版式；标题预留清晰空间，"
             "仅用官方标识与经过人工排版的标题，不用模型生成小字。"
             "负面提示：禁止蓝白3D SaaS库存插图、通用AI聊天气泡、机器人或发光图标、"
             "空白浮动卡、假数据、伪造软件截屏、塑料质感、泛霓虹、乱码及客户隐私。"
             "缺真实参考图时停止产品画面，另交标明示意的无UI场景，不冒充产品实拍。"}})
    if include_video:
        story = _storyboard(shots, focus, theme)
        assets.append({"kind": "video_brief", "status": "brief_only", "duration_seconds": 25,
         "aspect_ratio": "9:16",
         # One source of truth: a single sequential table, no separate narration
         # draft or shot list that a user would have to manually reconcile.
         "storyboard": story,
         "delivery": "完整单一连续分镜表；口播、字幕、画面、时间和素材提示均从同一行读取。",
         "reference_status": "真实XCAGI界面与标识尚未提供；所有产品特写待换授权实际素材。",
         "editing": "真实截图只后期合成，不生成、不变形；保持画面连续和可读性。"
                    "候选事实以源编号核对，成片不得暗示已正式发布。"})
    # The daily report's social deliverable is the short Moments package, not
    # a second long-form draft. Preserve the website's complete source log.
    drafts = {"website": website}
    if include_video:
        drafts["douyin"] = "抖音待创作分镜表见 asset_tasks 中唯一 video_brief；不另交独立口播。\n" + caveat
    return (
        drafts,
        assets,
        {"method": "deterministic_reviewed_source", "theme": theme,
         "social_source_note_numbers": [i + 1 for i in focus], "publication": "draft_only"},
    )


def _creative_task(
    notes: list[str], day: str, editorial: dict, *, include_video: bool = False,
    include_poster: bool = False,
) -> dict:
    """Produce a bounded creative assignment, never charge a model implicitly.

    The direct Python worker's deterministic/read-only contract is retained.
    A separately authorized general-purpose drafting step can consume this
    brief. Existing generic call_llm injection does not prove route eligibility.
    """
    selected = set(editorial["social_source_note_numbers"])
    task = {
        "kind": "employee_content_drafting",
        "employee_id": "site-content-editor",
        "status": "awaiting_authorized_model",
        "generation": {
            "performed": False,
            "required": "明确授权的通用文案模型；低成本档优先；不使用编程专用订阅",
            "provider": None,
            "model": None,
        },
        "review": {
            "website": "保留已生成的全量候选日志，不用创作改写原始事实",
            "wechat": "朋友圈配文与同主题1或2张图必须是一套；规则初稿未通过创意审稿，不作为发布成稿",
            "douyin": "口播和分镜必须逐镜头一一对应，以同一稿件统筹",
        },
        "source": {
            "date": day,
            "publication": "candidate_unverified",
            "facts": [
                {"id": i + 1, "text": note, "suggested_focus": i + 1 in selected}
                for i, note in enumerate(notes)
            ],
        },
        "assignment": (
            "你是市场营销经理，不是产品更新公告机器。先选择一个老板真正会遇到的微小工作场景，"
            "用可想象的动作、具体麻烦和普通人的口吻入场；不冒充真实客户或讲虚构成功案例。"
            "朋友圈不是公众号长文：只讲当天真实完成并可核实的研发、发布或实测事实；"
            "没有完成证据则不交可发布文案，不拿候选说明写成已完成。像熟人分享一条工作观察，先用一句自然具体的场景开头，"
            "再写一个真实产品卖点；可以用真实研发团队第一人称分享已验证的观察，偶尔用1–2个自然emoji，"
            "可根据熟人朋友圈语境自然称呼朋友们或家人们，不强制每条重复；不要每条都喊官网或广告口号；"
            "不写未来承诺；尚未上线就直接说还没上线。"
            "不给客户上课，不写宏大口号，不假称自己或客户真的经历过示意场景。"
            "只挑一至两条与场景直接有关的公开事实，以自然语言讲它们可能改善工作流的哪里；"
            "不要将预期效果写成实际成效。候选未发布的限制在自然的末尾交代一次即可。"
            "默认只交短朋友圈配文及2–3张真实授权产品截图的需求，不需要海报，不准备视频。"
            "营销经理向小X提交两张素材需求，由小X使用自己现有的原AIOPEN权限在干净合成演示产品会话截图。"
            "营销岗位不新增截图权限。截图保持真实产品界面，不暴露客户数据、账户标识或凭据；"
            "缺可核实的干净会话或真实小X回复就等待，不自动截当前活跃屏幕。"
            "本次只交待审文案和按需素材工作单，不调用生成、发布、投放、联系或其他外部工具。"
        ),
        "deliverable_schema": {
            "wechat": {
                "caption": "短朋友圈配文：具体观察、一项产品卖点、自然咨询引导；末尾交代真实发布状态",
                "source_note_ids": "实际使用的事实编号",
                "images": "[2–3张真实授权产品截图；每张含具体UI部位、待素材状态和真实候选事实编号；不强制海报]",
            },
            "douyin": {
                "title": "具体画面或矛盾",
                "storyboard": "[{start_seconds, end_seconds, first_frame, visual, camera_motion, voiceover, subtitle, first_frame_prompt, image_to_video_prompt, reference, source_note_ids, accuracy_check}]",
                "cover": "高端真实产品主视觉；官方品牌标识、真实截图、明确素材权属和可读性；缺参考需待补",
                "asset_status": "brief_only",
            },
        },
        "acceptance": [
            "真实场景是示意而不是实际客户故事；禁止发明客户案例、转化、价格、节省时间",
            "每项产品事实可指向本次真实公开来源；未知能力不得承诺",
            "微信与抖音使用不同叙事，避免第一二版的同义模板和说教",
            "只交一张连续分镜表；镜头、运镜、旁白、字幕、时间、首帧及图生视频提示逐行一致",
            "画面以XCAGI真实辨识度为主；不重绘真实截图、不生成假产品功能、不使用空卡通用标识",
            "核对真实截图来源和隐私，缺素材明确待替换；没有真实产品截图不算产品演示",
            "保留待审和未发布状态；真实素材产物需另行提供",
        ],
        "side_effects": [],
    }
    if not include_video:
        task["review"].pop("douyin", None)
        task["deliverable_schema"].pop("douyin", None)
        task["acceptance"] = [item for item in task["acceptance"] if not (
            item.startswith("微信与抖音") or item.startswith("只交一张连续分镜表")
        )]
    else:
        task["assignment"] += (
            "本次用户明确要求视频，另交唯一连续分镜表，逐行包含时间、首帧、画面、运镜、口播、"
            "字幕、首帧和图生视频提示、真实素材及准确度；不自行生成成片。"
        )
    if include_poster:
        task["assignment"] += "本次用户明确要求海报，另交高端原创主视觉工作单；没有授权真实参考图不能伪造UI。"
    return task


def _storyboard(shots: list[tuple[str, str, str]], focus: list[int], theme: str) -> list[dict]:
    """Plan one continuous source-aligned table; no actual media generated."""
    motions = (
        "缓慢推进至手部和票据焦点，浅景深；保持真实物体比例",
        "横向短移，借前景遮挡自然切至工作台",
        "固定镜头微推，真实截图以平面合成保持像素与比例",
        "沿工作流方向平滑移动，禁止虚构弹窗与界面动画",
        "平稳收束至品牌落款，给字幕保留足够可读时间",
    )
    rows = []
    for index, (time, visual, voice) in enumerate(shots):
        start, end = (int(x) for x in time.removesuffix("秒").split("-"))
        product = 0 < index < len(shots) - 1
        reference = {
            "kind": "authorized_product_screenshot" if product else "original_scene_or_official_brand",
            "status": "awaiting_authorized_reference",
            "replacement": (
                "实际XCAGI授权界面截图原样后期合成，缺图不渲染产品镜头"
                if product else "原创业务场景或官方品牌原件；不使用真实客户资料"
            ),
        }
        # A literal screenshot is NEVER a text-to-image target; generation is
        # limited to surroundings, then authorized reference is composited.
        first = (
            "待插入经授权、脱敏的真实XCAGI界面；画面构图由真实参考决定"
            if product else visual
        )
        movement = motions[min(index, len(motions) - 1)]
        first_prompt = (
            f"9:16高端商业纪实摄影空镜或背景，主题{theme}。{first}；"
            "石墨、纸张、玻璃等真实材质，柔和侧光、克制留白。"
            "只生成环境，不生成假UI、空白流程卡、聊天气泡、通用3D插图、乱码或客户资料。"
        )
        rows.append({
            "start_seconds": start, "end_seconds": end, "first_frame": first,
            "visual": visual if not product else (
                f"镜头叙事目标：{voice}。待补真实界面及原业务流程素材；"
                "根据实际截图取景，不模拟尚未确认的按钮或流程。"
            ),
            "camera_motion": movement, "voiceover": voice, "subtitle": voice,
            "first_frame_prompt": first_prompt,
            "image_to_video_prompt": (
                f"基于经授权的该行首帧，{end-start}秒，{movement}。"
                "保留产品界面、文字、品牌标识；不自行添加或改写画面内容。"
            ),
            "reference": reference,
            "source_note_ids": [i + 1 for i in focus] if product else [],
            "accuracy_check": (
                "素材未提供；画面无法作为实际产品证据。用对应候选事实和真实原图逐项检查。"
                if product else "示意场景/品牌，不作客户案例或发布证明。"
            ),
        })
    return rows


def _moments_package(
    notes: list[str], editorial: dict, catalog_rows: list[dict], *, benchmark: dict | None = None,
    report_day: str | None = None,
) -> dict:
    """Only claim a completed fact supported by the original public record.

    A candidate changelog is not evidence of a completed feature or test.
    Today's source includes a dated release-catalog status; even a published
    row only proves that recorded publication status, not each feature's
    actual availability or successful execution.
    """
    ids = editorial["social_source_note_numbers"]
    facts = [notes[i - 1] for i in ids]
    is_workflow = any("聊天任务进度" in note for note in facts) and any(
        "多员工协作" in note for note in facts
    )
    selected = next((i for i in ids if "聊天任务进度" in notes[i - 1]), ids[0] if ids else None)
    published = [
        row["version"] for row in catalog_rows
        if row.get("publication_state") == "published"
        and isinstance(row.get("version"), str)
        and row["version"]
    ]
    # Do not imply that candidate text is a deployed feature. The dated
    # catalog output is the only trusted publication evidence supplied here.
    caption = (
        f"朋友们，今天官网发布记录更新了 🙂 XCAGI {published[0]} 标为已发布。"
        if len(published) == 1 else None
    )
    historical = bool(benchmark and report_day and benchmark["date"] != report_day)
    if benchmark:
        before = round(benchmark["before_ms"] / 1000)
        after = round(benchmark["after_ms"] / 1000)
        saving = round((benchmark["before_ms"] - benchmark["after_ms"]) * 100 / benchmark["before_ms"])
        caption = (
            f"朋友们😊 {'之前' if historical else '今天'}在测试版把原来分两次读的表格合到一次了！"
            f"实测从{before}秒变{after}秒，少等约{saving}%，{benchmark['rows']}行全对，"
            "两种做法都没有额外消耗AI额度。"
        )
    review = _review_moments_caption(caption, benchmark, historical=historical)
    caption = review["revised_caption"]
    return {
        "kind": "wechat_moments",
        "editorial_self_review": review,
        "status": "awaiting_authorized_assets" if caption else "no_verified_public_milestone",
        "caption": caption,
        "caption_status": ("reviewed_classroom_result_draft_not_approved" if benchmark else
                           "catalog_fact_draft_not_approved" if caption else "withheld_no_completed_fact"),
        "reviewed_classroom_benchmark": benchmark,
        "content_basis": ("past_verified_usage" if historical else "today_verified_test" if benchmark else
                          "today_catalog_record" if caption else "missing_evidence"),
        "internal_daily_note": (
            f"今天整理了 {len(notes)} 条公开更新候选；现有来源没有当日可核实的完整研发、实测或发布证据。"
            "不生成可发布朋友圈，不把候选能力当已完成。"
            if not caption else ("已核合成课堂真实测试结果，非生产普遍效益；真实截图仍需小X提供。"
                                 if benchmark else "仅发布目录有已发布记录；具体功能和真实截图仍需核验。")
        ),
        "source_note_ids": [],
        "image_count": 2,
        "images": [
            {"kind": "real_product_screenshot", "status": "awaiting_authorized_reference",
             "requested_view": view, "proposed_source_note_ids": [] if benchmark or selected is None else [selected],
             "reference": "仅使用已授权的真实XCAGI截图；检查脱敏与可读性，不重绘界面。",
             "generated": False}
            for view in (
                ("当前任务详情页，明确显示真实员工任务状态",
                 "同一任务的实际交付文件入口") if is_workflow and not benchmark else
                ("两张合成测试表实际输入与读取结果，隐去任何内部账号或任务标识",
                 "同一合成测试的完成结果及耗时，保留真实24行与真实测试状态") if benchmark else
                ("展示公开候选事实的实际产品页面", "同一事实的另一真实操作页面")
            )
        ],
        "capture_handoff": {
            "status": "awaiting_xiaox_material_reply" if caption else "internal_evidence_needed_not_dispatched",
            "requester": "site-content-editor",
            "recipient": "management_main_agent",
            "recipient_label": "小X",
            "purpose": "请小X核实今天实际完成且可公开的功能，再用原截图能力提供两张对应真实演示图",
            "suggested_host_tool": {"tool_id": "aiopen", "action": "ui_screenshot"},
            "surface": "product_only",
            "session_id": None,
            "required": [
                "原宿主已绑定的当前账号、租户和实际任务授权",
                "独立合成演示产品页面，不截整机、不打开真实业务账本",
                "当日真实完成或实测/发布证据与画面功能对应，不以候选记录冒充",
                "先检查无客户、个人信息、凭据、后台秘密；只截允许区域",
                "使用原AIOPEN执行与真实回执，营销岗位不自行取得更广权限",
            ],
            "dispatched": False,
            "receipt": None,
        },
        "optional_poster": "仅在用户明确要求时单独准备高端原创海报",
        "publication": "not_published",
        "side_effects": [],
    }


def _reviewed_daily_benchmark(root, day: str) -> dict | None:
    """Consume only a fixed, manually reviewed daily public aggregate file.

    The marketing role does not read the private ledger, arbitrary paths or
    caller-supplied claims. Source reviewers must supply the sanitized record
    after verifying actual synthetic test receipts and independent rows.
    """
    import json
    import re

    path = root / "docs" / "changelog" / f"{day}.marketing-benchmark.json"
    if path.resolve() != path or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    required = {
        "date", "kind", "scope", "reviewed_for_draft", "files", "rows",
        "correct_rows", "before_ms", "after_ms", "before_calls", "after_calls",
        "before_model_calls", "after_model_calls", "proof_sha256",
    }
    if not isinstance(data, dict) or set(data) != required:
        return None
    if (data["date"] != day or data["kind"] != "spreadsheet_read_comparison"
        or data["scope"] != "synthetic_classroom_test" or data["reviewed_for_draft"] is not True
        or not isinstance(data["proof_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", data["proof_sha256"])):
        return None
    counts = ("files", "rows", "correct_rows", "before_ms", "after_ms",
              "before_calls", "after_calls", "before_model_calls", "after_model_calls")
    if any(type(data[k]) is not int or not 0 <= data[k] <= 10**9 for k in counts):
        return None
    if (data["files"] != 2 or data["rows"] <= 0 or data["correct_rows"] != data["rows"]
        or not 0 < data["after_ms"] < data["before_ms"]
        or (data["before_calls"], data["after_calls"]) != (2, 1)
        or data["before_model_calls"] != 0 or data["after_model_calls"] != 0):
        return None
    return data


def _review_moments_caption(
    caption: str | None, benchmark: dict | None, *, historical: bool = False,
) -> dict:
    """One lightweight deterministic editorial pass, not an LLM judgment.

    Evaluate the actual preliminary wording and recompose from approved
    facts only when the rule pass finds an actionable problem.
    """
    if not caption:
        return {
            "method": "deterministic_editorial_review", "performed": True,
            "model_generated": False, "initial_caption": None, "revised_caption": None,
            "questions": [{"question": "有真实证据吗？", "answer": "缺当日已完成证据，不能写成已完成。"}],
            "changes": [], "customer_intent": "unknown",
        }
    issues = []
    if benchmark:
        before = round(benchmark["before_ms"] / 1000)
        after = round(benchmark["after_ms"] / 1000)
        saving = round((benchmark["before_ms"] - benchmark["after_ms"]) * 100 / benchmark["before_ms"])
        work_clear = "表格" in caption and "两次" in caption
        value_clear = "少等" in caption and f"{saving}%" in caption
        actual_state = "测试版" in caption
        evidence_clear = f"{benchmark['rows']}行全对" in caption and f"{before}秒" in caption and f"{after}秒" in caption
        benefit_first = caption.find("少等") < 22 if "少等" in caption else False
        customer_scene = "每天" in caption and "一张张" in caption
        if not customer_scene:
            issues.append("我是客户，还不知道这与我的日常有什么关系；先说每天一张张打开和等待表格的具体麻烦。")
        elif not benefit_first:
            issues.append("收益出现得晚，先讲客户少等多久。")
        if len(caption) > 92 or "两种做法" in caption:
            issues.append("配文偏长，删去重复比较和不必要的说明，保留真实数字。")
        if historical:
            issues.append("使用的是此前已完成的真实测试，不应描述为今天的新改动。")
        # Do not claim consultation likelihood: use concrete value and no
        # invented customer reactions. Evidence/status stay in the final copy.
        questions = [
            {"question": "我看懂是什么工作了吗？", "answer": "知道两张表由两次变一次，但还不知道与我每天一张张打开表格有什么关系。" if work_clear and not customer_scene else "明确是两张表格由两次读取合到一次。" if work_clear else "不够清楚。"},
            {"question": "这帮我省什么？", "answer": f"真实耗时减少约{saving}%，但应把收益提前。" if value_clear and not benefit_first else "具体耗时及节省比例已说明。" if value_clear else "没有清楚交代节省。"},
            {"question": "现在能不能用？", "answer": "在正文以测试版实测自然限定，没有说已面向客户上线。" if actual_state else "发布状态没有交代。"},
            {"question": "有真实证据吗？", "answer": "原合成测试对照的耗时、正确行数明确。" if evidence_clear else "未完整写出对照事实。"},
            {"question": "我会不会咨询？", "answer": "无法从规则推断真实客户意愿；先把可理解的收益放在开头，切忌硬推销。"},
        ]
        revised = (
            "每天要一张张打开表格的朋友，知道等得多烦吧 😊 "
            f"{'之前' if historical else '今天'}在测试版让两张样表一次读完，{before}秒变{after}秒（少等约{saving}%），{benchmark['rows']}行全对。"
            "同样的活少操作、少等，还没多花AI额度。"
            if issues else caption
        )
    else:
        questions = [
            {"question": "我看懂是什么工作了吗？", "answer": "只知道发布记录更新，具体业务能力未知。"},
            {"question": "这帮我省什么？", "answer": "没有可核实的效率数据，不作承诺。"},
            {"question": "现在能不能用？", "answer": "目录发布状态不等于实际功能验收。"},
            {"question": "有真实证据吗？", "answer": "只有发布目录记录，不冒充实测。"},
            {"question": "我会不会咨询？", "answer": "客户意愿未知，不编造或催促。"},
        ]
        revised = caption
    return {
        "method": "deterministic_editorial_review", "performed": True,
        "model_generated": False, "initial_caption": caption, "questions": questions,
        "changes": issues, "revised_caption": revised,
        "customer_intent": "unknown", "result_verification_gate": False,
    }


def _latest_reviewed_benchmark(root, day: str) -> dict | None:
    """Use verified historical usage knowledge without inventing a new change."""
    import re
    folder = root / "docs" / "changelog"
    if folder.resolve() != folder or not folder.is_dir():
        return None
    candidates = [
        path.name[:10] for path in folder.glob("*.marketing-benchmark.json")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.marketing-benchmark\.json", path.name)
        and path.name[:10] < day
    ]
    # Fixed source directory, bounded inspection; never take arbitrary caller paths.
    for prior in sorted(candidates, reverse=True)[:30]:
        benchmark = _reviewed_daily_benchmark(root, prior)
        if benchmark:
            return benchmark
    return None
