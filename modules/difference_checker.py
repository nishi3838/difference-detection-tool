"""
差分チェックモジュール
Anthropic Claude API を呼び出し、
設計書とソースコードを比較して差分をJSON形式で返します。
仕様項目の抽出・差分分析はいずれも内容を最大4チャンクに分割し、
並列スレッドでLLM呼び出しを行うことで処理速度を向上させています。
"""

import concurrent.futures
import json
import math
import queue
import re
from typing import Callable, Generator

DEFAULT_MODEL = "claude-sonnet-4-6"

AVAILABLE_MODELS = [
    "claude-sonnet-4-6",
    "claude-haiku-4-5-20251001",
    "claude-opus-4-8",
]

# 設計書項目のカテゴリ（結果画面・CSVでの表示順もこの順序に従う）
CATEGORY_ORDER = ["画面項目", "イベント仕様", "その他"]

# 並列分割の最大数
MAX_CHUNKS = 4

# 設計書をこの文字数以下なら分割せず単一呼び出しにする
_EXTRACT_CHUNK_THRESHOLD = 12_000

_SYSTEM_PROMPT = """あなたはシステム設計書とソースコードを比較する専門家です。
設計書の仕様とソースコードの実装を詳細に比較し、差異を検出することが役割です。
必ず日本語で回答してください。必ず指定されたJSON形式のみで回答してください。説明文やマークダウンは不要です。"""

_ITEM_BASED_COMPARISON_PROMPT = """以下の設計書から抽出した仕様項目リストについて、ソースコードを確認し、各項目の実装状況を調べてください。

## 確認ルール
各設計書の項目ごとに以下を判断してください：
1. **Code側の状態**: ソースコードに該当する実装があるか → 「あり」または「なし」
2. **差分の内容**:
   - 「あり」の場合：設計書の仕様通りに実装されているか（例: OK / バリデーション不足 / ラベル名が異なるなど）
   - 「なし」の場合：「Codeに未実装」と記載

## 設計書の仕様項目
{extracted_items}

## ソースコードの内容
{source_code}

## 回答形式
以下のJSON形式のみで回答してください。JSON以外のテキストは一切不要です。

{{
  "items": [
    {{
      "item_name": "設計書の項目名",
      "code_status": "あり",
      "difference": "差分の詳細説明（例：OK。ただしラベルが「お名前」になっている）",
      "status": "要確認",
      "severity": "Medium"
    }}
  ]
}}

status の値:
- "一致"   : 設計書とソースコードが完全に一致している
- "問題あり": 未実装、またはバリデーション・ロジックに明確な差異がある
- "要確認" : 実装はあるが細かい差異がある、または詳細確認が必要な場合

severity の値（重要度）:
- "High"   : ユーザーが入力・送信・完了できない、または設計書の必須情報が欠落するもの
             （例：必須フィールドが丸ごと欠如、送信ボタンが動作しない、完了画面へ遷移しない、登録・申込が成立しない）
- "Medium" : 仕様には関係するが業務停止まではしない品質・堅牢性の問題
             （例：生年月日の当日判定のズレ、max属性の欠如、フロントのみ制御でバックエンド検証なし）
- "Low"    : 設計書との差分というより実装細部・コード品質の改善寄りの指摘
             （例：比較条件の微細な差異、型変換の違い、HTML属性の指定不足等）
- "N/A"    : 差分なし（status が「一致」の場合は必ず N/A にすること）

設計書の仕様項目を1件も省略せず、すべて列挙してください。"""


_ID_BASED_COMPARISON_PROMPT = """以下の設計書の仕様項目リスト（連番付き）について、ソースコードを確認し、各項目の実装状況を調べてください。

## 確認ルール
各項目について以下を判断してください：
1. **Code側の状態**: ソースコードに該当する実装があるか → 「あり」または「なし」
2. **差分の内容**:
   - 「あり」の場合：設計書の仕様通りに実装されているか（例: OK / バリデーション不足 / ラベル名が異なるなど）
   - 「なし」の場合：「Codeに未実装」と記載

## 設計書の仕様項目（連番）
{extracted_items}

## ソースコードの内容
{source_code}

## 回答形式
以下のJSON形式のみで回答してください。JSON以外のテキストは一切不要です。
"id" には対象項目の連番を必ずそのまま記載してください（項目名は記載不要です）。

{{
  "items": [
    {{
      "id": 0,
      "code_status": "あり",
      "difference": "差分の詳細説明（例：OK。ただしラベルが「お名前」になっている）",
      "status": "要確認",
      "severity": "Medium"
    }}
  ]
}}

status の値:
- "一致"   : 設計書とソースコードが完全に一致している
- "問題あり": 未実装、またはバリデーション・ロジックに明確な差異がある
- "要確認" : 実装はあるが細かい差異がある、または詳細確認が必要な場合

severity の値（重要度）:
- "High"   : ユーザーが入力・送信・完了できない、または設計書の必須情報が欠落するもの
- "Medium" : 仕様には関係するが業務停止まではしない品質・堅牢性の問題
- "Low"    : 設計書との差分というより実装細部・コード品質の改善寄りの指摘
- "N/A"    : 差分なし（status が「一致」の場合は必ず N/A にすること）

連番に対応する項目を1件も省略せず、すべて列挙してください。"""


_EXTRACT_ITEMS_SYSTEM_PROMPT = """あなたは設計書から仕様項目を抽出する専門家です。
設計書に記載された仕様・ルール・要件を漏れなく抽出し、JSON形式のみで返してください。
必ず日本語で回答してください。"""

_EXTRACT_ITEMS_PROMPT = """以下の設計書から、実装すべき仕様項目をすべて抽出してください。

## 設計書の内容
{design_doc}

## 回答形式
以下のJSON形式のみで回答してください。JSON以外のテキストは不要です。

{{
  "items": [
    {{
      "item_name": "項目名（例：氏名バリデーション）",
      "description": "仕様の詳細（例：必須項目、最大50文字、全角文字のみ）",
      "category": "画面項目"
    }}
  ]
}}

category の値（必ず以下のいずれか1つ）:
- "画面項目"  : 画面上の入力・選択・表示項目（フィールド、ラベル、テーブル表示など）
- "イベント仕様": ボタン押下時の処理、画面遷移、API・バックエンドの処理ロジック、業務ルール、エラーハンドリングなど
- "その他"    : 上記に当てはまらない仕様項目

入力バリデーション、業務ルール、計算ロジック、エラーハンドリング等、
設計書に記載されたすべての仕様項目を網羅的に抽出してください。"""


def extract_items_from_doc(
    design_doc_content: str,
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
) -> Generator[dict, None, None]:
    """
    設計書から仕様項目をLLMで抽出する。
    設計書が長い場合は最大4チャンクに分割し、並列にLLM呼び出しを行う。

    Yields:
        {"type": "progress", "chunk_index": int, "content": str}  ストリーミング中の部分テキスト
        {"type": "chunk_done", "chunk_index": int, "ok": bool}     各チャンクの完了通知
        {"type": "result",   "data": list, "warnings": list[str]} 抽出された項目リスト（warningsは失敗時のみ）
        {"type": "error",    "message": str}  全チャンク失敗時のメッセージ
    """
    try:
        import anthropic  # noqa: F401
    except ImportError:
        yield {
            "type": "error",
            "message": "anthropic パッケージがインストールされていません。pip install anthropic を実行してください。",
        }
        return

    if not api_key:
        yield {
            "type": "error",
            "message": "Anthropic API キーが設定されていません。サイドバーで API キーを入力してください。",
        }
        return

    capped_content = design_doc_content[:50_000]
    chunks = _split_text_into_chunks(capped_content, MAX_CHUNKS)

    worker_fns = [
        (lambda c=chunk: _extract_items_single_call(c, model, api_key))
        for chunk in chunks
    ]

    chunk_results: dict[int, list[dict]] = {}
    chunk_errors: dict[int, str] = {}

    for event in _run_parallel_generators(worker_fns):
        if event["type"] == "progress":
            yield {"type": "progress", "chunk_index": event["chunk_index"], "content": event["content"]}
        elif event["type"] == "chunk_result":
            chunk_results[event["chunk_index"]] = event["data"]
        elif event["type"] == "chunk_error":
            chunk_errors[event["chunk_index"]] = event["message"]
        elif event["type"] == "chunk_done":
            yield {"type": "chunk_done", "chunk_index": event["chunk_index"], "ok": event["ok"]}

    if not chunk_results:
        message = "; ".join(chunk_errors.values()) or "仕様項目の抽出に失敗しました。"
        yield {"type": "error", "message": message}
        return

    merged = _merge_extracted_chunks(chunk_results)
    result_event: dict = {"type": "result", "data": merged}
    if chunk_errors:
        result_event["warnings"] = [
            f"チャンク{idx + 1}の抽出に失敗しました: {msg}" for idx, msg in sorted(chunk_errors.items())
        ]
    yield result_event


def _extract_items_single_call(
    doc_chunk: str,
    model: str,
    api_key: str,
) -> Generator[dict, None, None]:
    """設計書1チャンクに対する単発の仕様項目抽出呼び出し"""
    import anthropic

    prompt = _EXTRACT_ITEMS_PROMPT.format(design_doc=doc_chunk)
    full_response = ""

    try:
        client = anthropic.Anthropic(api_key=api_key)

        with client.messages.stream(
            model=model,
            max_tokens=8192,
            system=_EXTRACT_ITEMS_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            for text in stream.text_stream:
                full_response += text
                yield {"type": "progress", "content": text}

        items = _parse_extracted_items_json(full_response)
        if items is None:
            yield {"type": "error", "message": "抽出結果のJSON解析に失敗しました。モデルの出力を確認してください。"}
        else:
            yield {"type": "result", "data": items}

    except Exception as e:
        yield {"type": "error", "message": _friendly_error_message(e)}


def _parse_extracted_items_json(text: str) -> list[dict] | None:
    """
    抽出項目JSONをパースする。抽出・パースに失敗した場合は None を返す（0件抽出と区別する）。
    出力が max_tokens 到達などで途中で切れている場合は、完全に閉じている項目だけを救出する。
    """
    raw_items = None
    json_str = _extract_json_object(text)
    if json_str:
        try:
            raw_items = json.loads(json_str).get("items", [])
        except json.JSONDecodeError:
            raw_items = None

    if raw_items is None:
        raw_items = _salvage_array_objects(text, "items")
        if raw_items is None:
            return None

    return [
        {
            "item_name": str(item.get("item_name", "不明")),
            "description": str(item.get("description", "")),
            "category": _normalize_category(str(item.get("category", "その他"))),
        }
        for item in raw_items
    ]


def check_differences(
    design_doc_content: str,
    source_code_content: str,
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
    extracted_items: list[dict] | None = None,
) -> Generator[dict, None, None]:
    """
    Claude API で設計書とソースコードの差分をチェックする。
    抽出済み仕様項目が4件以上ある場合は最大4グループに分割し、
    各グループにソースコード全文を渡して並列にLLM呼び出しを行う。

    Yields:
        {"type": "progress", "chunk_index": int, "content": str}  ストリーミング中の部分テキスト
        {"type": "chunk_done", "chunk_index": int, "ok": bool}     各チャンクの完了通知
        {"type": "result",   "data": list, "warnings": list[str]} 解析完了後の比較結果リスト
        {"type": "error",    "message": str}  全チャンク失敗時のメッセージ
    """
    try:
        import anthropic  # noqa: F401
    except ImportError:
        yield {
            "type": "error",
            "message": "anthropic パッケージがインストールされていません。\npip install anthropic を実行してください。",
        }
        return

    if not api_key:
        yield {
            "type": "error",
            "message": "Anthropic API キーが設定されていません。サイドバーで API キーを入力してください。",
        }
        return

    capped_source = source_code_content[:100_000]

    if not extracted_items:
        # レガシーパス: 項目リストがない場合は設計書全文をそのまま渡す単発呼び出し
        items_text = design_doc_content[:50_000]
        for event in _check_raw_text_single_call(items_text, capped_source, model, api_key):
            if event["type"] == "progress":
                yield {"type": "progress", "chunk_index": 0, "content": event["content"]}
            elif event["type"] == "result":
                yield {"type": "result", "data": event["data"]}
            elif event["type"] == "error":
                yield {"type": "error", "message": event["message"]}
        return

    item_groups = _split_items_into_groups(extracted_items, MAX_CHUNKS)

    worker_fns = [
        (lambda g=group: _check_group_single_call(g, capped_source, model, api_key))
        for group in item_groups
    ]

    chunk_results: dict[int, list[dict]] = {}
    chunk_errors: dict[int, str] = {}

    for event in _run_parallel_generators(worker_fns):
        if event["type"] == "progress":
            yield {"type": "progress", "chunk_index": event["chunk_index"], "content": event["content"]}
        elif event["type"] == "chunk_result":
            chunk_results[event["chunk_index"]] = event["data"]
        elif event["type"] == "chunk_error":
            chunk_errors[event["chunk_index"]] = event["message"]
        elif event["type"] == "chunk_done":
            yield {"type": "chunk_done", "chunk_index": event["chunk_index"], "ok": event["ok"]}

    if not chunk_results:
        message = "; ".join(chunk_errors.values()) or "差分チェック結果を取得できませんでした。"
        yield {"type": "error", "message": message}
        return

    merged = _merge_check_chunks(chunk_results, item_groups, chunk_errors)
    result_event: dict = {"type": "result", "data": merged}
    if chunk_errors:
        result_event["warnings"] = [
            f"チャンク{idx + 1}の差分チェックに失敗しました: {msg}" for idx, msg in sorted(chunk_errors.items())
        ]
    yield result_event


def _check_raw_text_single_call(
    items_text: str,
    source_code: str,
    model: str,
    api_key: str,
) -> Generator[dict, None, None]:
    """
    レガシーパス用の単発差分チェック呼び出し。
    抽出済み項目リストがない場合に設計書全文をそのまま渡す（item_nameはLLMが自由に命名する）。
    """
    import anthropic

    prompt = _ITEM_BASED_COMPARISON_PROMPT.format(
        extracted_items=items_text,
        source_code=source_code,
    )
    full_response = ""

    try:
        client = anthropic.Anthropic(api_key=api_key)

        with client.messages.stream(
            model=model,
            max_tokens=8192,
            system=_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            for text in stream.text_stream:
                full_response += text
                yield {"type": "progress", "content": text}

        result = _extract_and_parse_json(full_response)
        if len(result) == 1 and result[0]["item_name"] == "チェックエラー":
            yield {"type": "error", "message": result[0]["difference"]}
        else:
            result = [_attach_category(item, {}) for item in result]
            yield {"type": "result", "data": result}

    except Exception as e:
        yield {"type": "error", "message": _friendly_error_message(e)}


def _check_group_single_call(
    group: list[dict],
    source_code: str,
    model: str,
    api_key: str,
) -> Generator[dict, None, None]:
    """
    項目グループ1つに対する単発の差分チェック呼び出し。
    各項目に連番(id)を振ってLLMに渡し、結果は id で元の項目に突き戻すことで、
    LLMが item_name を多少書き換えてもデータが失われないようにする。
    戻り値の result は常に group と同じ順序・同じ件数になるよう補完される。
    """
    import anthropic

    items_text = "\n".join(
        f"{i}. {item['item_name']}: {item.get('description', '')}" for i, item in enumerate(group)
    )
    prompt = _ID_BASED_COMPARISON_PROMPT.format(
        extracted_items=items_text,
        source_code=source_code,
    )
    full_response = ""

    try:
        client = anthropic.Anthropic(api_key=api_key)

        with client.messages.stream(
            model=model,
            max_tokens=8192,
            system=_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            for text in stream.text_stream:
                full_response += text
                yield {"type": "progress", "content": text}

        parsed_items = _extract_and_parse_id_based_json(full_response)
        if parsed_items is None:
            yield {"type": "error", "message": "JSONの解析に失敗しました。モデルの出力を確認してください。"}
            return

        result = _reconcile_group_results(group, parsed_items)
        yield {"type": "result", "data": result}

    except Exception as e:
        yield {"type": "error", "message": _friendly_error_message(e)}


def get_available_models() -> list[str]:
    """利用可能な Claude モデル一覧を返す。"""
    return AVAILABLE_MODELS


def count_extract_chunks(design_doc_content: str) -> int:
    """extract_items_from_doc が実際に使用する並列チャンク数を返す（UI表示用）"""
    capped_content = design_doc_content[:50_000]
    return len(_split_text_into_chunks(capped_content, MAX_CHUNKS))


def count_check_chunks(extracted_items: list[dict] | None) -> int:
    """check_differences が実際に使用する並列チャンク数を返す（UI表示用）"""
    if not extracted_items:
        return 1
    return len(_split_items_into_groups(extracted_items, MAX_CHUNKS))


# ---- 並列処理ヘルパー ---------------------------------------------------


def _run_parallel_generators(
    worker_fns: list[Callable[[], Generator[dict, None, None]]],
) -> Generator[dict, None, None]:
    """
    複数のジェネレータ関数を並列スレッドで実行し、
    各イベントに chunk_index を付与して1本の合成ジェネレータとして yield する。
    Claude呼び出しはネットワークI/Oが大半でGILが解放されるため、
    スレッドベースの並列実行で十分な速度向上が得られる。

    Yields:
        {"type": "progress",     "chunk_index": int, "content": str}
        {"type": "chunk_result", "chunk_index": int, "data": list}
        {"type": "chunk_error",  "chunk_index": int, "message": str}
        {"type": "chunk_done",   "chunk_index": int, "ok": bool}
    """
    n = len(worker_fns)
    event_q: "queue.Queue" = queue.Queue()
    _SENTINEL = object()

    def _drain_one(idx: int, fn: Callable[[], Generator[dict, None, None]]) -> None:
        try:
            for ev in fn():
                if ev["type"] == "progress":
                    event_q.put({"type": "progress", "chunk_index": idx, "content": ev["content"]})
                elif ev["type"] == "result":
                    event_q.put({"type": "chunk_result", "chunk_index": idx, "data": ev["data"]})
                    event_q.put({"type": "chunk_done", "chunk_index": idx, "ok": True})
                elif ev["type"] == "error":
                    event_q.put({"type": "chunk_error", "chunk_index": idx, "message": ev["message"]})
                    event_q.put({"type": "chunk_done", "chunk_index": idx, "ok": False})
        except Exception as e:
            event_q.put({"type": "chunk_error", "chunk_index": idx, "message": _friendly_error_message(e)})
            event_q.put({"type": "chunk_done", "chunk_index": idx, "ok": False})
        finally:
            event_q.put(_SENTINEL)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(n, 1)) as executor:
        for idx, fn in enumerate(worker_fns):
            executor.submit(_drain_one, idx, fn)

        finished = 0
        while finished < n:
            event = event_q.get()
            if event is _SENTINEL:
                finished += 1
                continue
            yield event


def _friendly_error_message(e: Exception) -> str:
    """例外メッセージをユーザー向けの分かりやすい文言に変換する"""
    error_str = str(e)
    if "authentication" in error_str.lower() or "api_key" in error_str.lower() or "401" in error_str:
        return "API キーが無効です。正しい Anthropic API キーを入力してください。"
    return f"エラーが発生しました: {error_str}"


# ---- チャンク分割ヘルパー ------------------------------------------------


def _snap_to_newline(text: str, idx: int, lookback: int = 500) -> int:
    """
    指定位置 idx から遡って直近の改行位置にスナップする。
    テーブルや文を不自然に分断しないための調整。見つからない場合は idx をそのまま返す。
    """
    window_start = max(0, idx - lookback)
    window = text[window_start:idx]
    pos = window.rfind("\n\n")
    if pos != -1:
        return window_start + pos + 2
    pos = window.rfind("\n")
    if pos != -1:
        return window_start + pos + 1
    return idx


def _split_text_into_chunks(text: str, max_chunks: int) -> list[str]:
    """
    テキストを最大 max_chunks 個のチャンクに分割する。
    しきい値以下の短いテキストは分割せず1チャンクのまま返す（並列化のオーバーヘッドを避ける）。
    """
    if len(text) <= _EXTRACT_CHUNK_THRESHOLD:
        return [text]

    n = min(max_chunks, math.ceil(len(text) / _EXTRACT_CHUNK_THRESHOLD))
    n = max(n, 1)

    chunk_size = math.ceil(len(text) / n)
    chunks = []
    start = 0
    for i in range(n):
        if start >= len(text):
            break
        if i == n - 1:
            # 最終チャンクは残り全文を含める（スナップによる取りこぼしを防ぐ）
            end = len(text)
        else:
            end = min(start + chunk_size, len(text))
            if end < len(text):
                end = _snap_to_newline(text, end)
                if end <= start:
                    end = min(start + chunk_size, len(text))
        chunks.append(text[start:end])
        start = end

    return [c for c in chunks if c.strip()] or [text]


def _split_items_into_groups(items: list[dict], max_groups: int) -> list[list[dict]]:
    """項目リストを最大 max_groups 個のグループに均等分割する（サイズ差は最大1）"""
    n = min(max_groups, len(items))
    if n <= 1:
        return [items]

    base, remainder = divmod(len(items), n)
    groups = []
    start = 0
    for i in range(n):
        size = base + (1 if i < remainder else 0)
        groups.append(items[start : start + size])
        start += size
    return groups


# ---- マージ・カテゴリヘルパー --------------------------------------------


def _merge_extracted_chunks(chunk_results: dict[int, list[dict]]) -> list[dict]:
    """チャンクごとの抽出結果をチャンク順に結合し、項目名の重複を排除する"""
    merged: list[dict] = []
    seen: set[str] = set()
    for idx in sorted(chunk_results):
        for item in chunk_results[idx]:
            key = re.sub(r"\s+", "", item["item_name"]).strip().lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return merged


def _merge_check_chunks(
    chunk_results: dict[int, list[dict]],
    item_groups: list[list[dict]],
    chunk_errors: dict[int, str],
) -> list[dict]:
    """
    チャンクごとの差分チェック結果を、元の extracted_items の順序で連結する。
    各チャンクの結果は _check_group_single_call により group と同じ順序・件数が保証されている。
    チャンク全体が失敗した場合は、そのグループの全項目にフォールバック行を生成する。
    """
    merged: list[dict] = []
    for idx, group in enumerate(item_groups):
        if idx in chunk_results:
            merged.extend(chunk_results[idx])
        else:
            error_message = chunk_errors.get(idx, "不明なエラー")
            merged.extend(
                _fallback_check_item(
                    item, f"このチェックはエラーのため未完了です（{error_message}）。再実行してください。"
                )
                for item in group
            )
    return merged


def _reconcile_group_results(group: list[dict], parsed_items: list[dict]) -> list[dict]:
    """
    LLMが返した id 付きの結果を、元の項目グループの順序・件数に正確に突き戻す。
    id が欠落・重複・範囲外の場合や、その項目自体が応答に含まれない場合は、
    取得できなかったことを示すフォールバック行で補う（項目を黙って失わない）。
    """
    by_id: dict[int, dict] = {}
    for parsed in parsed_items:
        try:
            idx = int(parsed.get("id"))
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(group) and idx not in by_id:
            by_id[idx] = parsed

    result = []
    for i, original in enumerate(group):
        parsed = by_id.get(i)
        if parsed is not None:
            result.append(_normalize_check_item(parsed, original))
        else:
            result.append(
                _fallback_check_item(original, "モデルの応答からこの項目の結果を取得できませんでした。再実行してください。")
            )
    return result


def _normalize_check_item(parsed: dict, original: dict) -> dict:
    """id で突き戻したLLM出力を正規化し、項目名・カテゴリは元の抽出結果の値で確定させる"""
    status = _normalize_status(str(parsed.get("status", "要確認")))
    return {
        "item_name": original["item_name"],
        "code_status": str(parsed.get("code_status", "不明")),
        "difference": str(parsed.get("difference", "")),
        "status": status,
        "severity": _normalize_severity(str(parsed.get("severity", "N/A")), status),
        "category": original.get("category", "その他"),
    }


def _fallback_check_item(original: dict, message: str) -> dict:
    """この項目の結果が取得できなかった場合のフォールバック行を生成する"""
    return {
        "item_name": original["item_name"],
        "code_status": "不明",
        "difference": message,
        "status": "要確認",
        "severity": "Medium",
        "category": original.get("category", "その他"),
    }


def _normalize_category(category: str) -> str:
    """カテゴリ文字列を画面項目／イベント仕様／その他のいずれかに正規化する"""
    category = category.strip()
    if category in CATEGORY_ORDER:
        return category

    low = category.lower()
    if any(k in category for k in ("画面", "表示", "入力", "選択")) or "screen" in low or "ui" in low:
        return "画面項目"
    if any(k in category for k in ("イベント", "処理", "ロジック", "api", "ボタン")) or "event" in low or "logic" in low:
        return "イベント仕様"
    return "その他"


def _attach_category(item: dict, category_lookup: dict[str, str]) -> dict:
    """正規化済み比較結果に、抽出時に決定したカテゴリを付与する（LLMには再質問しない）"""
    item["category"] = category_lookup.get(item["item_name"], "その他")
    return item


# ---- JSON 抽出・正規化ヘルパー ----------------------------------------


def _find_matching_brace(text: str, start: int) -> int | None:
    """
    text[start] が '{' であることを前提に、対応する閉じ括弧の位置を返す。
    文字列リテラル内の波括弧（例：正規表現 ^\\d{3}-\\d{4}$ を含む説明文）は
    カウント対象から除外し、誤った位置で閉じないようにする。
    閉じ括弧が見つからない場合（出力が途中で切れている場合）は None を返す。
    """
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
    return None


def _extract_json_object(text: str) -> str | None:
    """
    テキストから最初の完全なJSONオブジェクトを抽出する。
    コードブロック（```json ... ```）がある場合はその中を優先して探す。
    波括弧カウントで正確に開始・終了位置を特定するため、
    前後の余分なテキストや入れ子の括弧にも対応できる。
    """
    code_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    search_text = code_match.group(1).strip() if code_match else text

    start = search_text.find("{")
    if start == -1:
        return None

    end = _find_matching_brace(search_text, start)
    if end is None:
        return None
    return search_text[start : end + 1]


def _salvage_array_objects(text: str, array_key: str) -> list[dict] | None:
    """
    `"<array_key>": [ ... ]` 配列の要素を、JSON全体が途中で切れていても
    完全に閉じているものだけ可能な限り個別に救出する（max_tokens到達による
    出力途切れへの対策）。1件も救出できない場合は None を返す。
    """
    match = re.search(rf'"{re.escape(array_key)}"\s*:\s*\[', text)
    if not match:
        return None

    objects = []
    i = match.end()
    n = len(text)
    while i < n:
        while i < n and text[i] not in "{]":
            i += 1
        if i >= n or text[i] == "]":
            break
        end = _find_matching_brace(text, i)
        if end is None:
            break
        try:
            objects.append(json.loads(text[i : end + 1]))
        except json.JSONDecodeError:
            pass
        i = end + 1

    return objects or None


def _extract_and_parse_json(text: str) -> list[dict]:
    """
    Claude の出力テキストから JSON を抽出してパースする。
    出力が max_tokens 到達などで途中で切れている場合は、完全に閉じている項目だけを救出する。
    """
    items = None
    json_str = _extract_json_object(text)
    if json_str:
        try:
            items = json.loads(json_str).get("items", [])
        except json.JSONDecodeError:
            items = None

    if not items:
        items = _salvage_array_objects(text, "items")

    if not items:
        return _error_item("JSONの抽出に失敗しました。モデルの出力を確認してください。")

    return [_normalize_item(item) for item in items]


def _extract_and_parse_id_based_json(text: str) -> list[dict] | None:
    """
    id ベースの比較結果JSONを抽出してパースする。
    出力が max_tokens 到達などで途中で切れている場合は、完全に閉じている項目だけを救出する。
    1件も取得できない場合は None を返す。
    """
    json_str = _extract_json_object(text)
    if json_str:
        try:
            items = json.loads(json_str).get("items", [])
            if items:
                return items
        except json.JSONDecodeError:
            pass

    return _salvage_array_objects(text, "items")


def _normalize_item(item: dict) -> dict:
    """比較項目データを正規化して統一的な構造にする"""
    status = _normalize_status(str(item.get("status", "要確認")))
    return {
        "item_name": str(item.get("item_name", "不明")),
        "code_status": str(item.get("code_status", "不明")),
        "difference": str(item.get("difference", "")),
        "status": status,
        "severity": _normalize_severity(str(item.get("severity", "N/A")), status),
    }


def _normalize_status(status: str) -> str:
    """ステータス文字列を3種類のいずれかに正規化する"""
    status = status.strip()
    if status in ("一致", "問題あり", "要確認"):
        return status

    low = status.lower()
    if any(k in low for k in ("match", "ok", "正常", "合致")):
        return "一致"
    if any(k in low for k in ("error", "ng", "問題", "missing", "未実装", "mismatch")):
        return "問題あり"
    return "要確認"


def _normalize_severity(severity: str, status: str) -> str:
    """重要度文字列を High / Medium / Low / N/A のいずれかに正規化する"""
    if status == "一致":
        return "N/A"
    s = severity.strip()
    if s in ("High", "Medium", "Low", "N/A"):
        return s
    low = s.lower()
    if "high" in low:
        return "High"
    if "medium" in low:
        return "Medium"
    if "low" in low:
        return "Low"
    return "N/A"


def _error_item(message: str) -> list[dict]:
    """エラー発生時のフォールバック結果を生成する"""
    return [
        {
            "item_name": "チェックエラー",
            "code_status": "不明",
            "difference": message,
            "status": "要確認",
            "severity": "N/A",
        }
    ]
