"""
実行履歴モジュール
差分チェックの実行結果をローカルJSONファイルに保存・読み込みします。
"""

import json
import uuid
from datetime import datetime
from pathlib import Path

_HISTORY_DIR = Path(__file__).resolve().parent.parent / ".history"
_HISTORY_FILE = _HISTORY_DIR / "history.json"
_MAX_ENTRIES = 50


def load_history() -> list[dict]:
    """保存済みの実行履歴を古い順のリストで返す"""
    if not _HISTORY_FILE.exists():
        return []
    try:
        with open(_HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return []


def save_history_entry(
    design_doc_name: str,
    source_label: str,
    file_count: int,
    results: list[dict],
) -> None:
    """差分チェック結果を1件、履歴ファイルに追記する（最新 _MAX_ENTRIES 件まで保持）"""
    history = load_history()

    summary = {
        "total": len(results),
        "high": sum(1 for r in results if r.get("severity") == "High"),
        "medium": sum(1 for r in results if r.get("severity") == "Medium"),
        "low": sum(1 for r in results if r.get("severity") == "Low"),
        "ok": sum(1 for r in results if r.get("status") == "一致"),
    }

    entry = {
        "id": uuid.uuid4().hex[:8],
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "design_doc_name": design_doc_name,
        "source_label": source_label,
        "file_count": file_count,
        "results": results,
        "summary": summary,
    }

    history.append(entry)
    history = history[-_MAX_ENTRIES:]

    _HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    with open(_HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
