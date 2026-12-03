# pairwise-attachment-expire-reupload

## 领域

应用开发

## 主题

附件过期与重新上传

## 说明

六个缺陷修复点与对应实现：

| 缺陷现象 | 修复策略 | 核心函数 |
| --- | --- | --- |
| 附件失效只显示「请求失败」 | 失效按重新上传引导，返回带动作的结构化提示 | `aer_expire_guidance` |
| 重传后历史引用仍指向旧附件 | 引用按内容哈希这一稳定标识重绑，保留旧 ID 供审计 | `aer_rebind_ref` |
| 重传产生两条同名附件，模型选错 | 重复按内容去重，完整可用记录优先，合并引用 | `aer_dedupe_content` |
| 上传中断却显示已上传 | 按字节数与内容哈希做完整性校验 | `aer_integrity_check` |
| 超限时附件被静默丢弃 | 超限按明确提示，逐条列出被拒文件名 | `aer_limit_notice` |
| 界面状态与真实结果不符 | 状态按真实校验结果落定，不完整文件不显示「已上传」 | `aer_status_truth` |

基础设施函数：

- `load_attachretry`：从 dict / JSON 装载并标准化状态
- `build_attachretry`：构建附件记录，内容哈希与 ID 确定性派生
- `render_attachretry`：渲染界面视图模型（状态文案、徽标、引导横幅）
- `validate_attachretry`：记录字段合法性校验
- `metrics_attachretry`：上传/失效/重绑/去重/超限指标汇总
- `audit_attachretry`：内容指纹驱动的确定性审计记录
- `fallback_attachretry`：统一安全兜底，不抛异常、给出可操作提示
- `determinism_attachretry`：同输入同输出的确定性校验
- `replay_attachretry`：事件重放，重建完整会话状态用于故障复盘

## 目录

- `ai/__init__.py`
- `ai/attachretry.py`：15 个函数的完整实现
- `tests/test_attachretry.py`：15 个参数化契约用例
- `tests/test_attachretry_behavior.py`：六个缺陷场景与全链路重放行为用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前状态：44 个用例全部通过（15 个契约用例 + 29 个行为用例）。
