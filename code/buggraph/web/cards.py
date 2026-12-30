"""Read a bug from a local text box or the read-only card CLI."""
from __future__ import annotations

from html.parser import HTMLParser
import json
import os
import re
import subprocess
from urllib.parse import urlsplit

from ..config import Seed
from .ingest import InputError


MAX_INPUT_BYTES = 64 * 1024
MAX_DESCRIPTION_CHARS = 48 * 1024
MAX_TITLE_CHARS = 2000
MAX_ID_CHARS = 128
CLI_TIMEOUT = 8
CARD_BASE_URL = "https://cards.example.com"
CARD_CLI = "card-cli"
CARD_PATH = "/issues/"
_CARD_REF = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9_-]{0,63})-([1-9][0-9]{0,9})$"
)
_URL_LIKE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://|www\.)", re.I)


def _card_url_pattern() -> re.Pattern:
    base = urlsplit(os.environ.get("BUGGRAPH_CARD_BASE_URL", CARD_BASE_URL).rstrip("/"))
    host = re.escape(base.hostname or "")
    prefix = re.escape(base.path.rstrip("/"))
    return re.compile(
        rf"^https://{host}{prefix}/issues/"
        r"([A-Za-z0-9][A-Za-z0-9_-]{0,63})-([1-9][0-9]{0,9})"
        r"/?(?:\?[^\s#]*)?(?:#[^\s]*)?$"
    )

_LABELS = {
    "expected": re.compile(
        r"^(?:预期(?:结果|行为)?|期望(?:结果|行为)?|"
        r"expected(?:\s+(?:result|behavior))?)\s*[:：]?\s*(.*)$",
        re.I,
    ),
    "actual": re.compile(
        r"^(?:实际(?:结果|行为)?|actual(?:\s+(?:result|behavior))?)\s*[:：]?\s*(.*)$",
        re.I,
    ),
    "steps": re.compile(
        r"^(?:复现步骤|重现步骤|操作步骤|步骤|repro(?:duction)?\s+steps?)"
        r"\s*[:：]?\s*(.*)$",
        re.I,
    ),
}
_PROPERTY_NAMES = {
    "expected": {"预期", "预期结果", "预期行为", "期望", "期望结果", "expected", "expected result",
                 "expected behavior"},
    "actual": {"实际", "实际结果", "实际行为", "actual", "actual result", "actual behavior"},
    "steps": {"步骤", "复现步骤", "重现步骤", "操作步骤", "repro steps", "reproduction steps"},
}


class _HTMLText(HTMLParser):
    """Small HTML-to-text converter; scripts and styles are never card text."""

    _ignored = {"script", "style", "noscript", "template"}
    _break_before = {"br", "p", "div", "section", "article", "li", "tr",
                     "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self._ignored:
            self.ignored += 1
        elif tag in self._break_before:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self._ignored and self.ignored:
            self.ignored -= 1
        elif tag in self._break_before:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def _plain(value: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(value)
        parser.close()
        text = "".join(parser.parts)
    except (ValueError, AssertionError):
        text = value
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _field_sections(text: str) -> dict[str, str]:
    fields: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        line = line.strip()
        found = next(((name, pattern.match(line)) for name, pattern in _LABELS.items()
                      if pattern.match(line)), None)
        if found:
            current, match = found
            fields.setdefault(current, [])
            if match.group(1).strip():
                fields[current].append(match.group(1).strip())
        elif current and line:
            fields[current].append(line)
    return {name: "\n".join(values).strip() for name, values in fields.items() if values}


def _property_name(value: str) -> str:
    return " ".join(value.strip().lower().split())


def _property_fields(properties) -> dict[str, str]:
    if not isinstance(properties, list):
        raise InputError("卡片返回格式无效。")
    fields: dict[str, str] = {}
    for item in properties:
        if not isinstance(item, dict):
            raise InputError("卡片返回格式无效。")
        name, display = item.get("name"), item.get("value")
        if not isinstance(name, str) or not isinstance(display, str):
            raise InputError("卡片返回格式无效。")
        key = _property_name(name)
        for field, names in _PROPERTY_NAMES.items():
            if key in names:
                fields[field] = _plain(display)
                break
    return fields


def _steps(value: str) -> list[str]:
    values = []
    for line in value.splitlines():
        line = re.sub(r"^\s*(?:\d+\s*[.、)]|[-*])\s*", "", line).strip()
        if line:
            values.append(line)
    return values or ([value.strip()] if value.strip() else [])


def _safe_seed(data: dict) -> Seed:
    try:
        seed = Seed.model_validate(data)
    except (TypeError, ValueError):
        raise InputError("Bug 卡片格式不正确。") from None
    if (len(seed.bug_id) > MAX_ID_CHARS or len(seed.title) > MAX_TITLE_CHARS
            or len(seed.description) > MAX_DESCRIPTION_CHARS
            or len(seed.error_log) > MAX_DESCRIPTION_CHARS):
        raise InputError("Bug 内容过大，请缩短后重试。")
    if isinstance(seed.repro_steps, list) and sum(len(step) for step in seed.repro_steps) > MAX_DESCRIPTION_CHARS:
        raise InputError("Bug 内容过大，请缩短后重试。")
    if len(json.dumps(seed.model_dump(), ensure_ascii=False)) > MAX_INPUT_BYTES:
        raise InputError("Bug 内容过大，请缩短后重试。")
    return seed


def _seed_from_text(text: str, *, bug_id: str = "TEXT-1") -> Seed:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise InputError("请粘贴卡片链接、Bug JSON 或卡片正文。")
    title = re.sub(r"^标题\s*[:：]\s*", "", lines[0], flags=re.I).strip()
    if not title:
        raise InputError("卡片标题不能为空。")
    body = "\n".join(lines[1:]).strip()
    fields = _field_sections(body)
    return _safe_seed({
        "bug_id": bug_id,
        "title": title,
        "description": body,
        "repro_steps": _steps(fields["steps"]) if "steps" in fields else [],
        "expected_behavior": fields.get("expected"),
        "actual_behavior": fields.get("actual"),
        "error_log": "",
    })


def _seed_from_card(card: dict, space: str, sequence: int) -> Seed:
    if not isinstance(card, dict):
        raise InputError("卡片返回格式无效。")
    title = card.get("title")
    detail = card.get("detail")
    returned_space = card.get("space")
    returned_sequence = card.get("sequence")
    if (not isinstance(title, str) or not title.strip() or not isinstance(detail, str)
            or not isinstance(returned_space, str) or returned_space != space
            or type(returned_sequence) is not int or returned_sequence != sequence):
        raise InputError("卡片返回格式无效。")
    detail_text = _plain(detail)
    sections = _field_sections(detail_text)
    properties = _property_fields(card.get("properties"))
    expected = properties.get("expected") or sections.get("expected")
    actual = properties.get("actual") or sections.get("actual")
    steps_text = properties.get("steps") or sections.get("steps")
    return _safe_seed({
        "bug_id": f"{space}-{sequence}",
        "title": _plain(title),
        "description": detail_text,
        "repro_steps": _steps(steps_text) if steps_text else [],
        "expected_behavior": expected,
        "actual_behavior": actual,
        "error_log": "",
    })


def _read_remote(space: str, sequence: int) -> Seed:
    command = [
        os.environ.get("BUGGRAPH_CARD_CLI", CARD_CLI), "card", "get", "--space", space,
        "--sequence", str(sequence), "--brief",
    ]
    try:
        result = subprocess.run(
            command,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=CLI_TIMEOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise InputError("读取卡片超时，请稍后重试。") from None
    except OSError:
        raise InputError("无法使用本机卡片 CLI 读取卡片。") from None
    output = result.stdout if isinstance(result.stdout, str) else ""
    if len(output.encode("utf-8", "replace")) > 256 * 1024 or result.returncode != 0:
        raise InputError("卡片读取失败。")
    try:
        payload = json.loads(output)
    except (TypeError, json.JSONDecodeError):
        raise InputError("卡片返回的 JSON 无效。") from None
    if (not isinstance(payload, dict) or type(payload.get("code")) is not int
            or payload.get("code") != 200 or not isinstance(payload.get("cards"), list)
            or len(payload["cards"]) != 1):
        raise InputError("卡片返回格式无效。")
    return _seed_from_card(payload["cards"][0], space, sequence)


def _card_reference(value: str) -> tuple[str, int] | None:
    match = _card_url_pattern().fullmatch(value) or _CARD_REF.fullmatch(value)
    if not match:
        return None
    return match.group(1), int(match.group(2))


def read_card(value: str) -> Seed:
    """Parse a BugSeed JSON/text card or fetch one read-only card."""
    if not isinstance(value, str):
        raise InputError("卡片内容必须是文本。")
    if not value.strip() or len(value.encode("utf-8", "replace")) > MAX_INPUT_BYTES:
        raise InputError("卡片内容不能为空或过大。")
    text = value.strip()
    reference = _card_reference(text)
    if reference:
        return _read_remote(*reference)
    if _URL_LIKE.match(text):
        raise InputError("请粘贴卡片详情页链接，例如 "
                         "https://cards.example.com/issues/demo-space-123，"
                         "或直接输入卡片编号 demo-space-123。")
    if text[:1] in "[{":
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            raise InputError("Bug JSON 格式无效。") from None
        if not isinstance(raw, dict):
            raise InputError("Bug JSON 必须是对象。")
        return _safe_seed(raw)
    return _seed_from_text(_plain(text))
