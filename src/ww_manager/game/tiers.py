"""档位语义：SD / HD / UHD 三个资源档位。"""

from ww_manager.base.errors import ConfigError

# 顺序即菜单顺序；hd 是默认档位，也是全量清单里唯一允许的档位目录。
RESOURCE_TIERS = ("hd", "sd", "uhd")
DEFAULT_TIER = "hd"


def validate_tier(tier: str) -> str:
    """规范化档位名；非法值直接报错，避免后面写成半截目录。"""
    tier = tier.lower()
    if tier not in RESOURCE_TIERS:
        raise ConfigError(f"无效的资源档位: {tier} (可选: {', '.join(RESOURCE_TIERS)})")
    return tier
