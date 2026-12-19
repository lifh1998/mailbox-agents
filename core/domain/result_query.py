"""在一份不可变的工具输出上执行有界、只读的分页和统计。"""

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from math import isfinite
from operator import eq, ge, gt, le, lt, ne

from .artifacts import ArtifactError

PREVIEW_CHARS = 1200
PAGE_CHARS = 6000 - 80  # 给外层添加的 result_id 预留空间。
_COMPARISONS = {"eq": eq, "ne": ne, "lt": lt, "lte": le, "gt": gt, "gte": ge}
_AGGREGATES = {"sum": sum, "min": min, "max": max, "avg": lambda values: sum(values) / len(values)}


def _encode(value) -> str:
    # 用默认转义估算上界。按完整记录分页，绝不切开返回给模型的 JSON。
    try:
        return json.dumps(value, allow_nan=False)
    except (RecursionError, ValueError, OverflowError):
        raise ArtifactError("结果超出可序列化范围。") from None


def _object(pairs: list[tuple]) -> dict:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError
    return row


def _finite(token: str) -> float:
    value = float(token)
    if not isfinite(value):
        raise ValueError
    return value


def _window(offset: int, limit: int, maximum: int) -> None:
    if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or not 1 <= limit <= maximum:
        raise ArtifactError(f"offset 必须是非负整数，limit 必须是 1 至 {maximum} 的整数。")


def _fields(names: list[str] | None, available: list[str]) -> list[str]:
    if names is None:
        return []
    if not isinstance(names, list) or len(names) > 32 or not all(
        isinstance(name, str) and 0 < len(name) <= 128 and name in available for name in names
    ) or len(set(names)) != len(names):
        raise ArtifactError("字段必须存在且不重复，最多选择 32 个字段。")
    return names


def _columns(rows: list) -> list[str]:
    return list(dict.fromkeys(key for row in rows if isinstance(row, dict) for key in row))


def _page(rows: list, offset: int, limit: int, fields: list[str], matched: int) -> dict:
    """字段投影在分页后进行，避免为了展示少量数据而复制整张表。"""
    result = dict(unit="row", matched=matched, rows=[], offset=offset, total_rows=len(rows),
                  partial=True, next_offset=None)
    remaining = PAGE_CHARS - len(_encode(result)) - 32
    for row in rows[offset:offset + limit]:
        if fields:
            if not isinstance(row, dict):
                raise ArtifactError("只能在对象记录上选取字段。")
            row = {key: row.get(key) for key in fields}
        remaining -= len(_encode(row)) + 2
        if remaining < 0:
            if not result["rows"]:
                raise ArtifactError("单条记录过长，请用 fields 缩减字段、指定字段路径或用 path='$' 分段读原文。")
            break
        # 只复制已入选的有限页，调用方修改返回值不会影响下一次查询。
        result["rows"].append(deepcopy(row))
    end = offset + len(result["rows"])
    result["next_offset"] = end if end < len(rows) else None
    result["partial"] = bool(offset or end < len(rows))
    return result


def _characters(text: str, offset: int, limit: int, search: str | None) -> dict:
    _window(offset, limit, 4000)
    start = text.find(search, offset) if search else min(len(text), offset)
    if start < 0:
        start = len(text)
    part = text[start:start + limit]
    while len(_encode(part)) > PAGE_CHARS - 256:
        part = part[:len(part) // 2]
    end = start + len(part)
    return dict(unit="character", rows=[part] if part else [], total_chars=len(text), offset=start,
                next_offset=end if end < len(text) else None, partial=bool(start or end < len(text)))


def _scalar_type(value: object) -> type:
    if type(value) is float and not isfinite(value):
        raise ArtifactError("比较值必须是有限数。")
    if type(value) in (int, float):
        return float
    if value is None or isinstance(value, (str, bool)):
        return type(value)
    raise ArtifactError("条件、排序和分组只支持标量字段。")


@dataclass(frozen=True)
class _Filter:
    field: str
    operator: str
    value: object

    @classmethod
    def build(cls, item: dict, columns: list[str]) -> "_Filter":
        if not isinstance(item, dict) or item.keys() != {"field", "operator", "value"}:
            raise ArtifactError("过滤条件需要 field、operator 和 value。")
        _fields([item["field"]], columns)
        op, value = item["operator"], item["value"]
        kind = _scalar_type(value)
        if not isinstance(op, str) or op not in (*_COMPARISONS, "contains"):
            raise ArtifactError("不支持的比较操作。")
        if isinstance(value, str) and len(value) > 512:
            raise ArtifactError("过滤条件文本最多 512 个字符。")
        if (op == "contains" and kind is not str) or (op not in ("eq", "ne") and kind not in (str, float)):
            raise ArtifactError("比较值类型与操作不匹配。")
        return cls(**item)

    def matches(self, row: dict) -> bool:
        if self.field not in row:
            return False
        current = row[self.field]
        if _scalar_type(current) != _scalar_type(self.value):
            if self.operator in ("eq", "ne"):
                return self.operator == "ne"
            if current is None:
                return False
            raise ArtifactError("比较字段与比较值类型不一致。")
        if self.operator == "contains":
            return self.value in current
        return _COMPARISONS[self.operator](current, self.value)


@dataclass(frozen=True)
class _Metric:
    function: str
    field: str | None

    @classmethod
    def build(cls, item: dict, columns: list[str]) -> "_Metric":
        if not isinstance(item, dict) or item.keys() - {"function", "field"}:
            raise ArtifactError("统计项只接受 function 和 field。")
        fn, name = item.get("function"), item.get("field")
        if not isinstance(fn, str) or fn not in (*_AGGREGATES, "count"):
            raise ArtifactError("不支持的统计函数。")
        if name is not None or fn != "count":
            _fields([name], columns)
        return cls(fn, name)

    @property
    def name(self) -> str:
        return f"{self.function}_{self.field}" if self.field else self.function

    def compute(self, rows: list[dict]) -> int | float | None:
        if self.field is None:
            return len(rows)
        values = [row[self.field] for row in rows if row.get(self.field) is not None]
        if self.function == "count":
            return len(values)
        if not all(type(v) in (int, float) for v in values):
            raise ArtifactError("数值统计只能使用数字列。")
        if not values:
            return 0 if self.function == "sum" else None
        try:
            value = _AGGREGATES[self.function](values)
            if isinstance(value, float) and not isfinite(value):
                raise OverflowError
            return value
        except OverflowError:
            raise ArtifactError("数值超出统计范围。") from None


def _group(rows: list[dict], keys: list[str], metrics: list[_Metric]) -> tuple[list, list[str]]:
    columns = keys + [metric.name for metric in metrics]
    if len(set(columns)) != len(columns):
        raise ArtifactError("分组字段与统计列名不能重复。")
    groups = {} if keys else {(): rows}
    if keys:
        for row in rows:
            identity = tuple((_scalar_type(row.get(k)), row.get(k)) for k in keys)
            groups.setdefault(identity, []).append(row)
    result = []
    for members in groups.values():
        record = {k: members[0].get(k) for k in keys}
        record.update({metric.name: metric.compute(members) for metric in metrics})
        result.append(record)
    return result, columns


@dataclass(frozen=True)
class ResultDocument:
    """保留原文供按字符读取。表格查询先计算所有匹配，再截取当前页。"""

    _raw: str = field(repr=False)
    _root: object = field(repr=False)
    _rows: list = field(repr=False)
    kind: str
    columns: list[str]

    @property
    def text(self) -> str:
        """与分页工具相同的文本视图，供隔离计算作为输入。"""
        return self._raw

    @property
    def total_rows(self) -> int:
        return len(self._rows)

    @classmethod
    def parse(cls, text: str, *, transform: Callable[[object], object] | None = None) -> "ResultDocument":
        """先校验数据结构，再套用调用方的纯转换函数。字符视图和统计使用同一份公开数据。"""
        if not isinstance(text, str):
            raise ArtifactError("仅支持文本结果。")
        try:
            root = json.loads(text, parse_float=_finite, parse_constant=_finite, object_pairs_hook=_object)
        except (ValueError, RecursionError):
            # 格式错误、重复键和非有限数只按原文展示，避免静默改写记录。
            if transform is not None:
                visible = transform(text)
                if not isinstance(visible, str):
                    raise ArtifactError("文本转换必须返回字符串。")
                text = visible
            return cls(text, text, text.splitlines(), "text", [])
        if transform is not None:
            visible = transform(root)
            if visible != root:
                text = json.dumps(visible, ensure_ascii=False, allow_nan=False)
            root = visible
        return cls._from_node(text, root, root)

    @classmethod
    def _from_node(cls, raw: str, root, node) -> "ResultDocument":
        if isinstance(node, dict):
            arrays = [value for value in node.values() if isinstance(value, list)]
            if len(arrays) == 1:
                node = arrays[0]
        rows = node if isinstance(node, list) else [node]
        table = isinstance(node, list) and all(isinstance(row, dict) for row in rows)
        return cls(raw, root, rows, "table" if table else "json", _columns(rows))

    def _select(self, path: str | None) -> "ResultDocument":
        if path is None:
            return self
        if not isinstance(path, str) or not 0 < len(path) <= 512 or path.count(".") >= 16:
            raise ArtifactError("路径应包含 1 至 16 段字段名或数组下标。")
        node = self._root
        for name in path.split("."):
            if isinstance(node, dict) and name and name in node:
                node = node[name]
            elif isinstance(node, list) and name.isascii() and name.isdecimal() and int(name) < len(node):
                node = node[int(name)]
            else:
                raise ArtifactError("找不到指定字段或下标。")
        return self._from_node(self._raw, self._root, node)

    def preview(self) -> dict:
        result = dict(kind=self.kind, total_rows=self.total_rows, columns=[], rows=[], partial=True)
        for key in self.columns[:32]:
            if len(_encode(result)) + len(_encode(key)) > PREVIEW_CHARS // 2:
                break
            result["columns"].append(key)
        if len(result["columns"]) < len(self.columns):
            result["total_columns"] = len(self.columns)
        for row in self._rows[:3]:
            if len(_encode(result)) + len(_encode(row)) + 3 > PREVIEW_CHARS:
                break
            result["rows"].append(deepcopy(row))
        if self._rows and not result["rows"]:
            result["prefix"] = self._raw[:256]
            result["read_path"] = "$"
            while len(_encode(result)) > PREVIEW_CHARS:
                result["prefix"] = result["prefix"][:len(result["prefix"]) // 2]
        # 自动定位的单个数组只是根对象的一部分，其他字段仍可通过路径读取。
        envelope = isinstance(self._root, dict) and (not self._rows or self._rows[0] is not self._root)
        result["partial"] = envelope or len(result["rows"]) < self.total_rows
        return result

    def read(self, *, offset: int = 0, limit: int = 20, fields: list[str] | None = None,
             search: str | None = None, path: str | None = None) -> dict:
        """搜索按字面量匹配。原文和超长单行按字符分页，其余按匹配记录分页。"""
        if search is not None and (not isinstance(search, str) or not 0 < len(search) <= 512):
            raise ArtifactError("搜索内容必须是 1 至 512 字符的文本。")
        if path == "$":
            _fields(fields, [])
            return _characters(self._raw, offset, limit, search)
        doc = self._select(path)
        selected = _fields(fields, doc.columns)
        rows = doc._rows
        if len(rows) == 1 and isinstance(rows[0], str) and (
            len(rows[0]) > PAGE_CHARS or len(_encode(rows[0])) > PAGE_CHARS - 256
        ):
            return _characters(rows[0], offset, limit, search)
        _window(offset, limit, 100)
        if search:
            def matches(row) -> bool:
                text = row if isinstance(row, str) else json.dumps(row, ensure_ascii=False)
                return search in text

            rows = [row for row in rows if matches(row)]
        return _page(rows, offset, limit, selected, len(rows))

    def query(self, *, filters: list[dict] | None = None, order_by: str | None = None,
              descending: bool = False, group_by: list[str] | None = None, metrics: list[dict] | None = None,
              offset: int = 0, limit: int = 20, fields: list[str] | None = None, path: str | None = None) -> dict:
        """所有条件取交集。matched 是聚合前匹配数，total_rows 是最终可翻页的行数。"""
        _window(offset, limit, 100)
        doc = self._select(path)
        if doc.kind != "table":
            raise ArtifactError("仅能查询对象数组。请指定数组路径或用 read_result 读取原文。")
        if type(descending) is not bool or (descending and not order_by):
            raise ArtifactError("降序需要指定排序字段。")
        if any(x is not None and (not isinstance(x, list) or len(x) > 16) for x in (filters, metrics)):
            raise ArtifactError("过滤和统计条件各至多 16 项。")
        keys = _fields(group_by, doc.columns)
        predicates = [_Filter.build(f, doc.columns) for f in filters or []]
        aggregates = [_Metric.build(m, doc.columns) for m in metrics or []]
        rows = [row for row in doc._rows if all(pred.matches(row) for pred in predicates)]
        matched, columns = len(rows), doc.columns
        if keys or aggregates:
            rows, columns = _group(rows, keys, aggregates or [_Metric("count", None)])
        if order_by is not None:
            _fields([order_by], columns)
            present = [row for row in rows if row.get(order_by) is not None]
            if len({_scalar_type(row[order_by]) for row in present}) > 1:
                raise ArtifactError("排序字段类型不一致。")
            present.sort(key=lambda row: row[order_by], reverse=descending)
            rows = present + [row for row in rows if row.get(order_by) is None]
        return _page(rows, offset, limit, _fields(fields, columns), matched)
