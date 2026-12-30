"""Load exactly the declared inputs. No workspace search or automatic model calls."""
from __future__ import annotations

import hashlib
from inspect import cleandoc
import json
import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints

Text = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
Mode = Literal['code_only','dual_structural','dual_semantic']


def omit_schema_docstring(schema: dict, model: type[BaseModel]) -> None:
    """Keep Python documentation out of schemas used by existing model caches."""
    if (docstring := model.__doc__) and schema.get('description') == cleandoc(docstring):
        schema.pop('description', None)


class Strict(BaseModel):
    """Base model that rejects extra fields, coercion, and nonfinite numbers."""
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False,
                              json_schema_extra=omit_schema_docstring)


class Seed(Strict):
    """Describe the reported defect and its expected and actual behavior."""
    bug_id: Text
    title: Text
    description: str = ''
    repro_steps: list[Text] | Text = Field(default_factory=list)
    input_data: JsonValue = None
    expected_behavior: JsonValue
    actual_behavior: JsonValue
    error_log: str = ''


class Project(BaseModel):
    """Configure the inputs, output directory, and options for analysis."""
    model_config = ConfigDict(extra='forbid', json_schema_extra=omit_schema_docstring)
    version: Literal[1] = 1
    project: str = Field(pattern=r'^[\w-]+$')
    source_root: Path
    runs: Path
    seed: Path
    graphs: dict[Mode,Path] = Field(default_factory=dict)
    repositories: dict[Annotated[str, Field(pattern=r'^[\w-][\w.-]*$')], Path] = Field(default_factory=dict)
    documents: dict[Literal['dual_structural','dual_semantic'],Path] = Field(default_factory=dict)
    mode: Mode = 'code_only'
    suffixes: tuple[Literal['.java','.py','.go','.js','.jsx','.ts','.tsx','.mjs','.cjs'],...] = ('.java','.py','.go')
    pairs: list[tuple[Text,Text]] = Field(default_factory=list)
    exclude_unreviewed: bool = True
    top_k: int = Field(default=12,ge=1,le=32)
    top_m: int = Field(default=20,ge=1,le=80)
    model: Text | None = None
    model_config_file: Path | None = None

    @classmethod
    def read(cls, file: Path, mode=None):
        """Load and validate project configuration from TOML.

        Args:
            file: Project configuration path and base for relative inputs.
            mode: Optional analysis mode overriding the file's setting.
        """
        file = file.resolve(strict=True)
        data = tomllib.loads(file.read_text(encoding='utf-8'))
        if mode:
            data['mode'] = mode
        p = cls.model_validate(data)
        if p.repositories and 'code_only' in p.graphs:
            raise ValueError('代码图只能选择 repositories 或 graphs.code_only 之一')
        if p.mode not in p.graphs and not (
                (p.mode == 'code_only' or p.mode in p.documents) and (p.repositories or 'code_only' in p.graphs)):
            raise ValueError(f'缺少图配置：{p.mode}')
        if p.graphs.keys() & p.documents.keys():
            raise ValueError('每个模式只能提供已合并图或独立文档图之一')
        for key in ('source_root','runs','seed','model_config_file'):
            value = getattr(p,key)
            if value is not None:
                setattr(p,key,(file.parent/value).resolve())
        p.graphs = {k:(file.parent/v).resolve() for k,v in p.graphs.items()}
        p.repositories = {k:(file.parent/v).resolve() for k,v in p.repositories.items()}
        p.documents = {k:(file.parent/v).resolve() for k,v in p.documents.items()}
        if not p.source_root.is_dir() or not p.suffixes:
            raise ValueError('源码根目录或扩展名配置无效')
        if p.runs.is_relative_to(p.source_root):
            raise ValueError('运行目录须独立于被测仓库')
        for path in [p.seed, *p.graphs.values(), *p.repositories.values()]:
            if path.suffix.lower() != '.json' or path.is_relative_to(p.runs):
                raise ValueError('种子与图必须是运行目录外的显式 JSON 输入')
        for path in p.documents.values():
            if path.suffix.lower() not in {'.json', '.md', '.markdown', '.txt'} or path.is_relative_to(p.runs):
                raise ValueError('文档须为运行目录外的 JSON、Markdown 或 TXT')
        return p

    @property
    def graph(self):
        """Return the configured graph path for the current mode."""
        return self.graphs['code_only' if self.mode in self.documents else self.mode]


def digest(path):
    """Return the SHA-256 digest of a file as hexadecimal text."""
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def read_json(path):
    """Read UTF-8 JSON from the given path."""
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, data):
    """Create a new UTF-8 file containing text or formatted JSON.

    Args:
        path: Destination that must not already exist.
        data: String to write verbatim or value to serialize as JSON.
    """
    with path.open('x',encoding='utf-8') as f:
        if isinstance(data,str):
            f.write(data)
        else:
            json.dump(data,f,ensure_ascii=False,indent=2,allow_nan=False)
            f.write('\n')


def snapshot(files):
    """Record a digest for each named input file."""
    return {label:digest(path) for label,path in sorted(files.items())}
