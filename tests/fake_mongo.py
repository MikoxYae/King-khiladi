"""A minimal in-memory async fake of the subset of Motor/PyMongo collection
API this project actually uses, so database/*.py repository modules can be
unit-tested without a real MongoDB server.

Not a full MongoDB emulator -- only supports the query/update shapes used
in this codebase ($set, $setOnInsert, $inc, $unset, $addToSet, simple
equality/$gt/$lte/$ne/$regex filters, sort/skip/limit, aggregation-pipeline
updates, and a couple of aggregation stages).
"""

import copy
import re
from datetime import datetime, timedelta
from typing import Any, Optional


class DuplicateKeyError(Exception):
    pass


def _matches(document: dict[str, Any], query: dict[str, Any]) -> bool:
    for key, condition in query.items():
        value = document.get(key)
        if isinstance(condition, dict) and any(k.startswith("$") for k in condition):
            for op, operand in condition.items():
                if op == "$gt" and not (value is not None and value > operand):
                    return False
                if op == "$lte" and not (value is not None and value <= operand):
                    return False
                if op == "$gte" and not (value is not None and value >= operand):
                    return False
                if op == "$lt" and not (value is not None and value < operand):
                    return False
                if op == "$ne" and value == operand:
                    return False
                if op == "$in" and value not in operand:
                    return False
                if op == "$nin" and value in operand:
                    return False
                if op == "$not":
                    # $not:{$elemMatch:{$eq:val}} -- treat as "value not in list"
                    sub = operand
                    if isinstance(sub, dict) and "$elemMatch" in sub:
                        elem = sub["$elemMatch"]
                        if isinstance(elem, dict) and "$eq" in elem:
                            if isinstance(value, list) and elem["$eq"] in value:
                                return False
                if op == "$regex":
                    flags = re.IGNORECASE if condition.get("$options") == "i" else 0
                    if value is None or not re.search(operand, value, flags):
                        return False
        elif key == "$or":
            if not any(_matches(document, sub) for sub in condition):
                return False
        elif key == "$and":
            if not all(_matches(document, sub) for sub in condition):
                return False
        else:
            if value != condition:
                return False
    return True


# ---------------------------------------------------------------------------
# Aggregation expression evaluator (supports pipeline-style updates)
# ---------------------------------------------------------------------------

def _eval_expr(expr: Any, doc: dict[str, Any]) -> Any:
    """Evaluate a MongoDB aggregation expression against a document."""
    if isinstance(expr, dict):
        if "$literal" in expr:
            return expr["$literal"]

        if "$ifNull" in expr:
            for arg in expr["$ifNull"]:
                val = _eval_expr(arg, doc)
                if val is not None:
                    return val
            return None

        if "$cond" in expr:
            cond = expr["$cond"]
            if isinstance(cond, dict):
                if_val = _eval_expr(cond["if"], doc)
                return _eval_expr(cond["then"] if if_val else cond["else"], doc)
            else:  # list form: [if, then, else]
                if_val = _eval_expr(cond[0], doc)
                return _eval_expr(cond[1] if if_val else cond[2], doc)

        if "$in" in expr:
            needle = _eval_expr(expr["$in"][0], doc)
            haystack = _eval_expr(expr["$in"][1], doc) or []
            return needle in haystack

        if "$concatArrays" in expr:
            result: list = []
            for arr_expr in expr["$concatArrays"]:
                arr = _eval_expr(arr_expr, doc)
                if arr is not None:
                    result.extend(arr)
            return result

        if "$add" in expr:
            args = [_eval_expr(a, doc) for a in expr["$add"]]
            if len(args) == 2:
                a0, a1 = args
                if isinstance(a0, datetime) and isinstance(a1, (int, float)):
                    return a0 + timedelta(milliseconds=a1)
                if isinstance(a1, datetime) and isinstance(a0, (int, float)):
                    return a1 + timedelta(milliseconds=a0)
            # Fallback: numeric sum
            return sum(a for a in args if a is not None)

        if "$or" in expr:
            return any(_eval_expr(a, doc) for a in expr["$or"])

        if "$and" in expr:
            return all(_eval_expr(a, doc) for a in expr["$and"])

        if "$ne" in expr:
            a, b = [_eval_expr(x, doc) for x in expr["$ne"]]
            return a != b

        if "$gt" in expr:
            a, b = [_eval_expr(x, doc) for x in expr["$gt"]]
            if a is None or b is None:
                return False
            return a > b

        if "$not" in expr:
            return not bool(_eval_expr(expr["$not"], doc))

        if "$toBool" in expr:
            return bool(_eval_expr(expr["$toBool"], doc))

        # Unknown operator dict -- treat as literal dict
        return expr

    if isinstance(expr, str) and expr.startswith("$"):
        # Field reference: "$fieldName"
        return doc.get(expr[1:])

    # Literal value (int, float, bool, None, str without "$", etc.)
    return expr


def _apply_pipeline(document: dict[str, Any], pipeline: list[dict[str, Any]]) -> None:
    """Apply a MongoDB aggregation pipeline update to a document in-place."""
    for stage in pipeline:
        if "$set" in stage:
            new_fields: dict[str, Any] = {}
            for key, expr in stage["$set"].items():
                new_fields[key] = _eval_expr(expr, document)
            document.update(new_fields)


def _apply_update(document: dict[str, Any], update: dict[str, Any]) -> None:
    for op, fields in update.items():
        if op == "$set":
            document.update(fields)
        elif op == "$setOnInsert":
            pass  # handled at insert time by the caller
        elif op == "$unset":
            for key in fields:
                document.pop(key, None)
        elif op == "$inc":
            for key, amount in fields.items():
                document[key] = document.get(key, 0) + amount
        elif op == "$addToSet":
            for key, value in fields.items():
                current = document.get(key)
                if not isinstance(current, list):
                    document[key] = []
                if value not in document[key]:
                    document[key].append(value)
        else:
            raise NotImplementedError(f"Unsupported update operator: {op}")


class _Cursor:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self._documents = documents

    def sort(self, key: str, direction: int = 1) -> "_Cursor":
        self._documents = sorted(self._documents, key=lambda d: d.get(key), reverse=direction < 0)
        return self

    def skip(self, count: int) -> "_Cursor":
        self._documents = self._documents[count:]
        return self

    def limit(self, count: int) -> "_Cursor":
        self._documents = self._documents[:count]
        return self

    async def to_list(self, length: Optional[int] = None) -> list[dict[str, Any]]:
        documents = self._documents if length is None else self._documents[:length]
        return [copy.deepcopy(document) for document in documents]


class FakeCollection:
    def __init__(self) -> None:
        self._documents: list[dict[str, Any]] = []
        self._unique_fields: set[str] = set()
        self._next_id = 1

    def _new_id(self):
        value = self._next_id
        self._next_id += 1
        return value

    def _check_unique(self, document: dict[str, Any], *, exclude_id=None) -> None:
        for field in self._unique_fields:
            if field not in document or document[field] is None:
                continue
            for existing in self._documents:
                if existing is exclude_id:
                    continue
                if field in existing and existing[field] == document[field] and existing.get("_id") != document.get("_id"):
                    raise DuplicateKeyError(field)

    async def create_index(self, *args, **kwargs) -> None:
        unique = kwargs.get("unique", False)
        field = args[0] if args and isinstance(args[0], str) else None
        if unique and field:
            self._unique_fields.add(field)

    async def insert_one(self, document: dict[str, Any]):
        document = dict(document)
        if "_id" not in document:
            document["_id"] = self._new_id()
        self._check_unique(document)
        self._documents.append(document)

        class _Result:
            inserted_id = document["_id"]

        return _Result()

    async def find_one(self, query: Optional[dict[str, Any]] = None, projection: Optional[dict[str, Any]] = None, sort=None):
        query = query or {}
        candidates = [d for d in self._documents if _matches(d, query)]
        if sort:
            key, direction = sort[0]
            candidates.sort(key=lambda d: d.get(key), reverse=direction < 0)
        if not candidates:
            return None
        return copy.deepcopy(candidates[0])

    def find(self, query: Optional[dict[str, Any]] = None, projection: Optional[dict[str, Any]] = None, **kwargs) -> _Cursor:
        query = query or {}
        # Projection is accepted but not applied — fake returns full docs (fine for tests).
        return _Cursor([d for d in self._documents if _matches(d, query)])

    async def update_one(self, query: dict[str, Any], update: Any, upsert: bool = False):
        for document in self._documents:
            if _matches(document, query):
                if isinstance(update, list):
                    _apply_pipeline(document, update)
                else:
                    _apply_update(document, update)
                self._check_unique(document)

                class _Result:
                    modified_count = 1
                    upserted_id = None

                return _Result()

        class _NoMatchResult:
            modified_count = 0
            upserted_id = None

        if upsert:
            new_document = dict(query)
            for key in list(new_document):
                if key.startswith("$"):
                    del new_document[key]
            if isinstance(update, list):
                _apply_pipeline(new_document, update)
            else:
                if "$setOnInsert" in update:
                    new_document.update(update["$setOnInsert"])
                _apply_update(new_document, update)
            if "_id" not in new_document:
                new_document["_id"] = new_document.get("_id", self._new_id())
            self._check_unique(new_document)
            self._documents.append(new_document)
            _NoMatchResult.upserted_id = new_document["_id"]

        return _NoMatchResult()

    async def update_many(self, query: dict[str, Any], update: dict[str, Any]):
        count = 0
        for document in self._documents:
            if _matches(document, query):
                _apply_update(document, update)
                count += 1

        class _Result:
            modified_count = count

        return _Result()

    async def delete_one(self, query: dict[str, Any]):
        for index, document in enumerate(self._documents):
            if _matches(document, query):
                del self._documents[index]

                class _Result:
                    deleted_count = 1

                return _Result()

        class _NoResult:
            deleted_count = 0

        return _NoResult()

    async def count_documents(self, query: dict[str, Any]) -> int:
        return len([d for d in self._documents if _matches(d, query)])

    async def find_one_and_update(self, query, update, return_document=None, upsert=False):
        for document in self._documents:
            if _matches(document, query):
                if isinstance(update, list):
                    _apply_pipeline(document, update)
                else:
                    _apply_update(document, update)
                self._check_unique(document)
                return copy.deepcopy(document)

        if upsert:
            new_document = dict(query)
            for key in list(new_document):
                if key.startswith("$"):
                    del new_document[key]
            if isinstance(update, list):
                _apply_pipeline(new_document, update)
            else:
                if "$setOnInsert" in update:
                    new_document.update(update["$setOnInsert"])
                _apply_update(new_document, update)
            if "_id" not in new_document:
                new_document["_id"] = self._new_id()
            self._check_unique(new_document)
            self._documents.append(new_document)
            return copy.deepcopy(new_document)

        return None

    def aggregate(self, pipeline: list[dict[str, Any]]) -> _Cursor:
        documents = [copy.deepcopy(d) for d in self._documents]
        for stage in pipeline:
            if "$match" in stage:
                documents = [d for d in documents if _matches(d, stage["$match"])]
            elif "$group" in stage:
                group_spec = stage["$group"]
                group_key = group_spec["_id"]
                seen = set()
                grouped = []
                for document in documents:
                    key_field = group_key.lstrip("$") if isinstance(group_key, str) else None
                    key_value = document.get(key_field) if key_field else None
                    if key_value not in seen:
                        seen.add(key_value)
                        grouped.append({"_id": key_value})
                documents = grouped
            elif "$count" in stage:
                documents = [{stage["$count"]: len(documents)}]
        return _Cursor(documents)


class FakeDatabase:
    """Drop-in fake for the subset of database.db used across the repository
    modules: ``get_collection(name)`` returning per-name FakeCollection
    instances, all sharing the lifetime of one FakeDatabase instance."""

    def __init__(self) -> None:
        self._collections: dict[str, FakeCollection] = {}

    def get_collection(self, name: str) -> FakeCollection:
        if name not in self._collections:
            self._collections[name] = FakeCollection()
        return self._collections[name]
