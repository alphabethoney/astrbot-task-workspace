"""Dependency-free validation shared by the runtime and offline installer."""
from __future__ import annotations

import json


def validate_target(value):
    fields = {
        "user": {"kind", "platform", "bot", "user_id"},
        "group": {"kind", "platform", "bot", "group_id"},
        "member": {"kind", "platform", "bot", "group_id", "user_id"},
    }
    if not isinstance(value, dict) or not isinstance(value.get("kind"), str):
        raise ValueError("target 必须为作用域对象")
    if value["kind"] not in fields or set(value) != fields[value["kind"]]:
        raise ValueError("作用域字段无效")
    if any(not isinstance(v, str) or not v.strip() or len(v) > 200 for v in value.values()):
        raise ValueError("作用域值无效")
    return value


def validate_access_config(value):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError("access 配置必须为对象")
    supported = {"max_requests", "max_concurrent", "max_windows", "max_cost_micros"}
    quota_keys = {"quota_ceilings", "global_quotas", "user_quotas", "group_quotas"}
    if set(value) - quota_keys - {"super_admins", "workspace_owners", "admissions", "dashboard_identities"}:
        raise ValueError("access 包含未知配置字段")
    for key in ("super_admins", "workspace_owners"):
        items = value.get(key, [])
        if not isinstance(items, list):
            raise ValueError(key + " 必须为列表")
        for item in items:
            if validate_target(item)["kind"] != "user":
                raise ValueError(key + " 仅接受完整用户身份")
    for key in quota_keys:
        values = value.get(key, {})
        if (not isinstance(values, dict) or set(values) - supported
                or any(type(v) is not int or v < 1 for v in values.values())):
            raise ValueError(key + " 配置无效")
    rules = value.get("admissions", [])
    if not isinstance(rules, list):
        raise ValueError("主机准入必须为列表")
    for rule in rules:
        if (not isinstance(rule, dict) or set(rule) != {"target", "enabled"}
                or type(rule["enabled"]) is not bool):
            raise ValueError("主机准入配置无效")
        validate_target(rule["target"])
    mappings = value.get("dashboard_identities", {})
    if not isinstance(mappings, dict):
        raise ValueError("后台身份映射配置无效")
    for name, mapping in mappings.items():
        if (not isinstance(name, str) or not name.strip() or not isinstance(mapping, dict)
                or set(mapping) != {"platform", "bot", "user_id", "umo", "group_id"}):
            raise ValueError("后台身份映射字段无效")
        if (any(not isinstance(v, str) for v in mapping.values())
                or not all(mapping[k].strip() for k in ("platform", "bot", "user_id", "umo"))):
            raise ValueError("后台身份映射值无效")
        validate_target({"kind": "user", **{k: mapping[k] for k in ("platform", "bot", "user_id")}})
    return value
