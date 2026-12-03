"""附件过期与重新上传领域模块。

覆盖六个缺陷修复点：

1. 失效按重新上传引导（``aer_expire_guidance``）：附件失效时不再只暴露
   「请求失败」，而是返回带动作的结构化引导，明确提示用户重新上传。
2. 引用按标识重绑（``aer_rebind_ref``）：消息引用以内容哈希作为稳定标识，
   重新上传后把历史引用重绑到新的附件记录，而不是继续指向旧附件 ID。
3. 重复按内容去重（``aer_dedupe_content``）：重传产生同名附件时按内容哈希
   去重，优先保留完整可用的记录，合并引用，避免模型选到错误的那条。
4. 上传按完整性校验（``aer_integrity_check``）：以上传字节数与内容哈希做
   完整性校验，中断导致的不完整文件无法通过校验。
5. 超限按明确提示（``aer_limit_notice``）：超出附件数量上限时给出明确的
   拒绝清单与提示，绝不静默丢弃。
6. 状态按真实结果（``aer_status_truth``）：界面状态只能来源于真实校验结果，
   不完整的文件永远不会显示为「已上传」。

附件记录使用普通 dict，便于 JSON 序列化与事件重放。
"""

import hashlib
import json
import time

__all__ = [
    "STATUS_UPLOADING",
    "STATUS_UPLOADED",
    "STATUS_FAILED",
    "STATUS_EXPIRED",
    "STATUS_REJECTED",
    "DEFAULT_LIMIT",
    "aer_expire_guidance",
    "aer_rebind_ref",
    "aer_dedupe_content",
    "aer_integrity_check",
    "aer_limit_notice",
    "aer_status_truth",
    "load_attachretry",
    "build_attachretry",
    "render_attachretry",
    "validate_attachretry",
    "metrics_attachretry",
    "audit_attachretry",
    "fallback_attachretry",
    "determinism_attachretry",
    "replay_attachretry",
]

# --- 状态常量 -------------------------------------------------------------

STATUS_UPLOADING = "uploading"
STATUS_UPLOADED = "uploaded"
STATUS_FAILED = "failed"
STATUS_EXPIRED = "expired"
STATUS_REJECTED = "rejected"

_KNOWN_STATUSES = {
    STATUS_UPLOADING,
    STATUS_UPLOADED,
    STATUS_FAILED,
    STATUS_EXPIRED,
    STATUS_REJECTED,
}

# 去重时挑选规范记录的状态优先级：完整可用者优先于失效/失败记录。
_STATUS_RANK = {
    STATUS_UPLOADED: 0,
    STATUS_UPLOADING: 1,
    STATUS_FAILED: 2,
    STATUS_EXPIRED: 3,
    STATUS_REJECTED: 4,
}

DEFAULT_LIMIT = 10


# --- 通用辅助 -------------------------------------------------------------


def _sha256(data):
    """返回带 ``sha256:`` 前缀的内容哈希，作为附件的稳定标识。"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return "sha256:" + hashlib.sha256(bytes(data)).hexdigest()


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _coerce_records(value):
    """把输入规整为附件记录列表；非记录输入返回 None 表示无法识别。"""
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, dict)]
    return None


def _canonical(value):
    """稳定的规范化 JSON 文本，用于指纹与确定性校验。"""
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )


def _fingerprint(value):
    return "sha256:" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


# --- 1. 失效按重新上传引导 -------------------------------------------------


def aer_expire_guidance(target, *, reupload_hint=None):
    """把附件失效错误转成可操作的重新上传引导。

    相比界面只显示「请求失败」，这里区分失效原因并给出明确动作：

    * 已失效（``expired``）→ 引导重新上传；
    * 上传失败（``failed``）→ 引导重试/重新上传；
    * 可用 → 返回无需动作的成功结构。

    支持单个记录或记录列表；无法识别的输入走安全兜底。
    """
    if isinstance(target, (list, tuple)):
        return [aer_expire_guidance(item, reupload_hint=reupload_hint) for item in target]
    if not isinstance(target, dict):
        return fallback_attachretry("expire_guidance", target=target)

    filename = target.get("filename") or "附件"
    base = {
        "filename": filename,
        "attachment_id": target.get("attachment_id"),
        "content_hash": target.get("content_hash"),
    }
    status = target.get("status")

    if status == STATUS_EXPIRED or target.get("expired") is True:
        result = {
            "ok": False,
            "code": "ATTACHMENT_EXPIRED",
            "action": "reupload",
            "message": reupload_hint
            or f"附件「{filename}」已失效，请重新上传该文件后再发送。",
        }
    elif status == STATUS_FAILED:
        result = {
            "ok": False,
            "code": "ATTACHMENT_UPLOAD_FAILED",
            "action": "retry_or_reupload",
            "message": f"附件「{filename}」上传失败，请重试或重新上传。",
        }
    elif status == STATUS_REJECTED:
        result = {
            "ok": False,
            "code": "ATTACHMENT_REJECTED",
            "action": "adjust_and_reupload",
            "message": f"附件「{filename}」因超出数量限制未上传，请调整后重新上传。",
        }
    else:
        result = {
            "ok": True,
            "code": "ATTACHMENT_AVAILABLE",
            "action": "none",
            "message": f"附件「{filename}」可用。",
        }
    result.update(base)
    return result


# --- 2. 引用按标识重绑 -----------------------------------------------------


def aer_rebind_ref(refs, attachments=None):
    """按内容哈希把历史消息引用重绑到当前可用附件。

    附件记录的 ID 会在重新上传时变化，但同一文件的内容哈希不变，因此引用
    以 ``content_hash`` 作为稳定标识：找到哈希相同且当前可用的附件记录后，
    把引用的 ``attachment_id`` 更新为新 ID，并保留旧 ID 便于审计。

    入参也可以是 ``{"refs": [...], "attachments": [...]}`` 形式的状态字典。
    返回重绑后的引用列表、已重绑/未解析清单与计数。
    """
    if isinstance(refs, dict) and attachments is None:
        state = refs
        refs = state.get("refs", [])
        attachments = state.get("attachments", [])

    refs = [r for r in _as_list(refs) if isinstance(r, dict)]
    records = _coerce_records(attachments) or []

    # 每个内容哈希只指向一个可用附件；失效/失败/被拒记录不可作为重绑目标。
    # 同哈希存在多条可用记录时（典型场景：旧附件尚未置失效、用户已重传），
    # 采用与去重一致的优先级挑选规范记录，确保引用指向最新的可用附件。
    index = {}
    for att in records:
        key = att.get("content_hash")
        if not key or att.get("status") in (
            STATUS_EXPIRED,
            STATUS_FAILED,
            STATUS_REJECTED,
        ):
            continue
        incumbent = index.get(key)
        if incumbent is None or _dedupe_key(att) < _dedupe_key(incumbent):
            index[key] = att

    updated, rebound, unresolved = [], [], []
    for ref in refs:
        new_ref = dict(ref)
        target = index.get(new_ref.get("content_hash"))
        if target is None:
            new_ref["rebound"] = False
            unresolved.append(new_ref)
        else:
            old_id = new_ref.get("attachment_id")
            new_ref["previous_attachment_id"] = old_id
            new_ref["attachment_id"] = target["attachment_id"]
            new_ref["rebound"] = old_id != target["attachment_id"]
            if new_ref["rebound"]:
                rebound.append(new_ref)
        updated.append(new_ref)

    return {
        "refs": updated,
        "rebound": rebound,
        "unresolved": unresolved,
        "rebound_count": len(rebound),
    }


# --- 3. 重复按内容去重 -----------------------------------------------------


def _dedupe_key(record):
    created_at = record.get("created_at")
    return (
        _STATUS_RANK.get(record.get("status"), 9),
        created_at if created_at is not None else float("inf"),
        str(record.get("attachment_id") or ""),
    )


def aer_dedupe_content(attachments):
    """按内容哈希对附件去重。

    同一文件重新上传会产生两条同名记录。以 ``content_hash`` 分组后，组内
    按「状态优先级（完整可用优先）→ 上传时间 → 附件 ID」选出唯一规范记录，
    其余记录标记为重复并把它们的引用合并进规范记录。

    没有内容哈希的记录无法安全去重，原样保留。
    """
    records = _coerce_records(attachments)
    if records is None:
        return fallback_attachretry("dedupe_content", target=attachments)

    groups = {}
    group_order = []
    passthrough = []
    for record in records:
        key = record.get("content_hash")
        if not key:
            passthrough.append(record)
            continue
        if key not in groups:
            groups[key] = []
            group_order.append(key)
        groups[key].append(record)

    kept, removed = [], []
    merged_ref_count = 0
    for key in group_order:
        members = sorted(groups[key], key=_dedupe_key)
        canonical = dict(members[0])
        merged_refs = list(canonical.get("refs") or [])
        for duplicate in members[1:]:
            for ref_id in duplicate.get("refs") or []:
                if ref_id not in merged_refs:
                    merged_refs.append(ref_id)
                    merged_ref_count += 1
            removed.append(
                {
                    **duplicate,
                    "duplicate_of": canonical["attachment_id"],
                    "content_hash": key,
                }
            )
        canonical["refs"] = merged_refs
        kept.append(canonical)

    return {
        "attachments": kept + passthrough,
        "removed": removed,
        "duplicate_count": len(removed),
        "merged_ref_count": merged_ref_count,
    }


# --- 4. 上传按完整性校验 ---------------------------------------------------


def _integrity_failure(code, message, *, expected_size=None, actual_size=None,
                       expected_hash=None, actual_hash=None):
    return {
        "ok": False,
        "code": code,
        "message": message,
        "expected_size": expected_size,
        "actual_size": actual_size,
        "expected_hash": expected_hash,
        "actual_hash": actual_hash,
    }


def aer_integrity_check(attachment, *, data=None, actual_size=None, actual_hash=None):
    """校验上传结果的完整性（字节数 + 内容哈希）。

    可传入实际上传字节 ``data``，或直接传入 ``actual_size`` / ``actual_hash``；
    都缺省时退回记录自身的 ``bytes_received`` 做一致性检查。

    中断场景下 ``actual_size < size`` 判定为 ``INTEGRITY_INCOMPLETE``；
    字节数不符为 ``INTEGRITY_SIZE_MISMATCH``；哈希不符为
    ``INTEGRITY_HASH_MISMATCH``。校验不通过的文件不得进入可用状态。
    """
    if not isinstance(attachment, dict):
        return fallback_attachretry("integrity_check", target=attachment)

    expected_size = attachment.get("size")
    expected_hash = attachment.get("content_hash")

    if data is not None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        data = bytes(data)
        actual_size = len(data)
        actual_hash = _sha256(data)

    if actual_size is None:
        actual_size = attachment.get("bytes_received")
    if actual_hash is None:
        actual_hash = attachment.get("actual_hash")

    if expected_size is not None and actual_size is not None:
        if actual_size < expected_size:
            return _integrity_failure(
                "INTEGRITY_INCOMPLETE",
                "上传被中断，文件不完整，请重新上传。",
                expected_size=expected_size,
                actual_size=actual_size,
                expected_hash=expected_hash,
                actual_hash=actual_hash,
            )
        if actual_size != expected_size:
            return _integrity_failure(
                "INTEGRITY_SIZE_MISMATCH",
                "文件大小与预期不一致，上传内容可能已损坏。",
                expected_size=expected_size,
                actual_size=actual_size,
                expected_hash=expected_hash,
                actual_hash=actual_hash,
            )

    if expected_hash and actual_hash and actual_hash != expected_hash:
        return _integrity_failure(
            "INTEGRITY_HASH_MISMATCH",
            "内容哈希校验失败，文件内容与原始文件不一致。",
            expected_size=expected_size,
            actual_size=actual_size,
            expected_hash=expected_hash,
            actual_hash=actual_hash,
        )

    # 没有外部实测值时，检查记录自身的内部一致性。
    if (
        attachment.get("status") == STATUS_UPLOADED
        and expected_size is not None
        and attachment.get("bytes_received") is not None
        and attachment["bytes_received"] < expected_size
    ):
        return _integrity_failure(
            "INTEGRITY_INCOMPLETE",
            "记录显示已上传但接收字节数不足，状态与事实不符。",
            expected_size=expected_size,
            actual_size=attachment["bytes_received"],
            expected_hash=expected_hash,
            actual_hash=actual_hash,
        )

    if attachment.get("status") == STATUS_UPLOADED and not expected_hash:
        return _integrity_failure(
            "INTEGRITY_UNVERIFIED",
            "缺少内容哈希，无法确认上传完整性。",
            expected_size=expected_size,
            actual_size=actual_size,
        )

    return {
        "ok": True,
        "code": "INTEGRITY_OK",
        "message": "完整性校验通过。",
        "expected_size": expected_size,
        "actual_size": actual_size,
        "expected_hash": expected_hash,
        "actual_hash": actual_hash,
    }


# --- 5. 超限按明确提示 -----------------------------------------------------


def aer_limit_notice(attachments, limit=DEFAULT_LIMIT):
    """对超出数量上限的附件给出明确拒绝提示，而非静默丢弃。

    前 ``limit`` 个附件进入 ``accepted``，其余进入 ``rejected`` 并逐条标注
    原因；``notice`` 文案直接列出被拒绝的文件名，让用户知道少了什么。
    """
    records = _coerce_records(attachments)
    if records is None:
        return fallback_attachretry("limit_notice", target=attachments)

    if limit is None or limit < 0:
        limit = DEFAULT_LIMIT

    accepted = [dict(a) for a in records[:limit]]
    rejected = []
    for record in records[limit:]:
        item = dict(record)
        item["status"] = STATUS_REJECTED
        item["reject_reason"] = "ATTACHMENT_LIMIT_EXCEEDED"
        rejected.append(item)

    if rejected:
        names = "、".join(r.get("filename") or r.get("attachment_id") or "未知文件"
                         for r in rejected)
        notice = (
            f"最多可上传 {limit} 个附件，以下 {len(rejected)} 个未上传：{names}。"
            "请移除多余附件后重新发送。"
        )
    else:
        notice = None

    return {
        "ok": not rejected,
        "code": "ATTACHMENT_LIMIT_EXCEEDED" if rejected else "ATTACHMENT_LIMIT_OK",
        "limit": limit,
        "accepted": accepted,
        "rejected": rejected,
        "rejected_count": len(rejected),
        "notice": notice,
    }


# --- 6. 状态按真实结果 -----------------------------------------------------


def aer_status_truth(attachment, integrity=None):
    """根据真实校验结果计算界面应显示的状态。

    规则：

    * 已失效 → ``expired``；
    * 进行中（``uploading``）保持 ``uploading``；
    * 声称已上传的记录必须通过完整性校验才能显示 ``uploaded``，
      校验失败一律显示 ``failed``——中断的文件永远不会显示为已上传；
    * 被拒绝记录保持 ``rejected``。

    返回先前状态、真实状态、是否发生变化及原因。
    """
    if not isinstance(attachment, dict):
        return fallback_attachretry("status_truth", target=attachment)

    previous = attachment.get("status")
    attachment_id = attachment.get("attachment_id")

    if previous == STATUS_EXPIRED:
        display, reason = STATUS_EXPIRED, "附件已失效"
    elif previous == STATUS_REJECTED:
        display, reason = STATUS_REJECTED, "附件因超出限制被拒绝"
    elif previous == STATUS_UPLOADING:
        display, reason = STATUS_UPLOADING, "上传尚未完成"
    elif previous == STATUS_FAILED:
        display, reason = STATUS_FAILED, "上传失败"
    else:
        check = integrity if isinstance(integrity, dict) else aer_integrity_check(attachment)
        if check.get("ok"):
            display, reason = STATUS_UPLOADED, "完整性校验通过"
        else:
            display, reason = STATUS_FAILED, check.get("code", "INTEGRITY_FAILED")

    return {
        "attachment_id": attachment_id,
        "previous_status": previous,
        "display_status": display,
        "changed": previous != display,
        "reason": reason,
    }


# --- 状态装载与构建 --------------------------------------------------------


def _empty_state():
    return {"attachments": [], "refs": [], "events": [], "notices": [], "audit": []}


def load_attachretry(source):
    """从字典或 JSON 字符串装载附件状态。

    输出标准化状态结构 ``attachments / refs / events / notices / audit``；
    缺失字段补默认值，无法识别的输入返回空状态而不是抛异常。
    """
    if source is None or not isinstance(source, (dict, str, list, tuple)):
        return _empty_state()

    if isinstance(source, str):
        try:
            source = json.loads(source)
        except json.JSONDecodeError as exc:
            raise ValueError("无法解析附件状态数据：不是合法 JSON") from exc

    if isinstance(source, (list, tuple)):
        source = {"attachments": list(source)}
    if not isinstance(source, dict):
        return _empty_state()

    attachments = []
    for raw in _as_list(source.get("attachments")):
        if isinstance(raw, dict):
            attachments.append(_normalize_attachment(raw))

    state = _empty_state()
    state["attachments"] = attachments
    state["refs"] = [dict(r) for r in _as_list(source.get("refs")) if isinstance(r, dict)]
    state["events"] = [dict(e) for e in _as_list(source.get("events")) if isinstance(e, dict)]
    state["notices"] = list(_as_list(source.get("notices")))
    state["audit"] = [dict(a) for a in _as_list(source.get("audit")) if isinstance(a, dict)]
    return state


def _normalize_attachment(raw):
    record = dict(raw)
    content_hash = record.get("content_hash")
    if not record.get("attachment_id"):
        # 缺失 ID 时由内容标识确定性派生，保证装载后记录始终可被引用/重绑。
        if content_hash:
            record["attachment_id"] = "att_" + content_hash.split(":", 1)[1][:16]
        else:
            record["attachment_id"] = "att_" + _fingerprint(record)[:19]
    record.setdefault("filename", "attachment")
    record.setdefault("content_hash", None)
    record.setdefault("size", None)
    record.setdefault("bytes_received", record.get("size"))
    record.setdefault("status", STATUS_UPLOADING)
    record.setdefault("refs", [])
    return record


def build_attachretry(filename=None, data=b"", *, attachment_id=None, status=None,
                      content_hash=None, size=None, bytes_received=None,
                      created_at=None, refs=None, **extra):
    """构建一条附件记录。

    传入文件字节时自动计算内容哈希与大小，附件 ID 默认由内容哈希确定性派生
    （同一内容始终得到同一 ID）；显式传入 ``attachment_id`` 可模拟服务端
    重新上传时分配新 ID 的场景。第一个参数也可以是待规范化的记录字典。
    """
    if isinstance(filename, dict):
        return _normalize_attachment(filename)
    if isinstance(filename, int) and not isinstance(filename, bool):
        filename = f"attachment_{filename}"
    if filename is None:
        filename = "attachment"

    if isinstance(data, str):
        data = data.encode("utf-8")
    data = bytes(data or b"")

    content_hash = content_hash or _sha256(data)
    if size is None:
        size = len(data)
    if status is None:
        status = STATUS_UPLOADED if data else STATUS_UPLOADING
    if bytes_received is None:
        bytes_received = size if status == STATUS_UPLOADED else 0
    if attachment_id is None:
        attachment_id = "att_" + content_hash.split(":", 1)[1][:16]

    record = {
        "attachment_id": attachment_id,
        "filename": str(filename),
        "content_hash": content_hash,
        "size": size,
        "bytes_received": bytes_received,
        "status": status,
        "created_at": created_at,
        "refs": list(refs or []),
    }
    record.update(extra)
    return record


# --- 视图渲染与校验 --------------------------------------------------------


_STATUS_VIEW = {
    STATUS_UPLOADED: ("已上传", "ok"),
    STATUS_UPLOADING: ("上传中", "warning"),
    STATUS_FAILED: ("上传失败，请重试或重新上传", "danger"),
    STATUS_EXPIRED: ("已失效，请重新上传", "danger"),
    STATUS_REJECTED: ("未上传（超出数量限制）", "danger"),
}


def render_attachretry(state):
    """把附件状态渲染成界面视图模型。

    每个附件给出状态文案、徽标级别与失效引导；状态文案与
    :func:`aer_status_truth` 的真实状态保持一致，横幅中汇总失效引导与
    超限提示，界面不再出现无解释的「请求失败」。
    """
    if isinstance(state, dict) and ("attachments" in state or "refs" in state):
        attachments = state.get("attachments", [])
        notices = list(state.get("notices") or [])
    else:
        records = _coerce_records(state)
        if records is None:
            return {"items": [], "banners": []}
        attachments = records
        notices = []

    items, banners = [], []
    for record in attachments:
        truth = aer_status_truth(record)
        text, badge = _STATUS_VIEW.get(truth["display_status"], ("未知状态", "warning"))
        guidance = aer_expire_guidance(record)
        item = {
            "attachment_id": record.get("attachment_id"),
            "filename": record.get("filename"),
            "content_hash": record.get("content_hash"),
            "display_status": truth["display_status"],
            "status_text": text,
            "badge": badge,
            "guidance": guidance if not guidance["ok"] else None,
        }
        items.append(item)
        if item["guidance"] is not None:
            banners.append(item["guidance"]["message"])

    for notice in notices:
        if isinstance(notice, str):
            banners.append(notice)
        elif isinstance(notice, dict) and notice.get("notice"):
            banners.append(notice["notice"])

    return {"items": items, "banners": banners}


def validate_attachretry(obj):
    """校验附件记录（或包含附件列表的状态）的字段合法性。"""
    if isinstance(obj, dict) and "attachments" in obj and not (
        "content_hash" in obj or "filename" in obj
    ):
        records = _coerce_records(obj.get("attachments")) or []
        if not records:
            return {"ok": True, "errors": []}
        errors = []
        for index, record in enumerate(records):
            result = validate_attachretry(record)
            for error in result["errors"]:
                errors.append(f"[{index}] {error}")
        return {"ok": not errors, "errors": errors}

    if not isinstance(obj, dict):
        return {"ok": False, "errors": ["输入不是附件记录"]}

    errors = []
    if not obj.get("filename") or not isinstance(obj.get("filename"), str):
        errors.append("filename 必须为非空字符串")
    if obj.get("size") is not None and (
        not isinstance(obj["size"], int) or obj["size"] < 0
    ):
        errors.append("size 必须为非负整数")
    content_hash = obj.get("content_hash")
    if content_hash is not None and not (
        isinstance(content_hash, str) and content_hash.startswith("sha256:")
    ):
        errors.append("content_hash 必须为 sha256: 前缀的字符串")
    if obj.get("status") is not None and obj["status"] not in _KNOWN_STATUSES:
        errors.append(f"status 取值非法：{obj['status']}")
    size = obj.get("size")
    received = obj.get("bytes_received")
    if (
        isinstance(size, int)
        and isinstance(received, int)
        and received > size
    ):
        errors.append("bytes_received 不能大于 size")
    return {"ok": not errors, "errors": errors}


# --- 指标与审计 ------------------------------------------------------------


def metrics_attachretry(source):
    """从状态或事件列表汇总附件运营指标。"""
    if isinstance(source, dict):
        attachments = _coerce_records(source.get("attachments")) or []
        events = [e for e in _as_list(source.get("events")) if isinstance(e, dict)]
        refs = [r for r in _as_list(source.get("refs")) if isinstance(r, dict)]
    else:
        records = _coerce_records(source)
        if records is None:
            attachments, events, refs = [], [], []
        else:
            attachments, events, refs = records, [], []

    metrics = {
        "total": len(attachments),
        "uploaded": 0,
        "uploading": 0,
        "failed": 0,
        "expired": 0,
        "rejected": 0,
        "expired_guided": 0,
        "integrity_failed": 0,
        "rebound": 0,
        "deduped": 0,
        "limit_rejected": 0,
        "success_rate": 0.0,
    }

    for record in attachments:
        status = record.get("status")
        if status in metrics:
            metrics[status] += 1
        if status == STATUS_EXPIRED:
            metrics["expired_guided"] += 1

    for ref in refs:
        if ref.get("rebound"):
            metrics["rebound"] += 1

    for event in events:
        etype = event.get("type")
        if etype == "integrity_failed":
            metrics["integrity_failed"] += 1
        elif etype == "rebind":
            metrics["rebound"] += event.get("rebound_count", 1)
        elif etype == "dedupe":
            metrics["deduped"] += event.get("duplicate_count", 0)
        elif etype == "limit_enforced":
            metrics["limit_rejected"] += event.get("rejected_count", 0)
        elif etype == "expire_guided":
            metrics["expired_guided"] += 1

    if metrics["total"]:
        metrics["success_rate"] = round(metrics["uploaded"] / metrics["total"], 4)
    return metrics


def audit_attachretry(action_or_event=None, **details):
    """生成一条不可变审计记录。

    ``audit_id`` 由内容指纹确定性派生；时间戳可通过 ``now`` 注入以便测试。
    返回的记录经过冻结处理（外层只读包装语义，调用方不应再修改）。
    """
    if isinstance(action_or_event, dict):
        event = dict(action_or_event)
        action = event.pop("action", None) or event.pop("type", "unknown")
        merged = {**event, **details}
    else:
        action = "unknown" if action_or_event is None else str(action_or_event)
        merged = dict(details)

    seq = merged.pop("seq", None)
    now = merged.pop("now", None)
    ts = now if now is not None else time.time()

    entry = {
        "audit_id": "aud_" + _fingerprint({"action": action, "seq": seq, "details": merged})[:19],
        "seq": seq,
        "ts": ts,
        "action": action,
        "details": merged,
    }
    return entry


# --- 兜底与确定性 ----------------------------------------------------------


def fallback_attachretry(context=None, **details):
    """统一安全兜底：任何无法处理的输入都返回可操作提示而非抛出异常。"""
    return {
        "ok": False,
        "code": "FALLBACK",
        "action": "retry_or_reupload",
        "message": "操作未完成，请检查网络后重试；如附件已失效请重新上传。",
        "context": str(context) if context is not None else None,
        "details": details,
    }


def determinism_attachretry(value, *extra):
    """验证同一输入是否产生同一输出。

    若 ``value`` 是可调用对象，则用剩余参数连续调用两次并比较结果；
    否则对输入做规范化并验证 JSON 往返一致，返回内容指纹。
    附件 ID、去重选择、审计 ID 都基于内容哈希，因此全链路具备确定性。
    """
    if callable(value):
        first = value(*extra)
        second = value(*extra)
        ok = first == second
        target = first
    else:
        target = value
        canonical = _canonical(target)
        roundtrip = json.loads(json.dumps(target, default=str))
        ok = canonical == _canonical(roundtrip)

    return {
        "deterministic": ok,
        "fingerprint": _fingerprint(target),
        "canonical": _canonical(target),
    }


# --- 事件重放 --------------------------------------------------------------


_REPLAY_EVENTS = {
    "upload_started",
    "upload_completed",
    "upload_interrupted",
    "attachment_expired",
    "reupload",
    "bind_ref",
    "batch_upload",
}


def replay_attachretry(events, state=None, *, now=None):
    """按顺序重放附件事件，重建最终状态。

    支持的事件类型：

    * ``upload_started``：新增一条上传中的附件；
    * ``upload_completed``：做完整性校验，状态只按真实结果落定；
    * ``upload_interrupted``：记录实际接收字节，状态保持上传中/失败；
    * ``attachment_expired``：附件置为失效并生成重新上传引导；
    * ``reupload``：新增重传记录后按内容去重并重绑历史引用；
    * ``bind_ref``：加入消息引用并立即按标识重绑；
    * ``batch_upload``：按数量上限拦截，拒绝项进入明确提示。

    每一步都追加审计记录，返回完整状态，可用于故障复盘与会话恢复。
    """
    if state is None:
        state = _empty_state()
    else:
        state = load_attachretry(state)

    if not isinstance(events, (list, tuple)):
        return state

    seq = len(state["audit"])
    for event in events:
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        seq += 1
        audit_entry = audit_attachretry(etype, seq=seq, now=now,
                                        details={k: v for k, v in event.items() if k != "type"})
        state["audit"].append(audit_entry)
        state["events"].append(dict(event))

        if etype == "upload_started":
            record = build_attachretry(event["attachment"]) if isinstance(
                event.get("attachment"), dict
            ) else build_attachretry(
                event.get("filename", "attachment"),
                event.get("data", b""),
                attachment_id=event.get("attachment_id"),
            )
            record["status"] = STATUS_UPLOADING
            state["attachments"].append(record)

        elif etype == "upload_completed":
            record = _find_attachment(state, event.get("attachment_id"))
            if record is not None:
                check = aer_integrity_check(
                    record,
                    data=event.get("data"),
                    actual_size=event.get("actual_size"),
                    actual_hash=event.get("actual_hash"),
                )
                truth = aer_status_truth(
                    {**record, "status": STATUS_UPLOADED}, check
                )
                record["status"] = truth["display_status"]
                if not check["ok"]:
                    state["events"].append({"type": "integrity_failed",
                                            "attachment_id": record["attachment_id"],
                                            "code": check["code"]})

        elif etype == "upload_interrupted":
            record = _find_attachment(state, event.get("attachment_id"))
            if record is not None:
                received = event.get("bytes_received")
                if received is not None:
                    record["bytes_received"] = received
                truth = aer_status_truth(record)
                record["status"] = truth["display_status"]

        elif etype == "attachment_expired":
            record = _find_attachment(state, event.get("attachment_id"))
            if record is not None:
                record["status"] = STATUS_EXPIRED
                guidance = aer_expire_guidance(record)
                state["notices"].append(guidance)
                state["events"].append({"type": "expire_guided",
                                        "attachment_id": record["attachment_id"]})

        elif etype == "reupload":
            new_record = build_attachretry(event["attachment"]) if isinstance(
                event.get("attachment"), dict
            ) else build_attachretry(
                event.get("filename", "attachment"),
                event.get("data", b""),
                attachment_id=event.get("attachment_id"),
            )
            state["attachments"].append(new_record)
            deduped = aer_dedupe_content(state["attachments"])
            state["attachments"] = deduped["attachments"]
            state["events"].append({"type": "dedupe",
                                    "duplicate_count": deduped["duplicate_count"]})
            rebound = aer_rebind_ref(state["refs"], state["attachments"])
            state["refs"] = rebound["refs"]
            state["events"].append({"type": "rebind",
                                    "rebound_count": rebound["rebound_count"]})

        elif etype == "bind_ref":
            ref = event.get("ref")
            if isinstance(ref, dict):
                state["refs"].append(dict(ref))
                rebound = aer_rebind_ref(state["refs"], state["attachments"])
                state["refs"] = rebound["refs"]
                state["events"].append({"type": "rebind",
                                        "rebound_count": rebound["rebound_count"]})

        elif etype == "batch_upload":
            incoming = _coerce_records(event.get("attachments")) or []
            limit = event.get("limit", DEFAULT_LIMIT)
            decision = aer_limit_notice(incoming, limit)
            state["attachments"].extend(decision["accepted"])
            if decision["rejected"]:
                state["notices"].append(decision)
                state["events"].append({"type": "limit_enforced",
                                        "rejected_count": decision["rejected_count"]})

    return state


def _find_attachment(state, attachment_id):
    for record in state["attachments"]:
        if record.get("attachment_id") == attachment_id:
            return record
    return None
