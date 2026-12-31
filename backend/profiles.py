"""profile 契约实现（07 §1、05 §1.8、08 §1.1）。

profile 是「方向」的声明式定义：`output schema + mask 规则 + prompt 模板 + 默认 recipe`。
本模块是字段定义的**唯一入口**：训练装配、质检、评测计分、预览都从这里取字段，
不允许任何环节硬编码字段；profile 是不可信输入，解析阶段就要按白名单与资源上限设限。

标识是复合键 `(profile_id, version)`；`definition_json` 写入后不可变，
`definition_sha256 = sha256(canonical_json(definition))` 用于冻结与追溯。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from backend.config import CUTOFF_LEN, PROJECT_ROOT
from backend.errors import ApiError

PROFILE_DIR = PROJECT_ROOT / "configs" / "profiles"
AUDIT_CONFIG = PROJECT_ROOT / "configs" / "audit.yaml"

TOP_KEYS = {"profile_id", "version", "example", "source", "output", "mask", "prompt", "default_recipe_id"}
OUTPUT_KEYS = {"extra_fields", "fields"}
FIELD_KEYS = {"name", "type", "values", "pattern", "max_length", "nullable", "required"}
MASK_KEYS = {"field", "rule"}
PROMPT_KEYS = {"system", "template_version", "max_new_tokens"}
FIELD_TYPES = {"enum", "string", "boolean"}
MASK_RULES = {"trim", "upper", "regex_normalize", "none"}
SOURCES = {"builtin", "agent"}
PROFILE_STATUSES = ("PROFILE_DRAFT", "ACTIVE", "DISABLED")

FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u2028\u2029]")
FORBIDDEN_PROMPT_TOKENS = ("{{", "}}", "{%", "%}", "${", "<script", "`")
NESTED_QUANTIFIER_RE = re.compile(r"\([^()]*[+*][^()]*\)\s*(?:[+*]|\{\d*,?\d*\})")
QUANTIFIED_ALTERNATION_RE = re.compile(r"\((?:[^()]|\([^()]*\))*\|(?:[^()]|\([^()]*\))*\)\s*(?:[+*]|\{\d*,?\d*\})")
DOT_STAR_REPEAT_RE = re.compile(r"\.\*[^)]{0,8}\.\*")
BACKREF_RE = re.compile(r"\\[1-9]")
NESTED_LOOKAROUND_RE = re.compile(r"\(\?[=!<][^()]*\([^()]*\)")

PROFILE_IMPORT_ERRORS: list[dict] = []
_DEFAULT_CACHE: dict | None = None


def token_len(text: str) -> int:
    """中英混排的确定性长度度量（与质检口径同源），避免引入分词依赖。"""
    return len(TOKEN_RE.findall(text))


# ---------------------------------------------------------------- 规范化与哈希


def canonical_json(value: Any) -> str:
    """规范化 JSON（05 §1.3.1）：键序字典序、无空格、UTF-8、不转义中文。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def definition_sha256(definition: dict) -> str:
    return hashlib.sha256(canonical_json(definition).encode("utf-8")).hexdigest()


def job_fingerprint(
    profile_id: str,
    profile_version: int | str,
    definition_sha256_value: str,
    dataset_id: str,
    recipe_id: str,
) -> str:
    """幂等体指纹（05 §1.3.1）：五个字符串字段结构化编码后再哈希，禁止分隔符拼接。"""
    body = {
        "profile_id": str(profile_id),
        "profile_version": str(int(profile_version)),
        "definition_sha256": str(definition_sha256_value),
        "dataset_id": str(dataset_id),
        "recipe_id": str(recipe_id),
    }
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 资源上限


def limits() -> dict:
    """读取 `configs/audit.yaml` 的 `profile_limits`（上限唯一来源，代码里不落魔数）。"""
    try:
        raw = yaml.safe_load(AUDIT_CONFIG.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ApiError("TL-4001", "profile 限额配置无法读取", {"path": str(AUDIT_CONFIG), "error": str(exc)}) from None
    if not isinstance(raw, dict) or not isinstance(raw.get("profile_limits"), dict):
        raise ApiError("TL-4001", "profile 限额配置缺少 profile_limits 段", {"path": str(AUDIT_CONFIG)})
    return dict(raw["profile_limits"])


def _limit(name: str, fallback: int) -> int:
    value = limits().get(name, fallback)
    return int(value)


def _recipe_cutoff_len(recipe_id: str | None) -> int:
    """默认配方的上下文上限（07 §1.1）：配方不存在时退化到全局 cutoff_len。"""
    try:
        from backend import recipes

        for row in recipes.load_all():
            if row["recipe_id"] == recipe_id:
                return int(row["cutoff_len"])
    except (ApiError, OSError, KeyError, ValueError, TypeError):
        pass
    return CUTOFF_LEN


# ---------------------------------------------------------------- 严格 YAML 解析


class _ProfileYamlError(Exception):
    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message
        super().__init__(message)


def _construct_mapping(loader: yaml.SafeLoader, node, deep: bool = False) -> dict:
    seen: set = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise _ProfileYamlError("DUPLICATE_KEY", f"同一层出现重复键 {key}")
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


class _StrictLoader(yaml.SafeLoader):
    """拒绝别名/锚点；自定义标签由 SafeLoader 的构造器白名单兜底拒绝。"""

    def compose_node(self, parent, index):  # type: ignore[override]
        if self.check_event(yaml.events.AliasEvent):
            raise _ProfileYamlError("UNSUPPORTED_YAML_TAG", "禁止使用别名 *alias")
        event = self.peek_event()
        if getattr(event, "anchor", None):
            raise _ProfileYamlError("UNSUPPORTED_YAML_TAG", "禁止使用锚点 &anchor")
        return super().compose_node(parent, index)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_definition_file(path: str | Path) -> dict:
    """解析一份 profile YAML：拒绝重复键、别名/锚点、自定义标签与多文档。"""
    target = Path(path)
    max_bytes = _limit("definition_max_bytes", 65536)
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise ApiError("TL-4001", "profile 文件无法读取", {"path": str(target), "error": str(exc)}) from None
    # 解析前先卡字节数：YAML 解析本身也会消耗 CPU/内存，超限文件不应进入解析器
    if len(raw) > max_bytes:
        raise ApiError(
            "TL-4001",
            "profile 定义校验失败",
            {"reason": "PROFILE_TOO_LARGE", "path": str(target), "bytes": len(raw), "limit": max_bytes},
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError("TL-4001", "profile 文件必须是 UTF-8", {"path": str(target), "error": str(exc)}) from None
    try:
        documents = list(yaml.load_all(text, Loader=_StrictLoader))
    except _ProfileYamlError as exc:
        raise ApiError(
            "TL-4001", "profile YAML 结构被拒绝", {"path": str(target), "reason": exc.reason, "error": exc.message}
        ) from None
    except yaml.YAMLError as exc:
        raise ApiError(
            "TL-4001",
            "profile YAML 无法解析",
            {"path": str(target), "reason": "UNSUPPORTED_YAML_TAG", "error": str(exc)},
        ) from None
    except (TypeError, ValueError) as exc:
        raise ApiError(
            "TL-4001",
            "profile YAML 结构无法构造",
            {"path": str(target), "reason": "INVALID", "error": str(exc)},
        ) from None
    documents = [doc for doc in documents if doc is not None]
    if len(documents) != 1:
        raise ApiError(
            "TL-4001",
            "profile YAML 只允许单文档",
            {"path": str(target), "reason": "UNSUPPORTED_YAML_TAG", "documents": len(documents)},
        )
    if not isinstance(documents[0], dict):
        raise ApiError("TL-4001", "profile 定义必须是映射", {"path": str(target), "reason": "INVALID"})
    return documents[0]


# ---------------------------------------------------------------- 定义校验（VR-11）


def _unknown(mapping: dict, allowed: set[str]) -> list[str]:
    """白名单外的键（非字符串键也按未知键报，避免 sorted/集合比较抛 TypeError）。"""
    return sorted(str(key) for key in set(mapping) - allowed)


def _regex_problem(pattern: str) -> str | None:
    limit = _limit("pattern_max_chars", 256)
    if len(pattern) > limit:
        return f"pattern 长度超过 {limit} 字符"
    if NESTED_QUANTIFIER_RE.search(pattern):
        return "禁止嵌套量词（回溯灾难）"
    if QUANTIFIED_ALTERNATION_RE.search(pattern):
        return "禁止对分支组使用量词（回溯灾难）"
    if DOT_STAR_REPEAT_RE.search(pattern):
        return "禁止重复的通配重复（.*.* 回溯灾难）"
    if BACKREF_RE.search(pattern):
        return "禁止反向引用"
    if "(?>" in pattern:
        return "禁止原子组 (?>...)"
    if NESTED_LOOKAROUND_RE.search(pattern):
        return "禁止嵌套顾视"
    try:
        re.compile(pattern)
    except re.error as exc:
        return f"正则无法编译：{exc}"
    return None


def _depth(value: Any, level: int = 0) -> int:
    """只统计容器嵌套层数（标量不占层），与 07 §1.1「attributes 为最深处」口径一致。"""
    if isinstance(value, dict):
        return max([level, *(_depth(item, level + 1) for item in value.values())])
    if isinstance(value, list):
        return max([level, *(_depth(item, level + 1) for item in value)])
    return max(level - 1, 0)


def _prompt_problem(text: str) -> str | None:
    for token in FORBIDDEN_PROMPT_TOKENS:
        if token in text:
            return f"禁止模板/可执行片段 {token!r}"
    if CONTROL_RE.search(text):
        return "禁止控制符"
    return None


def validate_definition(definition: Any) -> list[dict]:
    """VR-11：返回逐字段错误列表，空列表表示通过（错误含字段路径与原因）。"""
    if not isinstance(definition, dict):
        return [{"field": "$", "reason": "定义必须是映射", "code": "INVALID"}]

    errors: list[dict] = []

    def err(field: str, reason: str, code: str = "INVALID") -> None:
        errors.append({"field": field, "reason": reason, "code": code})

    for key in _unknown(definition, TOP_KEYS):
        err(key, "未声明的顶层键", "UNKNOWN_KEY")
    missing = [key for key in ("profile_id", "version", "output") if key not in definition]
    for key in missing:
        err(key, "缺少必填键", "MISSING_KEY")
    if missing:
        return errors

    profile_id = definition.get("profile_id")
    if not isinstance(profile_id, str) or not FIELD_NAME_RE.match(profile_id):
        err("profile_id", "profile_id 只允许 ^[a-z][a-z0-9_]{0,31}$", "INVALID")
    version = definition.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        err("version", "version 必须是 ≥ 1 的整数", "INVALID")
    if "example" in definition and not isinstance(definition["example"], bool):
        err("example", "example 必须是布尔", "INVALID")
    if "source" in definition and definition["source"] not in SOURCES:
        err("source", f"source 只能是 {sorted(SOURCES)}", "INVALID")
    recipe = definition.get("default_recipe_id", "")
    if not isinstance(recipe, str) or not recipe.strip():
        err("default_recipe_id", "default_recipe_id 必须是非空字符串", "INVALID")

    output = definition.get("output")
    if not isinstance(output, dict):
        err("output", "output 必须是映射", "INVALID")
        return errors
    for key in _unknown(output, OUTPUT_KEYS):
        err(f"output.{key}", "未声明的键", "UNKNOWN_KEY")
    if output.get("extra_fields", "reject") != "reject":
        err("output.extra_fields", "extra_fields 只允许 reject（未声明字段判 Schema 错误）", "INVALID")
    fields = output.get("fields")
    if not isinstance(fields, list) or not fields:
        err("output.fields", "output.fields 必须是非空数组", "INVALID")
        return errors
    max_fields = _limit("max_fields", 32)
    if len(fields) > max_fields:
        err("output.fields", f"字段数 {len(fields)} 超过上限 {max_fields}", "LIMIT_EXCEEDED")

    enum_total = 0
    names: set[str] = set()
    required_count = 0
    for index, spec in enumerate(fields):
        prefix = f"output.fields[{index}]"
        if not isinstance(spec, dict):
            err(prefix, "字段项必须是映射", "INVALID")
            continue
        for key in _unknown(spec, FIELD_KEYS):
            err(f"{prefix}.{key}", "字段属性不在白名单内", "UNKNOWN_KEY")
        name = spec.get("name")
        if not isinstance(name, str) or not FIELD_NAME_RE.match(name):
            err(f"{prefix}.name", "字段名只允许 ^[a-z][a-z0-9_]{0,31}$", "INVALID")
        elif name in names:
            err(f"{prefix}.name", f"字段名重复 {name}", "INVALID")
        else:
            names.add(name)
        ftype = spec.get("type")
        if ftype not in FIELD_TYPES:
            err(f"{prefix}.type", f"type 只能是 {sorted(FIELD_TYPES)}", "INVALID")
            continue
        if not isinstance(spec.get("nullable", False), bool):
            err(f"{prefix}.nullable", "nullable 必须是布尔", "INVALID")
        if not isinstance(spec.get("required", False), bool):
            err(f"{prefix}.required", "required 必须是布尔", "INVALID")
        if spec.get("required") is True:
            required_count += 1
        if ftype == "enum":
            values = spec.get("values")
            if not isinstance(values, list) or not values:
                err(f"{prefix}.values", "枚举为空或不是数组", "INVALID")
            else:
                if len(values) > _limit("enum_max_items", 32):
                    err(f"{prefix}.values", f"枚举项数超过上限 {_limit('enum_max_items', 32)}", "LIMIT_EXCEEDED")
                seen: set[str] = set()
                for pos, value in enumerate(values):
                    if not isinstance(value, str) or not value.strip():
                        err(f"{prefix}.values[{pos}]", "枚举值必须是非空字符串", "INVALID")
                        continue
                    if len(value) > _limit("enum_value_max_chars", 64):
                        err(f"{prefix}.values[{pos}]", "枚举值超过长度上限", "LIMIT_EXCEEDED")
                    if value in seen:
                        err(f"{prefix}.values[{pos}]", f"枚举值重复 {value}", "INVALID")
                    seen.add(value)
                enum_total += len(values)
            for key in ("pattern", "max_length"):
                if key in spec:
                    err(f"{prefix}.{key}", f"enum 字段不允许声明 {key}", "INVALID")
        elif ftype == "boolean":
            for key in ("values", "pattern", "max_length"):
                if key in spec:
                    err(f"{prefix}.{key}", f"boolean 字段不允许声明 {key}", "INVALID")
        else:  # string
            if "values" in spec:
                err(f"{prefix}.values", "string 字段不允许声明 values", "INVALID")
            pattern = spec.get("pattern")
            if pattern is not None:
                if not isinstance(pattern, str):
                    err(f"{prefix}.pattern", "pattern 必须是字符串", "INVALID")
                else:
                    problem = _regex_problem(pattern)
                    if problem:
                        err(f"{prefix}.pattern", problem, "INVALID_PATTERN")
            max_length = spec.get("max_length")
            if max_length is not None:
                limit = _limit("max_length_limit", 512)
                if not isinstance(max_length, int) or isinstance(max_length, bool) or max_length < 1:
                    err(f"{prefix}.max_length", "max_length 必须是正整数", "INVALID")
                elif max_length > limit:
                    err(f"{prefix}.max_length", f"max_length 超过上限 {limit}", "LIMIT_EXCEEDED")
            # 可判分性：required 的 string 必须有 pattern 或 max_length，否则任何字符串都算对
            if spec.get("required") and pattern is None and max_length is None:
                err(
                    f"{prefix}",
                    f"required 的 string 字段 {name} 必须有 pattern 或 max_length，否则无法判分",
                    "PROFILE_NOT_SCORABLE",
                )

    if enum_total > _limit("enum_total_max_items", 512):
        err("output.fields", f"枚举值总规模 {enum_total} 超过上限", "LIMIT_EXCEEDED")
    if required_count == 0:
        err("output.fields", "至少需要一个 required=true 的字段", "PROFILE_NOT_SCORABLE")

    mask = definition.get("mask", [])
    if mask is None:
        mask = []
    if not isinstance(mask, list):
        err("mask", "mask 必须是数组", "INVALID")
    else:
        if len(mask) > _limit("mask_max_rules", 32):
            err("mask", f"mask 规则条数超过上限 {_limit('mask_max_rules', 32)}", "LIMIT_EXCEEDED")
        for index, rule in enumerate(mask):
            prefix = f"mask[{index}]"
            if not isinstance(rule, dict):
                err(prefix, "mask 项必须是映射", "INVALID")
                continue
            for key in _unknown(rule, MASK_KEYS):
                err(f"{prefix}.{key}", "mask 属性不在白名单内", "UNKNOWN_KEY")
            field = rule.get("field")
            if field not in names:
                err(f"{prefix}.field", f"mask 绑定的字段 {field!r} 不存在", "INVALID")
            if rule.get("rule") not in MASK_RULES:
                err(f"{prefix}.rule", f"rule 只能是 {sorted(MASK_RULES)}", "INVALID")

    prompt = definition.get("prompt")
    if not isinstance(prompt, dict):
        err("prompt", "prompt 必须是映射", "INVALID")
    else:
        for key in _unknown(prompt, PROMPT_KEYS):
            err(f"prompt.{key}", "prompt 属性不在白名单内", "UNKNOWN_KEY")
        system = prompt.get("system")
        if not isinstance(system, str) or not system.strip():
            err("prompt.system", "prompt.system 必须是非空字符串", "INVALID")
        else:
            problem = _prompt_problem(system)
            if problem:
                err("prompt.system", problem, "PROMPT_INJECTION")
            if len(system) > _limit("prompt_system_max_chars", 4000):
                err("prompt.system", "prompt.system 超过长度上限", "LIMIT_EXCEEDED")
        total = sum(len(str(value)) for value in prompt.values() if isinstance(value, str))
        if total > _limit("prompt_total_max_chars", 8000):
            err("prompt", f"prompt 段总长 {total} 超过上限", "LIMIT_EXCEEDED")
        max_new_tokens = prompt.get("max_new_tokens", 0)
        max_limit = _limit("max_new_tokens_limit", 1024)
        if not isinstance(max_new_tokens, int) or isinstance(max_new_tokens, bool) or max_new_tokens < 1:
            err("prompt.max_new_tokens", "max_new_tokens 必须是正整数", "INVALID")
        elif max_new_tokens > max_limit:
            err("prompt.max_new_tokens", f"max_new_tokens 超过上限 {max_limit}", "LIMIT_EXCEEDED")
        elif isinstance(system, str):
            # 预算按配方 cutoff_len 计算（07 §1.1）：渲染后提示 + 生成长度必须塞得进上下文
            budget = _recipe_cutoff_len(recipe)
            if token_len(system) + max_new_tokens > budget:
                err(
                    "prompt",
                    f"渲染后提示 {token_len(system)} + max_new_tokens {max_new_tokens} 超过 token 预算 {budget}",
                    "PROMPT_BUDGET_EXCEEDED",
                )

    if not errors:
        try:
            size = len(canonical_json(definition).encode("utf-8"))
        except (TypeError, ValueError):
            err("$", "定义含不可序列化类型（只允许字符串/数字/布尔/null）", "INVALID")
        else:
            if size > _limit("definition_max_bytes", 65536):
                err("$", f"定义总字节 {size} 超过上限 64 KB", "PROFILE_TOO_LARGE")
        depth = _depth(definition)
        if depth > _limit("max_depth", 4):
            err("$", f"结构嵌套深度 {depth} 超过上限", "LIMIT_EXCEEDED")
    return errors


def assert_definition(definition: Any) -> dict:
    """校验不通过即拒绝（内置 YAML 启动失败 / 草案 valid=false）；通过返回定义本体。"""
    errors = validate_definition(definition)
    if errors:
        codes = [item.get("code", "INVALID") for item in errors]
        reason = next(
            (
                code
                for code in ("PROFILE_TOO_LARGE", "PROMPT_BUDGET_EXCEEDED", "PROFILE_NOT_SCORABLE", "INVALID_PATTERN")
                if code in codes
            ),
            codes[0],
        )
        raise ApiError("TL-4001", "profile 定义校验失败", {"reason": reason, "errors": errors})
    return definition


# ---------------------------------------------------------------- 内置 profile


def builtin_definitions(profile_dir: str | Path | None = None) -> list[dict]:
    """加载 `configs/profiles/*.yaml`；任何一份不合法即抛错（fail fast，不静默跳过）。"""
    target = Path(profile_dir) if profile_dir else PROFILE_DIR
    files = sorted(Path(target).glob("*.yaml")) + sorted(Path(target).glob("*.yml"))
    definitions = []
    for path in files:
        definition = load_definition_file(path)
        definition.setdefault("source", "builtin")
        assert_definition(definition)
        definitions.append(definition)
    return definitions


def default_definition() -> dict:
    """内置示例 profile（ticket_extract）；用于未显式传 definition 的旧调用路径。"""
    global _DEFAULT_CACHE
    if _DEFAULT_CACHE is None:
        definitions = builtin_definitions()
        chosen = next((d for d in definitions if d.get("profile_id") == "ticket_extract"), None)
        if chosen is None:
            if not definitions:
                raise ApiError("TL-4001", "缺少内置 profile 定义", {"dir": str(PROFILE_DIR)})
            chosen = definitions[0]
        _DEFAULT_CACHE = chosen
    return _DEFAULT_CACHE


def definition_fields(definition: dict | None = None) -> list[dict]:
    return list((definition or default_definition())["output"]["fields"])


def definition_field_names(definition: dict | None = None) -> list[str]:
    return [spec["name"] for spec in definition_fields(definition)]


def mask_map(definition: dict | None = None) -> dict[str, str]:
    definition = definition or default_definition()
    return {rule["field"]: rule["rule"] for rule in definition.get("mask") or []}


def normalize_value(value: Any, spec: dict, rule: str = "none") -> Any:
    """按字段声明与 mask 规则归一化（评测/预览/质检共用同一份实现）。"""
    if value is None:
        return None
    if spec["type"] == "boolean":
        return value if isinstance(value, bool) else None
    if not isinstance(value, str):
        return None
    text = value.strip() if rule != "none" else value
    if rule == "upper":
        text = text.upper()
    if rule == "regex_normalize" and spec.get("pattern"):
        match = re.match(spec["pattern"], text)
        text = match.group(0) if match else ""
    if spec.get("pattern") and not re.match(spec["pattern"], text):
        return None
    max_length = spec.get("max_length")
    if max_length:
        text = text[: int(max_length)]
    return text or None


def normalize_payload(obj: dict, definition: dict | None = None) -> dict:
    """对已通过 Schema 校验的输出做归一化；缺失字段按 null 处理。"""
    definition = definition or default_definition()
    rules = mask_map(definition)
    return {
        spec["name"]: normalize_value(obj.get(spec["name"]), spec, rules.get(spec["name"], "none"))
        for spec in definition_fields(definition)
    }


def extra_fields(obj: dict, definition: dict | None = None) -> list[str]:
    return sorted(set(obj) - set(definition_field_names(definition)))


def value_multiset(obj: dict, definition: dict | None = None) -> list:
    """按 (类型, 值) 做多重集合，用于识别「值对但填错字段」（VALUE_SHIFT）。"""
    normalized = normalize_payload(obj, definition)
    return sorted((type(value).__name__, repr(value)) for value in normalized.values())


def shifted_fields(gold: dict, pred: dict, definition: dict | None = None) -> list[list[str]]:
    """返回 gold 与 pred 中取值互换的字段对，供 VALUE_SHIFT 记录错位字段对。"""
    left, right = normalize_payload(gold, definition), normalize_payload(pred, definition)
    names = definition_field_names(definition)
    pairs: list[list[str]] = []
    for i, first in enumerate(names):
        for second in names[i + 1 :]:
            if left[first] == right[second] and left[second] == right[first] and left[first] != left[second]:
                pairs.append([first, second])
    return pairs


def schema_validate(obj: Any, definition: dict | None = None) -> list[str]:
    """VR-03/04/05：按 profile 字段声明校验输出，返回错误描述列表（空表示通过）。"""
    definition = definition or default_definition()
    if not isinstance(obj, dict):
        return ["VR-03 输出不是 JSON 对象"]
    fields = definition_fields(definition)
    names = [spec["name"] for spec in fields]
    errors: list[str] = []
    if definition["output"].get("extra_fields", "reject") == "reject":
        extra = sorted(set(obj) - set(names))
        if extra:
            errors.append(f"VR-03 多余字段 {','.join(extra)}")
    rules = mask_map(definition)

    for spec in fields:
        name, ftype = spec["name"], spec["type"]
        if name not in obj:
            if spec.get("required"):
                errors.append(f"VR-03 缺字段 {name}")
            continue
        raw = obj[name]
        if raw is None:
            if not spec.get("nullable"):
                errors.append(f"VR-03 字段 {name} 不允许为 null")
            continue
        if ftype == "boolean":
            if not isinstance(raw, bool):
                errors.append(f"VR-05 字段 {name} 必须是布尔")
            continue
        if not isinstance(raw, str):
            errors.append(f"VR-03 字段 {name} 必须是字符串")
            continue
        value = normalize_value(raw, spec, rules.get(name, "none"))
        if ftype == "enum":
            if value not in spec["values"]:
                errors.append(f"VR-04 字段 {name} 枚举非法")
            continue
        if value is None:
            if spec.get("pattern"):
                errors.append(f"VR-05 字段 {name} 不满足 pattern {spec['pattern']}")
            elif not spec.get("nullable"):
                errors.append(f"VR-03 字段 {name} 不能为空")
            continue
        if spec.get("pattern") and not re.match(spec["pattern"], value):
            errors.append(f"VR-05 字段 {name} 不满足 pattern")
    return errors


# 兼容旧名（worker/split.py、tests 等以 validate_payload 调用）
def validate_payload(obj: Any, definition: dict | None = None) -> list[str]:
    return schema_validate(obj, definition)


# ---------------------------------------------------------------- 入库与查询


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def definition_of(row) -> dict:
    return json.loads(row["definition_json"])


def get_version(conn, profile_id: str, version: int):
    return conn.execute(
        "SELECT * FROM profile WHERE profile_id = ? AND version = ?", (profile_id, int(version))
    ).fetchone()


def get_active(conn, profile_id: str):
    return conn.execute(
        "SELECT * FROM profile WHERE profile_id = ? AND status = 'ACTIVE' ORDER BY version DESC LIMIT 1",
        (profile_id,),
    ).fetchone()


def assert_active(conn, profile_id: str, version: int):
    """版本必须存在且为 ACTIVE：不存在 → TL-4001；非 ACTIVE → TL-4093（detail.status）。"""
    row = get_version(conn, profile_id, version)
    if row is None:
        raise ApiError("TL-4001", "profile 版本不存在", {"profile_id": profile_id, "version": version})
    if row["status"] != "ACTIVE":
        raise ApiError(
            "TL-4093",
            "profile 版本不是 ACTIVE",
            {"profile_id": profile_id, "version": int(version), "status": row["status"]},
        )
    return row


def assert_uploadable(conn, profile_id: str, version: int):
    """上传数据集的版本校验：不存在 → TL-4001；DISABLED → TL-4093。

    允许 `PROFILE_DRAFT` 上传，依据 FR-14 前置（确认前必须有按该版本质检并获批的数据集），
    否则草案永远无法满足确认条件；任务创建仍要求 ACTIVE（见 `assert_active`）。
    """
    row = get_version(conn, profile_id, version)
    if row is None:
        raise ApiError("TL-4001", "profile 版本不存在", {"profile_id": profile_id, "version": version})
    if row["status"] == "DISABLED":
        raise ApiError(
            "TL-4093",
            "profile 版本已停用，不再接受新数据集",
            {"profile_id": profile_id, "version": int(version), "status": row["status"]},
        )
    return row


def definition_for(conn, profile_id: str, version: int) -> dict:
    row = get_version(conn, profile_id, version)
    if row is None:
        raise ApiError("TL-4001", "profile 版本不存在", {"profile_id": profile_id, "version": version})
    return definition_of(row)


def register_builtin(conn, profile_dir: str | Path | None = None) -> list[dict]:
    """内置 YAML 启动导入（07 §6）：幂等；同 sha 空操作；sha 不同拒绝覆盖；不复活 DISABLED。"""
    errors: list[dict] = []
    try:
        definitions = builtin_definitions(profile_dir)
    except ApiError as exc:
        errors.append({"profile_id": "", "version": 0, "reason": exc.code, "detail": exc.detail})
        definitions = []

    for definition in definitions:
        profile_id = str(definition["profile_id"])
        version = int(definition["version"])
        sha = definition_sha256(definition)
        row = get_version(conn, profile_id, version)
        try:
            if row is None:
                has_active = conn.execute(
                    "SELECT 1 FROM profile WHERE profile_id = ? AND status = 'ACTIVE'", (profile_id,)
                ).fetchone()
                status = "PROFILE_DRAFT" if has_active else "ACTIVE"
                stamp = _now()
                conn.execute(
                    "INSERT INTO profile (profile_id, version, status, definition_json, definition_sha256,"
                    " example, source, created_at, activated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        profile_id,
                        version,
                        status,
                        json.dumps(definition, ensure_ascii=False),
                        sha,
                        1 if definition.get("example") else 0,
                        "builtin",
                        stamp,
                        stamp if status == "ACTIVE" else None,
                    ),
                )
                conn.commit()
            elif row["definition_sha256"] != sha:
                errors.append(
                    {
                        "profile_id": profile_id,
                        "version": version,
                        "reason": "DEFINITION_CHANGED",
                        "detail": "同版本内容不可变：请把 YAML 的 version +1 后再导入",
                    }
                )
        except Exception as exc:  # 单条导入失败不得影响启动其余部分，但必须可见
            conn.rollback()
            errors.append({"profile_id": profile_id, "version": version, "reason": "IMPORT_FAILED", "detail": str(exc)})

    PROFILE_IMPORT_ERRORS[:] = errors
    for item in errors:
        print(f"[profile] 内置导入失败: {item}")
    return errors
