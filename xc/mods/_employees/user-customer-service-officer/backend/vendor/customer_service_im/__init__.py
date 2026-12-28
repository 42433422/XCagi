"""用户客服员工：外部微信/抖音私信与指定业务群接待能力。"""

from .core import (
    clean_group_title,
    default_im_config,
    draft_customer_reply,
    handle_im_turn,
    im_status,
    is_excluded_contact,
    is_explicit_contact,
    is_target_group,
    load_im_config,
    match_target,
    name_matches,
)

__all__ = [
    "clean_group_title",
    "default_im_config",
    "draft_customer_reply",
    "handle_im_turn",
    "im_status",
    "is_excluded_contact",
    "is_explicit_contact",
    "is_target_group",
    "load_im_config",
    "match_target",
    "name_matches",
]
