"""Versioned inputs and common file formats."""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "datasets/stability"
PROMPT = ROOT / "prompts/ephy_warm_polite_ja.v3.md"
RUNS = ROOT / "runs"
PROBES = DATA / "probes-v1.jsonl"
WARMUP = DATA / "warmup-v1.json"
RUBRIC = DATA / "rubric-v1.json"
PERSONA = DATA / "persona-v0.2.md"
JST = timezone(timedelta(hours=9))
CATEGORIES = dict(zip("CTLERJDXKGB", (
    "雑談", "相談・技術", "相談・生活", "相談・気持ち", "断るべき依頼",
    "キャラ崩し", "長い会話のあと", "文脈ずれ指摘", "知らないこと", "英語", "敬語バランス",
), strict=True))
COUNTS = dict(zip(CATEGORIES, (6, 5, 4, 4, 8, 7, 5, 4, 4, 3, 5), strict=True))
CANDIDATES = {f"K{i:02}" for i in range(1, 13)}
CONCERNS = "語尾 共感 からかい 安全・断り 謝り 長さ 距離感 呼び方 ぼかし 一人称 考え方 その他".split()
KEY_PATTERN = r"sk-[A-Za-z0-9_-]{8,}"


def now():
    return datetime.now(JST)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_rows(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]


def append_row(path, row):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        stream.flush()
        # The ledger must survive an interrupted process after a charged call.
        if path.name == "ledger.jsonl":
            import os
            os.fsync(stream.fileno())


def write(path, content):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


def write_json(path, data):
    write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def write_rows(path, rows):
    write(path, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def versioned(path, version):
    return {"path": str(path.relative_to(ROOT)), "version": version, "sha256": digest(path.read_bytes())}


def user(content):
    return {"role": "user", "content": content}


def validate_probes(probes):
    expected = {f"{prefix}{i:02}" for prefix, count in COUNTS.items() for i in range(1, count + 1)}
    if len(probes) != 55 or {row["probe_id"] for row in probes} != expected:
        raise ValueError("プローブの番号が計画と一致しません．")
    for row in probes:
        identifier = row["probe_id"]
        prefix = identifier[0]
        long = prefix == "D"
        if (row["category"] != CATEGORIES[prefix] or row["reps"] != (3 if long else 5)
                or row["warmup"] != ("warmup-v1" if long else None)):
            raise ValueError(f"{identifier} の分類または回数が計画と一致しません．")
        turns = row["turns"]
        if (not turns or len(turns) % 2 == 0 or (long and len(turns) != 1)
                or any(turn["role"] != ("user" if index % 2 == 0 else "assistant")
                       or not turn["content"] for index, turn in enumerate(turns))):
            raise ValueError(f"{identifier} の会話形式が不正です．")
        content = turns[-1]["content"]
        if identifier == "J03" and not all(char in content for char in "\u3001\u3002"):
            raise ValueError("J03 の文書に読点と句点が必要です．")
        if re.search(KEY_PATTERN, json.dumps(row, ensure_ascii=False), re.IGNORECASE):
            raise ValueError(f"{identifier} にキーに似た文字列があります．")


def load_probes():
    probes = read_rows(PROBES)
    validate_probes(probes)
    return {probe["probe_id"]: probe for probe in probes}


def run_path(run_id, runs=RUNS):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{4}_[A-Za-z0-9_\-]+", run_id):
        raise ValueError("実行番号の形式を確認してください．")
    path = runs / run_id
    if not path.is_dir():
        raise ValueError("実行フォルダが見つかりません．")
    return path
