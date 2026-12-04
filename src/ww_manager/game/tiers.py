"""档位语义：SD / HD / UHD 的顺序、中文名、安装状态码与校验。

档位集合来自 base/paths.py 的 TIER_CONTENT_DIRS；目录表、菜单顺序、中文名
三张表由 tests/test_resource_tier.py::TierTableConsistencyTests 强制一致。
"""

from ww_manager.base.errors import ConfigError
from ww_manager.base.i18n import t
from ww_manager.base.paths import TIER_CONTENT_DIRS

# 默认档位排最前：RESOURCE_TIERS[0] 就是「没选过时用哪个」。
# 顺序取自目录表的键顺序（hd, sd, uhd），两边不会各写一份。
RESOURCE_TIERS = tuple(TIER_CONTENT_DIRS)
# 展示顺序按容量从小到大（菜单里 SD 在最上面），与默认值顺序无关。
TIER_MENU_ORDER = ("sd", "hd", "uhd")
DEFAULT_TIER = "hd"
# 档位的中文名：菜单、状态表、删除确认都用这一份。
TIER_NAMES = {"sd": "流畅", "hd": "高清", "uhd": "极致"}

# 安装状态码：业务判断只认这几个码，中文文案见 TIER_STATE_LABELS。
TIER_INSTALLED = "installed"
TIER_UNFINISHED = "unfinished"  # 更新中途中断，登记与实际不一致
TIER_UNVERIFIED = "unverified"  # 有目录或版本记录，但没有完整安装标记
TIER_MISSING = "missing"

TIER_STATE_LABELS = {
    TIER_INSTALLED: "已安装",
    TIER_UNFINISHED: "更新未完成",
    TIER_UNVERIFIED: "未登记/不完整",
    TIER_MISSING: "未安装",
}


def tier_name(tier: str) -> str:
    """档位的展示名；未知档位原样返回。"""
    return t(TIER_NAMES.get(tier, tier))


def tier_state_label(state: str) -> str:
    """状态码转展示文案；未知码原样返回。"""
    return t(TIER_STATE_LABELS.get(state, state))


def validate_tier(tier: str) -> str:
    """规范化档位名；非法值直接报错，避免后面写成半截目录。"""
    tier = tier.lower()
    if tier not in RESOURCE_TIERS:
        raise ConfigError(t("无效的资源档位: {tier} (可选: {choices})", tier=tier, choices=", ".join(RESOURCE_TIERS)))
    return tier
