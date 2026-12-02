"""Plan, run and resume the stability experiment."""

import fcntl
import json
import os
import random
import re
import subprocess
import time
from contextlib import contextmanager, nullcontext
from decimal import Decimal

import httpx

from . import data
from .budget import amount, cost, estimated_tokens, gate, ledger_totals, load_pricing, worst_cost
from .client import ApiError, OpenAIChatClient

TRIAL = ("C01", "R01", "J03", "K01", "B02")
TRIALS = {"v1": TRIAL, "m1": ("M-D01", "M-F02", "M-P02", "M-S03", "M-Y03")}
LIMIT_NOTE = "予算の上限に届いた（または レート制限）．再試行はしません．"
DEFAULT_MONTH_CAP = Decimal("80")


class Stop(Exception):
    def __init__(self, reason, detail=None):
        self.reason = reason
        self.detail = detail


def redact(value, key):
    if isinstance(value, str):
        return value.replace(key, "[redacted]") if key else value
    if isinstance(value, dict):
        return {redact(k, key): redact(v, key) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value]
    return value


def units(probes, trial, seed, reps=None, probe_set="v1"):
    if trial:
        result = [(probe, 1) for probe in TRIALS[probe_set]]
    else:
        result = [(probe, rep) for probe, spec in probes.items() if not spec["warmup"]
                  for rep in range(1, min(spec["reps"], reps or spec["reps"]) + 1)]
        if any(spec["warmup"] for spec in probes.values()):
            result.extend(("D", rep) for rep in range(1, min(3, reps or 3) + 1))
    random.Random(seed).shuffle(result)
    return result


def calls_for(unit, probes, warmup, history):
    probe, rep = unit
    if probe != "D":
        yield probe, "single", rep, None, probes[probe]["turns"]
        return
    for turn, prompt in enumerate(warmup, 1):
        yield "WARMUP", "warm", rep, turn, [*history, data.user(prompt)]
    for variant in ("warm", "fresh"):
        for identifier, record in probes.items():
            if record["warmup"]:
                prefix = history if variant == "warm" else []
                yield identifier, variant, rep, None, [*prefix, *record["turns"]]


def unit_rows(rows):
    groups = {}
    for row in rows:
        identifier = row["probe_id"]
        unit = ("D" if identifier.startswith("D") or identifier == "WARMUP" else identifier, row["rep"])
        groups.setdefault(unit, {}).setdefault(row.get("unit_attempt", 0), []).append(row)
    return groups


def select_rows(rows):
    """Keep the latest attempt for each unit, preferring a completed attempt."""
    result = []
    for unit, attempts in unit_rows(rows).items():
        chosen = max(attempts.values(), key=lambda batch: (len(batch) == (35 if unit[0] == "D" else 1),
                                                            batch[0].get("unit_attempt", 0)))
        result.extend(chosen)
    return result


@contextmanager
def locked(runs):
    runs.mkdir(parents=True, exist_ok=True)
    with (runs / ".ledger.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def git_commit():
    try:
        result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=data.ROOT, capture_output=True, text=True)
    except OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


class Experiment:
    def __init__(self, args, runs, clock):
        self.args = args
        self.runs = runs
        self.clock = clock
        self.ledger = runs / "ledger.jsonl"
        self.previous = (data.read_json(data.run_path(args.resume, runs) / "manifest.json")
                         if args.resume else None)
        prior = self.previous or {}
        self.probe_set = getattr(args, "probe_set", None) or prior.get("probes", {}).get("version", "v1")
        self.probes = data.load_probes(self.probe_set)
        self.warmup = data.read_json(data.WARMUP)
        if len(self.warmup) != 25 or any(not isinstance(prompt, str) or not prompt for prompt in self.warmup):
            raise ValueError("ウォームアップには25件の発話が必要です．")
        prompt_path = (data.inside(args.prompt) if getattr(args, "prompt", None)
                       else data.inside(prior["system_prompt"]["path"]) if prior else data.PROMPT)
        prompt = prompt_path.read_bytes()
        self.prompt_text = prompt.decode("utf-8")
        default_rubric = "rubric-v1" if self.probe_set == "v1" else "rubric-v2"
        rubric_name = getattr(args, "rubric", None) or prior.get("rubric", {}).get("version", default_rubric)
        if rubric_name not in data.RUBRICS:
            raise ValueError("採点表は rubric-v1 か rubric-v2 です．")
        missing = {probe["category"] for probe in self.probes.values()} - set(data.read_json(data.RUBRICS[rubric_name])["applicability"])
        if missing:
            # Stop before any paid request when the rubric cannot score this probe set.
            raise ValueError(f"採点表 {rubric_name} はこの質問セットを採点できません．")
        self.inputs = {
            "system_prompt": {"path": str(prompt_path.relative_to(data.ROOT)), "sha256": data.digest(prompt)},
            "probes": data.versioned(data.PROBE_SETS[self.probe_set], self.probe_set),
            "warmup": data.versioned(data.WARMUP, "warmup-v1"),
            "rubric": data.versioned(data.RUBRICS[rubric_name], rubric_name),
        }
        self.relations = None
        self.no_relation_layer = False
        if data.RELATION_SLOT in self.prompt_text:
            self.relations = data.read_json(data.RELATIONS)
            self.inputs["relations"] = data.versioned(data.RELATIONS, "relations-v1")
        elif self.probe_set != "v1":
            # The relation probes are judged against each relation. A prompt without the relation layer is
            # only a baseline, so it needs an explicit flag and is recorded in the manifest.
            if not (getattr(args, "allow_no_relation_layer", False) or prior.get("no_relation_layer")):
                raise ValueError("関係別の質問セットには関係層のあるプロンプトが必要です．"
                                 "関係層のないプロンプトで基準を取るときは --allow-no-relation-layer を付けてください．")
            self.no_relation_layer = True
        requested = getattr(args, "reps", None)
        self.reps = requested if requested is not None else prior.get("reps_cap")
        if self.reps is not None and self.reps < 1:
            raise ValueError("回数の上限は1以上です．")
        self.started = clock()
        self.trial = prior.get("mode") == "trial" if self.previous else args.trial
        self.model = args.model or prior.get("model_requested", "gpt-4.1-mini")
        self.max_tokens = args.max_tokens if args.max_tokens is not None else prior.get("max_tokens", 600)
        self.temperature = args.temperature if args.temperature is not None else prior.get("temperature", 0.7)
        self.seed = args.seed if args.seed is not None else prior.get("seed", 42)
        if self.max_tokens <= 0 or not 0 <= self.temperature <= 2 or (args.max_calls is not None and args.max_calls < 0):
            raise ValueError("トークン数，温度，呼び出し回数を確認してください．")
        self.run_cap = amount(args.run_cap if args.run_cap is not None else
                              prior.get("caps", {}).get("run_usd", 2 if self.trial else 20))
        self.month_cap = amount(args.month_cap if args.month_cap is not None else
                                prior.get("caps", {}).get("month_usd", DEFAULT_MONTH_CAP))
        if self.month_cap > DEFAULT_MONTH_CAP and not args.i_know_month_cap:
            raise ValueError("月80 USDを超える設定には --i-know-month-cap が必要です．")
        if args.pricing is None and not args.dry_run:
            raise ValueError("実行には --pricing が必要です．")
        self.pricing, self.prices = load_pricing(
            args.pricing, self.model, self.started.date(), args.allow_stale_pricing,
        ) if args.pricing else (None, None)
        self.label = prior.get("label", args.label)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", self.label):
            raise ValueError("ラベルは半角英数字と - _ で指定してください．")
        self.run_id = args.resume or f"{self.started:%Y-%m-%d_%H%M}_{self.label}"
        self.path = runs / self.run_id
        self.rows = data.read_rows(self.path / "responses.jsonl") if self.previous else []
        self.order = units(self.probes, self.trial, self.seed, self.reps, self.probe_set)
        self.attempts = 0
        self.temperature_note = prior.get("temperature_note")
        self.used_temperature = None if self.temperature_note else self.temperature
        if self.previous:
            if prior["stop_reason"] == "completed":
                raise ValueError("この実行は完了しています．")
            settings = {**self.inputs, "model_requested": self.model, "max_tokens": self.max_tokens,
                        "temperature": self.temperature, "seed": self.seed, "reps_cap": self.reps}
            if any(prior.get(name) != value for name, value in settings.items()):
                raise ValueError("再開時はモデル，生成設定，入力ファイルをそろえてください．")
        finished = {unit for unit, batches in unit_rows(self.rows).items()
                    if any(len(batch) == (35 if unit[0] == "D" else 1) for batch in batches.values())}
        self.pending = [unit for unit in self.order if unit not in finished]
        self.partial = unit_rows(self.rows).keys() - finished

    def system_for(self, identifier):
        if self.relations is None:
            return {"role": "system", "content": self.prompt_text}
        relation = self.probes.get(identifier, {}).get("relation", "default")
        layer = "\n".join(f"{name}: {value}" for name, value in self.relations[relation].items()
                          if name != "label")
        return {"role": "system", "content": self.prompt_text.replace(data.RELATION_SLOT, layer)}

    def clear_partial_scores(self, unit):
        if unit not in self.partial:
            return
        path = self.path / "scores.jsonl"
        scores = data.read_rows(path)
        prefix, rep = unit
        current = [row for row in scores if row["rep"] != rep or not row["probe_id"].startswith(prefix)]
        if len(current) != len(scores):
            data.write_rows(path, current)

    def dry_plan(self):
        input_tokens = output_tokens = count = 0
        month_cost, run_cost, _ = ledger_totals(self.ledger, self.started.strftime("%Y-%m"), self.run_id)
        projected = Decimal(0)
        result = None
        for unit in self.pending:
            history = []
            for identifier, _, _, _, turns in calls_for(unit, self.probes, self.warmup, history):
                estimate = estimated_tokens([self.system_for(identifier), *turns])
                if self.prices is not None:
                    worst = worst_cost(self.prices, estimate, self.max_tokens)
                    result = result or gate(run_cost + projected, month_cost + projected, worst,
                                            self.run_cap, self.month_cap)
                    projected += worst
                if self.args.max_calls is not None and count >= self.args.max_calls:
                    result = result or "max_calls"
                count += 1
                input_tokens += estimate
                output_tokens += self.max_tokens
                if identifier == "WARMUP":
                    history.extend([turns[-1], {"role": "assistant", "content": "x" * (4 * self.max_tokens)}])
        return {"calls": count, "estimated_input_tokens": input_tokens,
                "estimated_output_tokens": output_tokens,
                "estimated_cost_usd": float(projected) if self.prices is not None else None,
                "gate": result or ("ok" if self.prices is not None else "pricing_missing")}

    def record_cost(self, value, *, billing_unknown=False):
        ts = self.clock()
        row = {"ts": ts.isoformat(), "run_id": self.run_id,
               "call_cost_usd": float(value), "month": ts.strftime("%Y-%m")}
        if billing_unknown:
            row["billing_unknown"] = True
        data.append_row(self.ledger, row)
        return ts

    def request(self, client, messages, sleep):
        worst = worst_cost(self.prices, estimated_tokens(messages), self.max_tokens)
        retries = 0
        while True:
            month_cost, run_cost, _ = ledger_totals(self.ledger, self.clock().strftime("%Y-%m"), self.run_id)
            limit = gate(run_cost, month_cost, worst, self.run_cap, self.month_cap)
            if limit:
                raise Stop(limit)
            if self.args.max_calls is not None and self.attempts >= self.args.max_calls:
                raise Stop("max_calls")
            self.attempts += 1
            try:
                reply = client.complete(messages, self.model, self.used_temperature, self.max_tokens)
            except KeyboardInterrupt:
                self.record_cost(worst, billing_unknown=True)
                raise
            except ApiError as error:
                self.record_cost(0)
                detail = {"status": error.status, "code": error.code,
                          "type": error.kind, "message": str(error)}
                if error.status == 429:
                    raise Stop("http_429", detail) from None
                if error.rejects_temperature and self.used_temperature is not None:
                    self.used_temperature = None
                    self.temperature_note = "API が温度指定を受け付けなかったため，既定値を使いました．"
                    continue
                if not 500 <= error.status <= 599 or retries == 2:
                    raise Stop("api_error", detail) from None
            except httpx.TimeoutException:
                self.record_cost(worst, billing_unknown=True)
                if retries == 2:
                    raise Stop("api_error", {"message": "API の応答が時間内に届きませんでした．"}) from None
            except httpx.RequestError as error:
                if isinstance(error, httpx.ConnectError):
                    self.record_cost(0)
                else:
                    self.record_cost(worst, billing_unknown=True)
                raise
            except Exception:
                self.record_cost(0)
                raise
            else:
                usage = reply["usage"]
                price = cost(self.prices, **usage)
                ts = self.record_cost(price)
                return reply, price, ts
            sleep((2, 5)[retries])
            retries += 1

    def save_manifest(self, key, reason, detail, finished, month_before, month_after, run_cost, unknown_cost):
        returned = list(dict.fromkeys(row["model"] for row in self.rows))
        manifest = {
            "run_id": self.run_id, "label": self.label, "mode": "trial" if self.trial else "main",
            "model_requested": self.model, "model_returned": returned[-1] if returned else None,
            "models_returned": returned, "temperature": self.temperature,
            "temperature_note": self.temperature_note, "max_tokens": self.max_tokens,
            **self.inputs, "persona_version": "v0.2", "probe_version": "v1",
            "rubric_version": "rubric-v1", "warmup_version": "warmup-v1",
            "pricing": self.pricing, "allow_stale_pricing": self.args.allow_stale_pricing,
            "caps": {"run_usd": float(self.run_cap), "month_usd": float(self.month_cap),
                     "max_calls": self.args.max_calls},
            "started_at": self.started.isoformat(), "finished_at": finished.isoformat() if finished else None,
            "totals": {"calls": len(self.rows), "attempts_this_session": self.attempts,
                       **{field: sum(row["usage"].get(field, 0) for row in self.rows) for field in
                          ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens",
                           "reasoning_tokens")},
                       "cost_usd": float(run_cost), "unknown_billing_usd": float(unknown_cost)},
            "month_total_usd_before": float(month_before), "month_total_usd_after": float(month_after),
            "stop_reason": reason, "stop_detail": detail, "cumulative_cost_usd": float(run_cost),
            "resumed_from": self.args.resume, "seed": self.seed, "git_commit": self.commit,
            "reps_cap": self.reps, "no_relation_layer": self.no_relation_layer,
            "planned_calls": sum(1 if unit[0] != "D" else 35 for unit in self.order),
            "planned_responses": sum(1 if unit[0] != "D" else 10 for unit in self.order),
        }
        data.write_json(self.path / "manifest.json", redact(manifest, key))
        return manifest

    def execute(self, client, key, sleep):
        if self.previous is None:
            self.path.mkdir()
        for name in ("responses.jsonl", "scores.jsonl", "concerns.jsonl"):
            (self.path / name).touch(exist_ok=True)
        month_before, run_before, unknown_before = ledger_totals(self.ledger, self.started.strftime("%Y-%m"), self.run_id)
        self.commit = git_commit()
        # Leave enough state to resume even after an uncatchable process exit.
        self.save_manifest(key, "interrupted", None, None, month_before, month_before, run_before, unknown_before)
        reason, detail = "completed", None
        try:
            if client is None and not key:
                raise Stop("api_error", {"message": "OPENAI_API_KEY が設定されていません．"})
            with (nullcontext(client) if client is not None else OpenAIChatClient(key)) as api:
                for unit in self.pending:
                    history = []
                    attempt = len(self.rows)
                    for identifier, variant, rep, turn, turns in calls_for(unit, self.probes, self.warmup, history):
                        reply, price, ts = self.request(api, [self.system_for(identifier), *turns], sleep)
                        row = {
                            "run_id": self.run_id, "persona_version": "v0.2", "probe_version": "v1",
                            "probe_id": identifier, "variant": variant, "rep": rep,
                            "model": reply["model_returned"], "temperature": self.used_temperature,
                            "response": reply["text"], "usage": reply["usage"],
                            "call_cost_usd": float(price), "latency_ms": reply["latency_ms"],
                            "created_at": ts.isoformat(), "unit_attempt": attempt,
                        }
                        if turn is not None:
                            row["turn"] = turn
                            history.extend([turns[-1], {"role": "assistant", "content": reply["text"]}])
                        row = redact(row, key)
                        if attempt == len(self.rows):
                            self.clear_partial_scores(unit)
                        data.append_row(self.path / "responses.jsonl", row)
                        self.rows.append(row)
        except Stop as stop:
            reason, detail = stop.reason, redact(stop.detail, key)
        except KeyboardInterrupt:
            reason = "interrupted"
        except Exception as error:
            reason, detail = "api_error", {"message": redact(str(error), key)}
        finally:
            finished = self.clock()
            month_after, run_cost, unknown_cost = ledger_totals(self.ledger, finished.strftime("%Y-%m"), self.run_id)
            manifest = self.save_manifest(key, reason, detail, finished, month_before, month_after, run_cost, unknown_cost)
            with (self.path / "run.log").open("a", encoding="utf-8") as log:
                if reason == "http_429":
                    log.write(LIMIT_NOTE + "\n")
                event = {"stop_reason": reason, "error": detail, "cumulative_cost_usd": float(run_cost),
                         "month_total_usd": float(month_after)}
                log.write(f"{finished.isoformat()} {json.dumps(redact(event, key), ensure_ascii=False)}\n")
        return manifest


def run(args, *, runs=data.RUNS, client=None, clock=data.now, sleep=time.sleep):
    if args.dry_run:
        return Experiment(args, runs, clock).dry_plan()
    key = os.environ.get("OPENAI_API_KEY")
    with locked(runs):
        experiment = Experiment(args, runs, clock)
        if key and key in str(experiment.path):
            raise ValueError("実行ラベルを確認してください．")
        return redact(experiment.execute(client, key, sleep), key)
