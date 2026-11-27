"""档位语义：SD / HD / UHD 三个资源档位。

档位集合（有哪些档位）来自 `base/paths.py` 的目录表；本模块补顺序、中文名与校验。
加一个档位要同时动三张表（目录表 / `TIER_MENU_ORDER` / `TIER_NAMES`），
`tests/test_resource_tier.py::TierTableConsistencyTests` 会强制它们保持一致。
"""

from ww_manager.base.errors import ConfigError
from ww_manager.base.paths import TIER_CONTENT_DIRS

# 默认档位排最前：`RESOURCE_TIERS[0]` 就是「没选过时用哪个」。
# 顺序取自目录表的键顺序（hd, sd, uhd），两边不会各写一份。
RESOURCE_TIERS = tuple(TIER_CONTENT_DIRS)
# 展示顺序按容量从小到大（菜单里 SD 在最上面），与默认值顺序无关。
TIER_MENU_ORDER = ("sd", "hd", "uhd")
DEFAULT_TIER = "hd"
# 档位的中文名：菜单、状态表、删除确认都用这一份。
TIER_NAMES = {"sd": "流畅", "hd": "高清", "uhd": "极致"}


def validate_tier(tier: str) -> str:
    """规范化档位名；非法值直接报错，避免后面写成半截目录。"""
    tier = tier.lower()
    if tier not in RESOURCE_TIERS:
        raise ConfigError(f"无效的资源档位: {tier} (可选: {', '.join(RESOURCE_TIERS)})")
    return tier
