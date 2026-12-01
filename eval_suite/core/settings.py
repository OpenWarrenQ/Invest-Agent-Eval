"""配置文件（``harness_config.toml``）的读取与优先级解析。

为什么要有这一层
----------------
原先散在 ``config.py`` 里的那些量——评委网关地址、主/副评委模型名、Layer 1B 比较
模型、三个平台的钉模型、HardGate 封顶值、单题窗口、补跑次数上限——都是「随轮次和
部署环境变化、但不该硬编码」的东西。改一次要动代码、跑一遍测试，而且**改没改、
改成了什么**在产物里查不到。

现在的分工：

* ``harness_config.toml``：人手维护的**配置文件**（推荐放仓库根，或运行根下）。
* :mod:`eval_suite.core.settings`（本模块）：只读解析层，负责「从哪读、怎么读、
  缺了怎么办」。不写任何文件——配置文件是人手维护的，程序不回写。
* :mod:`eval_suite.core.config`：仍然是**唯一出口**。全仓照旧 ``config.XXX``
  取用，模块级常量的值由本模块填充，调用面一行都不用改。

优先级（高 → 低）
-----------------
1. 命令行参数（``run_harness_eval.py --config/--testset/...``，经
   :func:`apply_overrides` 落地）；
2. 环境变量（``HARNESS_EVAL_*``，兼容既有跑批机）；
3. 配置文件；
4. :func:`get` 的 ``default`` 实参（即内置默认）。

配置文件查找顺序（只认第一个存在的）
------------------------------------
1. ``--config`` / ``HARNESS_EVAL_CONFIG`` 指向的路径。**显式指定，读不到（不存在 /
   解析失败 / 顶层不是表）就抛 :class:`ConfigError`**，不静默回退——写了路径却在读
   另一份，是最难查的一种错：整批会在内置默认上跑完，而产物里每一列都长得正常。
2. ``<当前工作目录>/harness_config.toml``。
3. ``<仓库根>/harness_config.toml``。
4. ``<HARNESS_EVAL_ROOT>/harness_config.toml``。

**默认查找（第 2、3 条）找不到或读不出不是错误**：所有取值回退到内置默认，行为与
「配置文件出现之前」完全一致；解析失败会打印警告并**整体回退**——那份文件不是你
指定的（可能是别的批次留下的），不该让它把一批评测挡在门外，但也绝不能静默假装
读到了（告警会进 ``settings.warnings()``，随报告落盘）。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable, Mapping

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 3.10 及更早
    tomllib = None  # type: ignore[assignment]

FILE_NAME = "harness_config.toml"
ENV_VAR = "HARNESS_EVAL_CONFIG"


class ConfigError(RuntimeError):
    """显式指定的配置文件不可用。

    这条**故意是异常而不是警告**。默认查找（仓库根 / 运行根）找不到配置文件不算错
    ——那是「这一批就用内置默认」的正常情形；但 ``--config`` / ``HARNESS_EVAL_CONFIG``
    是有人**指着**一份文件说「用这份」，此时读不到只能说明路径写错了。继续跑下去，
    整批会在另一套参数上跑完（换了评委、换了封顶值），而产物里每一列都长得正常。
    """


#: 本文件是 ``<repo>/eval_suite/core/settings.py``，所以仓库根是上两级。
REPO_ROOT = Path(__file__).resolve().parents[2]

_DATA: dict[str, Any] = {}
_SOURCE: str = ""
_WARNINGS: list[str] = []
_LOADED: bool = False
#: 命令行覆盖。与配置文件**分开存**，这样 ``get`` 的优先级一眼可读，也不会
#: 把命令行值写回配置文件（重跑别的批次时会带着上一批的覆盖值）。
_OVERLAY: dict[str, Any] = {}


def _env_root() -> Path:
    """只读环境变量得到运行根——不能 import ``config``（那是本模块的调用方）。

    内置默认 = 本仓库根（与 ``config.HARNESS_EVAL_ROOT`` 的默认一致：数据随代码
    放在 ``<repo>`` 下）。
    """
    return Path(os.environ.get("HARNESS_EVAL_ROOT", str(REPO_ROOT)))


def candidates() -> list[Path]:
    """按优先级列出候选配置文件的路径。"""
    explicit = os.environ.get(ENV_VAR, "").strip()
    if explicit:
        # 相对路径按**仓库根**解析（与 ``path_of`` 同一口径）：命令行给的
        # ``--config harness_config.toml`` 不该取决于当时在哪个目录敲的命令，
        # 而且解析后的绝对路径才是能写进产物、事后核得对的那一个。
        path = Path(os.path.expanduser(os.path.expandvars(explicit)))
        return [path if path.is_absolute() else REPO_ROOT / path]
    # 默认查找：当前工作目录 → 仓库根 → 运行根。去重后保持顺序。
    out: list[Path] = []
    for path in (Path.cwd() / FILE_NAME, REPO_ROOT / FILE_NAME, _env_root() / FILE_NAME):
        resolved = Path(os.path.normpath(path))
        if resolved not in out:
            out.append(resolved)
    return out


def load(*, force: bool = False) -> dict[str, Any]:
    """读配置文件（带缓存）。返回解析后的整个字典；没读到就是空字典。"""
    global _DATA, _SOURCE, _WARNINGS, _LOADED
    if _LOADED and not force:
        return _DATA
    _LOADED = True
    _DATA, _SOURCE, _WARNINGS = {}, "", []

    explicit = bool(os.environ.get(ENV_VAR, "").strip())
    for path in candidates():
        if not path.is_file():
            if explicit:
                raise ConfigError(
                    f"显式指定的配置文件不存在：{path}"
                    f"（来自 --config 或 {ENV_VAR}；显式指定不会静默回退，"
                    "请检查路径，或去掉该参数改用默认查找）"
                )
            continue
        if tomllib is None:
            _WARNINGS.append("当前 Python 没有 tomllib（需 3.11+），已忽略配置文件")
            print("⚠ 当前 Python 没有 tomllib（需 3.11+），"
                  f"已忽略配置文件 {path}，全部改用内置默认")
            if explicit:
                raise ConfigError(
                    f"当前 Python 没有 tomllib（需 3.11+），无法读取显式指定的"
                    f"配置文件：{path}"
                )
            return _DATA
        try:
            # ``utf-8-sig``：Windows 上记事本/PowerShell 写出来的 UTF-8 多半带 BOM，
            # 而 TOML 解析器会把它当成第一个字符、在 line 1 column 1 报
            # "Invalid statement"。这个错读起来像是文件内容坏了，实际只是编码前缀，
            # 所以在这里吃掉它，而不是让每个改配置的人各踩一次。
            parsed = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            if explicit:
                # 显式指定的文件读不出来 = 有人指着它说"用这份"。回退到内置默认会
                # 让整批在另一套参数上跑完，而屏幕上只有一行警告——这类错必须当场停。
                raise ConfigError(
                    f"显式指定的配置文件读不出来：{path}（{exc}）"
                ) from exc
            _WARNINGS.append(f"配置文件解析失败：{path}（{exc}）")
            print(f"⚠ 配置文件解析失败，已整体回退到内置默认：{path}（{exc}）")
            return _DATA
        if not isinstance(parsed, dict):
            if explicit:
                raise ConfigError(f"显式指定的配置文件顶层不是表：{path}")
            _WARNINGS.append(f"配置文件顶层不是表：{path}")
            print(f"⚠ 配置文件顶层不是表，已整体回退到内置默认：{path}")
            return _DATA
        _DATA = parsed
        _SOURCE = str(path)
        return _DATA
    return _DATA


def reload() -> dict[str, Any]:
    """丢弃缓存重读（命令行改了 ``HARNESS_EVAL_CONFIG`` 之后要用）。"""
    return load(force=True)


def source() -> str:
    """实际生效的配置文件路径；空串 = 全部走内置默认。"""
    load()
    return _SOURCE


def warnings() -> list[str]:
    load()
    return list(_WARNINGS)


def apply_overrides(values: Mapping[str, Any]) -> None:
    """登记命令行覆盖（点分键 → 值）。``None`` 视为「没给」。"""
    for key, value in values.items():
        if value is None:
            continue
        _OVERLAY[str(key)] = value


def _walk(node: Any, parts: Iterable[str]) -> Any:
    for part in parts:
        if isinstance(node, Mapping):
            if part not in node:
                return None
            node = node[part]
        elif isinstance(node, (list, tuple)):
            if not part.isdigit() or int(part) >= len(node):
                return None
            node = node[int(part)]
        else:
            return None
    return node


def get(path: str, default: Any = None) -> Any:
    """按点分路径取值，命令行覆盖 > 配置文件 > ``default``。

    环境变量的优先级由调用方（``config``）决定：本模块只负责「命令行/文件/默认」
    这三层，因为环境变量在各常量上的名字与语义并不统一（有的叫
    ``HARNESS_EVAL_BASE_URL``、有的叫 ``HARNESS_EVAL_ROOT``），把它们硬塞进
    通用查找里只会让「这个值是哪儿来的」更难回答。
    """
    if path in _OVERLAY:
        return _OVERLAY[path]
    load()
    found = _walk(_DATA, str(path).split("."))
    return default if found is None else found


# --------------------------------------------------------------------------
# 带类型的取值
# --------------------------------------------------------------------------

def text(path: str, default: str = "") -> str:
    """字符串。配置文件里写了空串/空白 = 没写，回退 ``default``。"""
    value = get(path, None)
    if value is None:
        return default
    rendered = str(value).strip()
    return rendered or default


def strings(path: str, default: Iterable[str] = ()) -> list[str]:
    value = get(path, None)
    if isinstance(value, str):
        items = [chunk.strip() for chunk in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(chunk).strip() for chunk in value]
    else:
        return [str(item) for item in default]
    kept = [item for item in items if item]
    return kept or [str(item) for item in default]


def integer(path: str, default: int) -> int:
    value = get(path, None)
    if value is None or isinstance(value, bool):
        return int(default)
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return int(default)


def number(path: str, default: float) -> float:
    value = get(path, None)
    if value is None or isinstance(value, bool):
        return float(default)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return float(default)


def flag(path: str, default: bool) -> bool:
    value = get(path, None)
    if isinstance(value, bool):
        return value
    if value is None:
        return bool(default)
    text_value = str(value).strip().lower()
    if text_value in {"1", "true", "yes", "on", "是", "开"}:
        return True
    if text_value in {"0", "false", "no", "off", "否", "关"}:
        return False
    return bool(default)


def path_of(path: str, default: Path | str) -> Path:
    """路径。空串 = 没写，回退 ``default``；相对路径按仓库根解析。

    相对路径按仓库根解析后会做一次 ``normpath``：写 ``root = '.'``（数据根 =
    仓库根）时得到的就是干净的仓库根，而不是「仓库根 + 一个点」。
    """
    raw = text(path, "")
    if not raw:
        return Path(default)
    expanded = Path(os.path.expanduser(os.path.expandvars(raw)))
    if not expanded.is_absolute():
        expanded = REPO_ROOT / expanded
    return Path(os.path.normpath(expanded))


def table(path: str) -> dict[str, Any]:
    """一张子表（如 ``[layer2]``）；不是表就返回空字典。"""
    value = get(path, None)
    return dict(value) if isinstance(value, Mapping) else {}


def records(path: str) -> list[dict[str, Any]]:
    """``[[a.b]]`` 形式的表数组；非表元素被丢掉。"""
    value = get(path, None)
    if not isinstance(value, (list, tuple)):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def numbers(path: str) -> dict[str, float]:
    """``{模型名: 数值}`` 形式的表；值读不成数字的条目跳过。"""
    out: dict[str, float] = {}
    for key, value in table(path).items():
        try:
            out[str(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return out


def summary() -> dict[str, Any]:
    """给产物/自检用的来源说明：读的是哪一份、有没有告警。"""
    return {
        "配置文件": source() or "（未使用：全部走内置默认）",
        "命令行覆盖": sorted(_OVERLAY),
        "告警": warnings(),
    }


def selftest() -> list[str]:
    """配置层自检。返回问题列表（空 = 通过）。"""
    problems: list[str] = []
    for problem in warnings():
        problems.append(problem)
    for path in ("paths.root", "llm.base_url"):
        if get(path, None) is None and source():
            problems.append(f"配置文件里没有 {path}，该项将走内置默认")
    return problems
