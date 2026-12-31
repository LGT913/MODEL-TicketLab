"""训练装配与执行（05 §3、TC-15~TC-17）。

用法：
    python -m worker.train --config configs/t4-smoke.yaml --max-steps 11
    python -m worker.train --config configs/t4-smoke.yaml --dry-run
    python -m worker.train --recipe configs/recipes/base.yaml \
        --dataset data/raw/<sha256>.jsonl --output-dir artifacts/job_x/adapter/1

约定：
- 超参只来自 `configs/recipes/*.yaml` 或 claim 下发的 `recipe_snapshot`，代码里不写死；
- `template` 必须为 `qwen`（RISK-05）；
- 训练结束写 `train_summary.json`（05 §3 约束 4）：步数取日志实测值，不拿 `max_steps` 冒充；
- 退出码 0 之后还要确认适配器真的落盘，否则按失败处理；
- OOM 降级只按固定顺序执行，每次尝试都记进 `attempts` 并单独落日志。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):  # 允许直接 python worker/train.py
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml

from backend.config import PROJECT_ROOT
from backend.errors import ApiError
from backend.recipes import by_id, normalize_recipe, read_yaml
from backend.storage import sha256_bytes

DATASET_NAME = "ticket_sft"
OOM_MARKERS = ("cuda out of memory", "outofmemoryerror", "out of memory")
GPU_SAMPLE_SECONDS = 2.0
LOG_TAIL_BYTES = 4000
WEIGHT_SUFFIXES = (".safetensors", ".bin")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 装配


def plan_degradations(recipe: dict) -> list[dict]:
    """05 §3 的固定降级顺序：batch-1 且 grad×2 ⇒ cutoff 减半 ⇒ 仍 OOM 则失败。

    batch 已为 1 的配方（如 rc_low_vram）跳过第一步，直接减半 cutoff，避免出现「batch 1 再减一」的无意义尝试。
    """
    current = {
        "batch_size": int(recipe["batch_size"]),
        "grad_accum": int(recipe["grad_accum"]),
        "cutoff_len": int(recipe["cutoff_len"]),
    }
    plan = [{**current, "reason": "baseline"}]
    if current["batch_size"] > 1:
        current = {
            "batch_size": current["batch_size"] - 1,
            "grad_accum": current["grad_accum"] * 2,
            "cutoff_len": current["cutoff_len"],
        }
        plan.append({**current, "reason": "batch-1 & grad x2"})
    halved = max(256, current["cutoff_len"] // 2)
    if halved != current["cutoff_len"]:
        plan.append({**current, "cutoff_len": halved, "reason": "cutoff halved"})
    return plan


def prepare_dataset(dataset_path: Path, dataset_dir: Path) -> tuple[Path, str]:
    """把训练集复制到 dataset_dir 并以 alpaca 列映射注册为 ticket_sft（不改 LLaMA-Factory 源码）。

    返回（副本路径, 副本 sha256）：摘要用副本哈希，避免「校验一份、训练另一份」。
    """
    source = Path(dataset_path)
    if not source.is_file():
        raise ApiError("TL-5001", "训练数据不存在", {"dataset": str(source)})
    for line_no, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            json.loads(line)
        except json.JSONDecodeError:
            raise ApiError("TL-4001", "训练数据存在非法 JSON 行", {"line": line_no}) from None

    dataset_dir.mkdir(parents=True, exist_ok=True)
    target = dataset_dir / "train.jsonl"
    shutil.copyfile(source, target)
    info = {
        DATASET_NAME: {
            "file_name": target.name,
            "formatting": "alpaca",
            "columns": {"prompt": "instruction", "query": "input", "response": "output"},
        }
    }
    (dataset_dir / "dataset_info.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return target, sha256_bytes(target.read_bytes())


def build_config(
    recipe: dict,
    dataset_dir: Path,
    output_dir: Path,
    *,
    batch_size: int | None = None,
    grad_accum: int | None = None,
    cutoff_len: int | None = None,
    max_steps: int | None = None,
    seed: int = 42,
) -> dict:
    """装配 LLaMA-Factory 训练配置：QLoRA 4bit + qwen 模板 + 配方超参。"""
    config = {
        "model_name_or_path": recipe["base_model"],
        "stage": "sft",
        "do_train": True,
        "finetuning_type": "lora",
        "lora_target": recipe["lora_target"],
        "lora_rank": recipe["lora_rank"],
        "lora_alpha": recipe["lora_alpha"],
        "quantization_bit": 4,
        "template": recipe["template"],
        "dataset": DATASET_NAME,
        "dataset_dir": str(dataset_dir),
        "cutoff_len": int(cutoff_len or recipe["cutoff_len"]),
        "per_device_train_batch_size": int(batch_size or recipe["batch_size"]),
        "gradient_accumulation_steps": int(grad_accum or recipe["grad_accum"]),
        "learning_rate": recipe["lr"],
        "num_train_epochs": recipe["epochs"],
        "lr_scheduler_type": "cosine",
        "logging_steps": 1,
        "plot_loss": True,
        "report_to": "none",
        "fp16": True,  # T4 不支持 bf16
        "seed": int(seed),
        "data_seed": int(seed),
        "output_dir": str(output_dir),
        "overwrite_output_dir": True,
    }
    if max_steps:
        config["max_steps"] = int(max_steps)
    return config


def write_config(config: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------- 执行


class GpuPeakSampler(threading.Thread):
    """子进程训练读不到本进程的 torch 统计，改为采样 nvidia-smi 的整卡已用显存峰值（口径见 05 §3）。"""

    def __init__(self, interval: float = GPU_SAMPLE_SECONDS) -> None:
        super().__init__(daemon=True)
        self.interval = interval
        self.peak_mb = 0
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            self._sample()
            self._stop_event.wait(self.interval)

    def _sample(self) -> None:
        try:
            proc = subprocess.run(
                ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            self._stop_event.set()  # 无 GPU / 无驱动：不再采样，峰值记 null
            return
        if proc.returncode != 0:
            self._stop_event.set()  # 命令存在但取不到值（如驱动异常）：不把空输出当 0
            return
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line.isdigit():
                self.peak_mb = max(self.peak_mb, int(line))

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=10)


def read_tail(path: Path, size: int = LOG_TAIL_BYTES) -> str:
    if not path.exists():
        return ""
    with path.open("rb") as handle:
        handle.seek(0, 2)
        handle.seek(max(0, handle.tell() - size))
        return handle.read().decode("utf-8", "replace")


def log_contains_oom(path: Path) -> bool:
    """全量扫日志：OOM 栈不一定落在尾部，不能用 tail 当唯一判据。"""
    if not path.exists():
        return False
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            lowered = line.lower()
            if any(marker in lowered for marker in OOM_MARKERS):
                return True
    return False


def parse_trainer_log(output_dir: Path) -> dict:
    """从 trainer_log.jsonl 取步数、末次 loss 与耗时区间；缺失时字段为 None。"""
    path = Path(output_dir) / "trainer_log.jsonl"
    step = first_step = loss = first_t = last_t = None
    samples = 0
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            current = entry.get("current_steps")
            if isinstance(current, int):
                first_step = current if first_step is None else first_step
                step = current
            if isinstance(entry.get("loss"), (int, float)):
                loss = float(entry["loss"])
            elapsed = entry.get("elapsed_time")
            if isinstance(elapsed, (int, float)):
                samples += 1
                first_t = float(elapsed) if first_t is None else first_t
                last_t = float(elapsed)
    return {
        "step": step,
        "first_step": first_step,
        "loss_last": loss,
        "first_t": first_t,
        "last_t": last_t,
        "samples": samples,
    }


def actual_step(output_dir: Path) -> int | None:
    """实际训练步数：优先 trainer_state.json，其次结果文件，最后日志；都没有则为 None（不猜）。"""
    for name in ("trainer_state.json", "all_results.json", "train_results.json"):
        path = Path(output_dir) / name
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        value = data.get("global_step")
        if isinstance(value, int):
            return value
    return parse_trainer_log(output_dir)["step"]


def seconds_per_step(output_dir: Path, step: int | None) -> float | None:
    """首末两条日志的区间平均；不足两条记录时返回 None，不拿请求步数补算。"""
    stats = parse_trainer_log(output_dir)
    if stats["samples"] < 2 or stats["last_t"] is None or stats["first_t"] is None:
        return None
    delta_steps = (stats["step"] or 0) - (stats["first_step"] or 0)
    if delta_steps <= 0:
        return None
    return round((stats["last_t"] - stats["first_t"]) / delta_steps, 2)


def verify_adapter(output_dir: Path) -> dict:
    """训练返回 0 不等于适配器已落盘：必须同时有 adapter_config.json 与非空权重文件。"""
    config_path = Path(output_dir) / "adapter_config.json"
    weights = [
        path
        for path in Path(output_dir).rglob("*")
        if path.suffix in WEIGHT_SUFFIXES and path.is_file() and path.stat().st_size > 0
    ]
    if not config_path.is_file() or not weights:
        files = sorted(path.name for path in Path(output_dir).iterdir()) if Path(output_dir).is_dir() else []
        raise ApiError(
            "TL-5001",
            "训练进程退出但未产出适配器",
            {"output_dir": str(output_dir), "adapter_config": config_path.is_file(), "weights": len(weights), "files": files[:10]},
        )
    return {"adapter_config": str(config_path), "weights": [str(path) for path in weights]}


def llamafactory_cli() -> str:
    exe = shutil.which("llamafactory-cli")
    if exe is None:
        raise ApiError(
            "TL-5001",
            "未找到 llamafactory-cli（云端 GPU 会话内需先安装 LLaMA-Factory）",
            {"hint": "pip install llamafactory"},
        )
    return exe


def run_training(config: dict, output_dir: Path, log_path: Path) -> tuple[int, str, float | None]:
    """跑一次训练子进程；返回退出码、日志尾部、采样到的整卡峰值显存（GB）。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    config_path = write_config(config, output_dir / "llamafactory.yaml")
    sampler = GpuPeakSampler()
    sampler.start()
    try:
        with log_path.open("w", encoding="utf-8") as log:
            proc = subprocess.run(
                [llamafactory_cli(), "train", str(config_path)],
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(PROJECT_ROOT),
            )
    finally:
        sampler.stop()
    peak = round(sampler.peak_mb / 1024, 2) if sampler.peak_mb else None
    return proc.returncode, read_tail(log_path), peak


def write_summary(
    output_dir: Path,
    recipe: dict,
    config: dict,
    *,
    status: str,
    dataset_sha: str,
    attempts: list[dict],
    peak_mem_gb: float | None,
    started_at: str,
    error: dict | None = None,
) -> dict:
    step = actual_step(output_dir)
    summary = {
        "status": status,
        "step": step,
        "loss_last": parse_trainer_log(output_dir)["loss_last"],
        "peak_mem_gb": peak_mem_gb,
        "s_per_step": seconds_per_step(output_dir, step),
        "cutoff_len": config["cutoff_len"],
        "batch_size": config["per_device_train_batch_size"],
        "grad_accum": config["gradient_accumulation_steps"],
        "recipe_id": recipe["recipe_id"],
        "base_model": recipe["base_model"],
        "template": recipe["template"],
        "lora_target": recipe["lora_target"],
        "epochs_config": recipe["epochs"],
        "max_steps": config.get("max_steps"),
        "metrics_note": {
            "peak_mem_gb": "nvidia-smi 整卡采样峰值，估计值（含其它进程）",
            "s_per_step": "首末两条训练日志的区间平均",
            "step": "训练器实际完成步数，取 trainer_state/all_results/trainer_log",
        },
        "dataset_sha256": dataset_sha,
        "adapter_dir": str(output_dir),
        "attempts": attempts,
        "started_at": started_at,
        "finished_at": now(),
    }
    if error:
        summary["error"] = error
    (output_dir / "train_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def train(
    recipe: dict,
    dataset_path: Path,
    output_dir: Path,
    *,
    max_steps: int | None = None,
    seed: int = 42,
    dry_run: bool = False,
) -> dict:
    output_dir = Path(output_dir)
    # 数据集放在 output_dir 的同级目录：overwrite_output_dir 清空输出目录时不会连带删掉训练数据
    dataset_dir = output_dir.with_name(output_dir.name + "-data")
    _, dataset_sha = prepare_dataset(Path(dataset_path), dataset_dir)
    started_at = now()
    plan = plan_degradations(recipe)
    attempts: list[dict] = []
    peak_mem_gb = None
    config: dict = {}

    for index, item in enumerate(plan):
        params = {key: value for key, value in item.items() if key != "reason"}
        config = build_config(recipe, dataset_dir, output_dir, max_steps=max_steps, seed=seed, **params)
        config_path = write_config(config, output_dir / "llamafactory.yaml")
        if dry_run:
            return {
                "dry_run": True,
                "config_path": str(config_path),
                "dataset_dir": str(dataset_dir),
                "dataset_sha256": dataset_sha,
                "config": config,
                "degradation_plan": plan,
            }

        log_path = output_dir / f"train-{index}.log"
        code, tail, peak_mem_gb = run_training(config, output_dir, log_path)
        oom = code != 0 and log_contains_oom(log_path)
        attempts.append({**params, "reason": item["reason"], "exit_code": code,
                         "result": "OK" if code == 0 else ("OOM" if oom else "ERROR")})
        if code == 0:
            try:
                verify_adapter(output_dir)
                step = actual_step(output_dir)
                if max_steps and step != max_steps:
                    raise ApiError(
                        "TL-5001",
                        "训练步数与预期不符",
                        {"max_steps": max_steps, "actual_step": step},
                    )
            except ApiError as exc:
                write_summary(
                    output_dir, recipe, config, status="FAILED", dataset_sha=dataset_sha,
                    attempts=attempts, peak_mem_gb=peak_mem_gb, started_at=started_at,
                    error={"code": exc.code, "message": exc.message},
                )
                raise
            return write_summary(
                output_dir, recipe, config, status="OK", dataset_sha=dataset_sha,
                attempts=attempts, peak_mem_gb=peak_mem_gb, started_at=started_at,
            )
        if not oom:
            write_summary(
                output_dir, recipe, config, status="FAILED", dataset_sha=dataset_sha,
                attempts=attempts, peak_mem_gb=peak_mem_gb, started_at=started_at,
                error={"code": "TL-5001", "message": tail[-500:]},
            )
            raise ApiError("TL-5001", "训练进程异常退出", {"exit_code": code, "log": str(log_path)})

    write_summary(
        output_dir, recipe, config, status="FAILED", dataset_sha=dataset_sha,
        attempts=attempts, peak_mem_gb=peak_mem_gb, started_at=started_at,
        error={"code": "TL-5001", "message": "降级方案已用尽，仍显存不足"},
    )
    raise ApiError("TL-5001", "显存不足且降级方案已用尽", {"attempts": attempts})


# ---------------------------------------------------------------- CLI


def resolve_recipe(args: argparse.Namespace, run_cfg: dict) -> dict:
    if args.recipe_snapshot:
        raw = json.loads(Path(args.recipe_snapshot).read_text(encoding="utf-8"))
        return normalize_recipe(raw)
    if args.recipe:
        return normalize_recipe(read_yaml(Path(args.recipe)))
    if run_cfg.get("base_model"):
        return normalize_recipe(run_cfg)
    if run_cfg.get("recipe_id"):
        return by_id(str(run_cfg["recipe_id"]))
    raise ApiError("TL-4001", "未指定配方", {"hint": "--config / --recipe / --recipe-snapshot 三选一"})


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="worker.train")
    parser.add_argument("--config", default="", help="运行配置，如 configs/t4-smoke.yaml")
    parser.add_argument("--recipe", default="", help="配方文件，如 configs/recipes/base.yaml")
    parser.add_argument("--recipe-snapshot", default="", help="claim 下发的 recipe_snapshot JSON 文件")
    parser.add_argument("--dataset", default="")
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--max-steps", type=int, default=0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true", help="只装配配置与数据集注册，不启动训练")
    args = parser.parse_args(argv)

    try:
        run_cfg = read_yaml(Path(args.config)) if args.config else {}
        recipe = resolve_recipe(args, run_cfg)
        dataset = args.dataset or run_cfg.get("dataset")
        output_dir = args.output_dir or run_cfg.get("output_dir")
        if not dataset or not output_dir:
            print("缺少 --dataset 或 --output-dir（也可写在 --config 里）", file=sys.stderr)
            return 2
        summary = train(
            recipe,
            Path(dataset),
            Path(output_dir),
            max_steps=args.max_steps or run_cfg.get("max_steps") or None,
            seed=args.seed or run_cfg.get("seed") or 42,
            dry_run=args.dry_run,
        )
    except ApiError as exc:
        print(
            json.dumps({"code": exc.code, "message": exc.message, "detail": exc.detail}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1 if exc.code == "TL-5001" else 2
    except (OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"code": "TL-4001", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
