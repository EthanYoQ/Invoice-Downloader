import pytest

import app_api
import email_fetcher
from app_api import InvoiceAppAPI


class _Fetcher:
    outcome = "ok"

    def __init__(self, *_args, **_kwargs):
        self.certificate_error = False
        self.timeout_error = False

    def connect(self):
        if self.outcome == "raise":
            raise OSError("boom")
        self.certificate_error = self.outcome == "certificate"
        self.timeout_error = self.outcome == "timeout"
        return self.outcome == "ok"

    def disconnect(self):
        pass


class _Runtime:
    def __init__(self, *_args, **_kwargs):
        pass

    def request(self, *_args, **_kwargs):
        return "ok"

    def close(self):
        pass


@pytest.fixture
def fetcher(monkeypatch):
    monkeypatch.setattr(email_fetcher, "EmailFetcher", _Fetcher)
    monkeypatch.setattr(app_api, "GlmRuntime", _Runtime)
    return _Fetcher


@pytest.mark.parametrize(
    ("outcome", "code", "success"),
    [
        ("ok", "ok", True),
        ("auth_failed", "auth_failed", False),
        ("timeout", "timeout", False),
        ("certificate", "certificate", False),
        ("raise", "error", False),
    ],
)
def test_email_auth_reports_reason_code(fetcher, monkeypatch, outcome, code, success):
    monkeypatch.setattr(fetcher, "outcome", outcome)
    result = InvoiceAppAPI().test_email_auth("a@qq.com", "fake-secret")
    assert result["code"] == code
    assert result["success"] is success
    assert result["message"]


def test_email_auth_reports_empty_when_fields_missing():
    result = InvoiceAppAPI().test_email_auth("a@qq.com", "")
    assert result == {"success": False, "code": "empty", "message": "请先填写邮箱地址和授权码"}


@pytest.mark.parametrize(
    ("outcome", "code"),
    [("auth_failed", "auth_failed"), ("timeout", "timeout"), ("certificate", "certificate"), ("raise", "error")],
)
def test_connection_mail_branch_reports_mail_reason_code(fetcher, monkeypatch, outcome, code):
    monkeypatch.setattr(fetcher, "outcome", outcome)
    result = InvoiceAppAPI().test_connection("a@qq.com", "fake-secret", "valid-local-key")
    assert result["success"] is False
    assert result["code"] == code


def test_connection_with_empty_auth_code_only_tests_key(fetcher, monkeypatch):
    monkeypatch.setattr(fetcher, "outcome", "raise")
    result = InvoiceAppAPI().test_connection("a@qq.com", "", "valid-local-key")
    assert result["success"] is True
    assert result["code"] == "ok"


def test_connection_reports_format_for_short_key():
    result = InvoiceAppAPI().test_connection("", "", "abc")
    assert result["code"] == "format"
    assert result["message"] == "连接失败 - API Key 格式不正确"


def test_connection_reports_http_error_for_unmapped_status(monkeypatch):
    from glm_runtime import GlmRequestError

    class Runtime(_Runtime):
        def request(self, *_args, **_kwargs):
            raise GlmRequestError("text", http_status=500, business_code=None, reason="http_error")

    monkeypatch.setattr(app_api, "GlmRuntime", Runtime)
    result = InvoiceAppAPI().test_connection("", "", "valid-local-key")
    assert result == {"success": False, "code": "http_error", "message": "连接异常 - 状态码: 500"}
