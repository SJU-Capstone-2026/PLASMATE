"""Read the Markdown rulebook and render only the planner's instructions."""

from dataclasses import dataclass
from importlib.resources import files
import re

MARKDOWN_NAME = "plan_instructions.md"
HEADINGS = re.compile(r"^(#{1,2}) ([^\n]+)\n", re.MULTILINE)
RULE_ID = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")


@dataclass(frozen=True)
class Rule:
    section: str
    text: str
    start: int


class PlanRulebook:
    def __init__(self, markdown: str):
        self.markdown = markdown
        self.rules: dict[str, Rule] = {}
        headings = list(HEADINGS.finditer(markdown))
        if not headings or headings[0].start() != 0 or not markdown.endswith("\n"):
            raise ValueError("Invalid plan Markdown boundaries")
        section = None
        for index, heading in enumerate(headings):
            end = headings[index + 1].start() if index + 1 < len(headings) else len(markdown)
            body = markdown[heading.end():end]
            level, name = heading.groups()
            if level == "#":
                if body.strip() or index + 1 == len(headings) or headings[index + 1][1] != "##":
                    raise ValueError("Each plan section must contain rules")
                section = name
            else:
                if section is None or not RULE_ID.fullmatch(name) or name in self.rules or not body.strip():
                    raise ValueError(f"Invalid or duplicate plan rule ID: {name}")
                self.rules[name] = Rule(section, body.rstrip("\n"), heading.end())

    def render(self) -> str:
        return HEADINGS.sub(lambda m: "" if m[1] == "##" else m[0], self.markdown).removesuffix("\n")

    def replace(self, rule_id: str, text: str) -> "PlanRulebook":
        rule = self.rules[rule_id]
        end = rule.start + len(rule.text)
        return PlanRulebook(self.markdown[:rule.start] + text + self.markdown[end:])

    def editor_rules(self) -> dict:
        return {key: {"section": rule.section, "text": rule.text} for key, rule in self.rules.items()}


PLAN_RULEBOOK = PlanRulebook(files(__package__).joinpath(MARKDOWN_NAME).read_text(encoding="utf-8"))
