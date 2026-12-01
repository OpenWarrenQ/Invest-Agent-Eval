"""Access to the scoring assets of the current 「评分资产最新版本」 pack.

Two things happen here:

1. The frozen deterministic validator engine is imported as a module so its
   evaluators can be reused verbatim instead of reimplemented.
2. The frozen configuration files (scorecards, double-judge protocol, the
   validator/judge contract and the two perspective policies) are loaded once
   and handed out as plain dicts.

Nothing in this module writes to the frozen pack.  ``build_arch90_asset_root``
emits a *new* asset tree for the Smoke12 batch under the run's own output
directory, because the engine resolves ``assets/<task_id>/`` and
``task_specs`` relative to a root that it is given.

哪个包是「当前包」由 :data:`eval_suite.core.config.SCORING_ENGINE_ROOT` 决定：
默认在 ``<root>/scoring_assets``（历史名「评分资产最新版本」）下按内容探测（认得出静态规则引擎或打分卡即算），
也可以用 ``--scoring-root`` / ``HARNESS_EVAL_SCORING_ENGINE`` 指到别处。**本模块
不再读** ``RETRO36-DELIVERY-v1.0`` 或 ``ARCH-ROUND1-30-正式评分资产交付-*``：
那两套是历史目录，不是最新版。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from eval_suite.core import config


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


# --------------------------------------------------------------------------
# The frozen validator engine
# --------------------------------------------------------------------------

_ENGINE: Any | None = None


def load_engine() -> Any:
    """Import ``smoke12_validator_engine`` from the frozen baseline.

    Loaded by path rather than by package because the frozen pack is not an
    importable package and must not be modified to become one.
    """
    global _ENGINE
    if _ENGINE is not None:
        return _ENGINE
    path = config.VALIDATOR_ENGINE_PY
    if not path.is_file():
        raise FileNotFoundError(f"frozen validator engine not found: {path}")
    spec = importlib.util.spec_from_file_location("smoke12_validator_engine", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load validator engine from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("smoke12_validator_engine", module)
    spec.loader.exec_module(module)
    _ENGINE = module
    return module


# --------------------------------------------------------------------------
# Frozen configuration
# --------------------------------------------------------------------------

@dataclass
class FrozenConfig:
    scorecards: dict[str, Any]
    double_judge: dict[str, Any]
    contract: dict[str, Any]
    adjudication: dict[str, Any]
    perspective_p1: dict[str, Any]
    perspective_p2: dict[str, Any]
    enums: dict[str, Any]
    dimension_ownership: list[dict[str, Any]]
    known_limitations: dict[str, Any]

    # -- convenience -------------------------------------------------------

    def arch_weights(self, scorecard_id: str) -> dict[str, float]:
        for card in self.scorecards.get("cards", []):
            if card.get("scorecard_id") == scorecard_id:
                return {k: float(v) for k, v in (card.get("dimension_weights") or {}).items()}
        raise KeyError(f"unknown scorecard: {scorecard_id}")

    @property
    def ratio_bands(self) -> list[dict[str, Any]]:
        return self.contract["ratio_score_bands"]

    @property
    def efficiency_bands(self) -> list[dict[str, Any]]:
        return self.contract["efficiency_utilization_bands"]

    @property
    def batch_id(self) -> str:
        return str(self.contract.get("batch_id") or "")


#: 双视角政策在资产包里是**可选**的：新版包只带打分卡与合同，不带 P1／P2 两份
#: 视角政策（那两份是 RETRO36 时期按轮次固化的汇总口径）。缺了就退回这里的内置
#: 口径——取值与历史那两份一致（P1 不排除任何维度；P2 排除执行效率），差别只在
#: ``policy_id`` 不再是资产里的那个字符串。合并口径本身不受影响：两份政策的差别
#: 只有 ``normalization.exclude_dimensions``，而它在下游只被用来排除效率维。
_DEFAULT_PERSPECTIVE_P1: dict[str, Any] = {
    "perspective_id": "P1",
    "policy_id": "available-weight",
    "title": "结果审定与条件评分",
    "normalization": {
        "rule": "按实际可评分权重归一化",
        "empty_is_not_zero": True,
        "unscorable_kept": True,
    },
}

_DEFAULT_PERSPECTIVE_P2: dict[str, Any] = {
    "perspective_id": "P2",
    "policy_id": "exclude-efficiency",
    "title": "能力维度与统一覆盖评分",
    "normalization": {
        "rule": "排除效率后按剩余权重归一化",
        "exclude_dimensions": ["efficiency"],
        "empty_is_not_zero": True,
    },
}


def _config_files(pattern: str) -> list[Path]:
    directory = Path(config.FROZEN_CONFIG_DIR)
    if not directory.is_dir():
        return []
    return sorted(directory.glob(pattern))


def _read_first(*patterns: str) -> dict[str, Any]:
    """按通配符找配置文件并读成 dict；一个都没命中就返回空字典。

    按通配符而不是写死文件名：包换一版，文件名里的日期与版本号跟着变
    （``validator-judge-contract.smoke12.current-20261104.json``），写死等于
    每换一版改一次代码。同名多份时取文件名排序最大的那个，语义上就是「当前」。
    """
    for pattern in patterns:
        hits = _config_files(pattern)
        if hits:
            return _read_json(hits[-1])
    return {}


def _ownership_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("dimension_ownership", "rows"):
        rows = payload.get(key)
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    return []


_FROZEN: FrozenConfig | None = None


def load_frozen() -> FrozenConfig:
    global _FROZEN
    if _FROZEN is not None:
        return _FROZEN
    contract = _read_first("validator-judge-contract*.json")
    if not contract:
        raise FileNotFoundError(
            "评分引擎根下找不到 validator-judge-contract*.json："
            f"{config.FROZEN_CONFIG_DIR}（评分引擎根 = {config.SCORING_ENGINE_ROOT}）。"
            f"确认 {config.SCORING_ASSETS_DIRNAME}（或历史目录"
            f"「{config.LEGACY_SCORING_ASSETS_DIRNAME}」）下有带 config/ 的资产包，"
            "或用 --scoring-root / "
            "HARNESS_EVAL_SCORING_ENGINE 指定到具体的包目录。"
        )
    ownership = _read_first("dimension-ownership*.json", "scoring-ownership*.json")
    _FROZEN = FrozenConfig(
        scorecards=_read_first("scorecards*.json"),
        double_judge=_read_first("double-judge*.json"),
        contract=contract,
        adjudication=_read_first("adjudication-policy*.json"),
        perspective_p1=(_read_first("perspective-p1-policy*.json")
                        or dict(_DEFAULT_PERSPECTIVE_P1)),
        perspective_p2=(_read_first("perspective-p2-policy*.json")
                        or dict(_DEFAULT_PERSPECTIVE_P2)),
        enums=_read_first("scoring-status-enums*.json"),
        dimension_ownership=_ownership_rows(ownership),
        known_limitations=_read_first("known-limitations*.json"),
    )
    return _FROZEN


def reset_cache() -> None:
    """丢掉已加载的引擎与配置缓存。

    ``apply_overrides`` 换了评分引擎根之后必须调一次：模块级缓存是按**当时**的
    ``config.FROZEN_*`` 建的，不丢就会拿上一批的包跑完这一批。
    """
    global _FROZEN, _ENGINE
    _FROZEN = None
    _ENGINE = None


# --------------------------------------------------------------------------
# Per-task frozen bundles (the 12 Core12 anchors)
# --------------------------------------------------------------------------

@dataclass
class FrozenTaskBundle:
    task_id: str
    task: dict[str, Any]
    rubric: dict[str, Any]
    validators: dict[str, Any]
    hardgates: dict[str, Any]
    gold_contract: dict[str, Any]
    gold_snapshot: dict[str, Any]
    #: ``gold_calibration_rc6.json``——三张回收卡（ARCH-A/B/C）交叉核对后的收敛结论。
    #: ``adjudication.accepted_gold`` 是其中「哪些事实算数」的冻结答案，正是
    #: ``gold_adapter`` 在 ``gold_snapshot.facts`` 之外补充对照的来源。
    gold_calibration: dict[str, Any] = field(default_factory=dict)

    @property
    def gold_assessment(self) -> str:
        return str(
            self.gold_snapshot.get("freeze_assessment")
            or (self.gold_snapshot.get("freeze") or {}).get("assessment")
            or ""
        )

    @property
    def gold_is_complete(self) -> bool:
        return self.gold_assessment in {"complete", "frozen_complete"}

    @property
    def calibrated_gold_available(self) -> bool:
        """RC6 校准确认过收敛答案——``partial`` 也能出分的依据。

        这不是「Gold 完整」的另一种说法。它只说明**已有事实被交叉核对过**，
        允许对照已经在库里的事实出分；报告里仍如实标 ``partial``。
        """
        adjudication = self.gold_calibration.get("adjudication") or {}
        return bool(adjudication.get("accepted_gold"))


def frozen_task_ids() -> list[str]:
    if not config.FROZEN_ASSETS_DIR.is_dir():
        return []
    return sorted(d.name for d in config.FROZEN_ASSETS_DIR.iterdir() if d.is_dir())


def load_frozen_bundle(task_id: str) -> FrozenTaskBundle | None:
    task_dir = config.FROZEN_ASSETS_DIR / task_id
    if not task_dir.is_dir():
        return None
    return FrozenTaskBundle(
        task_id=task_id,
        task=_read_json(task_dir / "task.json"),
        rubric=_read_json(task_dir / "judge_rubric.json"),
        validators=_read_json(task_dir / "validators.json"),
        hardgates=_read_json(task_dir / "hardgates.json"),
        gold_contract=_read_json(task_dir / "gold_contract.json"),
        gold_snapshot=_read_json(task_dir / "gold_snapshot.json"),
        gold_calibration=_read_json(task_dir / "gold_calibration_rc6.json"),
    )


def load_all_frozen_bundles() -> dict[str, FrozenTaskBundle]:
    bundles: dict[str, FrozenTaskBundle] = {}
    for task_id in frozen_task_ids():
        bundle = load_frozen_bundle(task_id)
        if bundle is not None:
            bundles[task_id] = bundle
    return bundles


# --------------------------------------------------------------------------
# Writing a fresh asset root for the Smoke12 batch
# --------------------------------------------------------------------------

def build_arch90_asset_root(
    root: Path,
    *,
    batch_id: str,
    batch_as_of: str,
    bundles: dict[str, "TaskBundle"],  # noqa: F821 - see compile_rubrics.TaskBundle
    contract: dict[str, Any],
) -> Path:
    """Materialise ``root/config`` and ``root/assets/<task_id>/``.

    The layout mirrors the frozen pack exactly so
    ``smoke12_validator_engine.evaluate_run`` can be pointed at it unchanged.
    """
    root = Path(root)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "validator-judge-contract.v1.0.0.json").write_text(
        json.dumps(contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for task_id, bundle in bundles.items():
        task_dir = root / "assets" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        for name, payload in (
            ("validators.json", bundle.validators),
            ("judge_rubric.json", bundle.rubric),
            ("hardgates.json", bundle.hardgates),
            ("gold_snapshot.json", bundle.gold_snapshot),
            # 与另五个文件同权：``gold_adapter`` 直接从 bundle 取它拿校准事实，
            # 落盘是为了让离线复评（只看 asset_root 的那种）也能拿到同一份。
            ("gold_calibration_rc6.json", bundle.gold_calibration),
            ("task.json", bundle.task),
        ):
            (task_dir / name).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
    return root
