"""Product-level runtime configuration safeguards."""

from tengine.api.config import Settings


def test_manual_global_quote_injection_is_admin_only_by_default(monkeypatch) -> None:
    monkeypatch.delenv("TENGINE_QUOTES_REQUIRE_ADMIN", raising=False)
    assert Settings().quotes_require_admin is True


def test_legacy_environment_flag_cannot_enable_customer_order_matching(monkeypatch) -> None:
    monkeypatch.setenv("TENGINE_INTERNAL_MATCHING", "1")
    assert not hasattr(Settings(), "internal_matching")
