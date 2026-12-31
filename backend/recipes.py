"""配方加载与入库同步（07 §7.1）：`configs/recipes/*.yaml` 是唯一来源。

约定：
- 代码里不写死超参，DB 的 `recipe` 表在 `init_db()` 时按本目录同步（upsert）；
- `template` 必须为 `qwen`，违反即拒绝加载（RISK-05：训练/评测/Modelfile 三处一致）。
"""

from __future__ import annotations

from pathlib import Path

import yaml

from backend.config import PROJECT_ROOT
from backend.errors import ApiError

RECIPE_DIR = PROJECT_ROOT / "configs" / "recipes"
REQUIRED_TEMPLATE = "qwen"
INT_FIELDS = ("lora_rank", "lora_alpha", "epochs", "batch_size", "grad_accum", "cutoff_len")
FIELDS = ("recipe_id", "name", "base_model", "template", "lora_target", *INT_FIELDS, "lr")


def read_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ApiError("TL-4001", "配置文件无法解析", {"path": str(path), "error": str(exc)})
    if not isinstance(data, dict):
        raise ApiError("TL-4001", "配置文件内容必须是映射", {"path": str(path)})
    return data


def normalize_recipe(raw: dict) -> dict:
    missing = [key for key in FIELDS if raw.get(key) in (None, "")]
    if missing:
        raise ApiError("TL-4001", "配方缺少字段", {"missing": missing})
    recipe = {key: raw[key] for key in FIELDS}
    recipe["recipe_id"] = str(recipe["recipe_id"]).strip()
    recipe["base_model"] = str(recipe["base_model"]).strip()
    recipe["lora_target"] = str(recipe["lora_target"]).strip()
    recipe["template"] = str(recipe["template"]).strip()
    if recipe["template"] != REQUIRED_TEMPLATE:
        raise ApiError(
            "TL-4001",
            "template 必须为 qwen",
            {"template": recipe["template"], "required": REQUIRED_TEMPLATE},
        )
    try:
        for key in INT_FIELDS:
            recipe[key] = int(recipe[key])
        recipe["lr"] = float(recipe["lr"])
    except (TypeError, ValueError):
        raise ApiError("TL-4001", "配方字段类型非法", {"recipe_id": recipe["recipe_id"]}) from None

    invalid = {
        key: recipe[key]
        for key, low in (("lora_rank", 1), ("lora_alpha", 1), ("epochs", 1), ("batch_size", 1),
                         ("grad_accum", 1), ("cutoff_len", 64))
        if recipe[key] < low
    }
    if recipe["lr"] <= 0:
        invalid["lr"] = recipe["lr"]
    if invalid:
        raise ApiError("TL-4001", "配方字段取值越界", {"invalid": invalid})
    recipe["is_active"] = int(raw.get("is_active", 1))
    return recipe


def load_all(recipe_dir: Path | None = None) -> list[dict]:
    target = recipe_dir or RECIPE_DIR
    files = sorted(Path(target).glob("*.yaml")) + sorted(Path(target).glob("*.yml"))
    return [normalize_recipe(read_yaml(path)) for path in files]


def by_id(recipe_id: str, recipe_dir: Path | None = None) -> dict:
    for recipe in load_all(recipe_dir):
        if recipe["recipe_id"] == recipe_id:
            return recipe
    raise ApiError("TL-4221", "配方不存在", {"recipe_id": recipe_id})


def sync(conn, recipes: list[dict] | None = None) -> list[str]:
    """把配方 upsert 进 `recipe` 表，返回同步到的 recipe_id 列表。

    `is_active` 是运行时管理状态（停用/启用由库里改），因此只在新插入时取 YAML 值，
    已存在的行不被 YAML 覆盖，否则人工停用的配方会在每次启动时被重新启用。
    """
    items = recipes if recipes is not None else load_all()
    columns = [*FIELDS, "is_active"]
    marks = ", ".join("?" for _ in columns)
    updates = ", ".join(f"{name} = excluded.{name}" for name in FIELDS if name != "recipe_id")
    for recipe in items:
        conn.execute(
            f"INSERT INTO recipe ({', '.join(columns)}) VALUES ({marks})"
            f" ON CONFLICT(recipe_id) DO UPDATE SET {updates}",
            tuple(recipe[name] for name in columns),
        )
    conn.commit()
    return [recipe["recipe_id"] for recipe in items]
