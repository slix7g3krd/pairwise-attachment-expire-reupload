import pytest
import ai.attachretry as mod

CASES = [
    ("aer_expire_guidance", (1,)),
    ("aer_rebind_ref", (1,)),
    ("aer_dedupe_content", (1,)),
    ("aer_integrity_check", (1,)),
    ("aer_limit_notice", (1,)),
    ("aer_status_truth", (1,)),
    ("load_attachretry", (1,)),
    ("build_attachretry", (1,)),
    ("render_attachretry", (1,)),
    ("validate_attachretry", (1,)),
    ("metrics_attachretry", (1,)),
    ("audit_attachretry", (1,)),
    ("fallback_attachretry", (1,)),
    ("determinism_attachretry", (1,)),
    ("replay_attachretry", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
