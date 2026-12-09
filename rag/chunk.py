"""按带稳定标记的二级标题切分版本化 Markdown 规范。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Mapping

_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_SECTION = re.compile(r"[ ]{0,3}##[ \t]+(.+?)[ \t]+\{#([A-Za-z0-9][A-Za-z0-9_-]*)\}[ \t]*")
_LEVEL_TWO = re.compile(r"^[ ]{0,3}##(?:[ \t]|$)")
_FENCE = re.compile(r"^[ ]{0,3}(\x60{3,}|~{3,})(.*)")


@dataclass(frozen=True, slots=True)
class Chunk:
    chunk_id: str
    doc_id: str
    version: str
    section_id: str
    heading: str
    text: str
    start_line: int
    end_line: int
    content_sha: str


def _sections(path: Path, lines: list[str]) -> list[tuple[int, str, str]]:
    sections = []
    seen = set()
    open_fence = ""
    for line_no, line in enumerate(lines, 1):
        fence = _FENCE.match(line)
        if open_fence:
            if fence:
                marker, tail = fence.groups()
                if marker.startswith(open_fence) and not tail.strip():
                    open_fence = ""
            continue
        if fence:
            open_fence = fence.group(1)
            continue
        if not _LEVEL_TWO.match(line):
            continue
        section = _SECTION.fullmatch(line)
        if section is None:
            raise ValueError(f"{path}:{line_no} 的二级标题缺少有效的 {{#section-id}}")
        heading, section_id = section.groups()
        heading = heading.strip()
        if not heading:
            raise ValueError(f"{path}:{line_no} 的二级标题为空")
        if section_id in seen:
            raise ValueError(f"{path}:{line_no} 的段落 ID 重复 {section_id!r}")
        seen.add(section_id)
        sections.append((line_no, heading, section_id))
    if not sections:
        raise ValueError(f"{path} 缺少可切分的带 ID 二级标题")
    return sections


def _load_document(path: Path, doc_id: str, version: str) -> list[Chunk]:
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    sections = _sections(path, lines)
    chunks = []
    for index, (start, heading, section_id) in enumerate(sections):
        end = sections[index + 1][0] - 1 if index + 1 < len(sections) else len(lines)
        while end > start and not lines[end - 1].strip():
            end -= 1
        if end == start:
            raise ValueError(f"{path}:{start} 的段落 {section_id!r} 正文为空")
        # 指纹与实际投递正文一一对应，包括原始标题和段内空行。
        text = "\n".join(lines[start - 1:end])
        chunks.append(Chunk(
            chunk_id=f"{doc_id}@{version}#{section_id}",
            doc_id=doc_id,
            version=version,
            section_id=section_id,
            heading=heading,
            text=text,
            start_line=start,
            end_line=end,
            content_sha=f"sha256:v1:{sha256(text.encode('utf-8')).hexdigest()}",
        ))
    return chunks


def load_chunks(
    root: Path, *, versions: Mapping[str, str] | None = None
) -> tuple[Chunk, ...]:
    """读取指定的文档版本。省略版本映射时读取目录中的全部版本。"""
    root = Path(root)
    if versions is None:
        documents = [(path.parent.name, path.stem) for path in root.glob("*/*.md")]
    else:
        documents = list(versions.items())
    if not documents:
        raise ValueError(f"{root} 没有选中的规范文档")

    for doc_id, version in documents:
        if not all(isinstance(value, str) and _COMPONENT.fullmatch(value) for value in (doc_id, version)):
            raise ValueError(f"{root} 的文档 ID 或版本无效 {doc_id!r} / {version!r}")

    chunks = []
    for doc_id, version in sorted(documents):
        path = root / doc_id / f"{version}.md"
        if not path.is_file():
            raise ValueError(f"找不到选定的规范文档 {path}")
        chunks.extend(_load_document(path, doc_id, version))
    return tuple(chunks)

