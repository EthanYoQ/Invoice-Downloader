"""
邮箱通道注册表 — 统一 IMAP 路由配置

替代 app_api.py 中散布的 if/else IMAP 服务器选择逻辑。
新增邮箱只需在 EMAIL_CHANNELS 字典中加一行。
"""

EMAIL_CHANNELS = {
    "qq.com": {
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "requires_id_cmd": False,
        # 不带括号和引号的 UID SEARCH SINCE/BEFORE 在 QQ 上实测与逐封 INTERNALDATE 结果一致
        "server_date_search": True,
        "display": "QQ 邮箱",
    },
    "163.com": {
        "imap_host": "imap.163.com",
        "imap_port": 993,
        "requires_id_cmd": True,
        "server_date_search": False,
        "display": "163 邮箱",
    },
}

# 默认通道（向后兼容：未知域名回落到 QQ）
_DEFAULT_DOMAIN = "qq.com"


def resolve_channel(email_address: str) -> dict:
    """根据邮箱地址返回对应的通道配置。"""
    domain = email_address.rsplit("@", 1)[-1].lower() if "@" in email_address else ""
    return EMAIL_CHANNELS.get(domain, EMAIL_CHANNELS[_DEFAULT_DOMAIN])


def server_date_search_supported(imap_host: str) -> bool:
    """该 IMAP 服务器的按日期 SEARCH 是否经过实测可信。"""
    return any(
        channel["imap_host"] == imap_host and channel.get("server_date_search")
        for channel in EMAIL_CHANNELS.values()
    )


def supported_domains() -> list[str]:
    """返回所有支持的邮箱域名列表。"""
    return list(EMAIL_CHANNELS.keys())


def is_supported_email(email_address: str) -> bool:
    """检查邮箱是否属于已支持的通道。"""
    domain = email_address.rsplit("@", 1)[-1].lower() if "@" in email_address else ""
    return domain in EMAIL_CHANNELS
