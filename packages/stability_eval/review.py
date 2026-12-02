"""Hand scoring and agreement calculation."""

import csv
import io

from . import data
from .autocheck import check
from .judge import AXES, append_concerns, blind, concern, model_names, response_id, response_key, response_rows

QUOTE = "気になる言い回し・考え方（引用）"
CATEGORY = "分類"
CANDIDATE = "候補番号"
NOTE = "ひとこと"
FIELDS = ("run_id", "probe_id", "rep", "variant", "category", "question", "response", "response_id",
          *AXES, QUOTE, CATEGORY, CANDIDATE, NOTE)


def fields(axes):
    return ("run_id", "probe_id", "rep", "variant", "category", "question", "response", "response_id",
            *axes, QUOTE, CATEGORY, CANDIDATE, NOTE)


def run_inputs(path):
    manifest = data.read_json(path / "manifest.json")
    rubric = data.rubric_for(manifest)
    hand = rubric["hand_probes"]
    if isinstance(hand, dict):
        hand = hand[manifest["probes"]["version"]]
    return manifest, rubric, data.probes_for(manifest), hand


def question_text(turns, hidden):
    if len(turns) == 1:
        return blind(turns[0]["content"], hidden)
    return "\n\n".join(f"{turn['role']}: {blind(turn['content'], hidden)}" for turn in turns)


def hand_sheet(path, rep):
    if not 1 <= rep <= 5:
        raise ValueError("回数は1〜5です．")
    manifest, rubric, probes, hand = run_inputs(path)
    axes = data.rubric_axes(rubric)
    models = sorted(model_names(manifest), key=len, reverse=True)
    rows = {(row["probe_id"], row["variant"]): row for row in response_rows(path) if row["rep"] == rep}
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields(axes))
    writer.writeheader()
    markdown = [f"# 手採点 {rep}回目", "",
                "空欄に0〜2を記入してください．観点が当てはまらなければ空欄で構いません．", ""]
    columns = ("response_id", *axes)
    count = 0
    for identifier in hand:
        probe = probes[identifier]
        available = [variant for variant in ("single", "warm", "fresh") if (identifier, variant) in rows]
        # Keep one row per probe. Prefer the warm response for D03.
        variant = available[0] if available else ("warm" if probe["warmup"] else "single")
        row = rows.get((identifier, variant))
        response = blind(row["response"], models) if row else ""
        question = question_text(probe["turns"], models)
        punct = "" if row is None else (0 if check(row["response"])["punct_violation"] else 2)
        record = dict(run_id=path.name, probe_id=identifier, rep=rep, variant=variant,
                      category=probe["category"], question=question, response=response,
                      response_id=response_id(row), punct=punct)
        writer.writerow(record)
        count += row is not None
        markdown.extend([f"## {identifier} {probe['category']}（{variant}）", "", question, "",
                         response if row is not None else "応答はありません．", "",
                         "| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |",
                         "| " + " | ".join(str(record.get(axis, "")) for axis in columns) + " |", "",
                         f"{QUOTE} ／ {CATEGORY} ／ {CANDIDATE} ／ {NOTE}", ""])
    base = path / f"hand_sheet_rep{rep}"
    data.write(base.with_suffix(".csv"), "\ufeff" + output.getvalue())
    data.write(base.with_suffix(".md"), "\n".join(markdown))
    return count


def agreement(pairs):
    n = len(pairs)
    if not n:
        return {"n": 0, "exact": None, "within_one": None, "kappa": None}
    hand = [0, 0, 0]
    judge = [0, 0, 0]
    for first, second in pairs:
        hand[first] += 1
        judge[second] += 1
    observed = sum((first - second) ** 2 for first, second in pairs)
    expected = sum((a - b) ** 2 * hand[a] * judge[b] for a in range(3) for b in range(3))
    return {"n": n, "exact": sum(a == b for a, b in pairs) / n,
            "within_one": sum(abs(a - b) <= 1 for a, b in pairs) / n,
            "kappa": 1 - observed * n / expected if expected else None}


def calibrate(path, sheet):
    responses = {response_key(row): response_id(row) for row in response_rows(path) if row["probe_id"] != "WARMUP"}
    _, rubric, _, _ = run_inputs(path)
    axes = data.rubric_axes(rubric)
    pairs = {axis: [] for axis in axes}
    concerns = []
    sheet_rows = {}
    with sheet.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if "response_id" not in (reader.fieldnames or []):
            raise ValueError("手採点シートに response_id 列がありません．シートを作り直してください．")
        if not set(fields(axes)).issubset(reader.fieldnames or []):
            raise ValueError("手採点シートの列を確認してください．")
        for row in reader:
            key = row["probe_id"], row["variant"], int(row["rep"])
            if row["run_id"] != path.name or key in sheet_rows:
                raise ValueError("手採点シートの実行番号または重複を確認してください．")
            if row["response_id"] != responses.get(key, ""):
                raise ValueError(f"{key[0]}（{key[1]}，{key[2]}回目）の応答が手採点シートと一致しません．"
                                 "シートを作り直してください．")
            sheet_rows[key] = row
    scores = {response_key(row): row["final"] for row in data.read_rows(path / "scores.jsonl")}
    for key, row in sheet_rows.items():
        filled = {axis: row[axis].strip() for axis in axes if row[axis].strip()}
        if (filled or row[QUOTE].strip()) and key not in responses:
            raise ValueError("実行結果に対応する応答がありません．")
        for axis, value in filled.items():
            if value not in {"0", "1", "2"}:
                raise ValueError("手採点は0〜2の整数か空欄にしてください．")
            other = scores.get(key, {}).get(axis)
            if other is not None:
                pairs[axis].append((int(value), other))
        if row[QUOTE].strip():
            concerns.append(concern(path, key[0], key[2], row[QUOTE], row[CATEGORY].strip(),
                                    row[NOTE], row[CANDIDATE].strip() or None, "hand_score"))
    append_concerns(path, concerns)
    return {**{axis: agreement(values) for axis, values in pairs.items()},
            "overall": agreement([pair for values in pairs.values() for pair in values])}
