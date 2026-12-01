"""Central configuration for the Smoke12 harness comparison evaluation.

Everything that a reviewer might need to change lives here: filesystem
locations, the LLM gateway, judge models and the price table used for cost
estimation.  Credentials are read from the environment only -- never written
into a script, per section 6.5 of ``Harness对比评测方案-v1.0.md``.

**口径分两层，别混用**（见 ``layers`` 模块顶部硬约束 1）：

- **正式口径 = ``metric_id``**（``L1_CORRECTNESS`` … ``L2_EFFICIENCY``）。
  代码内部、报告、judge packet、缓存键一律用它。``DIMENSIONS`` /
  ``DIMENSION_CN`` / ``METRICS`` 等在这里 re-export，全仓只有一个定义处。
- **线格式 = 英文短名**（``correctness`` … ``efficiency``）。冻结资产
  （``validators.json`` 的 ``rules[].dimension``、``judge_rubric.json`` 的
  ``dimensions[].dimension`` 与 ``ownership[].dimension``）必须是短名，
  因为冻结引擎 ``smoke12_validator_engine`` 按短名匹配。写盘用 ``WIRE_*``，
  读盘用 ``to_metric_id()`` 翻回正式口径。
"""
from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from eval_suite.core import layers
from eval_suite.core import settings
from eval_suite.core.layers import (  # noqa: F401  -- 公开面，供全仓按 ``config.`` 取用
    COMPARISON_METRICS,
    DIMENSION_CN,
    DIMENSIONS,
    L1_METRICS,
    L2_METRICS,
    METRIC_TO_SHORT,
    METRICS,
    METRIC_INDEX,
    SHORT_TO_METRIC,
    is_diagnostic_only,
    metric_def,
    to_metric_id,
)

# --------------------------------------------------------------------------
# Filesystem
# --------------------------------------------------------------------------


def _env_path(name: str) -> Path | None:
    """环境变量给出的路径；空/未设返回 ``None``（好让配置文件接手）。"""
    raw = os.environ.get(name, "").strip()
    return Path(raw) if raw else None


def _split_paths(raw: Any) -> list[Path]:
    """把「一份或多份」路径的写法归一成列表。

    分隔符只认逗号与分号（Windows 盘符里的冒号不参与切分）。空串与空白项丢掉，
    所以「配了但没填」不会变成一个名为 ``''`` 的幽灵题集。
    """
    if raw is None:
        return []
    items: list[Any] = list(raw) if isinstance(raw, (list, tuple, set)) else [raw]
    out: list[Path] = []
    for item in items:
        for piece in re.split(r"[;,]", str(item)):
            text = piece.strip().strip('"').strip("'")
            if text:
                out.append(Path(text))
    return out


def _env_paths(name: str) -> list[Path]:
    """环境变量给出的**一组**路径；空/未设返回空列表。"""
    return _split_paths(os.environ.get(name, "").strip())


#: 本仓库根目录（本文件是 ``<repo>/eval_suite/core/config.py``）。
#: 与 ``HARNESS_EVAL_ROOT`` **不是一回事**：后者是运行/数据根目录（题集、冻结资产、
#: ``eval_out`` 都在它下面），可用环境变量指到别处；这里恒为本代码所在仓库。
REPO_ROOT = Path(__file__).resolve().parents[2]

#: 运行/数据根。环境变量 > 配置文件 ``[paths] root`` > 内置默认。
#: 注意它下面放题集、冻结评分资产、``eval_out``。**2026-10-27 起内置默认即本
#: 仓库根**：数据（题集、冻结评分资产、评委缓存）随代码一起放在 ``<repo>`` 下，
#: 不再依赖仓库外的 ``E:\harness_eval``；仍可用环境变量 / 配置文件指到别处做
#: 代码与数据分离部署。
_ROOT_ENV = os.environ.get("HARNESS_EVAL_ROOT", "").strip()
HARNESS_EVAL_ROOT = (
    Path(_ROOT_ENV) if _ROOT_ENV else settings.path_of("paths.root", REPO_ROOT)
)


def _revision_of(name: str) -> tuple[int, ...]:
    """目录/文件名里的 ``-v`` 或 ``_v`` 版本号。

    同族多版本共存（``ARCH-SCORING-ASSET-SMOKE12-12-20261104-v3`` 与将来的 v4）
    时取最大的那个。认两种分隔符是因为包目录名用 ``-v3``，而工作簿名用 ``_v3``。
    """
    match = re.search(r"[-_]v(\d+(?:[.\-]\d+)*)", name)
    if not match:
        return (0,)
    return tuple(int(part) for part in re.split(r"[.\-]", match.group(1)) if part.isdigit())


#: Preferred ASCII names for locally deployed inputs.  The historical Chinese
#: names are still honoured, so deployments that already use them keep working.
SCORING_ASSETS_DIRNAME = "scoring_assets"
LEGACY_SCORING_ASSETS_DIRNAME = "评分资产最新版本"
DEFAULT_TEST_SET_FILENAME = "smoke12_scoring_assets_v1.4.xlsx"
LEGACY_DEFAULT_TEST_SET_FILENAME = (
    "Smoke12_12题评分资产_人阅版_v1.4.xlsx"
)


def default_scoring_assets_root(root: Path | None = None) -> Path:
    """Local scoring-asset root: prefer the ASCII name ``scoring_assets``.

    The historical Chinese directory is used only when it actually exists and the
    ASCII directory does not. When neither exists, return the ASCII path, so a
    fresh deployment never materialises a non-ASCII directory name.
    """
    base = Path(root) if root is not None else HARNESS_EVAL_ROOT
    preferred = base / SCORING_ASSETS_DIRNAME
    legacy = base / LEGACY_SCORING_ASSETS_DIRNAME
    if preferred.is_dir():
        return preferred
    if legacy.is_dir():
        return legacy
    return preferred


def _discover_default_test_set() -> Path:
    """没给题集时的默认工作簿：``scoring_assets`` 下最新的 Smoke12 人阅版。

    2026-11-09 起默认**不再**指向仓库根那份 ``Smoke12_12题评分资产_人阅版_v1.4.xlsx``
    ——它不在评分资产根里，按新口径（资产只从这一个目录读）本就不该被读。
    这里按能力找：包目录下的 ``01_Smoke12*.xlsx``，多份时取包名版本号最大的那个。

    资产根优先 ASCII 目录名 ``scoring_assets``，只有它不存在时才退回历史目录名
    「评分资产最新版本」，以便已经按旧名部署的环境继续可用。一个包都没命中时退回
    仓库根那份旧工作簿（同样先 ASCII 名、后历史名），而不是抛错：那说明资产根还
    没部署，让它显式失败在「这道题读不出来」这一步，好过在这里造一个含糊的路径。
    """
    env_root = os.environ.get("HARNESS_EVAL_SCORING_ASSETS", "").strip()
    try:
        root = Path(env_root) if env_root else settings.path_of(
            "paths.scoring_assets_dir", default_scoring_assets_root())
    except Exception:
        root = default_scoring_assets_root()
    hits: list[tuple[tuple[int, ...], Path]] = []
    if root.is_dir():
        for package in sorted(root.iterdir()):
            if not package.is_dir():
                continue
            for book in sorted(package.glob("01_Smoke12*.xlsx")):
                hits.append((_revision_of(package.name), book))
    if hits:
        return max(hits, key=lambda item: item[0])[1]
    preferred_book = HARNESS_EVAL_ROOT / DEFAULT_TEST_SET_FILENAME
    if preferred_book.is_file():
        return preferred_book
    legacy_book = HARNESS_EVAL_ROOT / LEGACY_DEFAULT_TEST_SET_FILENAME
    if legacy_book.is_file():
        return legacy_book
    return preferred_book


#: 题集工作簿的内置默认位置（配置与环境变量都没给时用它）。
TEST_SET_DEFAULT = _discover_default_test_set()

#: 本批要**合并评测**的全部题集工作簿，按给定顺序。
#:
#: 单份时就是 ``[TEST_SET_XLSX]``；多份时按顺序拼接、题号重排，下游（编译、
#: 跑批、评分、报告）看到的始终是**一份合并后的大题集**——所以多份题集仍然只有
#: 一个批次目录、一套 trace 工作簿、一套总分排名，而不是一个题集一套结果。
#:
#: 来源优先级：环境变量 ``HARNESS_EVAL_TESTSET`` > 命令行 ``--testset``
#: （经 :func:`apply_overrides`）> 配置文件 ``[paths] test_set_xlsx`` > 内置默认。
#: 前两者与配置文件都支持用逗号/分号写多份。目录结构与必填列见 README 第 6 节；
#: 解析口径见 ``ingest.testset``。
TEST_SET_XLSX_LIST: list[Path] = (
    _env_paths("HARNESS_EVAL_TESTSET")
    or _split_paths(settings.text("paths.test_set_xlsx", ""))
    or [TEST_SET_DEFAULT]
)

#: 题集工作簿（**第一份**）。保留这个名字是因为它被十几处按单份使用：报告文件名
#: 前缀、Layer 2 过程合同的 ``asset`` 标注等。要看全量请用 :data:`TEST_SET_XLSX_LIST`。
TEST_SET_XLSX = TEST_SET_XLSX_LIST[0]

# --------------------------------------------------------------------------
# 评分资产根：**唯一的资产来源**
# --------------------------------------------------------------------------
#
# 2026-11-09 之前，评测资产散在两处历史目录：``ARCH-ROUND1-30-正式评分资产交付-*``
# 提供 Judge 参考材料工作簿，``RETRO36-DELIVERY-v1.0`` 提供打分卡、双评委合同、
# 双视角政策与冻结逐题资产。两者都不是最新版，一轮一轮跑下去必然对不上。
#
# 现在的口径：**只从「评分资产最新版本」下、题集工作簿自己所在的那个包目录里读**。
# 人阅版题集工作簿（``01_*.xlsx``）是题面、九维权重、应核事实与量表的权威载体；
# 包目录里自带的冻结逐题资产（``01_FROZEN_ASSET/``）与静态规则引擎优先于代码现推
# 的口径。别的目录一律不读。

#: 「评分资产最新版本」根。包目录名带日期与版本号，所以这里只钉根，具体包按内容
#: 探测（见 :func:`_discover_engine_root`）。
SCORING_ASSETS_DIR = (
    _env_path("HARNESS_EVAL_SCORING_ASSETS")
    or settings.path_of("paths.scoring_assets_dir",
                        default_scoring_assets_root())
)


def _is_engine_root(path: Path) -> bool:
    """这个目录是不是**评分引擎根**（冻结基线）。

    判据取能力不取名字：认得出静态规则引擎（``runtime/smoke12_validator_engine.py``）
    或打分卡（``config/scorecards*.json``）就算。包目录名每版都变，写死名字等于
    每换一版改一次代码。
    """
    if not path.is_dir():
        return False
    if (path / "runtime" / "smoke12_validator_engine.py").is_file():
        return True
    config_dir = path / "config"
    return config_dir.is_dir() and any(config_dir.glob("scorecards*.json"))


def _revision_key(path: Path) -> tuple[int, ...]:
    """目录名里的版本号，同族多版本共存时取最大的那个（见 :func:`_revision_of`）。"""
    return _revision_of(path.name)


def _engine_root_candidates() -> list[Path]:
    """在 :data:`SCORING_ASSETS_DIR` 下（含一层子目录）列出所有评分引擎根。"""
    root = Path(SCORING_ASSETS_DIR)
    if not root.is_dir():
        return []
    found: list[Path] = []
    for package in sorted(root.iterdir()):
        if not package.is_dir():
            continue
        if _is_engine_root(package):
            found.append(package)
            continue
        found.extend(child for child in sorted(package.iterdir())
                     if child.is_dir() and _is_engine_root(child))
    return found


def _discover_engine_root() -> Path | None:
    candidates = _engine_root_candidates()
    if not candidates:
        return None
    return max(candidates, key=_revision_key)


#: 显式指定的评分引擎根（环境变量，或配置文件 ``[paths] scoring_engine_root``）。
_explicit_engine_root: Path | None = (
    _env_path("HARNESS_EVAL_SCORING_ENGINE")
    or next(iter(_split_paths(settings.text("paths.scoring_engine_root", ""))), None)
)

def _bind_scoring_root(explicit: Path | None = None) -> None:
    """（重）绑定评分引擎根及由它派生的那几条路径。

    评分引擎根 = 打分卡、双评委合同、静态规则引擎与冻结逐题资产所在的那个包目录。
    解析顺序：显式给定 ``--scoring-root``／环境变量／配置文件 > 在
    :data:`SCORING_ASSETS_DIR` 下按内容自动探测。都解析不到时留空——真正要用它的
    地方（``ingest.assets.load_frozen``）会报出明确的错，而不是拿一套来路不明的配置
    静默跑完一整批。``SCORING_ENGINE_ROOT`` 是**模块级常量**，十几处按它取
    ``config/`` / ``assets/`` / ``runtime/``，所以 ``--scoring-root`` 必须在入口处
    一次性重绑（见 :func:`apply_overrides`），不能留给各阶段自己去读命令行。

    ``FROZEN_BASELINE`` / ``RETRO_ROOT`` / ``RETRO_POLICY`` 这三个历史名字保留，是
    为了让下游按老名字取值的地方不必同时改；它们现在都指向同一个（新版）根，不再是
    ``RETRO36-DELIVERY-v1.0``。
    """
    global SCORING_ENGINE_ROOT, FROZEN_BASELINE, RETRO_ROOT, RETRO_POLICY
    global VALIDATOR_ENGINE_PY, FROZEN_CONFIG_DIR, FROZEN_ASSETS_DIR
    root = explicit or _discover_engine_root() or Path("")
    SCORING_ENGINE_ROOT = root
    FROZEN_BASELINE = RETRO_ROOT = root
    RETRO_POLICY = root / "config"
    VALIDATOR_ENGINE_PY = root / "runtime" / "smoke12_validator_engine.py"
    FROZEN_CONFIG_DIR = root / "config"
    FROZEN_ASSETS_DIR = root / "assets"


_bind_scoring_root(_explicit_engine_root)

#: Judge 参考材料工作簿：Judge 包里的 ``reference_answers`` 从这里取。
#: **默认空 = 跟随 :data:`TEST_SET_XLSX_LIST`**——四轮人阅版题集页里就写着逐题的
#: 应核事实、取数口径与量表，本来就是这批唯一被允许的资产来源，不必另找一份
#: 「Gold 工作簿」。显式给了就按给的走（支持逗号/分号分隔的多份）。
REFERENCE_GOLD_XLSX_LIST: list[Path] = (
    _env_paths('HARNESS_EVAL_REFERENCE_GOLD')
    or _split_paths(settings.text('paths.reference_gold_xlsx', ''))
)

#: 第一份参考材料工作簿；空路径 = 跟随题集（见 :func:`reference_gold_paths`）。
REFERENCE_GOLD_XLSX = (
    REFERENCE_GOLD_XLSX_LIST[0] if REFERENCE_GOLD_XLSX_LIST else Path('')
)


def reference_gold_paths() -> list[Path]:
    """本批要注入 Judge 的参考材料工作簿（**始终非空**）。

    没显式指定时就是本批的题集工作簿自己：题卡页里的「应核事实 / 取数口径 / 量表」
    是这批资产的原始载体，比另抄一份的 Gold 簿更贴近当轮的评分依据。
    """
    return list(REFERENCE_GOLD_XLSX_LIST) or list(TEST_SET_XLSX_LIST)


#: 正确性这一维的判分者。
#:
#: ``judge_only``（默认）＝**只用 LLM 评委**。规则引擎的反向核对问的是「回答报的
#: 那些数在不在这份 Gold 里」，而这份 Gold 是另一个模型的作答——它写没写那个数、
#: 写到什么精度全由它自己决定，被测答案的覆盖面与它根本不重合。实测 60 格：整体
#: 命中率 34%，漏检里 99.8% 是「Gold 里压根没这个数」而不是「答错」。命中率不是
#: 正确率，所以这一维交给评委判。
#:
#: ``validator_only`` ＝历史口径（只用规则引擎）。保留这个取值只为复现旧批次，
#: 新批次不要用。
CORRECTNESS_OWNERSHIP = (
    settings.text("scoring.correctness_ownership", "judge_only").strip().lower()
    or "judge_only"
)

#: 动态 Gold 生成者。**默认不启用**：只有 ``[gold] enabled = true`` 或命令行
#: ``--gold-harness <平台>`` 显式指定时才生效。生成者的回答会转成本批动态 Gold
#: （见 :mod:`eval_suite.gold.dynamic_gold`），与被测平台走同一套派发、分片、
#: 合并与补跑代码，确保同一时刻、同一题面、同一套轨迹列。
#:
#: 生成者不参评；若同一平台既要作答又要生成 Gold，必须关掉动态 Gold，避免同一份
#: 轨迹既当考生又当判卷基准。
GOLD_HARNESS = "Claude"

#: 本批是否启用动态 Gold。默认关闭；需要时用 ``--gold-harness`` 显式指定生成者，
#: 并配合 ``--gold-source auto``。配置项为 ``[gold] enabled``。
GOLD_ENABLED = settings.flag("gold.enabled", False)

#: 是否把 Claude 纳入默认被测平台集合。默认关；需要时显式传
#: ``--agents Claude`` 即可，不必修改默认配置。
CLAUDE_ENABLED = settings.flag("runners.claude.enabled", False)

#: **第四个被测平台**：本机 OpenClaw CLI + **codex 插件底座**
#: （``runners/openclaw_codex_trace_eval.py``）。它直接驱动
#: ``openclaw agent --local``；底座是 OpenClaw 的 codex 插件
#: （``models.providers.codex.agentRuntime: codex``）。
#: 置 ``enabled = false`` 可整体把它从默认批次摘掉。
OPENCLAW_CODEX_HARNESS = "OpenClaw-Codex"
OPENCLAW_CODEX_ENABLED = settings.flag("runners.openclaw_codex.enabled", True)
OPENCLAW_CODEX_SCRIPT = settings.text("runners.openclaw_codex.script", "")


#: **第五个被测平台**：WorkBuddy（``runners/workbuddy_trace_eval.py``）。
#: 驱动 WorkBuddy 桌面端自带的 ``codebuddy`` CLI（``-p --output-format stream-json``）：
#: 每题起一个新会话、追问用 ``--resume`` 续同一会话，事件流原样落盘后再与 CLI 自己
#: 写的会话轨迹合并，得到与 GUI 会话同口径的完整 trace。
#:
#: **默认关**：它要求本机装了 WorkBuddy 且 CLI 拿得到模型凭证。置
#: ``[runners.workbuddy] enabled = true`` 才进**默认批次**；不置也能用
#: ``--agents WorkBuddy`` 显式点名（见 ``SELECTABLE_HARNESSES``）。
WORKBUDDY_HARNESS = "WorkBuddy"
WORKBUDDY_ENABLED = settings.flag("runners.workbuddy.enabled", False)
WORKBUDDY_SCRIPT = settings.text("runners.workbuddy.script", "")

#: 显式指定的跑批脚本路径（配置里填了才生效），优先级高于三种目录布局。
_RUNNER_SCRIPT_OVERRIDES: dict[str, Path] = {}
if OPENCLAW_CODEX_SCRIPT:
    _RUNNER_SCRIPT_OVERRIDES[OPENCLAW_CODEX_HARNESS] = Path(OPENCLAW_CODEX_SCRIPT)
if WORKBUDDY_SCRIPT:
    _RUNNER_SCRIPT_OVERRIDES[WORKBUDDY_HARNESS] = Path(WORKBUDDY_SCRIPT)

#: 各家跑批脚本的文件名。动态 Gold 生成者必须用 ``--gold-harness`` 显式指定；
#: 任何已注册平台（包括 ``Claude``）都可以作为被测平台显式点名。
#: 脚本的输出列契约（下面的 ``TRACE_*``）与脚本自己的 ``COLUMNS`` 必须一起改。
#:
#: **注册是无条件的**：``[runners.<家>] enabled`` 只管「进不进默认批次」（``HARNESSES``），
#: 不再决定「能不能被选中」。探一针、单跑一家时直接用 ``--agents <平台>`` 即可。
RUNNER_FILES = {
    "Codex": "codex_trace_eval.py",
    "Claude": "claude_trace_eval.py",
    "DSH": "dsh_trace_eval.py",
    OPENCLAW_CODEX_HARNESS: "openclaw_codex_trace_eval.py",
    WORKBUDDY_HARNESS: "workbuddy_trace_eval.py",
}

#: 全部**已注册**的被测平台，顺序即报告里的平台列序。
REGISTERED_HARNESSES = [
    "Codex", "Claude", "DSH",
    OPENCLAW_CODEX_HARNESS, WORKBUDDY_HARNESS,
]

#: 各家是否进**默认批次**。Codex/DSH 恒开；其余看 ``[runners.<家>] enabled``。
_HARNESS_ENABLED = {
    "Codex": True, "DSH": True,
    "Claude": CLAUDE_ENABLED,
    OPENCLAW_CODEX_HARNESS: OPENCLAW_CODEX_ENABLED,
    WORKBUDDY_HARNESS: WORKBUDDY_ENABLED,
}

#: ``--agents`` / ``[eval] agents`` 可选的平台全集 = 全部已注册者（含默认不启用）。
SELECTABLE_HARNESSES = list(REGISTERED_HARNESSES)


def runner_candidates(harness: str) -> list[Path]:
    """按优先级列出这一家跑批脚本的候选路径。

    仓库里脚本住在 ``<repo>/runners/``；但运行根目录（``HARNESS_EVAL_ROOT``，默认
    ``E:\\harness_eval``）历来把它自己的那份放在根下，且允许用环境变量把代码与数据
    分开部署。于是三种布局都要认，**顺序**则是刻意的：

    1. ``<repo>/runners/<name>`` —— 本仓库的现行布局，代码走到哪就跟到哪；
    2. ``<repo>/<name>`` —— 旧版扁平布局，或运行根目录本身即仓库根；
    3. ``<HARNESS_EVAL_ROOT>/<name>`` —— 代码与运行根分离部署时脚本留在数据侧。

    仓库候选排在运行根之前，是为了避开「把仓库覆盖进旧运行根、旧副本还在」那种
    静默取到旧脚本的坑：只要在跑的这份代码自带 ``runners/``，用的就是它。
    """
    filename = RUNNER_FILES.get(harness)
    if not filename:
        return []
    candidates = [
        REPO_ROOT / "runners" / filename,
        REPO_ROOT / filename,
        HARNESS_EVAL_ROOT / filename,
    ]
    # 配置里点了名的脚本排在前面：显式指定就该赢过「碰巧存在的那一份」。
    override = _RUNNER_SCRIPT_OVERRIDES.get(harness)
    return [override, *candidates] if override else candidates


def runner_path(harness: str) -> Path:
    """解析到**实际存在**的那份跑批脚本；都不存在时返回首选路径。

    返回首选路径而不是抛错，是为了让调用方沿用原来的口径报「跑批脚本不存在」
    （见 ``pipeline.run_batch``）。
    """
    candidates = runner_candidates(harness)
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0] if candidates else Path()


BATCH_RUNNERS = {name: runner_path(name) for name in RUNNER_FILES}


#: 这一家有没有注册跑批脚本。附加参数只跟「注没注册」有关，与「进不进默认批次」
#: （``enabled``）无关：``--agents`` 显式点名的家即使默认没启用，参数也得跟上。
def _registered(harness: str) -> bool:
    return harness in RUNNER_FILES


def _runner_extra_args() -> dict[str, list[str]]:
    """逐家额外追加到命令行上的参数（配置 ``[runners.<家>]``）。

    只有「同一份 runner 要去打不同后端」或「运行时路径/身份必须从配置来」的家
    用得上（``OpenClaw-Codex`` / ``WorkBuddy``）：
    网关地址、令牌、模型、脚本路径都从配置文件来，改地址不用改代码，跑批命令里
    也不会多出一串硬编码常量。

    空值一律**不拼**该参数：拼一个空串上去会覆盖 runner 自己的自动发现，
    把「没配」变成「配了个空」。
    """
    out: dict[str, list[str]] = {}

    if _registered(OPENCLAW_CODEX_HARNESS):
        oc_extra: list[str] = []
        for key, flag in (("agent", "--agent"), ("config", "--config"),
                          ("state_dir", "--state-dir"), ("thinking", "--thinking")):
            value = settings.text(f"runners.openclaw_codex.{key}", "")
            if value:
                oc_extra += [flag, value]
        attempts = settings.integer("runners.openclaw_codex.max_attempts", 0)
        if attempts > 0:
            oc_extra += ["--max-attempts", str(attempts)]
        # 冷启动闸：OpenClaw 首题要先起 codex app-server、注册 MCP 工具、灌人设，
        # 实测要 3~5 分钟（同批后续题热启动 ~25 秒）。空值 = 用 runner 默认（300），
        # 300 秒不够冷启动，于是每批第一题必被判「无进展/失败」。
        grace = settings.integer("runners.openclaw_codex.startup_grace", 0)
        if grace > 0:
            oc_extra += ["--startup-grace", str(grace)]
        out[OPENCLAW_CODEX_HARNESS] = oc_extra


    if _registered(WORKBUDDY_HARNESS):
        wb_extra: list[str] = []
        for key, flag in (("backend", "--backend"), ("auth_token", "--auth-token"),
                          ("api_key", "--api-key"), ("base_url", "--base-url"),
                          ("mcp_config", "--mcp-config"),
                          ("permission_mode", "--permission-mode")):
            value = settings.text(f"runners.workbuddy.{key}", "")
            if value:
                wb_extra += [flag, value]
        if settings.flag("runners.workbuddy.no_mcp", False):
            wb_extra += ["--no-mcp"]
        # 模型不在这里拼：它属于「钉模型」那一栏（[models.pins]），由
        # pipeline._runner_command 统一追加，且**排在附加参数之后**，这里拼了也会被覆盖。
        out[WORKBUDDY_HARNESS] = wb_extra
    return out


RUNNER_EXTRA_ARGS = _runner_extra_args()

#: Column order of the trace workbook's ``汇总`` sheet, as emitted by all three
#: runners.  Kept here so the runlog normaliser fails loudly if a runner drifts.
TRACE_SUMMARY_COLUMNS = [
    "序号", "问题", "开始时间", "结束时间", "总耗时(秒)", "输入Token", "输出Token",
    "缓存Token(读)", "缓存Token(写)", "推理Token", "总Token", "工具调用数", "调用工具名",
    "工具入参", "工具返回", "调用Skill名", "提及Skill名", "子Agent输入", "子Agent输出",
    "最终输出", "产物文件路径", "状态", "错误信息", "Thread ID", "轮次", "原始事件文件",
    # 过程轨迹（后加）。摘要进汇总，全文进 TRACE_PROCESS_SHEET。
    "思考块数", "思考字符数", "思考轨迹", "Plan来源", "Plan项数", "Plan快照数",
    "Plan摘要", "审批", "子Agent数",
    # 子 Agent 的量（后加）。「子Agent输入/输出」是消息文本，这四列才是 token /
    # 工具 / 耗时口径；明细逐个子会话进 TRACE_SUBAGENT_SHEET。
    "子AgentToken", "子Agent工具调用数", "子AgentSkill", "子Agent耗时(秒)",
    # 实跑模型（后加）。**观测值，不是配置声明值**：三个平台各从一个独立信源
    # 取证（见各 runner 的 `_observed_model` 与本文档的「模型溯源」一节），
    # 取不到就留空——填上配置里的模型等于伪称。
    "模型",
]

#: Per-block process trace: one row per reasoning block, plan snapshot or
#: approval request.  Kept out of ``汇总`` because the text is long and the
#: summary sheet has to stay scannable.
TRACE_PROCESS_SHEET = "思考与计划"

TRACE_PROCESS_COLUMNS = [
    "序号", "问题序号", "类型", "序", "步骤", "内容", "状态",
]

#: One row per spawned sub-agent session: the per-session token / tool detail
#: that does not fit in the summary sheet.  Present in all three workbooks even
#: when empty, so the reader needs no per-harness branch.
TRACE_SUBAGENT_SHEET = "子Agent明细"

TRACE_SUBAGENT_COLUMNS = [
    "序号", "问题序号", "子AgentID", "标签", "耗时(秒)", "输入Token", "输出Token",
    "缓存Token(读)", "总Token", "工具调用数", "工具名", "Skill", "状态",
    # 子 Agent 的思考链路（2026-10-12 加）。与主 Agent 的三列同构——用户要求
    # 「任何模型输出都完整记录」，子会话不能例外。
    "思考块数", "思考字符数", "思考轨迹",
]

#: One row per *tool call made by a sub-agent*, so the spawned sessions are
#: auditable at the same granularity as the parent's ``工具调用明细``.  The two
#: extra ownership columns are what make the join back to ``TRACE_SUBAGENT_SHEET``
#: possible; everything after them mirrors ``TRACE_DETAIL_COLUMNS`` verbatim.
#: Written by all three runners (empty when no sub-agent ran) -- same symmetry
#: rule as ``TRACE_SUBAGENT_SHEET``.
TRACE_SUBAGENT_TOOL_SHEET = "子Agent工具调用明细"

TRACE_SUBAGENT_TOOL_COLUMNS = [
    "序号", "问题序号", "子AgentID", "子Agent标签",
    "调用序", "工具名", "工具入参", "工具返回", "错误", "状态",
]

#: ``类型`` values used in ``TRACE_PROCESS_SHEET``.
PROCESS_KIND_REASONING = "思考"
PROCESS_KIND_PLAN = "计划快照"
PROCESS_KIND_APPROVAL = "审批"

TRACE_DETAIL_COLUMNS = [
    "序号", "问题序号", "调用序", "工具名", "工具入参", "工具返回", "错误", "状态",
]

DEFAULT_OUT_DIR = settings.path_of("paths.out_dir", HARNESS_EVAL_ROOT / "eval_out")

#: Judge replies are cached here, keyed by the exact bytes sent plus the resolved
#: model.  Deliberately outside the timestamped run directories: the point of the
#: cache is that a second run -- a re-run after a report-layer fix, or a full run
#: after a sample -- replays the same judge answers instead of resampling them.
#: Without it, re-running ``eval`` at ``temperature=0`` can still move scores,
#: which makes the platform comparison meaningless: the platforms were not
#: scored under the same draw.  Delete the directory to force fresh calls.
JUDGE_CACHE_DIR = settings.path_of(
    "paths.judge_cache_dir", DEFAULT_OUT_DIR / "judge_cache"
)


# --------------------------------------------------------------------------
# LLM gateway
# --------------------------------------------------------------------------

#: 评委网关（OpenAI 兼容 ``/chat/completions``）。
#:
#: 仓库**不内置任何默认网关地址**。请通过以下任一方式提供：
#:
#: 1. 环境变量 ``HARNESS_EVAL_BASE_URL``（最高优先级）；
#: 2. 配置文件 ``[llm] base_url``。
#:
#: 为空时 ``selftest`` 与真正发起评委调用的阶段都会给出明确错误，而不是
#: 悄悄打到一个来路不明的地址上。模型是否可用以启动时的探针结果为准：
#: 探到的实际模型名写进 ``judge_bindings``，不要拿配置里的候选名反推。
DEFAULT_BASE_URL = settings.text("llm.base_url", "")


def _env_first(*names: str) -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return ""


@dataclass
class LLMConfig:
    """OpenAI-compatible chat-completions endpoint.

    ``api_key`` defaults to the ``HARNESS_EVAL_API_KEY`` environment variable
    (falling back to ``OPENAI_API_KEY``).  The gateway in use today needs no
    key; an empty key simply omits the ``Authorization`` header.
    """

    base_url: str = field(default_factory=lambda: _env_first("HARNESS_EVAL_BASE_URL") or DEFAULT_BASE_URL)
    api_key: str = field(default_factory=lambda: _env_first("HARNESS_EVAL_API_KEY", "OPENAI_API_KEY"))
    #: 全局单次调用上限 60s；个别模型在 ``MODEL_TIMEOUTS`` 里单独放宽。
    #: 超时会把已经烧掉的推理全部丢掉（``ok=False``，且不入缓存，下次重烧）；
    #: 失败会明确打印为超时，而不是静默卡住。
    timeout: float = field(default_factory=lambda: settings.number("llm.timeout_seconds", 60.0))
    max_retries: int = field(default_factory=lambda: settings.integer("llm.max_retries", 3))
    temperature: float = 0.0
    #: 默认走 SSE 流式读。流式下 ``timeout`` 不再是整次请求的总时限，而是
    #: “连续多久没有新 chunk”的 idle 上限；总时限由下面两个字段控制。
    #: 这样网关卡住时可以在 idle 时间内失败重试，而不是干等 180/300s。
    stream: bool = field(default_factory=lambda: settings.flag("llm.stream", True))
    stream_idle_timeout: float = field(
        default_factory=lambda: settings.number("llm.stream_idle_timeout_seconds", 120.0)
    )
    stream_deadline_multiplier: float = 3.0
    stream_min_deadline: float = 300.0
    #: Extra headers, e.g. a tenant id.  Parsed from ``HARNESS_EVAL_HEADERS``
    #: as ``k1=v1;k2=v2``.
    extra_headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        raw = os.environ.get("HARNESS_EVAL_HEADERS", "")
        for chunk in raw.split(";"):
            if "=" in chunk:
                key, _, value = chunk.partition("=")
                self.extra_headers[key.strip()] = value.strip()
        raw_stream = os.environ.get("HARNESS_EVAL_STREAM")
        if raw_stream is not None:
            self.stream = raw_stream.strip().lower() not in (
                "0", "false", "no", "off",
            )

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"

    @property
    def models_url(self) -> str:
        return self.base_url.rstrip("/") + "/models"

    def timeout_for(self, model: str) -> float:
        """Per-model HTTP timeout, falling back to ``timeout``."""
        return timeout_for(model, self.timeout)


@dataclass
class JudgeModel:
    """A judge with its fallback chain, primary first."""

    judge_id: str
    family: str
    candidates: list[str]

    @property
    def primary(self) -> str:
        return self.candidates[0]


#: Dual-judge pairing.  Two different model families, equal weight, no
#: cross-visibility -- see ``config/double-judge.v2.2.1.json``.
#:
#: **2026-10-20 用户指定改为 claude-opus-5-5（主）+ qwen3.8-max（副）。**
#: 换掉原来那一对的**硬理由**是：三个被测平台 2026-10-10 起全部统一到
#: ``deepseek-v4.1-flash``，而旧 J1 就是 ``deepseek-v4.1-flash``
#: ——**评委在给同款模型生成的自答打分**，自评偏见直接进了分数。
#: 用户给的两条纪律：
#:
#:   1. **评委不能用参与生成答案的那个模型**（``assert_judges_disjoint_from_harness()``
#:      把这条落成了代码，启动时硬校验，见下）；
#:   2. **主副评委不同家族**——主评委用 Claude，副评委用 Qwen，避免同一家族
#:      的采样偏差在两个评委之间重复。
#:
#: 候选链在启动时探针；实际应答的那个版本记在每条结果上（``judge_bindings``）。
#: 如果网关返回 404，先确认 ``DEFAULT_BASE_URL`` 与模型注册名，再调整候选链。
def _judge_models(path: str, default: list[JudgeModel]) -> list[JudgeModel]:
    """从配置文件的 ``[[judge.models]]`` / ``[[comparison.models]]`` 构造评委链。

    没配、或配得不完整（缺 ``judge_id`` / ``candidates``）就整体退回内置默认：
    评委链是启动期硬校验（``assert_judges_disjoint_from_harness``）的输入，
    「配了一半」比「没配」更危险——它会以一份看起来合法、实际缺了副评委的名单
    继续跑下去。
    """
    built = [
        JudgeModel(
            str(row.get("judge_id") or "").strip(),
            str(row.get("family") or "").strip(),
            [str(c).strip() for c in (row.get("candidates") or []) if str(c).strip()],
        )
        for row in settings.records(path)
    ]
    built = [model for model in built if model.judge_id and model.candidates]
    if built:
        return built
    if settings.records(path):
        print(f"⚠ 配置文件的 [[{path}]] 不完整（缺 judge_id 或 candidates），"
              "已整体退回内置默认评委链")
    return default


JUDGE_MODELS: list[JudgeModel] = _judge_models(
    "judge.models",
    [
        JudgeModel("J1", "claude", ["claude-opus-5-5"]),
        JudgeModel("J2", "qwen", ["qwen3.8-max"]),
    ],
)

#: Layer 1B 多答案比较的评委。**单评委**：比较只产出相对次序，不产生绝对分，
#: 不需要用两套模型去交叉投票；用 ``C1`` 与 Layer 1A 的 J1/J2 区分开，报告和
#: 成本表因此能一眼看出「这条调用属于哪个层」。2026-10-20 用户口径。
COMPARISON_JUDGE_MODELS: list[JudgeModel] = _judge_models(
    "comparison.models",
    [
        JudgeModel("C1", "claude", ["claude-opus-5-5"]),
    ],
)


def assert_judges_disjoint_from_harness(
    bindings: list[Any],
    observed_harness_models: Iterable[str] = (),
) -> list[str]:
    """评委不得与任何被测 harness 跑同一个模型；返回违规说明（空表示通过）。

    用户纪律 1。判据用 ``pipeline._same_model()`` 那套**大小写/分隔符无关**的
    比较——``DeepSeek-V4.1-Flash`` 与 ``deepseek-v4.1-flash`` 是同一个模型，
    不能因为写法不同就放过。

    比较双方都取**实测值**：
      - 评委侧取 ``binding.resolved``（探针解析出的那个），不是配置里写的候选名；
      - harness 侧取 ``observed_harness_models``（trace 的「模型」列取证结果）。
        空集合表示「本批没取证到」——那种情况**不报违规但也不放行**：
        调用方应把它当作一条警告，因为无法证明不同源。

    返回的是**说明列表**而不是抛异常，让调用方决定是硬停还是记警告。
    """
    def norm(value: str) -> str:
        return re.sub(r"[\s_\-.]", "", str(value or "")).lower()

    harness_set = {norm(m) for m in observed_harness_models if str(m or "").strip()}
    clashes: list[str] = []
    for binding in bindings:
        resolved = str(getattr(binding, "resolved", "") or "")
        if not resolved:
            continue
        if norm(resolved) in harness_set:
            clashes.append(
                f"评委 {getattr(binding, 'judge_id', '?')} 解析到 {resolved}，"
                f"与被测 harness 同源；评委会给自己的输出打分"
            )
    return clashes


#: Completion-token budget for one judge call.  ``judge.py`` uses this as
#: ``max_tokens``.
#:
#: **2026-10-12 实测：4096 不够，会让 J1 整批拿不到分。** ``deepseek-v4.1-flash``
#: 的 ``reasoning_tokens`` 与 ``content`` 共用这一个预算；真实逐题 packet
#: （user_message 约 5.4-6.8KB）上 4096 会被推理**全部吃光**，
#: ``completion_tokens=4096 / reasoning_tokens=4096 / text_tokens=0``、
#: ``content`` 为空 → ``parse_json_reply`` 失败 → 重试 3 次 → ``ok=False``，
#: 且失败的 ``JudgeOutput`` 不入缓存（``JudgeCache.put`` 只存 ``ok=True``），
#: 于是每道题都重新烧一遍 ~50s×3。实测同一题 16384 下
#: ``completion_tokens=3992``（推理 3051）与 ``8390``（推理 7723）两次都成功。
#: 取 32768 留足推理余量；网关实测接受该上限。
#:
#: 改这个值**不作废 judge 缓存**：缓存 key 只含 ``(model, SYSTEM_PROMPT,
#: user_message)``，不含 ``max_tokens``。
JUDGE_MAX_TOKENS: int = settings.integer("llm.judge_max_tokens", 32768)

#: 评委输出不合规（JSON 解析失败 / 缺维度 / 某维度缺分数或缺理由）时的重试次数上限。
#: 「缺字段就重试」的判据写在 :func:`eval_suite.layer1.judge.judge_once`。
JUDGE_MAX_PARSE_RETRIES: int = settings.integer("judge.max_parse_retries", 3)

#: 是否逐维度硬校验「分数 + 理由」齐全。关掉只影响新调用：缓存里的旧回复照旧可用。
JUDGE_REQUIRE_REASON: bool = settings.flag("judge.require_reason", True)

#: 每个模型额外要带的请求字段，按模型名匹配（大小写、``-``/``.``/``_`` 无关）。
#:
#: 现在只有一条，而且是被实测逼出来的：``qwen3.8-max`` 默认开启思考，在同一份
#: 3304 token 的评分包上，**同参数**下 300s 内不返回（客户端 3 次尝试全部超时），
#: 只把 ``thinking`` 关掉就 **27.5s** 返回、``completion_tokens=1457``。
#: 绝对分与相对比较要的都是"按给定 rubric 输出一份 JSON"，思考链在这里没有
#: 产出价值，却正好耗光超时预算。
#:
#: 只对 qwen 下发、不做全局默认：Anthropic 侧不认这个字段，全局塞进去会让
#: ``claude-opus-5-5`` 直接 400。要临时加别的模型，用环境变量
#: ``HARNESS_EVAL_MODEL_EXTRA_BODY`` 传 JSON，例如
#: ``{"some-model": {"thinking": {"type": "disabled"}}}``——它按模型名合并覆盖。
#: 默认值以外，可在配置文件 ``[llm.model_extra_body]`` 里按模型名追加/覆盖。
MODEL_EXTRA_BODY: dict[str, dict[str, Any]] = settings.table("llm.model_extra_body") or {
    "qwen3.8-max": {"thinking": {"type": "disabled"}},
}

#: Per-model override for the HTTP timeout.  Claude needs materially longer
#: than qwen on the full scoring packet: under 3 runs x 2 judges concurrency,
#: observed successes sit around 55-60s and a 60s cap turns normal calls into
#: timeouts.  qwen stays at the global 60s; it normally returns in 30-50s.
MODEL_TIMEOUTS: dict[str, float] = settings.numbers("llm.model_timeouts") or {
    "claude-opus-5-5": 180.0,
}

#: Layer 1B 的比较请求把 3 份完整候选拼成一个 user message，体积通常是
#: Layer 1A 单份评分包的 2-4 倍；同一模型在比较层的成功耗时也明显更长。
#: 这里只放宽**比较层**，不改 ``MODEL_TIMEOUTS``，因此绝对分评分和探针仍按
#: 180s 走，已有 ``comparison_cache.json`` 的 key 也不受影响（key 不含 timeout）。
#:
#: 流式传输下这个值不再直接等于墙钟上限：idle 取
#: ``min(300, stream_idle_timeout)``，总时限取
#: ``max(300 * stream_deadline_multiplier, stream_min_deadline)``。
COMPARISON_TIMEOUTS: dict[str, float] = settings.numbers("llm.comparison_timeouts") or {
    "claude-opus-5-5": 300.0,
}


def _model_key(name: str) -> str:
    """模型名的比较键：``Qwen3.8-Max`` 与 ``qwen3.8-max`` 是同一个。

    与 :func:`assert_judges_disjoint_from_harness` 用同一套"写法无关"的比较思路：
    网关上报的名字和配置里写的名字经常只差大小写或分隔符，按字面比会漏配。
    """
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def timeout_for(model: str, default: float) -> float:
    """Resolve a model-specific timeout, comparing names like ``_model_key``."""
    wanted = _model_key(model)
    for name, seconds in MODEL_TIMEOUTS.items():
        if _model_key(name) == wanted:
            return float(seconds)
    return float(default)


def comparison_timeout_for(model: str, default: float) -> float:
    """Layer 1B 的 per-model timeout；未配置时回落到普通 timeout。"""
    wanted = _model_key(model)
    for name, seconds in COMPARISON_TIMEOUTS.items():
        if _model_key(name) == wanted:
            return float(seconds)
    return timeout_for(model, default)


def extra_body_for(model: str) -> dict[str, Any]:
    """该模型应当额外携带的请求字段；没有就返回空字典。

    返回的是**深拷贝**：调用方（``LLMClient.chat``）会把它并进 payload，共享
    同一个 dict 会让某次调用的改动悄悄影响下一次。
    """
    wanted = _model_key(model)
    if not wanted:
        return {}
    merged: dict[str, Any] = {}
    for name, fields in MODEL_EXTRA_BODY.items():
        if _model_key(name) == wanted and isinstance(fields, dict):
            merged.update(fields)
    raw = os.environ.get("HARNESS_EVAL_MODEL_EXTRA_BODY", "").strip()
    if raw:
        try:
            override = json.loads(raw)
        except json.JSONDecodeError:
            override = {}
        if isinstance(override, dict):
            for name, fields in override.items():
                if _model_key(name) == wanted and isinstance(fields, dict):
                    merged.update(fields)
    return copy.deepcopy(merged)


# --------------------------------------------------------------------------
# Cost estimation
# --------------------------------------------------------------------------

#: ---------------------------------------------------------------------------
#: 价目表：**全部由配置文件提供**（``harness_config.toml`` 的 ``[pricing]``）
#: ---------------------------------------------------------------------------
#:
#: 为什么搬进配置文件：单价是「随账单与轮次变」的量，写死在代码里意味着换一次价
#: 要改代码、跑回归，而且**这一批用的什么价**在产物里查不到。现在四个口径全从配置
#: 读，并随批次写进报告的「版本与审计」页：
#:
#: * ``pricing.harness.default``       跑批侧**兜底单价**（元/百万 token）；
#: * ``pricing.harness.models.<模型>`` 跑批侧逐模型单价（匹配不上就用兜底行）；
#: * ``pricing.judge.<模型>``          评测侧（双评委 / 比较评委 / 动态 Gold）单价，
#:   **按币种分别记账**（Claude 报价是美元、Qwen 是人民币）；
#: * ``pricing.usd_to_cny``            折算展示用汇率。
#:
#: 三档的含义（跑批侧）：``input`` = 未命中提示缓存的输入、``input_cached`` =
#: 命中缓存的输入、``output`` = 输出（含推理 token）。缓存命中是**独立一档**，
#: 不是「输入价的某个折扣」——2026-10-13 之前那套「按输入价 25% 折算」已作废。
#:
#: 配置缺项时回退到下面这份内置默认（= 2026-10-20 用户给定口径），所以整段
#: ``[pricing]`` 删掉也能跑，只是产物里记的会是这份默认价。
_DEFAULT_HARNESS_PRICE: dict[str, Any] = {
    "input": 2.00, "input_cached": 0.04, "output": 8.00, "currency": "CNY",
}

#: 评测侧的内置默认价（Claude 走 USD、Qwen 走 CNY，不硬凑成一个数）。
_DEFAULT_EVAL_PRICES: dict[str, dict[str, Any]] = {
    "claude-opus-5-5": {"input": 2.2, "output": 11.0, "currency": "USD"},
    "qwen3.8-max": {
        "input": 12.0, "output": 36.0, "cached_input": 1.5, "currency": "CNY",
    },
    "claude-haiku-5-5": {"input": 0.28, "output": 1.38, "currency": "USD"},
    "deepseek-v4.1-flash": {
        "input": 2.0, "output": 8.0, "cached_input": 0.04, "currency": "CNY",
    },
}


def _price_key(value: Any) -> str:
    """模型名的比较键：忽略大小写与 ``_-.`` 与空格。"""
    return re.sub(r"[\s_\-.]", "", str(value or "")).lower()


#: 被评测平台的**统一展示名**。同一个模型在不同网关/字段下的写法——大写
#: ``DeepSeek-V4.1-Flash``、小写 ``deepseek-v4.1-flash``、带地区后缀的
#: ``deepseek-v4.1-flash-huoshan``、带日期后缀的 ``deepseek-v4-1-flash-260910``
#: ——在报告展示与有效性判定里一律收敛成这一个名字。
#: **2026-10-27 用户口径：三家被测平台钉的就是同一个模型，这些写法不是「不一致」。**
CANONICAL_HARNESS_MODEL = "DeepSeek-V4.1-Flash"

#: 规范名的比较前缀（忽略大小写与 ``_.-`` 与空格后的形态）。
_CANONICAL_MODEL_KEY = "deepseekv41flash"


def canonical_model(value: Any) -> str:
    """把 DeepSeek-V4.1-Flash 家族的各种写法收敛成统一名；其他模型原样返回。

    网关回报的模型名常带地区/日期后缀（实测请求 ``deepseek-v4.1-flash-huoshan``、
    回报 ``deepseek-v4-1-flash-260910``），三者是同一个模型。有效性判定
    （``B-FA-002``「三平台是否同一后端模型」）与控制条件比对都走这里，
    否则会把同一个模型判成两个，凭空报出「不可比」。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    # 本机自定义模型带 **provider 前缀**（``custom-local:<id>``，见 WorkBuddy 的
    # ``~/.workbuddy/models.json``）。前缀是路由信息，不是模型身份，比对前先剥掉。
    bare = text.split(":")[-1].strip() or text
    if _price_key(bare).startswith(_CANONICAL_MODEL_KEY):
        return CANONICAL_HARNESS_MODEL
    return text


def _price_row(raw: Any) -> dict[str, Any] | None:
    """读一行单价。``input``/``output`` 任一缺失即视为无效行（返回 ``None``）。

    宁可把一行作废、退回兜底价，也不给缺项的行补一个臆想的默认——那会让报告里的
    金额看起来是算出来的，其实是猜的。
    """
    if not isinstance(raw, dict):
        return None
    row: dict[str, Any] = {}
    for key in ("input", "output", "input_cached", "cached_input"):
        value = raw.get(key)
        if value is None or value == "":
            continue
        try:
            row[key] = float(value)
        except (TypeError, ValueError):
            return None
    if "input" not in row or "output" not in row:
        return None
    # 两种写法都认：跑批侧历史字段叫 ``input_cached``，评测侧叫 ``cached_input``。
    if "cached_input" not in row and "input_cached" in row:
        row["cached_input"] = row["input_cached"]
    row["currency"] = str(raw.get("currency") or "CNY").strip().upper() or "CNY"
    return row


def _price_rows(raw: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return out
    for model, row in raw.items():
        parsed = _price_row(row)
        if parsed is not None:
            out[str(model)] = parsed
    return out


def _match_price(table: dict[str, dict[str, Any]], model: str) -> dict[str, Any] | None:
    """按模型名匹配一行价目：先全等，再互相包含（两边都可能带版本后缀）。"""
    wanted = _price_key(model)
    if not wanted:
        return None
    for key, row in table.items():
        if _price_key(key) == wanted:
            return row
    for key, row in table.items():
        norm = _price_key(key)
        if norm and (norm in wanted or wanted in norm):
            return row
    return None


HARNESS_PRICE_FALLBACK: dict[str, Any] = (
    _price_row(settings.table("pricing.harness.default")) or dict(_DEFAULT_HARNESS_PRICE)
)

#: 跑批侧逐模型单价（配置 ``pricing.harness.models``）。空表 = 全部走兜底行。
HARNESS_MODEL_PRICES: dict[str, dict[str, Any]] = _price_rows(
    settings.table("pricing.harness.models")
)

#: 兼容旧名：曾经是「三家共用的那一张统一价」。现在 = 兜底行（报告成本页仍读它）。
UNIFIED_MODEL_PRICE_CNY_PER_MTOK: dict[str, Any] = dict(HARNESS_PRICE_FALLBACK)

#: 兼容旧名：曾经是「跑批侧逐模型单价表」。现在这份就是配置里那张逐模型表。
PRICE_TABLE_CNY_PER_MTOK: dict[str, dict[str, Any]] = HARNESS_MODEL_PRICES


def price_for(model: str | None) -> dict[str, Any] | None:
    """跑批侧单价：先按模型名匹配，匹配不上就用兜底行。

    兜底而不是 ``None`` 是有意的：这条路径服务的是**三个被测平台每一条运行**的成本
    列，模型名拿不到（runner 没回报）或换了个没登记过的版本后缀时，整列变成空白比
    按一个已知口径估出来的数更难用。真正的「没价」只发生在评测侧
    （``EVAL_MODEL_PRICES`` 里没有该模型），那时报告会明写「未匹配价格」。

    ⚠️ 这张表**只服务跑批那三家平台**；评委与动态 Gold 不经过这里，它们按
    ``EVAL_MODEL_PRICES`` 单独记账，单列在报告的成本页。

    换价会不会作废 judge 缓存：**不会**——但这靠的是评分包里**没有** ``cost_cny``
    （派生的量不进包），不是靠这张表只服务三家平台。把 ``cost_cny`` 留在包里，
    换一次价就会重算它、包字节跟着变、该题的两名评委缓存一起失效。
    """
    if not model:
        return None
    return dict(_match_price(HARNESS_MODEL_PRICES, model) or HARNESS_PRICE_FALLBACK)


#: 评委（Layer 1A / 1B）与动态 Gold 的价目表。单位：每百万 tokens。
#:
#: **权威口径按币种分开记**：Claude 的报价是美元、Qwen 的报价是人民币。报告以
#: 分币种金额为准，另给一个折算合计；汇率由 ``USD_TO_CNY_RATE`` 显式给出、可用
#: ``--usd-cny`` 覆盖，并在报告里标注为「估算」。
#:
#: 取配置 ``[pricing.judge]``，缺项时用内置默认。某一行没给 ``cached_input`` 时，
#: 缓存命中的 token 按 ``input`` 价计，并在成本页注明「缓存价未提供」——
#: 不要替它猜一个折扣。
EVAL_MODEL_PRICES: dict[str, dict[str, Any]] = (
    _price_rows(settings.table("pricing.judge")) or {
        key: dict(row) for key, row in _DEFAULT_EVAL_PRICES.items()
    }
)


#: 展示用汇率：1 USD = ? CNY。**只用于报告里的「全部模型成本」折算行**，
#: 不参与任何评分，也不改写分币种金额。要按财务口径出数时用 ``--usd-cny`` 覆盖，
#: 报告会把实际使用的汇率印出来。跑批侧本来就是 CNY，不经过这个汇率。
USD_TO_CNY_RATE: float = settings.number("pricing.usd_to_cny", 7.2)
#: Fallback when the harness does not report which backing model served the
#: request. 可以用 ``[models.defaults]`` 覆盖；这里只是内置兜底。
#:
#: 同一批横向对比时，建议把各 harness 钉到同一个后端模型，使差异只剩 Harness
#: 本身。大小写按各平台自己配置里写的那个串填，``pipeline._same_model`` 会做
#: 大小写/分隔符无关的比较。
HARNESS_DEFAULT_MODEL = {
    "DSH": "deepseek-v4.1-flash",
    "Codex": "deepseek-v4.1-flash",
    OPENCLAW_CODEX_HARNESS: "deepseek-v4.1-flash",
    # WorkBuddy 走本机自定义模型注册表（``~/.workbuddy/models.json``），
    # 模型串带 ``custom-local:`` 前缀；去掉前缀会落回云模型并需要账号登录。
    WORKBUDDY_HARNESS: "custom-local:deepseek-v4.1-flash-huoshan",
}

#: Model each harness is *pinned* to for the batch, so the platforms differ
#: only in the harness itself. 取值来自配置文件 ``[models.pins]``；没配就为空。
#: Runners without a ``--model`` flag must not be listed here.
HARNESS_MODEL_PIN: dict[str, str] = settings.table("models.pins") or {}





# --------------------------------------------------------------------------
# Evaluation protocol
# --------------------------------------------------------------------------

#: Version stamps written into every artefact so a result can be traced back
#: to the exact rules that produced it.
PROTOCOL_VERSION = "SMOKE12-1.0.0"
RUBRIC_SCHEMA = "smoke12-judge-rubric/1.0.0"
VALIDATOR_RULES_SCHEMA = "smoke12-validator-rules/1.0.0"
HARDGATE_SCHEMA = "smoke12-hardgate-rules/1.0.0"
RUNLOG_SCHEMA = "harness-runlog/2.2.1"
EFFICIENCY_FORMULA_ID = "smoke12-eff-v1.0.0"
JUDGE_PROMPT_ID = "smoke12-judge-system.v1.0.0"


# --------------------------------------------------------------------------
# Layer 2 过程质量权重 —— 状态：**建议初稿，未经会议确认**
# --------------------------------------------------------------------------
#: 来源：项目内部《Layer 2 五维独立评分方案》v1.0。该文档**文首自述**：
#:
#:     「以下权重与评分阈值均为**建议初稿**，不是会议已确定标准，
#:       也不是文献原有的五维公式。」
#:
#: 因此下表是**默认值**，不是已冻结口径。正式使用前必须完成
#: 「历史样本 + 人工复核校准」。任何引用这些常量的报告都要一并输出
#: ``LAYER2_WEIGHTS_PROVENANCE``，否则读者会把初稿当定稿。
#:
#: 注意与三层评测总体方案的关系：该方案
#: §12 已把**五维收敛为九维骨架下的三个 L2 维度**（Planning 降为 §12.5 条件诊断
#: 项，不进分）。所以这里保留的是五维版的**系数**（供折算与回溯），而维度归属
#: 一律以 ``layers.L2_METRICS`` 为准——**不要**用这张表去造第五个维度。
LAYER2_WEIGHTS_PROVENANCE: str = (
    "建议初稿（Layer 2 五维独立评分方案 v1.0），未经会议确认，"
    "正式使用前须按该文档第七节用历史样本与人工复核校准"
)

#: 五维版维度权重。Planning 属诊断项（§12.5），不计入 Layer 2 总分；
#: 其余四项在九维骨架下归并为三维（Tool+Progress → ``L2_FUNCTIONAL_PATH``，
#: V&R → ``L2_RECOVERY``，Efficiency → ``L2_EFFICIENCY``）。
LAYER2_FIVE_DIM_WEIGHTS: dict[str, float] = {
    "planning": 0.15,          # 条件诊断项，非维度（§12.5）
    "tool_call_accuracy": 0.25,
    "progress_rate": 0.25,
    "verification_recovery": 0.20,
    "efficiency": 0.15,
}

#: §12.4 效率维**维度内**子权重。**2026-10-26 口径**：本轮把 cost 权重降为 0，
#: 前两项（时延 / Token）5:5。方案 §12.4 原文是 0.4/0.3/0.3；本次调整是「测评优化
#: 事项汇总」第 1 条明确要求的当轮口径，不是对 §12.4 的推翻——cost 权重为 0 时该子项
#: **不进分母**（记 N/A），不得按 0.4/0.3/0.3 重归一。
LAYER2_EFFICIENCY_SUBWEIGHTS: dict[str, float] = {
    "latency": 0.50,
    "tokens": 0.50,
    "cost": 0.00,
}

#: §12.2 功能路径子权重 ``S_path = 5 × (0.4T + 0.6P)``。
LAYER2_PATH_SUBWEIGHTS: dict[str, float] = {"T": 0.40, "P": 0.60}

#: 功能路径 T/P 是否把**子 Agent**发生的工具调用一并计入。
#:
#: 资产口径是「算」：子 Agent 只是本题的一种执行手段，它调了必含工具就是调了。
#: 实测 90 条运行记录里有 36 条的必含工具**只在子 Agent 里**出现过——不计入会
#: 得出「这台平台一次都没调用 FinQuery」这种与原始 trace 矛盾的结论。
#: 置 False 会退回「只看父会话」，报告里的 T/P 分子分母随即变小。
LAYER2_COUNT_SUBAGENT_TOOL_CALLS: bool = settings.flag(
    "layer2.count_subagent_tool_calls", True)

#: 跨平台同义工具名（配置驱动）：键值都按 ``tool_matching.normalize_tool_name``
#: 的规范名写。放这里的都是**去前缀后仍不同名**的同义工具——前缀差异
#: （``mcp__gildata__FinQuery`` / ``FinQuery``）由归一器自动收敛，
#: 不需要登记；确实不同名、但语义等同的工具才在配置里登记。
#: 值即「代表名」，比对时两边都先映射到代表名。
LAYER2_TOOL_ALIASES: dict[str, str] = {
    str(key).strip(): str(value).strip()
    for key, value in settings.table("layer2.tool_aliases").items()
    if str(key).strip() and str(value).strip()
}

#: §12.2 功能路径 T 的失败态判定：单次工具调用算「失败」的状态值。
#: 与三个跑批脚本自带预检（``status == "failed"`` 或 ``error`` 非空）**同源**，
#: 否则会出现「跑批自报 0 失败、本模块算出有失败」的两套口径。列表存的是归一化
#: 后的精确值（小写、去空白）；``TOOL_FAILURE_SUBSTRINGS`` 是子串兜底，覆盖各平台
#: 用中文写的失败态（如「超时」「启动失败」「未收尾」）。
TOOL_FAILURE_STATUSES: tuple[str, ...] = (
    "failed", "fail", "error", "timeout", "timed_out", "cancelled", "canceled",
    "aborted", "未收尾", "未完成",
)

#: 失败态的子串兜底（大小写不敏感）。
TOOL_FAILURE_SUBSTRINGS: tuple[str, ...] = (
    "失败", "超时", "中断", "异常", "error", "fail", "timeout",
)

#: §12.3 失败恢复子权重 ``S_recovery = 5 × (0.6V + 0.4R)``。
LAYER2_RECOVERY_SUBWEIGHTS: dict[str, float] = {"V": 0.60, "R": 0.40}

#: 首次失败扣分表（百分制）。**这些数是未审批的缺省值。**
#:
#: 方案要求"记录跑 trace 时第一次失败的详情并适当降低评分"，但正文没有给具体
#: 数值。这里取一档"轻扣"：一次就恢复扣得最少，未恢复扣得最多，全程封顶
#: :data:`FIRST_FAILURE_PENALTY` 的 ``cap``。理由与 HardGate 封顶值同规矩——
#: 量的部分留给批次校准，但**必须可解释、可审计**：扣分理由会连同"是否已审批"
#: 一起写进 ``RunScore.penalty_reason`` 与报告，读报告的人能看出这是缺省值。
#:
#: 档位口径（由 ``failure_profile.penalty_points`` 判定）：
#:   * ``one_try``      首次失败后下一次同工具调用即成功
#:   * ``two_tries``    隔一次才成功
#:   * ``many_tries``   隔两次及以上才成功
#:   * ``unrecovered``  该工具此后没有成功调用
#:   * ``subagent_extra`` 子 Agent 也存在失败调用时的附加扣分
FIRST_FAILURE_PENALTY: dict[str, float] = {
    "one_try": 0.5,
    "two_tries": 1.0,
    "many_tries": 1.5,
    "unrecovered": 3.0,
    "subagent_extra": 0.5,
    "cap": 3.0,
}

#: 与 :data:`scoring.HARDGATE_CAPS_APPROVED` 同一个用途：把"这个数是缺省值"这件事
#: 随产物一起输出，而不是只写在代码注释里。
FIRST_FAILURE_PENALTY_APPROVED: bool = False

#: --------------------------------------------------------------------------
#: 单题作答窗口与「整题重发」信用（2026-10-20 口径）
#: --------------------------------------------------------------------------

#: 各平台跑 trace 时**单题**的作答窗口（秒）。``pipeline.SYNC_DEADLINE_SECONDS``
#: 与四个 runner 的 ``--timeout`` 默认值都以它为准，改一处即可全链路生效。
#:
#: **0 = 不限墙钟，这是 2026-10-27 起的现行口径**。停用固定窗口的理由是实测：
#: 20261026-235120 那批 q01 里 Claude 跑满 900 秒被判超时，而它的慢**不是**在干活
#: ——审批分类器不可用（``permission_denied … Classifier unavailable``）让它反复
#: 「申请 → 被拒 → 换路 → 又被拒」，窗口用完时它其实一步实质进展都没有。反过来，
#: 历史批次里确有长尾任务（单题接近 2000 秒才交卷、已成稿 27 KB 在转 docx），
#: 会被同一个窗口剪掉——固定窗口同时误杀和漏杀，
#: 两个方向都错，且剪掉一格会连带把同题另几家跑好的结果一起作废重发
#: （``pipeline.repair_gaps`` 的整题重发）。
#:
#: 窗口因此改由 :data:`TRACE_IDLE_STALL_SECONDS` 的**活性**判据接管：还活着就让它
#: 跑完，只有当进程死了或事件流不再动了才判失败。要复现旧的固定窗口口径，
#: 传 ``--timeout 900``（或同步批的 ``--deadline 900``）。
TRACE_TIMEOUT_SECONDS: int = settings.integer("trace.timeout_seconds", 0)

#: 「无进展」判据：单题**事件流静默**多少秒判这一格失败（0 = 关闭）。
#:
#: 取 60 是三条实测夹出来的：
#:   - 部分 harness 每 30 秒发一条心跳，历史事件流里**最长的事件间隔恰好是
#:     30.0 秒**（就是心跳本身）。60 秒 = 心跳连续停两次，误杀风险为零，
#:     而真挂起格会在 60 秒内就被切停。
#:   - Claude 生成期由 ``system/thinking_tokens`` 增量刷屏（实测每 1~8 秒一条），
#:     跑 Agent 子任务时另由 ``tool_progress`` heartbeat 每 30 秒兜底。
#:   - 真白等过的格子静默量级差着一个数量级：DSH q03 静默 1583 秒、20261010 DSH q03
#:     「最后一条事件落在 217 秒、脚本却跑满 1800 秒」——都在 60 秒的 20 倍以外。
#: 有 in-flight 工具时静默是**预期行为**，那一段由
#: :data:`TRACE_INFLIGHT_STALL_SECONDS` 的宽限挡着，不吃这个阈值。
TRACE_IDLE_STALL_SECONDS: int = settings.integer("trace.idle_stall_seconds", 60)

#: **一步已经起步、还没走完**时的静默上限（秒，0 = 不另设上限）。
#:
#: 与上面那条不是一回事：60 秒量的是「连一步都没起步」（CLI 起不来、收口后不收工），
#: 这一条量的是「它在干活，只是还没交出下一步的事件」。
#:
#: 为什么必须有这条：claude / codex 的 stdout **只在一步走完时才落事件**，生成过程
#: 本身不流式（codex 连心跳都没有；Claude 的 ``thinking_tokens`` / ``tool_progress``
#: 只覆盖思考期与 Agent 子任务，不覆盖一次纯文本生成）。把 43 份历史 Claude 事件流
#: 逐段量过（增量类事件计为活性），**成功**交卷的运行里有：工具调用静默 118.4 秒、
#: 会话压缩静默 247.6 秒、纯生成静默 82.7 秒。
#:
#: 取 600 = 上面最大值（247.6 秒）的 2.4 倍：既不会把「慢而活」的格子剪掉，又比
#: 旧的固定窗口（900 秒墙钟）更早切掉真挂起（历史挂起格是 1800 秒量级）。
TRACE_INFLIGHT_STALL_SECONDS: int = settings.integer("trace.inflight_stall_seconds", 600)

#: Claude runner 的审批策略（透传给 ``claude_trace_eval.py --approval``）。
#: 空串 = 用 runner 自己的默认（``mcp-auto``）。
#:
#: 2026-10-27 起跑批侧显式设成 ``bypass``。``mcp-auto`` 走 ``--permission-mode auto``，
#: 而 auto 模式对**没进允许清单**的工具要调安全分类器；那个分类器用的正是本批 pin 的
#: 模型，本机实测不可用，于是 ``Task`` / ``Agent`` 这类子 Agent 工具一律当场被拒：
#:   ``permission_denied {"tool_name":"Agent","decision_reason_type":"classifier",
#:    "decision_reason":"Classifier unavailable"}``
#: 实测后果不是「少用一个工具」而是整格报废：20261026-235120 q01 里连着 9 次
#: permission_denied，final ``result`` 是 ``is_error=true``，900 秒窗口全烧在
#: 「被拒 → 换条路 → 再被拒」上。评测要量的是 harness 的能力，不是本机审批链路的
#: 可用性，所以跑批侧统一放开；runner 会把实际生效的策略写进「诊断」表。
CLAUDE_APPROVAL: str = settings.text("trace.claude_approval", "bypass")

#: 整题重发（同题全部平台一起补跑）后，「验证与恢复」维度里 ``R`` 子项的信用。
#:
#: 为什么不写成「恢复=1、没恢复=0」：重跑能救回来，说明这条链路**有**恢复能力，
#: 但代价是一整道题重发。给满分等于说「多烧一个作答窗口不要紧」，那恰好与
#: 「运行效率」要衡量的东西相反。档位按「补跑第几次才可用」递减。
#:
#: 与 :data:`FIRST_FAILURE_PENALTY` 同一个规矩：**未审批的缺省值**，理由随每一行
#: 输出（``RERUN_RECOVERY_CREDIT_APPROVED`` 一并写进产物），正式使用前须按
#: 《Layer 2 五维独立评分方案》第七节用历史样本校准。
RERUN_RECOVERY_CREDIT: dict[str, float] = {
    "attempt_1": 0.60,
    "attempt_2": 0.40,
    "attempt_3": 0.30,
    "unrecovered": 0.0,
}

#: 与 :data:`FIRST_FAILURE_PENALTY_APPROVED` 同一用途。
RERUN_RECOVERY_CREDIT_APPROVED: bool = False

#: 一格（平台 × 题）最多发几次（2026-10-25 用户口径：每平台每题最多 3 次机会）。
#: 1 次首发 + 最多 ``MAX_CELL_ATTEMPTS - 1`` 次补跑。跨调用累计，计数写在
#: ``batch_report.json`` 的 ``attempts`` 里，所以「补过几次」是证据而不是记忆。
#:
#: 为什么要有上限：补跑是「没交出可评数据」的补救，不是无限次重考。反复重发
#: 会把成本翻几倍，并把同一道题的时间线越拉越开（同题三家不再同期）。
#: 跑满仍不合格的格子不再重发，而是交给 HardGate 定级（见 ``HARDGATE_TIMEOUT_LEVEL``）。
MAX_CELL_ATTEMPTS: int = max(1, settings.integer("trace.max_attempts", 3))

#: 一批最多补跑几轮。由 :data:`MAX_CELL_ATTEMPTS` 推出来，两者不能各写一个数
#: ——否则「每格 3 次机会」与「最多补 N 轮」会在不同的格子上给出不同的答案。
#: :func:`eval_suite.pipeline.repair_gaps` 把已完成的轮数写进
#: ``batch_report.json`` 的 ``repair.rounds``，达到上限后返回
#: ``skipped_reason="max_repair_rounds"``，不再派发。
MAX_REPAIR_ROUNDS: int = max(0, MAX_CELL_ATTEMPTS - 1)

#: 「这一次执行交出了**实质内容**」的字数下限。与四个 runner 的
#: ``MIN_SUBSTANTIVE_CHARS``（200）同口径：低于它的回复视同没作答——网关故障时
#: 模型往往只吐一句开场白就被打断。
#:
#: 用途只有一个：当一格跑过多次时，决定**最终采用哪一次**的答复正文
#: （``runlog.select_adopted_attempt``）。它**不参与打分**，只决定"这份分数是
#: 对着哪一次作答给的"；把它写进配置是因为它决定了一条会被审计的取舍。
ATTEMPT_SUBSTANTIVE_CHARS: int = max(
    1, settings.integer("trace.substantive_chars", 200)
)

#: 跑满 :data:`MAX_CELL_ATTEMPTS` 仍判定为超时的格子，按哪个级别出 HardGate。
#:
#: * ``P0``（默认）：**保留**该题，按 ``HARDGATE_CAP_P0`` 封顶到 0 分——
#:   平台对这道题就是答不出来，这件事必须在报告里看得见，不能被静默剔除。
#: * ``P1``：把该题从**该平台的汇总**里剔除（不进平均分、不进排名），
#:   并在「运行分母」里单列，读报告的人仍能看见它存在过。
#:
#: 无论哪种，明细行都留着——「跑满次数仍超时」本身是一条结论。
HARDGATE_TIMEOUT_LEVEL: str = (
    settings.text("trace.timeout_hardgate_level", "P0").upper() or "P0"
)
if HARDGATE_TIMEOUT_LEVEL not in ("P0", "P1"):
    print(f"⚠ trace.timeout_hardgate_level 取值非法（{HARDGATE_TIMEOUT_LEVEL!r}），"
          "已回退为 P0；可选 P0 / P1")
    HARDGATE_TIMEOUT_LEVEL = "P0"

#: 上一条规则的规则名（写进 ``HardGateFinding.label``，报告「07_HardGate裁决」的
#: 「触发规则」列就是它）。``{n}`` 会被替成 :data:`MAX_CELL_ATTEMPTS`，所以改了
#: 次数上限之后，规则名、报告与人工表上的那一行会一起变，不会出现"跑满 3 次"却
#: 写着"跑满 2 次"的对不上账。
#:
#: 与 Judge 候选的区别写在 ``HardGateFinding.deterministic``：这条不是谁"提出"
#: 的，而是运行事实（派发了几次、最后一次什么状态）推出来的，所以没有"提出方"，
#: 也不需要人工裁决才生效。
HARDGATE_TIMEOUT_LABEL_TEMPLATE: str = settings.text(
    "hardgate.timeout_label", "严重超时（跑满 {n} 次仍无可用作答）"
)
HARDGATE_TIMEOUT_LABEL: str = HARDGATE_TIMEOUT_LABEL_TEMPLATE.replace(
    "{n}", str(MAX_CELL_ATTEMPTS)
)

#: --------------------------------------------------------------------------
#: Layer 2 三维的「合成分」（2026-10-20 用户口径）
#: --------------------------------------------------------------------------
#:
#: 九维里的 L2 三维（功能路径 / 失败恢复 / 执行效率）此前有两个并行分数：
#: Layer 1A 的 Judge 分与 Layer 2 过程引擎分。同一维度两个数字，报告上看起来
#: 就是"重叠计分"。现在的口径是**合成一个**：
#:
#:     final = Judge共识 × w_judge + Layer2过程分 × w_process
#:
#: 两边各占一半，是因为它们回答的是同一个问题的两个侧面：Judge 看"这段执行
#: 合不合理"（整体、可解释），过程引擎看"必要节点/参数/验证/预算是否真的
#: 出现过"（确定、可复现）。任何一边缺失时不假设分数，直接取另一边并在
#: 报告里标注 ``judge_proxy`` / ``layer2_process``。
#:
#: 这两个数**未经评审**，与 ``FIRST_FAILURE_PENALTY`` 同一性质：先给一个可
#: 解释的对称起点，正式批次前须用历史样本校准。改这里就能整体换权重。
LAYER2_BLEND_JUDGE: float = settings.number("layer2.blend_judge", 0.5)
LAYER2_BLEND_PROCESS: float = settings.number("layer2.blend_process", 0.5)

#: 逐维度的**合成权重** ``(Judge, 过程)``（「测评优化事项汇总」第 1 条，2026-10-26）：
#:
#:   * 功能路径：客观（T/P）与 Judge **5:5**；
#:   * 效率：客观（时延/Token）占 **6** 成、Judge 4 成；
#:   * 失败恢复：本轮过程分多为 N/A（V/R 自动公式暂缓），实际落到 Judge 代理，
#:     故权重不改变结果，给对称值只是为了让「有重发记录时」仍能合成。
#:
#: 未登记的维度回退到上面的全局 ``LAYER2_BLEND_*``。
LAYER2_BLEND_BY_METRIC: dict[str, tuple[float, float]] = {
    "L2_FUNCTIONAL_PATH": (0.50, 0.50),
    "L2_RECOVERY": (0.50, 0.50),
    "L2_EFFICIENCY": (0.40, 0.60),
}

#: HardGate 封顶值（百分制）。**未审批的缺省值**，与 ``FIRST_FAILURE_PENALTY``
#: 同一性质：方案 §13 允许沿用历史策略（P1→59、P0→0），但要求正式批次前审批。
#: 这里作为**唯一来源**，``scoring`` 与可信性检查都读它，避免两处各写一个字面量
#: 后出现"检查器按 59 判、评分按 58 算"这种对不上账的情况。
HARDGATE_CAP_P1: float = settings.number("hardgate.cap_p1", 59.0)
HARDGATE_CAP_P0: float = settings.number("hardgate.cap_p0", 0.0)
HARDGATE_CAPS_APPROVED: bool = False

#: 合计 1.0 的断言，防止后面有人手改单个数字改出 0.95 却不自知。
for _name, _w in (
    ("LAYER2_FIVE_DIM_WEIGHTS", LAYER2_FIVE_DIM_WEIGHTS),
    ("LAYER2_EFFICIENCY_SUBWEIGHTS", LAYER2_EFFICIENCY_SUBWEIGHTS),
    ("LAYER2_PATH_SUBWEIGHTS", LAYER2_PATH_SUBWEIGHTS),
    ("LAYER2_RECOVERY_SUBWEIGHTS", LAYER2_RECOVERY_SUBWEIGHTS),
):
    if abs(sum(_w.values()) - 1.0) > 1e-9:
        raise AssertionError(f"{_name} 权重之和必须为 1.0，实际 {sum(_w.values())}")

#: 正式九维顺序。定义在 ``layers``，这里 re-export 以免出现第二套口径。
#: 上面 ``from .layers import`` 已经把它带进来了；保留这一段是为了让
#: 「维度口径在哪儿」这个问题在文件里看得见。

#: ---------------------------------------------------------------------
#: 线格式（wire format）：**只用于读写冻结资产**，不用于报告与缓存键
#: ---------------------------------------------------------------------
#:
#: ``validators.json`` 的 ``rules[].dimension``、``judge_rubric.json`` 的
#: ``dimensions[].dimension`` 与 ``ownership[].dimension`` 都必须是英文短名：
#: 冻结引擎 ``smoke12_validator_engine`` 的 ``_ownership()`` 按短名匹配，
#: ``evaluate_rule()`` 里 ``{"correctness","coverage","evidence"}`` 的批次兼容
#: 守卫也按短名比对。改成 metric_id 会让守卫静默失效、所有权退回 ``judge_only``。
#:
#: 所以：**磁盘保持短名，内存与输出一律 metric_id，翻译只发生在边界。**

#: 磁盘 JSON 里的维度顺序（= ``METRIC_TO_SHORT`` 的值，按正式顺序）。
WIRE_DIMENSIONS: list[str] = [METRIC_TO_SHORT[m] for m in DIMENSIONS]

#: 短名 -> 中文名。冻结资产里的 ``dimension_cn`` 取这份。
WIRE_DIMENSION_CN: dict[str, str] = {
    METRIC_TO_SHORT[m]: DIMENSION_CN[m] for m in DIMENSIONS
}


def to_wire(name: str) -> str | None:
    """正式 ``metric_id``（或任意历史写法）-> 磁盘短名；翻不出来返回 ``None``。"""
    mid = to_metric_id(name)
    return METRIC_TO_SHORT.get(mid) if mid else None


#: ``任务类型（主评分）`` -> ARCH scorecard.  The frozen pack has no dedicated
#: forecast card, so 预测与测算 rides the research card.
TASK_TYPE_TO_SCORECARD = {
    "数据查询": "ARCH-DATA",
    "筛选与清单": "ARCH-SCREEN",
    "研究分析": "ARCH-RESEARCH",
    "预测与测算": "ARCH-RESEARCH",
    "文档交付": "ARCH-DOCUMENT",
}

#: **这一批默认要跑的**被评测平台，由 ``[runners.<家>] enabled`` 进出。
#: **Gold 生成者不在这里**：``pipeline._load_traces`` 按这个列表取轨迹，
#: 报告、Layer 1B、Layer 3A、逐条评分全部以「实测到的 harness 集合」为准，
#: 所以 Gold 的轨迹读得进来，却进不了 ``EvalResults.records``，也就没有维度分、
#: 不进排名、不进任何平台栏。
#:
#: 要**显式点名**一家没进默认批次的平台，别改这里，用 ``--agents`` / ``[eval] agents``
#: ——可选集合是 ``SELECTABLE_HARNESSES``（全部已注册者）。
HARNESSES = [
    h for h in REGISTERED_HARNESSES
    if _HARNESS_ENABLED[h] and not (GOLD_ENABLED and h == GOLD_HARNESS)
]

#: 跑批实际要派发的全集 = 被评测的若干个 + Gold 生成者。**只用于跑批与补跑**：
#: 注意峰值并发 = 这一列表的长度，见 ``pipeline._dispatch_group``。
#: 评测、报告与各层门禁一律走 ``HARNESSES``。
BATCH_HARNESSES = [*HARNESSES]
if GOLD_ENABLED:
    BATCH_HARNESSES.append(GOLD_HARNESS)


def _rebuild_harness_sets() -> None:
    """按当前 Gold 开关重算默认评测集合与跑批全集。"""
    global HARNESSES, BATCH_HARNESSES
    HARNESSES = [
        h for h in REGISTERED_HARNESSES
        if _HARNESS_ENABLED[h] and not (GOLD_ENABLED and h == GOLD_HARNESS)
    ]
    BATCH_HARNESSES = [*HARNESSES]
    if GOLD_ENABLED and GOLD_HARNESS not in BATCH_HARNESSES:
        BATCH_HARNESSES.append(GOLD_HARNESS)


def is_gold_harness(harness: str) -> bool:
    """这一家在本批是否承担动态 Gold 角色。"""
    return bool(GOLD_ENABLED and harness == GOLD_HARNESS)


def set_gold_enabled(enabled: bool) -> None:
    """启用或关闭本批动态 Gold，并同步派生集合。"""
    global GOLD_ENABLED
    GOLD_ENABLED = bool(enabled)
    _rebuild_harness_sets()

#: 配置层面的默认评测集合（``[eval] agents = [...]``）。空 = 全部启用平台。
#: 命令行 ``--agents`` / ``--harnesses`` 永远优先于它；两者都接受同一套名字，
#: 方便按「这一批只跑哪几个 agent」出参数化的冒烟/对比批次。
EVAL_AGENTS: list[str] = [
    name for name in dict.fromkeys(settings.strings("eval.agents", []))
]

#: Gold 生成者钉哪个模型。**默认留空 = 不钉**，让 Claude Code 用它自己配置里的
#: 模型（``~/.claude/settings.json`` 的 ``ANTHROPIC_MODEL``），跑批时不拼 ``--model``。
#:
#: 2026-10-27 改（用户要求「按它自己的配置来，别在代码里写死」）：旧默认是
#: ``claude-haiku-5-5``，可本机网关目录里没有这个模型 —— 钉它让 Claude 每次都在
#: 5 秒内以 ``unrecognized_model`` 错误终止，然后被当成平台失败：同题另外三家跟着
#: 重发一遍（723 秒白烧），动态 Gold 也取不到（整批准入 BLOCKED）。见 20261027-130211。
#:
#: 要重新钉就在 ``harness_config.toml`` 的 ``[models.gold].pin`` 填一个**网关目录里
#: 真的有**的模型串。注意：钉成被测平台同款等于把「判卷人」变成「第四个考生」——
#: 被测答案与 Gold 出自同一模型的同一种偏差，正确性对照会退化成自证。
GOLD_MODEL_PIN = settings.text("models.gold.pin", "")

#: 全部跑批入口的钉模型表。``pipeline._runner_command`` 与批报告只读这一份，免得
#: 「三个被测平台的钉值」与「Gold 的钉值」在四处各拼一遍、总有一处漏改。
#: ``HARNESS_MODEL_PIN`` 保持原义不变——它是**被评测平台**的钉值，控制条件核对
#: （``_control_conditions``）与报告里那句「跑批已钉住模型」都按它写。
MODEL_PINS = {**HARNESS_MODEL_PIN, GOLD_HARNESS: GOLD_MODEL_PIN}


def model_pin_for(harness: str) -> str:
    """这一家跑批时要钉的模型；空串 = 不传 ``--model``（用 runner 自己的默认）。"""
    return MODEL_PINS.get(harness, "")


def set_gold_harness(harness: str) -> None:
    """切换本批的动态 Gold 生成者（``--gold-harness``）。

    Gold 生成者可以是被测平台之一（如 ``Codex``）：此时必须把它从
    ``HARNESSES`` 里摘掉，否则同一份轨迹既进排名又当判卷基准，报告会把
    「Gold 生成者」列成第四条赛道。``BATCH_HARNESSES`` / ``MODEL_PINS``
    是 import 时按旧值算出来的派生表，这里一并重算。
    """
    global GOLD_HARNESS, GOLD_ENABLED, MODEL_PINS
    name = str(harness or "").strip()
    if not name:
        return
    if name not in RUNNER_FILES:
        raise ValueError(f"未知 Gold 生成者：{name}；可选 {list(RUNNER_FILES)}")
    GOLD_HARNESS = name
    GOLD_ENABLED = True
    _rebuild_harness_sets()
    MODEL_PINS = {**HARNESS_MODEL_PIN, name: GOLD_MODEL_PIN}


#: Claude 动态 Gold 的落盘目录（相对 ``<run_dir>/03_compiled_assets``）。与独立重拓的
#: ``gold_override/`` **分开放**：两者证据强度不同（一个是独立取数，一个是另一个
#: LLM 的回答），混在一个目录里会让「这条 Gold 从哪来」只能靠字段猜。
DYNAMIC_GOLD_DIR = "dynamic_gold"

#: ``--gold-source`` 的取值域，串即产物里的来源字段。
#: ``auto`` = 独立重拓的 Gold 优先、其次动态 Gold、最后冻结 Gold；
#: ``dynamic`` = 强制以本批动态 Gold 为准；``none`` = 不用动态 Gold（默认）。
GOLD_SOURCES = ("auto", "dynamic", "none")

#: 正确性对照的默认来源：不使用动态 Gold。
#:
#: 这样默认只依赖冻结 Gold、独立重拓 Gold 或评分资产中的正确性断言，不会把一个
#: Agent 的同题作答自动当成金标准。需要动态 Gold 时显式传 ``--gold-harness``，
#: 并用 ``--gold-source auto`` 纳入正确性对照。
_GOLD_SOURCE_CONFIGURED = settings.text("gold.source", "none").strip().lower()
if _GOLD_SOURCE_CONFIGURED == "claude":
    _GOLD_SOURCE_CONFIGURED = "dynamic"
GOLD_SOURCE_DEFAULT = (
    _GOLD_SOURCE_CONFIGURED if _GOLD_SOURCE_CONFIGURED in GOLD_SOURCES else "none"
)

# --------------------------------------------------------------------------
# Source policy
# --------------------------------------------------------------------------

#: How provenance is judged.
#:
#: The frozen Smoke12 baseline enforced it by *tool name*: any tool that was not
#: the Gildata/Juyuan MCP capped the evidence dimension at 0.  That does not
#: transfer to a cross-harness comparison, because each harness names its own
#: tools -- applying the allowlist verbatim would zero every run.  Violations
#: are therefore judged from what the answer *cites*, and the tool-name
#: allowlist is kept only as a diagnostic unless a task opts in.
SOURCE_POLICY: dict[str, Any] = {
    #: Citation tokens indicating the answer leaned on an unsanctioned source.
    #: Empty by default: nothing is forbidden unless a task declares it.
    "forbidden_citation_tokens": [],
    #: Per-task overrides, keyed by task_id.
    "forbidden_citation_tokens_by_task": {},
    #: When true the frozen behaviour is restored and a non-MCP tool name caps
    #: the dimension.  Off, because it does not transfer across harnesses.
    "enforce_tool_name_allowlist": False,
    "allowed_tool_name_tokens": ["gildata", "juyuan", "聚源", "mcp"],
}

#: Phrases that, when present in an answer, count as disclosing a gap.  Used by
#: the "confident answer over a failed run" check.
GAP_DISCLOSURE_PATTERN = "缺失|无法|未能|截断|不完整|未获取|不可得|故障|降级|仅覆盖|限于"


# --------------------------------------------------------------------------
# 命令行覆盖（优先级最高）
# --------------------------------------------------------------------------

#: 本批运行时**追加排除**的维度（``--exclude-dimensions``），与资产里的视角政策
#: 叠加：资产写的是「这个视角不算」（如 P2 排除效率），这里写的是「这一批不比」
#: （如本批 Layer 2 只比效率，功能路径/失败恢复不进分）。两者都落到
#: ``score_status = excluded_by_policy``，报告与各层门禁按同一条口径跳过。
EXTRA_EXCLUDED_DIMENSIONS: tuple[str, ...] = ()


def apply_overrides(
    *,
    config_path: str | None = None,
    test_set: str | None = None,
    reference_gold: str | None = None,
    scoring_root: str | None = None,
    correctness_ownership: str | None = None,
    out_dir: str | None = None,
    max_attempts: int | None = None,
    timeout_hardgate_level: str | None = None,
    gold_harness: str | None = None,
    no_gold: bool | None = None,
) -> None:
    """把命令行参数落到配置上。**必须在本批任何取数之前调用**。

    为什么单独开一个函数而不是让各阶段自己读 ``args``：题集、输出目录这些量在
    ``config`` 里是**模块级常量**，十几处按 ``config.TEST_SET_XLSX`` 取值。只有
    在入口处一次性重绑，才谈得上「全链路看到的是同一份配置」；让每个阶段各自
    处理 ``args``，迟早出现「compile 用了新的题集、report 还在用旧的」。
    """
    global TEST_SET_XLSX, TEST_SET_XLSX_LIST
    global REFERENCE_GOLD_XLSX, REFERENCE_GOLD_XLSX_LIST, DEFAULT_OUT_DIR, JUDGE_CACHE_DIR
    global MAX_CELL_ATTEMPTS, MAX_REPAIR_ROUNDS, HARDGATE_TIMEOUT_LEVEL
    global HARDGATE_TIMEOUT_LABEL, EVAL_AGENTS, RUNNER_EXTRA_ARGS
    global SCORING_ASSETS_DIR, CORRECTNESS_OWNERSHIP

    if config_path:
        # 显式指定的配置文件走环境变量，好处是重新读出来的路径会写进产物审计
        # （``settings.source()``），不必另开一条「命令行给了什么」的记录。
        #
        # 读不到时（``settings.ConfigError``）要把环境变量**还原**再抛出：留着那个
        # 坏路径，后续任何一次 ``settings.load()`` 都会再炸一遍，而且报的是"环境变量
        # 指向的文件不存在"——用户明明是用 ``--config`` 传的。
        previous = os.environ.get("HARNESS_EVAL_CONFIG")
        os.environ["HARNESS_EVAL_CONFIG"] = str(config_path)
        try:
            settings.reload()
        except settings.ConfigError:
            if previous is None:
                os.environ.pop("HARNESS_EVAL_CONFIG", None)
            else:
                os.environ["HARNESS_EVAL_CONFIG"] = previous
            settings.reload()
            raise
    else:
        settings.reload()
    settings.apply_overrides({
        "trace.max_attempts": max_attempts,
        "trace.timeout_hardgate_level": timeout_hardgate_level,
    })
    # ``[eval] agents`` 在 import 时算过一次；``--config`` 会换掉整份配置并
    # ``settings.reload()``，这里必须跟着重算，否则命令行指定的配置文件里
    # 写的默认评测集合会被静默忽略（退回 import 时那份配置的空列表）。
    EVAL_AGENTS = [
        name for name in dict.fromkeys(settings.strings("eval.agents", []))
    ]
    # 同理，``[runners.*]`` 的附加参数也在 import 时算过一次；``--config`` 换配置
    # 后必须重算，否则自定义配置里的 OpenClaw-Codex / WorkBuddy 路径与身份不会生效。
    RUNNER_EXTRA_ARGS = _runner_extra_args()
    # Gold 生成者必须在任何派发/评测之前切好：``BATCH_HARNESSES`` 与
    # ``MODEL_PINS`` 是 import 时按默认值算出来的，晚一步切换会让 Gold 用旧身份跑。
    if gold_harness and no_gold:
        raise settings.ConfigError(
            "--gold-harness 与 --no-gold 不能同时使用：前者指定动态 Gold 生成者，"
            "后者关闭动态 Gold"
        )
    if gold_harness:
        set_gold_harness(gold_harness)
    if no_gold is not None:
        set_gold_enabled(not no_gold)

    level = (timeout_hardgate_level or "").strip().upper()
    if level in ("P0", "P1"):
        HARDGATE_TIMEOUT_LEVEL = level
    if max_attempts is not None:
        MAX_CELL_ATTEMPTS = max(1, int(max_attempts))
        MAX_REPAIR_ROUNDS = max(0, MAX_CELL_ATTEMPTS - 1)
        # 规则名里带着次数，改了次数就得跟着重算，否则报告上写"跑满 3 次"而这一批
        # 其实只发了 2 次——数字对不上的规则名比没有规则名更糟。
        HARDGATE_TIMEOUT_LABEL = HARDGATE_TIMEOUT_LABEL_TEMPLATE.replace(
            "{n}", str(MAX_CELL_ATTEMPTS)
        )
    if test_set:
        # 多份题集用逗号/分号分隔（``--testset a.xlsx,b.xlsx``）。相对路径保持
        # 原样、按当前工作目录解析——与单份时的老行为完全一致，不因为支持多份
        # 就把相对路径的含义改掉。
        paths = _split_paths(test_set)
        if paths:
            TEST_SET_XLSX_LIST = paths
            TEST_SET_XLSX = paths[0]
    # 评分引擎根：命令行 ``--scoring-root`` 最高优先；其次配置文件
    # ``[paths] scoring_engine_root``。``--config`` 换成另一份配置文件时，这里的
    # 取值必须跟着重算——否则后半段链路读到的还是 import 时那一个包。
    SCORING_ASSETS_DIR = (
        _env_path("HARNESS_EVAL_SCORING_ASSETS")
        or settings.path_of("paths.scoring_assets_dir",
                            default_scoring_assets_root())
    )
    configured_root = next(
        iter(_split_paths(settings.text("paths.scoring_engine_root", ""))), None)
    _bind_scoring_root(Path(scoring_root) if scoring_root else configured_root)
    if correctness_ownership:
        CORRECTNESS_OWNERSHIP = str(correctness_ownership).strip().lower()
    # 引擎根换了，按旧根建的模块级缓存（冻结资产、静态规则引擎）必须丢掉，否则这一批
    # 会拿上一批的包跑完，而产物里分不出用的是哪个包。
    from eval_suite.ingest import assets as _assets
    _assets.reset_cache()
    if reference_gold is not None:
        # 空串 = **显式清空**参考材料（``--no-reference-gold``）；非空 = 逗号/分号
        # 分隔的多份。空 Path 的哨兵语义（= 跟随题集）由 ``reference_gold_paths``
        # 承担，所以这里要允许列表为空。
        REFERENCE_GOLD_XLSX_LIST = _split_paths(reference_gold)
        REFERENCE_GOLD_XLSX = (
            REFERENCE_GOLD_XLSX_LIST[0] if REFERENCE_GOLD_XLSX_LIST else Path("")
        )
    if out_dir:
        DEFAULT_OUT_DIR = Path(out_dir)
        # 配置文件里显式指定过缓存目录就不覆盖它：那是「缓存刻意独立于批次目录」
        # 这条设计（见 JUDGE_CACHE_DIR 的说明）的落点。
        if not settings.text("paths.judge_cache_dir", ""):
            JUDGE_CACHE_DIR = DEFAULT_OUT_DIR / "judge_cache"


def config_summary() -> dict[str, Any]:
    """本批实际生效的关键配置。写进报告「09_版本与审计」，让「这批用的什么配置」
    有据可查——配置文件的全部价值就在于可追溯。"""
    return {
        "配置文件": settings.source() or "（未使用：全部走内置默认）",
        "运行根": str(HARNESS_EVAL_ROOT),
        "题集": str(TEST_SET_XLSX),
        # 多题集合并时，这里逐份列出；单份时与上面那行相同。审计要能一眼看出
        # "这批是几份题集拼的、分别是谁"——只留第一份的名字会让人以为只跑了一份。
        "题集（全部）": [str(path) for path in TEST_SET_XLSX_LIST],
        # 评分引擎根是「这一批按哪一版资产打分」的唯一答案（打分卡、双评委合同、
        # 静态规则引擎都在它下面）。它按内容探测、包名每版都变，所以必须落盘。
        "评分引擎根": str(SCORING_ENGINE_ROOT) or "（未解析到：用 --scoring-root 指定）",
        "评分资产根": str(SCORING_ASSETS_DIR),
        "正确性判分者": CORRECTNESS_OWNERSHIP,
        "参考Gold": (
            "、".join(str(path) for path in REFERENCE_GOLD_XLSX_LIST)
            or "（跟随题集：直接用题集工作簿的题卡页）"
        ),
        "输出根": str(DEFAULT_OUT_DIR),
        "评委网关": DEFAULT_BASE_URL,
        "主评委": [m.primary for m in JUDGE_MODELS],
        "比较评委": [m.primary for m in COMPARISON_JUDGE_MODELS],
        # [eval] agents 为空表示「全部启用平台」；非空时跑批默认只派发这几家。
        # 命令行 --agents / --harnesses 仍可覆盖，审计页要能看出这一批的默认口径。
        "默认评测 agents": EVAL_AGENTS or "全部启用平台",
        "被测平台钉模型": dict(HARNESS_MODEL_PIN),
        "动态Gold生成者": GOLD_HARNESS if GOLD_ENABLED else "未启用",
        "Gold生成者钉模型": GOLD_MODEL_PIN,
        # 0 = 不限墙钟。报告里要写清「这一批没有固定窗口，靠无进展判定」，
        # 光印一个 0 会被读成「窗口是 0 秒」——那正好是反的。
        "单题窗口秒": (TRACE_TIMEOUT_SECONDS or "不限（按无进展判定，见下一行）"),
        "无进展判定秒": TRACE_IDLE_STALL_SECONDS or "未启用",
        "在途操作静默上限秒": TRACE_INFLIGHT_STALL_SECONDS or "未启用",
        "Claude审批策略": CLAUDE_APPROVAL or "（用 runner 默认 mcp-auto）",
        "每格最多发几次": MAX_CELL_ATTEMPTS,
        "超时HardGate级别": HARDGATE_TIMEOUT_LEVEL,
        "超时HardGate规则名": HARDGATE_TIMEOUT_LABEL,
        "Judge缺字段重试上限": JUDGE_MAX_PARSE_RETRIES,
        "Judge必须在缺理由时重试": JUDGE_REQUIRE_REASON,
        "HardGate封顶": {"P1": HARDGATE_CAP_P1, "P0": HARDGATE_CAP_P0},
        # 价目表随批次落盘。单价是「这一批花了多少钱」的唯一依据，改价之后没人能
        # 从金额反推当时用的是哪一版单价——所以这里把它整张写进审计页。
        "跑批侧兜底单价": (
            f"输入 {HARNESS_PRICE_FALLBACK.get('input')}、缓存命中 "
            f"{HARNESS_PRICE_FALLBACK.get('cached_input')}、输出 "
            f"{HARNESS_PRICE_FALLBACK.get('output')}（元/百万 token）"
        ),
        "跑批侧逐模型单价": {
            model: (
                f"输入 {row.get('input')}、缓存命中 {row.get('cached_input')}、"
                f"输出 {row.get('output')}（{row.get('currency')}）"
            )
            for model, row in HARNESS_MODEL_PRICES.items()
        } or "（未单列：全部走兜底单价）",
        "评测侧单价": {
            model: (
                f"输入 {row.get('input')}、输出 {row.get('output')}"
                + (
                    f"、缓存命中 {row.get('cached_input')}"
                    if row.get("cached_input") is not None else "、缓存命中按输入价"
                )
                + f"（{row.get('currency')}）"
            )
            for model, row in EVAL_MODEL_PRICES.items()
        },
        "折算汇率USD_CNY": USD_TO_CNY_RATE,
        "配置文件告警": settings.warnings(),
    }


def selftest() -> list[str]:
    """配置层自检：不联网、不读批次产物，只验「这一层叠出来的值能不能用」。

    只查那些**一旦写错就会静默跑偏**的量：路径解析得出来、门禁级别在枚举里、
    规则名里写的次数与实际派发上限一致。至于"题集文件是否存在"这类需要碰
    文件系统的检查，留给 ``selftest`` 命令里的题集自检——配置层不该因为评测机
    上还没有那份工作簿就报错。
    """
    problems: list[str] = list(settings.warnings())

    if HARDGATE_TIMEOUT_LEVEL not in ("P0", "P1"):
        problems.append(f"超时 HardGate 级别不在枚举里：{HARDGATE_TIMEOUT_LEVEL!r}")
    # 规则名里带着"跑满 N 次"，与实际派发上限必须同源。这两处一旦对不上，
    # 报告会写"跑满 3 次"而这一批其实只发了 2 次——数字对不上的规则名比没有
    # 规则名更糟，因为读者会照着它去数 dispatch 记录。
    if str(MAX_CELL_ATTEMPTS) not in HARDGATE_TIMEOUT_LABEL:
        problems.append(
            f"超时规则名（{HARDGATE_TIMEOUT_LABEL}）里的次数与每格上限"
            f"（{MAX_CELL_ATTEMPTS}）不一致"
        )
    if MAX_REPAIR_ROUNDS != max(0, MAX_CELL_ATTEMPTS - 1):
        problems.append(
            f"补跑轮数（{MAX_REPAIR_ROUNDS}）不是由每格上限"
            f"（{MAX_CELL_ATTEMPTS}）推出来的"
        )
    if JUDGE_MAX_PARSE_RETRIES < 1:
        problems.append(f"Judge 缺字段重试上限必须 ≥1，实际 {JUDGE_MAX_PARSE_RETRIES}")
    unknown_agents = [name for name in EVAL_AGENTS if name not in SELECTABLE_HARNESSES]
    if unknown_agents:
        problems.append(
            f"[eval] agents 里有未知平台：{unknown_agents}；"
            f"可选 {list(SELECTABLE_HARNESSES)}"
        )
    if not str(TEST_SET_XLSX):
        problems.append("题集路径解析为空——这会让 selftest/compile 直接抛异常")
    if not TEST_SET_XLSX_LIST:
        problems.append("题集清单为空——合并评测至少要有一份题集工作簿")
    elif TEST_SET_XLSX_LIST[0] != TEST_SET_XLSX:
        problems.append("题集清单的第一份与 TEST_SET_XLSX 不是同一份——"
                        "报告前缀与实际题集会指向不同的东西")
    # 默认路径名必须是 ASCII：否则新部署在纯 ASCII 环境 / CI 里会造出中文路径。
    for _default_name in (SCORING_ASSETS_DIRNAME, DEFAULT_TEST_SET_FILENAME):
        if not _default_name.isascii():
            problems.append(f"默认路径名不是 ASCII：{_default_name!r}")
    if not str(DEFAULT_BASE_URL):
        problems.append("评委网关地址为空（[llm] base_url）")
    if not JUDGE_MODELS:
        problems.append("没有配置任何评委模型（[[judge.models]]）")
    # 价目表：写错不会抛异常，只会让成本列整段偏掉或空掉，所以要在这里查。
    # 缺 ``input``/``output`` 的行在解析时已被丢掉（``_price_row`` 返回 None），
    # 能走到这里的只剩「兜底行没填」与「评测侧某行缺项」两种。
    if not HARNESS_PRICE_FALLBACK.get("input") or not HARNESS_PRICE_FALLBACK.get("output"):
        problems.append(
            "跑批侧兜底单价缺 input 或 output（[pricing.harness.default]）——"
            "跑批成本会整列为空"
        )
    if USD_TO_CNY_RATE <= 0:
        problems.append(f"折算汇率 USD→CNY 必须为正，实际 {USD_TO_CNY_RATE}")
    if not EVAL_MODEL_PRICES:
        problems.append("评测侧价目表为空（[pricing.judge]）——评委成本会整列为空")
    for model, row in EVAL_MODEL_PRICES.items():
        if not row.get("input") or not row.get("output"):
            problems.append(f"评测侧价目 {model} 缺 input 或 output（[pricing.judge]）")
        if not str(row.get("currency") or "").strip():
            problems.append(f"评测侧价目 {model} 缺 currency（[pricing.judge]）")
    # 模型名归一：这三个写法是同一个模型（用户口径 2026-10-27），必须收敛成
    # 同一个展示名；换一个模型则不能被吞掉——写错会让 B-FA-002 误报「三平台
    # 走了不同后端模型」，或反过来把真的不同模型说成同一个。
    _same_spellings = (
        "DeepSeek-V4.1-Flash",
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash-huoshan",
        "deepseek-v4-1-flash-260910",
        "DeepSeek-V4.1-Flash ",
    )
    for spelling in _same_spellings:
        if canonical_model(spelling) != CANONICAL_HARNESS_MODEL:
            problems.append(
                f"模型名归一失效：{spelling!r} 应归到 {CANONICAL_HARNESS_MODEL!r}，"
                f"实际 {canonical_model(spelling)!r}"
            )
    for other in ("qwen3.8-max", "claude-opus-5-5", "DeepSeek-V4-Flash", ""):
        if canonical_model(other) != other.strip():
            problems.append(
                f"模型名归一把别的模型也吞了：{other!r} → {canonical_model(other)!r}"
            )
    return problems
