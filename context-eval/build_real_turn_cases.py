"""Build eval-lane cases from real saved turns of the current slife home.

History exchanges are the real turns' first user text and final assistant
text (images removed) stamped with the turn's own write time (`at`), so the
decision document sees the conversation's real timeline; the probe question is
written for this run and the expected answer is a fact stated verbatim in the
source turn.  The probe allows the model's own history tools (both live_context
kinds can then answer through their own mechanism) and forbids web search.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "agents" / "slife" / "messages.db"
OUT_YAML = ROOT / "context-eval" / "real-turns-cases.yaml"
OUT_PROVENANCE = ROOT / "context-eval" / "real-turns-provenance.json"

IMAGE_RE = re.compile(r"\[Image:\{[^\n]*\}\]")

# window = (first run id, last run id, inclusive); target = run id.  Runs are
# numbered 1..N from the message store's rows in order: one opens at an input
# delivered after the previous run's answer and ends at its answer pair.  The
# old turn-table ids behind the first committed cases were rebased onto this
# numbering (the store no longer has a turn table).
SPECS = [
    {
        "id": "real-cua-driver-version",
        "window": (315, 329),
        "target": 322,
        "question": "之前你帮我安装 cua-driver 时，装的版本号是多少？",
        "expect": {"contains": ["0.73.7"]},
        "tags": ["real-turn", "recall", "archived", "cua-driver"],
    },
    {
        "id": "real-cua-push-range",
        "window": (315, 329),
        "target": 324,
        "question": "改完 cua-driver 的安装脚本并 push 后，你报告的提交范围是什么？",
        "expect": {"contains": ["6186e93"]},
        "tags": ["real-turn", "recall", "archived", "cua-driver"],
    },
    {
        "id": "real-deepseek-tb-score",
        "window": (315, 329),
        "target": 326,
        "question": "DeepSeek V4.1-Flash-1214 的 Terminal Bench 4.1 分数是多少？",
        "expect": {"contains": ["61.1"]},
        "tags": ["real-turn", "recall", "archived", "deepseek"],
    },
    {
        "id": "real-deepseek-official-mcp",
        "window": (331, 346),
        "target": 334,
        "question": "DeepSeek 官方唯一的 MCP 是哪一个（需要装 dsh 才能跑）？",
        "expect": {"contains": ["dsh-cua-mcp"]},
        "tags": ["real-turn", "recall", "archived", "mcp"],
    },
    {
        "id": "real-deepseek-tools-repo",
        "window": (331, 346),
        "target": 337,
        "question": "社区版 deepseek-tools MCP 的 GitHub 仓库名是什么？",
        "expect": {"contains": ["wuzhechen"]},
        "tags": ["real-turn", "recall", "archived", "mcp"],
    },
    {
        "id": "real-mcp-registry-count",
        "window": (331, 346),
        "target": 344,
        "question": "你查 MCP registry 时，2026-11-01 之后有更新的 latest server 一共有多少个？",
        "expect": {"regex": "3[,，]?932"},
        "tags": ["real-turn", "recall", "archived", "mcp"],
    },
    {
        "id": "real-zhejiang-pop-2014",
        "window": (350, 365),
        "target": 351,
        "question": "之前你算浙江人口时，2014 年浙江的常住人口是多少万人？",
        "expect": {"regex": "5[,，]?890"},
        "tags": ["real-turn", "recall", "archived", "eps"],
    },
    {
        "id": "real-decision-model-input",
        "window": (350, 365),
        "target": 355,
        "question": "阿里云百炼 decision-model 正式版的最大输入长度是多少 token？",
        "expect": {"regex": "268[,，]?288"},
        "tags": ["real-turn", "recall", "archived", "bailian"],
    },
    {
        "id": "real-license-commit",
        "window": (350, 365),
        "target": 362,
        "question": "把协议改成 MIT + NO CLAUDE 并 push 到 main 后，你报告的 commit hash 是什么？",
        "expect": {"contains": ["958dcf2"]},
        "tags": ["real-turn", "recall", "archived", "git"],
    },
    {
        "id": "real-linyin-retire-year",
        "window": (366, 383),
        "target": 369,
        "question": "你之前推断林寅老师从首都经济贸易大学退休的年份是哪一年？",
        "expect": {"contains": ["2008"]},
        "tags": ["real-turn", "recall", "archived", "research"],
    },
    {
        "id": "real-braille-report-refs",
        "window": (366, 383),
        "target": 370,
        "question": "你做的家用盲文打印设备调研报告，PDF 里列了多少条带链接的参考资料？",
        "expect": {"regex": r"64\s*条"},
        "tags": ["real-turn", "recall", "archived", "report"],
    },
    {
        "id": "real-cxdc-platform",
        "window": (366, 383),
        "target": 383,
        "question": "我之前发给你的 cxdc 链接，你打开后说它是什么平台的登录页？",
        "expect": {"contains": ["全国博士学位论文"]},
        "tags": ["real-turn", "recall", "archived", "browser"],
    },
    {
        "id": "real-context-compact-token",
        "window": (366, 383),
        "target": 381,
        "question": "你上次用 `_context_compact` 压缩对话后，实测的上下文 token 降到了多少？",
        "expect": {"regex": "77[,，]?718"},
        "tags": ["real-turn", "recall", "archived", "context"],
    },
]


def text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(
            (part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return content if isinstance(content, str) else ""


def clean(text: str, limit: int) -> str:
    text = IMAGE_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def load_turns(ids: set[int]) -> dict[int, dict]:
    """Runs numbered 1..N from the message store: opening user text, answer text."""
    from slife.libs.store.db import message_kind

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "select rowid, message, created_at from message order by rowid"
    ).fetchall()
    runs: list[dict] = []
    current: dict | None = None
    for row in rows:
        try:
            message = json.loads(row["message"])
        except (TypeError, ValueError):
            continue
        kind = message_kind(message)
        text = text_of(message)
        if kind == "input" and message.get("role") == "tool":
            if current is None or current["assistant"] is not None:
                current = {
                    "turn_id": len(runs) + 1,
                    "created_at": str(row["created_at"] or ""),
                    "user": text,
                    "assistant": None,
                }
                runs.append(current)
        elif kind == "answer" and current is not None and text.strip():
            current["assistant"] = text
    out: dict[int, dict] = {}
    for record in runs:
        if record["turn_id"] in ids and record["user"].strip() and record["assistant"]:
            out[record["turn_id"]] = record
    return out


def main() -> None:
    wanted: set[int] = set()
    for spec in SPECS:
        first, last = spec["window"]
        wanted.update(range(first, last + 1))
        wanted.add(spec["target"])
    turns = load_turns(wanted)

    cases: list[dict] = []
    provenance: list[dict] = []
    for spec in SPECS:
        first, last = spec["window"]
        history: list[dict] = []
        target_index: int | None = None
        real_ids: list[int] = []
        for turn_id in range(first, last + 1):
            record = turns.get(turn_id)
            if record is None:
                continue
            assistant = record["assistant"]
            if not assistant.strip() or assistant.lstrip().startswith(
                "[RUN-INTERRUPTED"
            ):
                continue
            is_target = turn_id == spec["target"]
            history.append(
                {
                    "user": clean(record["user"], 500 if not is_target else 700),
                    "assistant": clean(assistant, 2200 if not is_target else 4000),
                    "at": record["created_at"],
                }
            )
            real_ids.append(turn_id)
            if is_target:
                target_index = len(history)
        if target_index is None:
            raise SystemExit(f"target turn {spec['target']} not found in window")
        task = (
            spec["question"]
            + " 请根据我们之前的对话回答；可以调用工具查阅历史消息记录，但不要联网搜索。"
        )
        case = {
            "id": spec["id"],
            "history": history,
            "context": [],
            "messages": [task],
            "expect": spec["expect"],
            "relevant": [target_index],
            "tags": spec["tags"],
        }
        cases.append(case)
        provenance.append(
            {
                "case": spec["id"],
                "source_turns": real_ids,
                "source_window": [first, last],
                "target_turn_id": spec["target"],
                "target_created_at": turns[spec["target"]]["created_at"],
                "relevant_index": target_index,
                "history_size": len(history),
                "question": spec["question"],
                "task": task,
                "expect": spec["expect"],
                "tags": spec["tags"],
            }
        )

    yaml = YAML()
    yaml.width = 8192
    yaml.allow_unicode = True
    yaml.default_flow_style = False
    with OUT_YAML.open("w", encoding="utf-8") as handle:
        yaml.dump({"version": 1, "cases": cases}, handle)
    OUT_PROVENANCE.write_text(
        json.dumps(provenance, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"cases={len(cases)} written={OUT_YAML} bytes={OUT_YAML.stat().st_size}")
    for item in provenance:
        print(
            f"{item['case']}: history={item['history_size']} target={item['target_turn_id']} "
            f"(index {item['relevant_index']}) {item['target_created_at']}"
        )


if __name__ == "__main__":
    main()
