"""Which office tools a stage gets (AO-29). Every tool definition costs context in each turn and one more tool is one
more wrong call to make, so a stage is offered what it can use.

A stage of a flow may say `tools:` (in the pack's flow, or StageDef.tools):
- a group name (below) or a tool name: only what is listed is offered (the `stage` group is always kept: without it
  the AI cannot finish the stage);
- `-name` / `-group`: everything but these;
- `*`: every tool.
A stage that says nothing gets every tool but the ones HIDDEN names for its flow and id: tools with no use there."""

from __future__ import annotations

import json
from typing import Any

from .atlassian_tools import ATLASSIAN_TOOLS
from .code_tools import CODE_TOOLS
from .docrepo_tools import DOCS_TOOLS
from .infra_tools import INFRA_TOOLS
from .knowledge_tools import KNOWLEDGE_TOOLS
from .office_tools import OFFICE_TOOLS
from .proposal_tools import PROPOSE_TICKETS
from .self_tools import SELF_TOOLS
from .source_tools import SOURCE_TOOLS
from .stage_tools import STAGE_TOOLS
from .work_tools import WORK_TOOLS

GROUPS: dict[str, list[Any]] = {
    "office": OFFICE_TOOLS,
    "knowledge": KNOWLEDGE_TOOLS,
    "docs": DOCS_TOOLS,
    "work": WORK_TOOLS,
    "code": CODE_TOOLS,
    "sources": SOURCE_TOOLS,
    "propose": [PROPOSE_TICKETS],
    "stage": STAGE_TOOLS,
    "atlassian": ATLASSIAN_TOOLS,
    "infra": INFRA_TOOLS,
    "self": SELF_TOOLS,
}
ALWAYS = "stage"

_PR = ["pr_create", "pr_comments", "pr_reply", "pr_link"]
_AUTOMATION = ["automation_save", "automation_list", "automation_run", "automation_stop"]
_LIVE = ["redis_scan", "redis_get", "kafka_peek", "mq_queues", "mq_peek", "scenario_record", "scenario_load"]
_BEFORE_CODE = [*_PR, *_AUTOMATION, "ui_screenshot", "scenario_record", "review_reply", "test_related"]
# Building follows an approved plan: no shaping of the work (tickets, links, flow), no document templates, no trackers.
# A build that needs one of these goes back with stage_reopen (AO-48). review_reply stays: the build's review_clean asks for it.
_NOT_WHILE_BUILDING = [
    "stage_switch", "doc_check", "doc_template", "source_skip", "rule_propose", "run_events", "self_improve_skip",
    "ticket_create", "ticket_update", "ticket_links", "change_notify", "ask_user", "list_actors", "skill_save",
    "memory_update", "memory_forget", "source_connections", "source_get", "source_search", "jira_issue", "jira_comment",
    "jira_search", "wiki_page", "wiki_search", "docs_grep", "docs_read", "docs_search", "docs_tree",
]  # fmt: skip
# The flows that write code: no pull request before there is code; no new tickets or tracker searches while coding; no
# poking at live systems once the work is a pull request. Other flows (automation, research, doc) get every tool.
_CODE_FLOW = {
    "understand": [*_BEFORE_CODE, "plan_deviation"],
    "scope": _BEFORE_CODE,
    "plan": _BEFORE_CODE,
    "build": ["pr_create", "pr_comments", "pr_reply", "propose_tickets", *_AUTOMATION, *_NOT_WHILE_BUILDING],
    "pr": ["propose_tickets", *_LIVE, *_AUTOMATION],
    "close": [*_PR, "propose_tickets", "ui_screenshot", *_LIVE, *_AUTOMATION],
}
HIDDEN: dict[str, dict[str, list[str]]] = {"code": _CODE_FLOW, "quick": _CODE_FLOW}


def _names(entry: str) -> set[str]:
    return {t.name for t in GROUPS[entry]} if entry in GROUPS else {entry}


def for_stage(tools: list[Any], flow: str | None, stage_id: str | None, wanted: list[str] | None) -> list[Any]:
    """The tools of `tools` a stage is offered; see the module text for what `wanted` may say."""
    wanted = [w.strip() for w in (wanted or []) if w and w.strip()]
    if "*" in wanted:
        return list(tools)
    if not wanted:
        hidden = set(HIDDEN.get(flow or "", {}).get(stage_id or "", []))
        return [t for t in tools if t.name not in hidden]
    hidden: set[str] = set()
    keep: set[str] = set()
    for entry in wanted:
        if entry.startswith("-"):
            hidden |= _names(entry[1:])
        else:
            keep |= _names(entry)
    hidden -= _names(ALWAYS)  # a pack cannot take away what finishes the stage
    return [t for t in tools if (not keep or t.name in keep or t.name in _names(ALWAYS)) and t.name not in hidden]


def weight(tools: list[Any]) -> int:
    """About how many tokens the definitions of these tools take in a turn (characters / 4)."""
    return sum(len(t.name) + len(t.description) + len(json.dumps(t.input_schema, ensure_ascii=False)) for t in tools) // 4
