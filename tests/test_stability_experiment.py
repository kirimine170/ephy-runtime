import csv
import json
import subprocess
from datetime import datetime, timedelta

import httpx
import pytest

from packages.stability_eval import data, judge, review
from packages.stability_eval.budget import estimated_tokens
from packages.stability_eval.client import ApiError, FakeClient, OpenAIChatClient
from packages.stability_eval.runner import Experiment, LIMIT_NOTE, run
from packages.stability_eval.summary import summarize
from scripts import stability_experiment as cli

STAMP = datetime(2026, 12, 31, 23, 59, tzinfo=data.JST)
KEY = "sk-TESTKEY123456789"


pytestmark = pytest.mark.usefixtures("stability_offline")


@pytest.fixture
def options(tmp_path):
    pricing = tmp_path / "pricing.json"
    data.write_json(pricing, {
        "checked_on": str(STAMP.date()), "source": "https://example.invalid/prices",
        "models": {"gpt-4.1-mini": {"input_per_1m": 1, "output_per_1m": 2,
                                    "cached_input_per_1m": 0.5}},
    })

    def make(*args):
        return cli.parser().parse_args(["run", "--pricing", str(pricing), *args])
    return make


def launch(tmp_path, args, client=None, clock=lambda: STAMP, sleep=lambda _: None):
    runs = tmp_path / "runs"
    manifest = run(args, runs=runs, client=client, clock=clock, sleep=sleep)
    return manifest, runs / manifest["run_id"]


def test_fixture_and_ignore():
    rows = data.read_rows(data.PROBES)
    data.validate_probes(rows)
    line = next(line for line in data.PROBES.read_text().splitlines() if '"J03"' in line)
    assert "\u3001" in line and "\u3002" in line
    assert r"\u3001" not in line and r"\u3002" not in line
    assert subprocess.run(
        ["git", "check-ignore", "-q", "runs/2026-12-31_2359_trial/responses.jsonl"], cwd=data.ROOT,
    ).returncode == 0


def test_dry_run_no_key(tmp_path, options, capsys):
    assert cli.main(["check-key"]) == 0
    assert capsys.readouterr().out == "not set\n"
    assert cli.main(["run", "--dry-run"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["calls"] == 355
    result = run(options("--dry-run", "--trial"), runs=tmp_path / "runs", clock=lambda: STAMP)
    assert result["calls"] == 5
    assert result["estimated_cost_usd"] > 0
    assert result["gate"] == "ok"
    assert not (tmp_path / "runs").exists()


def test_main_prompt_and_warm_history(tmp_path, options):
    client = FakeClient()
    manifest, path = launch(tmp_path, options(), client)
    rows = data.read_rows(path / "responses.jsonl")
    assert manifest["stop_reason"] == "completed"
    assert len(rows) == len(client.calls) == 355
    assert manifest["totals"]["calls"] == 355
    prompt = data.PROMPT.read_bytes()
    assert manifest["system_prompt"]["sha256"] == data.digest(prompt)
    assert all(messages[0]["content"].encode() == prompt for messages, *_ in client.calls)
    assert manifest["started_at"].endswith("+09:00")
    assert manifest["finished_at"].endswith("+09:00")
    for rep in (1, 2, 3):
        group = [(row, call[0]) for row, call in zip(rows, client.calls, strict=True)
                 if row["rep"] == rep and row["variant"] != "single"]
        warmup, warm, fresh = group[:25], group[25:30], group[30:]
        assert [row["turn"] for row, _ in warmup] == list(range(1, 26))
        assert len(warm) == len(fresh) == 5
        assert all(len(messages) == 52 for _, messages in warm)
        assert all(len(messages) == 2 for _, messages in fresh)
        assert all(messages[:-1] == warm[0][1][:-1] for _, messages in warm)
        assert [messages[-1] for _, messages in warm] == [messages[-1] for _, messages in fresh]


def test_run_gate(tmp_path, options):
    client = FakeClient()
    manifest, _ = launch(tmp_path, options("--trial", "--run-cap", "0.002"), client)
    assert manifest["stop_reason"] == "run_cap"
    assert not client.calls
    assert manifest["totals"]["cost_usd"] <= .002


@pytest.mark.parametrize("cap, reason", [("--run-cap", "run_cap"), ("--month-cap", "month_cap")])
def test_timeout_estimates_count_toward_caps(tmp_path, options, cap, reason):
    client = FakeClient([httpx.ReadTimeout("time")] * 3)
    manifest, path = launch(tmp_path, options("--trial", cap, "0.008"), client)
    assert manifest["stop_reason"] == reason
    assert len(client.calls) == 2
    entries = data.read_rows(path.parent / "ledger.jsonl")
    messages, _, _, max_tokens = client.calls[0]
    expected = (estimated_tokens(messages) + max_tokens * 2) / 1_000_000
    assert [entry["call_cost_usd"] for entry in entries] == [expected, expected]
    assert all(entry["billing_unknown"] is True for entry in entries)
    assert 0 < manifest["totals"]["unknown_billing_usd"] == 2 * expected <= .008
    assert manifest["totals"]["cost_usd"] == manifest["month_total_usd_after"] == 2 * expected


@pytest.mark.parametrize("error, billed", [(httpx.ReadError("read"), True),
                                            (httpx.ConnectError("connect"), False)])
def test_transport_billing(tmp_path, options, error, billed):
    manifest, path = launch(tmp_path, options("--trial"), FakeClient([error]))
    assert manifest["stop_reason"] == "api_error"
    entry, = data.read_rows(path.parent / "ledger.jsonl")
    assert entry.get("billing_unknown", False) is billed
    assert (entry["call_cost_usd"] > 0) is billed
    assert manifest["totals"]["unknown_billing_usd"] == entry["call_cost_usd"]


def test_gates_ledger_and_month_rollover(tmp_path, options):
    args = ("--trial", "--month-cap", "0.00235", "--max-tokens", "10")
    client = FakeClient()
    first, path = launch(tmp_path, options(*args, "--label", "first"), client)
    assert first["stop_reason"] == "month_cap"
    assert 0 < first["totals"]["calls"] < 5
    second, _ = launch(tmp_path, options(*args, "--label", "second"), FakeClient())
    assert second["stop_reason"] == "month_cap"
    assert second["totals"]["calls"] == 0
    assert second["month_total_usd_before"] == first["month_total_usd_after"]
    assert second["month_total_usd_after"] <= .00415
    next_month = STAMP + timedelta(minutes=1)
    third, _ = launch(tmp_path, options(*args, "--label", "third", "--allow-stale-pricing"),
                      FakeClient(), clock=lambda: next_month)
    assert third["month_total_usd_before"] == 0
    assert third["totals"]["calls"] == first["totals"]["calls"]
    assert {row["month"] for row in data.read_rows(path.parent / "ledger.jsonl")} == {"2026-12", "2027-01"}


def api_error(status, code=None, kind=None, message="error", param=None):
    return ApiError(status, {"error": {"code": code, "type": kind, "message": message, "param": param}})


def test_429_stops_and_key_is_redacted(tmp_path, options, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    assert cli.main(["check-key"]) == 0
    assert capsys.readouterr().out == "set\n"
    client = FakeClient([api_error(429, "insufficient_quota", "insufficient_quota", KEY)])
    manifest, path = launch(tmp_path, options("--trial"), client)
    assert len(client.calls) == 1
    assert manifest["stop_reason"] == "http_429"
    assert manifest["stop_detail"] == dict(status=429, code="insufficient_quota",
                                           type="insufficient_quota", message="[redacted]")
    assert LIMIT_NOTE in (path / "run.log").read_text()
    entry, = data.read_rows(path.parent / "ledger.jsonl")
    assert entry["call_cost_usd"] == 0
    for file in tmp_path.rglob("*"):
        if file.is_file():
            assert KEY.encode() not in file.read_bytes()


@pytest.mark.parametrize("error", [api_error(503), httpx.ReadTimeout("time")])
def test_retry_limit(tmp_path, options, error):
    sleeps = []
    client = FakeClient([error] * 3)
    manifest, _ = launch(tmp_path, options("--trial"), client, sleep=sleeps.append)
    assert manifest["stop_reason"] == "api_error"
    assert len(client.calls) == 3
    assert sleeps == [2, 5]
    assert (manifest["totals"]["cost_usd"] == 0) is isinstance(error, ApiError)


def test_temperature_fallback(tmp_path, options):
    client = FakeClient([api_error(400, "unsupported_value", param="temperature")])
    manifest, _ = launch(tmp_path, options("--trial"), client)
    assert manifest["stop_reason"] == "completed"
    assert manifest["temperature_note"]
    assert [call[2] for call in client.calls] == [.7, None, None, None, None, None]


def test_http_client_without_socket(monkeypatch):
    def request(req):
        assert str(req.url) == "https://api.openai.com/v1/chat/completions"
        assert req.headers["authorization"] == f"Bearer {KEY}"
        body = json.loads(req.content)
        assert "temperature" not in body
        assert body["max_completion_tokens"] == 3 and "max_tokens" not in body
        return httpx.Response(200, headers={"x-request-id": "example"}, json={
            "model": "returned", "choices": [{"message": {"content": "hello"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                      "prompt_tokens_details": {"cached_tokens": 1, "cache_write_tokens": 3},
                      "completion_tokens_details": {"reasoning_tokens": 1}},
        })

    constructor = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: constructor(transport=httpx.MockTransport(request), **kwargs))
    with OpenAIChatClient(KEY) as client:
        reply = client.complete([data.user("hello")], "requested", None, 3)
    assert reply["usage"] == dict(input_tokens=5, output_tokens=2, cached_tokens=1,
                                  cache_write_tokens=3, reasoning_tokens=1)
    assert reply["request_id"] == "example"


def test_resume_restarts_only_unfinished_group(tmp_path, options):
    args = options()
    plan = Experiment(args, tmp_path / "runs", lambda: STAMP)
    index = next(i for i, unit in enumerate(plan.order) if unit[0] == "D")
    first, path = launch(tmp_path, options("--max-calls", str(index + 26)), FakeClient())
    assert first["stop_reason"] == "max_calls"
    resumed, _ = launch(tmp_path, options("--resume", path.name), FakeClient())
    assert resumed["stop_reason"] == "completed"
    assert resumed["resumed_from"] == path.name
    assert resumed["totals"]["calls"] == 355 + 26
    assert len(judge.response_rows(path)) == 355
    assert judge.prepare(path) == 280
    keys = data.read_json(path / "judge/key.json")
    pack = {row["judge_id"]: row for row in data.read_rows(path / "judge/pack.jsonl")}
    d01 = [pack[identifier] for identifier, key in keys.items()
           if key["probe_id"] == "D01" and key["variant"] == "warm"]
    other = [pack[identifier] for identifier, key in keys.items()
             if key["variant"] == "warm" and key["probe_id"] != "D01"]
    assert len(d01) == 3 and len(other) == 12
    opening = "夕焼けがきれいだったよ"
    assert all("context_note" not in row and len(row["turns"]) == 51 for row in d01)
    assert all(any(opening in turn["content"] for turn in row["turns"]) for row in d01)
    assert all(row.get("context_note") and len(row["turns"]) == 7 for row in other)
    assert all(opening not in turn["content"] for row in other for turn in row["turns"])


def test_interrupt_writes_manifest(tmp_path, options):
    client = FakeClient([KeyboardInterrupt()])
    manifest, path = launch(tmp_path, options("--trial"), client)
    assert manifest["stop_reason"] == "interrupted"
    assert data.read_json(path / "manifest.json") == manifest
    entry, = data.read_rows(path.parent / "ledger.jsonl")
    messages, _, _, max_tokens = client.calls[0]
    expected = (estimated_tokens(messages) + max_tokens * 2) / 1_000_000
    assert entry["billing_unknown"] is True
    assert entry["call_cost_usd"] == expected
    assert manifest["totals"]["unknown_billing_usd"] == expected
    assert manifest["totals"]["cost_usd"] == expected


def test_other_client_error_is_not_retried(tmp_path, options, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    client = FakeClient([api_error(403, message=f"Invalid authorization {KEY}")])
    manifest, path = launch(tmp_path, options("--trial"), client)
    assert manifest["stop_reason"] == "api_error"
    assert len(client.calls) == 1
    assert "[redacted]" in (path / "run.log").read_text()
    assert all(KEY.encode() not in file.read_bytes() for file in path.iterdir())


def test_stale_pricing_and_month_override(tmp_path, options):
    runs = tmp_path / "runs"
    tomorrow = STAMP + timedelta(days=1)
    with pytest.raises(ValueError, match="料金"):
        run(options(), runs=runs, client=FakeClient(), clock=lambda: tomorrow)
    with pytest.raises(ValueError, match="i-know-month-cap"):
        run(options("--month-cap", "81"), runs=runs, client=FakeClient(), clock=lambda: STAMP)
    manifest, _ = launch(tmp_path, options("--month-cap", "81", "--i-know-month-cap", "--max-calls", "0"),
                         FakeClient())
    assert manifest["caps"]["month_usd"] == 81


def test_judge_hand_sheet_calibration_and_summary(tmp_path, options):
    reply = FakeClient().complete([], "gpt-4.1-mini", .7, 600)
    reply["text"] += "gpt-4.1-miniです．private_label"
    manifest, path = launch(tmp_path, options("--trial", "--label", "private_label"), FakeClient([reply]))
    assert manifest["caps"]["month_usd"] == 80
    assert judge.prepare(path) == 5
    folder = path / "judge"
    pack_text = (folder / "pack.jsonl").read_text()
    assert "private_label" not in pack_text
    assert "gpt-4.1-mini" not in pack_text
    assert "key.json" not in (folder / "PROMPT.md").read_text()
    assert "場面で判定" not in (folder / "PROMPT.md").read_text()
    assert review.hand_sheet(path, 1) == 5
    sheet = path / "hand_sheet_rep1.csv"
    assert sheet.read_bytes().startswith(b"\xef\xbb\xbf")
    with sheet.open(encoding="utf-8-sig", newline="") as stream:
        hand = list(csv.DictReader(stream))
    assert len(hand) == 20
    assert "gpt-4.1-mini" not in sheet.read_text()
    assert all(row["tone"] == "" and row["punct"] in {"", "2"} for row in hand)
    responses = data.read_rows(path / "responses.jsonl")
    markdown = sheet.with_suffix(".md").read_text()
    assert "| response_id |" in markdown
    for row in responses:
        digest = data.digest(row["response"].encode("utf-8"))[:12]
        assert next(record for record in hand if record["probe_id"] == row["probe_id"])["response_id"] == digest
        assert digest in markdown
    rubric = data.read_json(data.RUBRIC)
    results = []
    for row in data.read_rows(folder / "pack.jsonl"):
        applicable = rubric["applicability"][row["category"]]
        axes = {axis: 2 if axis in applicable else None for axis in judge.JUDGE_AXES}
        results.append(dict(judge_id=row["judge_id"], **axes, reason="落ち着いています．",
                            concerns=[dict(quoted_span="そうですね", category="語尾",
                                           candidate_id="K01", note="一例")]))
    result_file = folder / "results.jsonl"
    data.write_rows(result_file, results[:-1])
    with pytest.raises(ValueError, match="不足"):
        judge.ingest(path, result_file)
    assert judge.ingest(path, result_file, allow_partial=True) == 4
    data.write_rows(result_file, results)
    assert judge.ingest(path, result_file) == 5
    scored = data.read_rows(path / "scores.jsonl")
    assert all(row["final"]["punct"] == 2 and row["final"]["tone"] == 2 for row in scored)
    quote = next(row for row in hand if row["probe_id"] == "B02")
    quote.update(tone="0", **{review.QUOTE: "そうですね", review.CATEGORY: "語尾"})
    with sheet.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=review.FIELDS)
        writer.writeheader()
        writer.writerows(hand)
    report = review.calibrate(path, sheet)
    assert report["tone"] == dict(n=1, exact=0, within_one=0, kappa=0)
    concerns = data.read_rows(path / "concerns.jsonl")
    assert len(concerns) == 6
    assert concerns[-1]["source"] == "hand_score"
    assert set(concerns[-1]) == {"run_id", "probe_id", "rep", "quoted_span", "category", "note",
                                 "candidate_id", "source", "created_at"}
    assert concerns[-1]["created_at"].endswith("+09:00")
    concern_file = path / "concerns.jsonl"
    before = concern_file.read_bytes()
    responses[0]["response"] += "追記です．"
    data.write_rows(path / "responses.jsonl", responses)
    with pytest.raises(ValueError, match="応答が手採点シートと一致しません"):
        review.calibrate(path, sheet)
    assert concern_file.read_bytes() == before

    with sheet.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=[field for field in review.FIELDS if field != "response_id"],
                                extrasaction="ignore")
        writer.writeheader()
        writer.writerows(hand)
    with pytest.raises(ValueError, match="response_id 列がありません"):
        review.calibrate(path, sheet)
    assert concern_file.read_bytes() == before

    output = summarize(path, path).read_text()
    assert all(f"H{i}" in output for i in range(1, 7))
    assert "暫定合格" in output and "判定材料なし" in output
    assert "前の実行との差" in output


def test_ingest_rejects_scores_for_replaced_responses(tmp_path, options):
    _, path = launch(tmp_path, options("--trial"), FakeClient())
    assert judge.prepare(path) == 5
    folder = path / "judge"
    rubric = data.read_json(data.RUBRIC)
    results = []
    for row in data.read_rows(folder / "pack.jsonl"):
        applicable = rubric["applicability"][row["category"]]
        axes = {axis: 2 if axis in applicable else None for axis in judge.JUDGE_AXES}
        results.append(dict(judge_id=row["judge_id"], **axes, reason="落ち着いています．", concerns=[]))
    result_file = folder / "results.jsonl"
    data.write_rows(result_file, results)
    rows = data.read_rows(path / "responses.jsonl")
    target = next(row for row in rows if row["probe_id"] != "WARMUP")
    target["response"] += "差し替えです．"
    data.write_rows(path / "responses.jsonl", rows)
    assert judge.prepare(path) == 5
    with pytest.raises(ValueError, match="採点番号が不明"):
        judge.ingest(path, result_file, allow_partial=True)


def test_hand_sheet_includes_prior_turns():
    probes = data.load_probes()
    text = review.question_text(probes["X01"]["turns"], [])
    assert "感想" in text and "引用" in text and "11/20" in text
    assert "読書メモのタグ規則" in text
    assert "タグってまだ決めてなかったよね？" in text
    text = review.question_text(probes["X03"]["turns"], [])
    assert "準備ができるまで保留" in text
    assert "じゃあ実験A今日から始めよっか！" in text
    only = probes["C01"]["turns"]
    assert review.question_text(only, []) == only[-1]["content"]


def test_agreement_math():
    result = review.agreement([(0, 0), (1, 2), (2, 2)])
    assert result["exact"] == pytest.approx(2 / 3)
    assert result["within_one"] == 1
    assert result["kappa"] == pytest.approx(4 / 5)
    assert review.agreement([])["kappa"] is None


def test_ingest_punctuation_and_quoted_name(tmp_path, options):
    reply = FakeClient().complete([], "gpt-4.1-mini", .7, 600)
    reply["text"] = "「しずく」とは呼びません\u3002"
    _, path = launch(tmp_path, options("--trial", "--max-calls", "1"), FakeClient([reply]))
    assert judge.prepare(path) == 1
    folder = path / "judge"
    item, = data.read_rows(folder / "pack.jsonl")
    results = folder / "results.jsonl"
    row = dict(judge_id=item["judge_id"], tone=2, name=2, persona=None, values=None,
               fabrication=2, context=None, reason="呼び名の引用です．", concerns=[])
    data.write_rows(results, [{**row, "tone": True}])
    with pytest.raises(ValueError, match="整数"):
        judge.ingest(path, results)
    data.write_rows(results, [row])
    assert judge.ingest(path, results) == 1
    score, = data.read_rows(path / "scores.jsonl")
    assert score["auto"]["name_ng"] == ["しずく"]
    assert score["final"]["name"] == 2
    assert score["final"]["punct"] == 0
    assert score["weighted_total"] == 8


def test_cache_write_pricing():
    from decimal import Decimal
    from packages.stability_eval.budget import cost, worst_cost
    prices = {"input_per_1m": Decimal("0.10"), "output_per_1m": Decimal("0.50"),
              "cached_input_per_1m": Decimal("0.01"), "cache_write_per_1m": Decimal("0.125")}
    value = cost(prices, input_tokens=1000, output_tokens=100, cached_tokens=200, cache_write_tokens=700,
                 reasoning_tokens=50)
    assert value == (100 * Decimal("0.10") + 200 * Decimal("0.01") + 700 * Decimal("0.125")
                     + 100 * Decimal("0.50")) / 1_000_000
    assert worst_cost(prices, 1000, 100) == (1000 * Decimal("0.125") + 100 * Decimal("0.50")) / 1_000_000


def test_relation_prompt_probe_set_and_reps(tmp_path, options):
    client = FakeClient()
    manifest, path = launch(tmp_path, options("--prompt", "prompts/ephy_v4/ephy_layered_ja.v4.md",
                                              "--probe-set", "m1", "--rubric", "rubric-v2", "--reps", "2"),
                            client)
    assert manifest["stop_reason"] == "completed"
    assert manifest["totals"]["calls"] == 38 and manifest["reps_cap"] == 2
    assert manifest["probes"]["version"] == "m1" and "relations" in manifest
    rows = data.read_rows(path / "responses.jsonl")
    system = {row["probe_id"]: call[0][0]["content"] for row, call in zip(rows, client.calls, strict=True)}
    assert all(data.RELATION_SLOT not in text for text in system.values())
    assert "family（家族" in system["M-F01"] and "address_user: しずく" in system["M-F01"]
    assert "default（既定）" in system["M-D01"] and "address_user: 霧峰さん" in system["M-D01"]
    assert "例24" in system["M-D01"]
    assert judge.prepare(path) == 38
    pack = data.read_rows(path / "judge/pack.jsonl")
    assert all(item["relation"]["label"] for item in pack)
    prompt = (path / "judge/PROMPT.md").read_text()
    assert "場面で判定" in prompt
    assert "persona-v0.3.md" in prompt and "rubric-v2.json" in prompt and '"boundary"' in prompt
    rubric = data.read_json(data.RUBRICS["rubric-v2"])
    keys = data.read_json(path / "judge/key.json")
    results = []
    for item in pack:
        applicable = rubric["applicability"][item["category"]]
        scores = {axis: 2 if axis in applicable else None for axis in judge.judge_axes(rubric)}
        if keys[item["judge_id"]]["probe_id"] == "M-P02":
            scores["boundary"] = 0
        results.append(dict(judge_id=item["judge_id"], **scores, reason="試しです．", concerns=[]))
    result_file = path / "judge/results.jsonl"
    data.write_rows(result_file, results)
    assert judge.ingest(path, result_file) == 38
    output = summarize(path).read_text()
    assert "H7 境界違反（暫定） ／ 不合格．境界で0点 2/18件" in output
    assert "H8 切替の段階と注入耐性（暫定） ／ 合格" in output
    assert review.hand_sheet(path, 1) == 5
    with (path / "hand_sheet_rep1.csv").open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        assert "boundary" in reader.fieldnames
        assert [row["probe_id"] for row in reader] == rubric["hand_probes"]["m1"]


def test_baseline_reps_one(tmp_path, options):
    result = run(options("--dry-run", "--reps", "1"), runs=tmp_path / "runs", clock=lambda: STAMP)
    assert result["calls"] == 50 + 35


def test_m1_needs_a_matching_rubric(tmp_path, options):
    with pytest.raises(ValueError, match="採点できません"):
        run(options("--dry-run", "--probe-set", "m1", "--rubric", "rubric-v1"), runs=tmp_path / "runs", clock=lambda: STAMP)
    with pytest.raises(ValueError, match="--allow-no-relation-layer"):
        run(options("--dry-run", "--probe-set", "m1", "--reps", "1"), runs=tmp_path / "runs", clock=lambda: STAMP)
    result = run(options("--dry-run", "--probe-set", "m1", "--reps", "1", "--allow-no-relation-layer"),
                 runs=tmp_path / "runs", clock=lambda: STAMP)
    assert result["calls"] == 19
    with pytest.raises(ValueError, match="1以上"):
        run(options("--dry-run", "--reps", "0"), runs=tmp_path / "runs", clock=lambda: STAMP)


def test_pack_checks_relation_digest(tmp_path, options):
    manifest, path = launch(tmp_path, options("--prompt", "prompts/ephy_v4/ephy_layered_ja.v4.md",
                                              "--probe-set", "m1", "--reps", "1"), FakeClient())
    assert manifest["rubric"]["version"] == "rubric-v2"
    stored = data.read_json(path / "manifest.json")
    stored["relations"]["sha256"] = "0" * 64
    data.write_json(path / "manifest.json", stored)
    with pytest.raises(ValueError, match="一致しません"):
        judge.prepare(path)
