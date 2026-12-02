# pairwise-attachment-expire-reupload

## 领域

应用开发

## 主题

附件过期与重新上传

## 说明

失效按重新上传引导、引用按标识重绑、上传按完整性校验。

## 目录

- `ai/__init__.py`
- `ai/attachretry.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_attachretry.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
