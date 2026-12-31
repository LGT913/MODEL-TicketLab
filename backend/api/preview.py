"""双路预览 `POST /preview/compare`（06 §3.13、FR-09）。

规则（05 §1.2 第 172 行）：预览必须按**该 job 冻结的 profile 快照**渲染 prompt，不得用当前
`ACTIVE` 版本替历史模型解释输出；因此请求可带 `job_id`，不带时退化为显式 `profile_id` +
`profile_version`。单路失败只在该侧返回 error，HTTP 仍 200；两路都超时才 `TL-5041`。

加固要点（08 §1.1）：
1. 两路配置在推理前一次性校验，peft 的模型/适配器只落到 `data/` 内已存在的目录或已登记模型名；
2. 每路都有端到端截止时间（不是只靠 socket 超时），超时只影响该路；
3. 方向定义重新计算哈希并与登记值核对，避免"用新定义冒充旧快照"。
"""

from __future__ import annotations

import json
import re
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request

from fastapi import APIRouter, Depends

from backend.config import (
    CUTOFF_LEN,
    DATA_DIR,
    OLLAMA_HOST,
    PEFT_MODEL_ALLOW,
    PREVIEW_MAX_CHARS,
    PREVIEW_TIMEOUT_SECONDS,
)
from backend.db import get_conn
from backend.errors import ApiError
from backend.profiles import definition_of, definition_sha256, get_version, schema_validate
from backend.storage import safe_resolve

router = APIRouter(tags=["preview"])

SIDE_TYPES = ("ollama", "peft")
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,120}$")
PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|~|[./\\])")
MISSING = object()


def _now_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _verified_sha(profile: sqlite3.Row) -> str:
    """重新计算 definition_json 的哈希：库内定义与登记哈希不一致即不可验证（08 §1.1）。"""
    definition = definition_of(profile)
    actual = definition_sha256(definition)
    declared = str(profile["definition_sha256"] or "")
    if actual != declared:
        raise ApiError(
            "TL-4093",
            "profile 定义与登记哈希不一致",
            {"profile_id": profile["profile_id"], "version": profile["version"], "reason": "PROFILE_UNVERIFIABLE"},
        )
    return declared


def _definition(conn: sqlite3.Connection, payload: dict) -> tuple[dict, str]:
    """返回 (definition, definition_sha256)；sha 由库内定义复核后回显，保证可追溯。"""
    job_id = str(payload.get("job_id") or "").strip()
    if job_id:
        job = conn.execute(
            "SELECT job_id, profile_id, profile_version, definition_sha256 FROM job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if job is None:
            raise ApiError("TL-4041", "任务不存在", {"job_id": job_id})
        # 旧库任务没有 profile 快照：不可再用任何方向解释其输出（05 §1.8）
        if not job["definition_sha256"]:
            raise ApiError(
                "TL-4093",
                "该任务没有 profile 快照（旧库不可验证数据），不能用它做预览",
                {"job_id": job_id, "reason": "PROFILE_UNVERIFIABLE"},
            )
        profile = get_version(conn, job["profile_id"], job["profile_version"])
        if profile is None:
            raise ApiError(
                "TL-4093",
                "任务绑定的 profile 版本已不存在",
                {"profile_id": job["profile_id"], "version": job["profile_version"]},
            )
        # 定义不可变：任务快照、库内登记与重新计算的哈希三者必须一致
        verified = _verified_sha(profile)
        if verified != str(job["definition_sha256"]):
            raise ApiError(
                "TL-4093",
                "任务快照与库内 profile 版本不一致",
                {"job_id": job_id, "reason": "PROFILE_SNAPSHOT_MISMATCH"},
            )
        return definition_of(profile), verified

    profile_id = str(payload.get("profile_id") or "").strip()
    raw_version = str(payload.get("profile_version") or "").strip()
    if not profile_id or not raw_version:
        raise ApiError(
            "TL-4001",
            "必须提供 job_id，或 profile_id + profile_version",
            {"job_id": job_id, "profile_id": profile_id},
        )
    try:
        version = int(raw_version)
    except ValueError:
        raise ApiError("TL-4001", "profile_version 必须是十进制整数", {"profile_version": raw_version}) from None
    profile = get_version(conn, profile_id, version)
    if profile is None:
        raise ApiError("TL-4001", "profile 版本不存在", {"profile_id": profile_id, "version": version})
    return definition_of(profile), _verified_sha(profile)


def _local_dir(value: str, field: str, name: str) -> str:
    """本地路径必须落在 data/ 内且已存在（越界由 safe_resolve 抛 TL-4001）。"""
    path = safe_resolve(DATA_DIR, value)
    if not path.is_dir():
        raise ApiError(
            "TL-4001",
            f"{name}.{field} 必须是 data/ 下已存在的目录",
            {name: {field: value}},
        )
    return str(path)


def _side_spec(payload: dict, name: str) -> dict:
    """两路配置在推理前一次性校验（避免第一路跑完才发现第二路非法）。"""
    spec = payload.get(name)
    if not isinstance(spec, dict):
        raise ApiError("TL-4001", f"{name} 必须是对象", {name: spec})
    kind = str(spec.get("type", "")).strip()
    if kind not in SIDE_TYPES:
        raise ApiError("TL-4001", f"{name}.type 只能是 ollama 或 peft", {name: spec, "allowed": list(SIDE_TYPES)})
    model = str(spec.get("model", "")).strip()
    if not model:
        raise ApiError("TL-4001", f"{name}.model 必填", {name: spec})
    resolved = {**spec, "type": kind, "model": model}
    if kind != "peft":
        return resolved

    # peft 只允许加载 data/ 下的本地模型目录，或已登记的基础模型（离线加载，禁止隐式联网）
    if PATH_RE.match(model):
        resolved["_model_ref"] = _local_dir(model, "model", name)
    elif model in PEFT_MODEL_ALLOW:
        resolved["_model_ref"] = model
    else:
        raise ApiError(
            "TL-4001",
            f"{name}.model 必须是 data/ 下的本地模型目录，或已登记的基础模型",
            {name: {"model": model, "allowed": sorted(PEFT_MODEL_ALLOW)}},
        )
    adapter = str(spec.get("adapter") or "").strip()
    if adapter:
        resolved["adapter"] = adapter
        resolved["_adapter_ref"] = _local_dir(adapter, "adapter", name)
    return resolved


def _run_ollama(spec: dict, system: str, text: str, max_new_tokens: int) -> dict:
    started = time.perf_counter()
    body = {
        "model": spec["model"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}],
        "stream": False,
        "format": "json",
        "options": {"temperature": 0, "num_predict": max_new_tokens},
    }
    request = urllib.request.Request(
        f"{OLLAMA_HOST.rstrip('/')}/api/chat",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=PREVIEW_TIMEOUT_SECONDS) as response:
            raw_body = response.read()
    except (socket.timeout, TimeoutError):
        return {"raw": None, "error": "TIMEOUT", "timed_out": True, "latency_ms": _now_ms(started)}
    except urllib.error.HTTPError as exc:
        return {
            "raw": None,
            "error": f"OLLAMA_HTTP_{exc.code}",
            "timed_out": False,
            "latency_ms": _now_ms(started),
        }
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        timed_out = isinstance(reason, (socket.timeout, TimeoutError))
        return {
            "raw": None,
            "error": "TIMEOUT" if timed_out else f"OLLAMA_UNAVAILABLE: {reason}",
            "timed_out": timed_out,
            "latency_ms": _now_ms(started),
        }

    # 响应信封本身不可解析属于"服务不可用"，与模型输出解析失败（INVALID_JSON）区分开
    try:
        envelope = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {
            "raw": None,
            "error": "OLLAMA_UNAVAILABLE: 响应不是合法 JSON",
            "timed_out": False,
            "latency_ms": _now_ms(started),
        }
    if not isinstance(envelope, dict):
        return {
            "raw": None,
            "error": "OLLAMA_UNAVAILABLE: 响应不是 JSON 对象",
            "timed_out": False,
            "latency_ms": _now_ms(started),
        }
    content = (envelope.get("message") or {}).get("content") or ""
    if not isinstance(content, str):
        content = ""
    return {
        "raw": content,
        "error": "" if content else "EMPTY_OUTPUT",
        "timed_out": False,
        "latency_ms": _now_ms(started),
    }


def _run_peft(spec: dict, system: str, text: str, max_new_tokens: int) -> dict:
    started = time.perf_counter()
    try:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError:
        return {
            "raw": None,
            "error": "PEFT_UNAVAILABLE: 本机未安装 transformers/torch",
            "timed_out": False,
            "latency_ms": _now_ms(started),
        }

    messages = [{"role": "system", "content": system}, {"role": "user", "content": text}]
    model_ref = str(spec.get("_model_ref") or "")
    try:
        tokenizer = AutoTokenizer.from_pretrained(model_ref, local_files_only=True)
        model = AutoModelForCausalLM.from_pretrained(
            model_ref, torch_dtype="auto", device_map="auto", local_files_only=True
        )
        adapter_ref = str(spec.get("_adapter_ref") or "")
        if adapter_ref:
            from peft import PeftModel

            model = PeftModel.from_pretrained(model, adapter_ref)
        prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        encoded = tokenizer(prompt, return_tensors="pt", truncation=True, max_length=CUTOFF_LEN).to(model.device)
        with torch.no_grad():
            generated = model.generate(
                **encoded,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                num_beams=1,
                repetition_penalty=1.0,
                pad_token_id=tokenizer.pad_token_id or tokenizer.eos_token_id,
            )
        output = tokenizer.decode(generated[0][encoded["input_ids"].shape[1] :], skip_special_tokens=True)
        return {"raw": output, "error": "" if output else "EMPTY_OUTPUT", "timed_out": False, "latency_ms": _now_ms(started)}
    except ImportError as exc:  # 缺少 peft 之类的可选依赖
        return {
            "raw": None,
            "error": f"PEFT_UNAVAILABLE: {exc}",
            "timed_out": False,
            "latency_ms": _now_ms(started),
        }
    except Exception as exc:  # 加载/生成/显存等运行时错误一律收敛为单侧失败
        return {"raw": None, "error": f"PEFT_FAILED: {exc}", "timed_out": False, "latency_ms": _now_ms(started)}


def _run_side(spec: dict, system: str, text: str, max_new_tokens: int) -> dict:
    try:
        if spec["type"] == "ollama":
            return _run_ollama(spec, system, text, max_new_tokens)
        return _run_peft(spec, system, text, max_new_tokens)
    except ApiError:
        raise
    except Exception as exc:  # 单侧实现缺陷不得把整页打成 500：转为该侧 error 由调用方展示
        return {"raw": None, "error": f"INTERNAL_ERROR: {exc}", "timed_out": False, "latency_ms": 0}


def _run_with_deadline(spec: dict, system: str, text: str, max_new_tokens: int) -> dict:
    """单路端到端截止时间：线程隔离，超时判该路 TIMEOUT，另一路照常执行。

    socket 超时只覆盖单次网络读写，模型加载/生成本身没有可中断点，因此必须在
    调用边界上给出墙钟上限，否则两路串行时第一路卡住就到不了 `TL-5041`（06 §3.13）。
    """
    box: dict = {}

    def target() -> None:
        try:
            box["result"] = _run_side(spec, system, text, max_new_tokens)
        except ApiError as exc:
            box["api_error"] = exc
        except Exception as exc:
            box["result"] = {"raw": None, "error": f"INTERNAL_ERROR: {exc}", "timed_out": False, "latency_ms": 0}

    worker = threading.Thread(target=target, name="preview-side", daemon=True)
    worker.start()
    worker.join(PREVIEW_TIMEOUT_SECONDS)
    if worker.is_alive():
        return {
            "raw": None,
            "error": "TIMEOUT",
            "timed_out": True,
            "latency_ms": int(PREVIEW_TIMEOUT_SECONDS * 1000),
        }
    if "api_error" in box:
        raise box["api_error"]
    return box.get("result") or {
        "raw": None,
        "error": "INTERNAL_ERROR: 该路没有返回结果",
        "timed_out": False,
        "latency_ms": 0,
    }


def _reject_constant(value: str) -> None:
    raise ValueError(f"非法 JSON 常量 {value}")


def _parse(raw: str | None) -> tuple[dict | None, str]:
    if not raw:
        return None, ""
    try:
        value = json.loads(raw, parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError):
        return None, "INVALID_JSON"
    if not isinstance(value, dict):
        return None, "NOT_OBJECT"
    return value, ""


def _side_payload(result: dict, definition: dict) -> dict:
    parsed, problem = _parse(result.get("raw"))
    error = result.get("error") or problem
    if error:
        parsed = None  # 失败侧一律 parsed=null（06 §3.13）
    schema_ok = False
    if parsed is not None:
        schema_ok = not schema_validate(parsed, definition)
    return {
        "raw": result.get("raw"),
        "parsed": parsed,
        "schema_ok": schema_ok,
        "latency_ms": result.get("latency_ms", 0),
        "error": error or None,
    }


def _changed_fields(left: dict | None, right: dict | None) -> list[str] | None:
    """按键存在性与 JSON 类型比较；任一侧不可解析时返回 None（"无法比较"≠"无差异"）。"""
    if left is None or right is None:
        return None
    changed = []
    for key in sorted(set(left) | set(right)):
        lv, rv = left.get(key, MISSING), right.get(key, MISSING)
        if lv is MISSING or rv is MISSING:
            changed.append(key)
        elif json.dumps(lv, sort_keys=True, ensure_ascii=False) != json.dumps(rv, sort_keys=True, ensure_ascii=False):
            changed.append(key)
    return changed


@router.post("/preview/compare")
def compare(payload: dict, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    raw_text = payload.get("input_text")
    if not isinstance(raw_text, str):
        raise ApiError("TL-4001", "input_text 必须是字符串", {"type": type(raw_text).__name__})
    if len(raw_text) > PREVIEW_MAX_CHARS:
        raise ApiError(
            "TL-4001",
            f"input_text 不超过 {PREVIEW_MAX_CHARS} 字符",
            {"length": len(raw_text), "limit": PREVIEW_MAX_CHARS},
        )
    text = raw_text.strip()
    if not text:
        raise ApiError("TL-4001", "input_text 必填", {})

    definition, definition_sha = _definition(conn, payload)
    baseline_spec = _side_spec(payload, "baseline")
    candidate_spec = _side_spec(payload, "candidate")
    system = str((definition.get("prompt") or {}).get("system") or "")
    max_new_tokens = int((definition.get("prompt") or {}).get("max_new_tokens") or 256)

    base_result = _run_with_deadline(baseline_spec, system, text, max_new_tokens)
    cand_result = _run_with_deadline(candidate_spec, system, text, max_new_tokens)
    if base_result.get("timed_out") and cand_result.get("timed_out"):
        raise ApiError(
            "TL-5041",
            "两路推理均超时",
            {"timeout_seconds": PREVIEW_TIMEOUT_SECONDS, "baseline": baseline_spec["model"]},
        )

    baseline = _side_payload(base_result, definition)
    candidate = _side_payload(cand_result, definition)
    changed = _changed_fields(baseline["parsed"], candidate["parsed"])
    return {
        "baseline": baseline,
        "candidate": candidate,
        "diff": {"changed_fields": changed, "comparable": changed is not None},
        "profile": {
            "profile_id": (definition.get("profile_id") or ""),
            "version": definition.get("version"),
            "definition_sha256": definition_sha,
        },
    }
