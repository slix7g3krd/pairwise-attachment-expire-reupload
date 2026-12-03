"""六个缺陷场景的端到端行为测试。

对应用户反馈：
1. 失效按重新上传引导 —— 不再只显示「请求失败」；
2. 引用按标识重绑 —— 重传后历史引用指向新附件；
3. 重复按内容去重 —— 同名附件按内容哈希去重；
4. 上传按完整性校验 —— 中断的不完整文件无法通过；
5. 超限按明确提示 —— 被拒附件有明确清单与提示；
6. 状态按真实结果 —— 不完整文件不会显示为已上传。
"""

import json

import pytest

from ai.attachretry import (
    DEFAULT_LIMIT,
    STATUS_EXPIRED,
    STATUS_FAILED,
    STATUS_REJECTED,
    STATUS_UPLOADED,
    STATUS_UPLOADING,
    aer_dedupe_content,
    aer_expire_guidance,
    aer_integrity_check,
    aer_limit_notice,
    aer_rebind_ref,
    aer_status_truth,
    audit_attachretry,
    build_attachretry,
    determinism_attachretry,
    load_attachretry,
    metrics_attachretry,
    render_attachretry,
    replay_attachretry,
    validate_attachretry,
)


# --- 场景 1：失效按重新上传引导 -------------------------------------------


class TestExpireGuidance:
    def test_expired_returns_reupload_guidance_instead_of_generic_error(self):
        att = {"attachment_id": "old-1", "filename": "需求.docx",
               "content_hash": "sha256:abc", "status": STATUS_EXPIRED}
        result = aer_expire_guidance(att)

        assert result["ok"] is False
        assert result["code"] == "ATTACHMENT_EXPIRED"
        assert result["action"] == "reupload"
        assert "重新上传" in result["message"]
        assert "请求失败" not in result["message"]
        # 引导保留内容标识，供后续重绑使用
        assert result["content_hash"] == "sha256:abc"

    def test_failed_and_available_attachments_get_distinct_guidance(self):
        failed = aer_expire_guidance(
            {"attachment_id": "a", "filename": "f.pdf", "status": STATUS_FAILED})
        ok = aer_expire_guidance(
            {"attachment_id": "b", "filename": "g.pdf", "status": STATUS_UPLOADED})
        assert failed["action"] == "retry_or_reupload"
        assert ok["ok"] is True and ok["action"] == "none"

    def test_batch_guidance(self):
        results = aer_expire_guidance([
            {"filename": "a", "status": STATUS_EXPIRED},
            {"filename": "b", "status": STATUS_UPLOADED},
        ])
        assert [r["code"] for r in results] == [
            "ATTACHMENT_EXPIRED", "ATTACHMENT_AVAILABLE"]


# --- 场景 2：引用按标识重绑 ------------------------------------------------


class TestRebindRef:
    def test_historical_ref_rebinds_to_reuploaded_attachment_by_hash(self):
        old_att = build_attachretry("报告.xlsx", b"content", attachment_id="att_old")
        new_att = build_attachretry("报告.xlsx", b"content", attachment_id="att_new")
        refs = [{"message_id": "m1", "content_hash": old_att["content_hash"],
                 "attachment_id": "att_old"}]

        result = aer_rebind_ref(refs, [old_att, new_att])

        assert result["refs"][0]["attachment_id"] == "att_new"
        assert result["refs"][0]["previous_attachment_id"] == "att_old"
        assert result["refs"][0]["rebound"] is True
        assert result["rebound_count"] == 1

    def test_ref_still_unresolved_when_only_expired_copy_exists(self):
        expired = build_attachretry("f.txt", b"x", attachment_id="att_exp",
                                    status=STATUS_EXPIRED)
        refs = [{"message_id": "m2", "content_hash": expired["content_hash"],
                 "attachment_id": "att_older"}]
        result = aer_rebind_ref(refs, [expired])
        assert result["unresolved"][0]["message_id"] == "m2"
        assert result["rebound_count"] == 0

    def test_ref_with_same_id_is_not_marked_rebound(self):
        att = build_attachretry("f.txt", b"x", attachment_id="att_1")
        refs = [{"message_id": "m3", "content_hash": att["content_hash"],
                 "attachment_id": "att_1"}]
        result = aer_rebind_ref(refs, [att])
        assert result["refs"][0]["rebound"] is False


# --- 场景 3：重复按内容去重 ------------------------------------------------


class TestDedupeContent:
    def test_same_name_same_content_collapses_to_one_canonical(self):
        old_att = build_attachretry("合同.pdf", b"same-bytes",
                                    attachment_id="att_old", status=STATUS_EXPIRED)
        new_att = build_attachretry("合同.pdf", b"same-bytes",
                                    attachment_id="att_new", status=STATUS_UPLOADED)

        result = aer_dedupe_content([old_att, new_att])

        assert len(result["attachments"]) == 1
        # 完整可用的新记录胜出，而不是失效的旧记录
        assert result["attachments"][0]["attachment_id"] == "att_new"
        assert result["duplicate_count"] == 1
        assert result["removed"][0]["duplicate_of"] == "att_new"

    def test_different_content_with_same_name_is_not_deduped(self):
        a = build_attachretry("名字相同.txt", b"v1", attachment_id="att_a")
        b = build_attachretry("名字相同.txt", b"v2", attachment_id="att_b")
        result = aer_dedupe_content([a, b])
        assert len(result["attachments"]) == 2

    def test_dedupe_merges_ref_ids_onto_canonical(self):
        old_att = build_attachretry("f.csv", b"data", attachment_id="att_old",
                                    status=STATUS_EXPIRED)
        old_att["refs"] = ["ref-1"]
        new_att = build_attachretry("f.csv", b"data", attachment_id="att_new")
        new_att["refs"] = ["ref-2"]
        result = aer_dedupe_content([old_att, new_att])
        assert set(result["attachments"][0]["refs"]) == {"ref-1", "ref-2"}


# --- 场景 4：上传按完整性校验 ----------------------------------------------


class TestIntegrityCheck:
    def test_interrupted_upload_is_incomplete(self):
        att = build_attachretry("视频.mp4", b"x" * 100)
        check = aer_integrity_check(att, data=b"x" * 60)
        assert check["ok"] is False
        assert check["code"] == "INTEGRITY_INCOMPLETE"
        assert check["actual_size"] == 60

    def test_full_bytes_pass(self):
        att = build_attachretry("视频.mp4", b"x" * 100)
        assert aer_integrity_check(att, data=b"x" * 100)["ok"] is True

    def test_tampered_content_fails_hash_check(self):
        att = build_attachretry("视频.mp4", b"original")
        check = aer_integrity_check(att, data=b"originaL")
        assert check["ok"] is False
        assert check["code"] == "INTEGRITY_HASH_MISMATCH"

    def test_record_claiming_uploaded_with_short_receipt_is_rejected(self):
        att = build_attachretry("视频.mp4", b"x" * 100)
        att["bytes_received"] = 40  # 中断后却被标记为 uploaded
        check = aer_integrity_check(att)
        assert check["ok"] is False
        assert check["code"] == "INTEGRITY_INCOMPLETE"


# --- 场景 5：超限按明确提示 ------------------------------------------------


class TestLimitNotice:
    def test_over_limit_attachments_are_explicitly_rejected(self):
        attachments = [
            build_attachretry(f"f{i}.txt", f"content-{i}".encode(),
                              attachment_id=f"att_{i}")
            for i in range(12)
        ]
        result = aer_limit_notice(attachments, limit=10)

        assert result["ok"] is False
        assert len(result["accepted"]) == 10
        assert len(result["rejected"]) == 2
        assert result["rejected_count"] == 2
        assert all(r["status"] == STATUS_REJECTED for r in result["rejected"])
        assert all(r["reject_reason"] == "ATTACHMENT_LIMIT_EXCEEDED"
                   for r in result["rejected"])
        # 明确告诉用户少了哪两个文件，而不是静默丢弃
        assert "f10.txt" in result["notice"] and "f11.txt" in result["notice"]
        assert "10" in result["notice"]

    def test_within_limit_produces_no_notice(self):
        attachments = [build_attachretry("a.txt", b"a")]
        result = aer_limit_notice(attachments, limit=DEFAULT_LIMIT)
        assert result["ok"] is True and result["notice"] is None
        assert result["rejected"] == []


# --- 场景 6：状态按真实结果 ------------------------------------------------


class TestStatusTruth:
    def test_interrupted_attachment_never_shows_uploaded(self):
        att = build_attachretry("big.zip", b"x" * 100, status=STATUS_UPLOADING)
        att["bytes_received"] = 30
        truth = aer_status_truth(att)
        assert truth["display_status"] == STATUS_UPLOADING

    def test_uploaded_claim_fails_integrity_and_displays_failed(self):
        att = build_attachretry("big.zip", b"x" * 100, status=STATUS_UPLOADED)
        att["bytes_received"] = 30
        truth = aer_status_truth(att)
        assert truth["display_status"] == STATUS_FAILED
        assert truth["changed"] is True

    def test_verified_upload_displays_uploaded(self):
        att = build_attachretry("big.zip", b"x" * 100, status=STATUS_UPLOADED)
        truth = aer_status_truth(att)
        assert truth["display_status"] == STATUS_UPLOADED
        assert truth["changed"] is False

    def test_expired_status_is_preserved(self):
        att = build_attachretry("old.zip", b"x", status=STATUS_EXPIRED)
        assert aer_status_truth(att)["display_status"] == STATUS_EXPIRED

    def test_rendered_view_matches_truthful_status_and_guidance(self):
        att = build_attachretry("old.zip", b"x", status=STATUS_EXPIRED)
        view = render_attachretry({"attachments": [att], "notices": []})
        item = view["items"][0]
        assert item["display_status"] == STATUS_EXPIRED
        assert item["badge"] == "danger"
        assert "重新上传" in item["status_text"]
        assert any("重新上传" in banner for banner in view["banners"])


# --- 全链路事件重放：六个修复点协同工作 ------------------------------------


class TestReplayEndToEnd:
    def test_full_lifecycle(self):
        events = [
            {"type": "upload_started", "attachment_id": "att_1",
             "filename": "spec.pdf", "data": b"spec-bytes"},
            # 第一次上传被中断，只收到 4 字节
            {"type": "upload_interrupted", "attachment_id": "att_1",
             "bytes_received": 4},
            # 旧链接声称完成 → 完整性失败，状态落为 failed
            {"type": "upload_completed", "attachment_id": "att_1",
             "actual_size": 4},
            # 附件随后失效，界面给出重新上传引导
            {"type": "attachment_expired", "attachment_id": "att_1"},
            # 历史消息中的引用最初指向旧附件
            {"type": "bind_ref",
             "ref": {"message_id": "m1", "attachment_id": "att_1",
                     "content_hash": build_attachretry("spec.pdf", b"spec-bytes")["content_hash"]}},
            # 用户重新上传完整文件（服务端分配新 ID，内容哈希不变）
            {"type": "reupload", "attachment_id": "att_2",
             "filename": "spec.pdf", "data": b"spec-bytes"},
            # 批量上传触发超限拦截
            {"type": "batch_upload", "limit": 2,
             "attachments": [
                 build_attachretry("x1.txt", b"1", attachment_id="att_x1"),
                 build_attachretry("x2.txt", b"2", attachment_id="att_x2"),
                 build_attachretry("x3.txt", b"3", attachment_id="att_x3"),
             ]},
        ]

        state = replay_attachretry(events, now=1000)

        # 1) 中断文件从未进入 uploaded 状态：完整性事件有失败记录，
        #    且失效引导中保留了 att_1 的失效事实
        integrity_failures = [e for e in state["events"]
                              if e.get("type") == "integrity_failed"
                              and e.get("attachment_id") == "att_1"]
        assert integrity_failures and integrity_failures[0]["code"] == "INTEGRITY_INCOMPLETE"
        expired_notices = [n for n in state["notices"]
                           if isinstance(n, dict)
                           and n.get("attachment_id") == "att_1"
                           and n["code"] == "ATTACHMENT_EXPIRED"]
        assert expired_notices

        # 2) 重传后同名同内容附件去重，失效的 att_1 被移除，只保留完整的新记录
        spec_records = [a for a in state["attachments"]
                        if a["filename"] == "spec.pdf"]
        assert len(spec_records) == 1
        assert spec_records[0]["attachment_id"] == "att_2"
        assert all(a["attachment_id"] != "att_1" for a in state["attachments"])

        # 3) 历史引用已按内容哈希重绑到新附件
        ref = state["refs"][0]
        assert ref["attachment_id"] == "att_2"
        assert ref["previous_attachment_id"] == "att_1"

        # 4) 超限附件被明确拒绝，且有提示文案
        limit_notices = [n for n in state["notices"]
                         if isinstance(n, dict) and n["code"] == "ATTACHMENT_LIMIT_EXCEEDED"]
        assert limit_notices and limit_notices[0]["rejected_count"] == 1
        rejected_ids = {r["attachment_id"] for r in limit_notices[0]["rejected"]}
        assert rejected_ids == {"att_x3"}

        # 5) 失效引导与审计齐全
        assert any(isinstance(n, dict) and n["code"] == "ATTACHMENT_EXPIRED"
                   for n in state["notices"])
        assert [e["action"] for e in state["audit"]] == [
            ev["type"] for ev in events]

        # 6) 指标反映真实结果
        metrics = metrics_attachretry(state)
        assert metrics["limit_rejected"] == 1
        assert metrics["rebound"] >= 1
        assert metrics["expired_guided"] >= 1
        assert metrics["integrity_failed"] >= 1
        assert metrics["deduped"] >= 1

    def test_replay_is_deterministic_and_json_roundtrips(self):
        events = [
            {"type": "upload_started", "attachment_id": "a1",
             "filename": "f", "data": b"d"},
            {"type": "upload_completed", "attachment_id": "a1",
             "data": b"d"},
        ]
        run1 = replay_attachretry(events, now=42)
        run2 = replay_attachretry(events, now=42)
        assert json.loads(json.dumps(run1, default=str)) == json.loads(
            json.dumps(run2, default=str))


# --- 基础设施函数 ----------------------------------------------------------


class TestInfrastructure:
    def test_load_normalizes_missing_fields_and_parses_json(self):
        state = load_attachretry(
            '{"attachments": [{"filename": "a.txt", "content_hash": "sha256:z", '
            '"size": 1, "status": "uploaded"}]}')
        record = state["attachments"][0]
        assert record["bytes_received"] == 1
        assert record["attachment_id"] is not None
        assert state["refs"] == [] and state["audit"] == []

    def test_load_rejects_malformed_json(self):
        with pytest.raises(ValueError):
            load_attachretry("{not-json")

    def test_validate_accepts_good_record_and_flags_bad_ones(self):
        good = build_attachretry("ok.txt", b"hello")
        assert validate_attachretry(good)["ok"] is True

        bad = {"filename": "", "size": -3, "content_hash": "md5:x",
               "status": "weird", "bytes_received": 9}
        errors = validate_attachretry(bad)["errors"]
        assert len(errors) == 5

    def test_audit_entry_is_immutably_fingerprinted(self):
        e1 = audit_attachretry("reupload", seq=1, now=123,
                               attachment_id="att_2")
        e2 = audit_attachretry("reupload", seq=1, now=123,
                               attachment_id="att_2")
        assert e1["audit_id"] == e2["audit_id"]
        e3 = audit_attachretry("reupload", seq=2, now=123,
                               attachment_id="att_2")
        assert e3["audit_id"] != e1["audit_id"]

    def test_determinism_on_callable_and_data(self):
        record = build_attachretry("d.txt", b"same")
        callable_check = determinism_attachretry(
            build_attachretry, "d.txt", b"same")
        assert callable_check["deterministic"] is True

        data_check = determinism_attachretry(record)
        assert data_check["deterministic"] is True
        assert data_check["fingerprint"].startswith("sha256:")

    def test_fallback_never_raises_and_gives_actionable_message(self):
        from ai.attachretry import fallback_attachretry
        fallback = fallback_attachretry(None)
        assert fallback["ok"] is False
        assert fallback["action"] == "retry_or_reupload"
        assert "重新上传" in fallback["message"]

    def test_build_derives_stable_id_from_content(self):
        a = build_attachretry("name1.txt", b"identical")
        b = build_attachretry("name2.txt", b"identical")
        assert a["attachment_id"] == b["attachment_id"]
        assert a["content_hash"] == b["content_hash"]
