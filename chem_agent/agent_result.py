"""Контейнер результата прогноза.

Изначально ``class Result`` жил в ``agent.py``; вынесен в отдельный модуль,
чтобы слой сериализации (json/html/markdown) был независим от оркестратора.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass
class Result:
    data: dict

    def __getitem__(self, k):
        return self.data[k]

    def get(self, k, default=None):
        return self.data.get(k, default)

    def to_json(self) -> str:
        from .report.json_report import dumps
        return dumps(self.data)

    def save_json(self, path) -> Path:
        from .report.json_report import save
        return save(self.data, Path(path))

    def save_html(self, path, theme: str | None = None, language: str = "ru") -> Path:
        from .report.html import HTMLReport
        return HTMLReport(result=self.data, theme=theme or self.data["options"].get("theme", "light"),
                          language=language).save(Path(path))

    def save_markdown(self, path) -> Path:
        from .report.markdown import save
        return save(self.data, Path(path))

    def save_all(self, output_dir=None, formats=None) -> dict[str, Path]:
        from .report import save_all
        return save_all(self, output_dir, formats)
