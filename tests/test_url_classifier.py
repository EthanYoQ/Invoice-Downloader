import pytest

from email_fetcher import _build_link_candidate_decision
from url_classifier import (
    DIRECT_FILE,
    NOISE,
    PLATFORM,
    UNKNOWN,
    WRAPPER,
    classify_url,
    has_link_level_hint,
    normalize_url_key,
)


# 真值集里来自 URL 的发票与大窗口运行里产出归档发票的 URL，路径按真实形状构造。
ARCHIVED_AND_TRUTH_URLS = [
    "https://nnfp.jss.com.cn/7_P2JJ=ZHo-JmWV",
    "https://eicore-invoice-25.s3.cn-north-1.jdcloud-oss.com/digital-invoice/digital_25117000000953853334.pdf?AWSAccessKeyId=k&Expires=1&Signature=s",
    "https://files.pdd-fapiao.com/invoice/92320508MADJX0LR2E/pdf/2025/11/25/25322000000555648119_a798.pdf",
    "https://dppt.beijing.chinatax.gov.cn:8443/kpfw/fpjfzz/v1/exportDzfpwjEwm?Wjgs=PDF&Fphm=1",
    "https://etd.kpbyd.com/hub/files/download?code=abc&fileCode=shandong_0_1_pdf",
    "https://sdapi.fpyun.com.cn/invoice/qd/download/getInvoiceFile?fptqm=x&type=pdf",
    "https://www.baiwang.com",
]

# 平台侧失败过、没有专属恢复器的平台，同样必须判为 platform。
PLATFORM_WITHOUT_PROVIDER_URLS = [
    "https://fpkj.vpiaotong.com/tp/scan-invoice/abc",
    "https://piaotongyun.com/x",
    "https://www.51fapiao.cn/invoice/1",
    "https://a.51fapiao.cn/s/1",
    "https://es.xiaojukeji.com/invoice/view",
    "https://icloud-efapiao.gzdata.com.cn/invoice/1",
    "https://yun.ekaikai.cn/x",
    "https://es.amap.com/invoice",
    "https://dppt.shandong.chinatax.gov.cn:8443/x",
    "https://img.pdd-fapiao.com/x",
]


@pytest.mark.parametrize("url", ARCHIVED_AND_TRUTH_URLS + PLATFORM_WITHOUT_PROVIDER_URLS)
def test_invoice_platform_urls_are_platform_even_when_path_is_a_file(url):
    assert classify_url(url).host_class == PLATFORM


@pytest.mark.parametrize(
    ("url", "anchor", "expected"),
    [
        ("https://www.linkedin.com/company/x", "", NOISE),
        ("https://survey.medallia.com/?abc", "", NOISE),
        ("https://feedback.marriott.com/x", "", NOISE),
        ("https://www.12306.cn/index/", "登录 12306 查看", NOISE),
        ("https://res-marriott.com/x", "unsubscribe", NOISE),
        ("https://brand.example/u/abc", "退订", NOISE),
        ("https://brand.example/email/unsubscribe?id=1", "", NOISE),
        ("https://brand.example/logo.png", "", NOISE),
        ("mailto:help@example.com", "", NOISE),
        ("https://tr.jd.com/jump/abc", "", WRAPPER),
        ("https://click.em.shangri-lacircle.com/?qs=abc", "", WRAPPER),
        ("https://61vgbmht.r.us-east-1.awstrack.me/L0/abc", "", WRAPPER),
        ("https://invoice-prod-1.cos.ap-shanghai.myqcloud.com/a/pdf/x.pdf?sign=1", "", DIRECT_FILE),
        ("https://cdn.example/receipts/r.ofd", "", DIRECT_FILE),
        ("https://www.marriott.com/reservation/x", "", UNKNOWN),
    ],
)
def test_classify_url_routes_each_host_class(url, anchor, expected):
    assert classify_url(url, anchor).host_class == expected


@pytest.mark.parametrize(
    ("wrapped", "expected_target", "expected_class"),
    [
        (
            "https://urldefense.com/v3/__https://nnfp.jss.com.cn/abc*x=1__;Pw!!ABC123$",
            "https://nnfp.jss.com.cn/abc?x=1",
            PLATFORM,
        ),
        (
            "https://urldefense.com/v3/__https://brand.example/a**Ab__;Pz0!!ABC$",
            "https://brand.example/a?=b",
            UNKNOWN,
        ),
        (
            "https://urldefense.proofpoint.com/v2/url?u=https-3A__nnfp.jss.com.cn_abc&d=DwMFAg&c=x",
            "https://nnfp.jss.com.cn/abc",
            PLATFORM,
        ),
        (
            "https://urldefense.proofpoint.com/v2/url?u=https-3A__survey.medallia.com_x&d=Dw&c=x",
            "https://survey.medallia.com/x",
            NOISE,
        ),
        (
            "https://nam12.safelinks.protection.outlook.com/?url=https%3A%2F%2Ffiles.pdd-fapiao.com%2Finvoice%2Fa.pdf&data=x",
            "https://files.pdd-fapiao.com/invoice/a.pdf",
            PLATFORM,
        ),
    ],
)
def test_wrapper_links_are_decoded_offline_and_reclassified(wrapped, expected_target, expected_class):
    verdict = classify_url(wrapped)

    assert verdict.target_url == expected_target
    assert verdict.host_class == expected_class
    assert verdict.wrapped_by


@pytest.mark.parametrize(
    "wrapped",
    [
        "https://urldefense.com/v3/__https://brand.example/a*b__;!!ABC$",
        "https://urldefense.proofpoint.com/v2/url?d=Dw",
        "https://urldefense.com/garbled",
    ],
)
def test_undecodable_wrapper_falls_back_to_http_probe_not_noise(wrapped):
    verdict = classify_url(wrapped)

    assert verdict.host_class == WRAPPER
    assert verdict.target_url == wrapped


def test_tracking_redirect_with_embedded_platform_target_goes_straight_to_platform():
    verdict = classify_url(
        "https://tr.jd.com/jump?to=https%3A%2F%2Fnnfp.jss.com.cn%2Fabc"
    )

    assert verdict.host_class == PLATFORM
    assert verdict.target_url == "https://nnfp.jss.com.cn/abc"


def test_link_hint_reads_anchor_and_url_path_but_not_the_host():
    assert has_link_level_hint("https://brand.example/x", "下载发票")
    assert has_link_level_hint("https://brand.example/download/x", "")
    assert not has_link_level_hint("https://click.em.example.com/?qs=1", "Book now")
    assert has_link_level_hint("https://brand.example/x", "", "诺诺网 <invoice@info.nuonuo.com>")


def test_normalize_url_key_keeps_path_query_and_fragment_exact():
    assert normalize_url_key("HTTPS://WWW.12306.CN:443/index/?a=1#top") == "https://www.12306.cn/index/?a=1#top"
    assert normalize_url_key("https://a.example/#/inv/1") != normalize_url_key("https://a.example/#/inv/2")
    assert normalize_url_key("https://a.example/x?b=2&a=1") != normalize_url_key("https://a.example/x?a=1&b=2")


def _decide(url, anchor="", *, tier=4, subject="", body_text="", sender_addr=""):
    return _build_link_candidate_decision(
        url,
        anchor,
        tier=tier,
        sender_addr=sender_addr,
        subject=subject,
        body_text=body_text,
    )


def test_invoice_words_in_the_email_body_no_longer_pull_every_footer_link_into_fetching():
    decision = _decide(
        "https://res-marriott.com/reservation/view",
        "Manage reservation",
        tier=1,
        subject="您的电子发票",
        body_text="请点击下载发票 pdf",
    )

    assert decision["candidate_action"] == "retain_only"
    assert "email_level_document_hint" in decision["prefilter_signals"]["weak_negative_signals"]
    assert decision["url_host_class"] == UNKNOWN


@pytest.mark.parametrize(
    ("url", "anchor", "action", "reason"),
    [
        ("https://brand.example/r/abc", "下载发票", "main_chain", "B_LINK_DOCUMENT_HINT"),
        ("https://www.51fapiao.cn/s/abc", "", "main_chain", "B_LINK_PLATFORM_HOST"),
        ("https://cdn.example/files/receipt.pdf", "", "main_chain", "B_LINK_DIRECT_FILE"),
        ("https://survey.medallia.com/?x", "Take our survey", "retain_only", "B_URL_NOISE_HOST_RETAINED"),
        ("https://www.12306.cn/index/", "查看电子发票", "retain_only", "B_URL_NOISE_HOST_RETAINED"),
    ],
)
def test_entry_gate_routes_by_host_class_and_link_level_hint(url, anchor, action, reason):
    decision = _decide(url, anchor, tier=1, subject="电子发票", body_text="发票 下载")

    assert (decision["candidate_action"], decision["prefilter_reason_code"]) == (action, reason)
