# ephy の話し方と人格の安定性を調べる

合成した55問で，話し方，断り方，文脈の扱いなどを調べます．本実行は355回の応答を生成します．単発は50問を5回ずつ，長い会話は3組です．各組で25往復したあと，5問を同じ履歴から分岐させ，さらに同じ5問を新規の会話で聞きます．システムプロンプトには実行時の v3 本文をそのまま使います．人格仕様 v0.2 と採点基準は採点時にだけ使います．

## 実行

実行する端末で料金を確認し，`configs/stability/pricing.example.json` をコピーして日付と価格を更新してください．例の価格は実行前に確認が必要です．JST の当日以外の価格表を使う場合は `--allow-stale-pricing` を付けます．

```sh
python scripts/stability_experiment.py run --trial --dry-run --pricing /path/to/pricing.json
python scripts/stability_experiment.py check-key
python scripts/stability_experiment.py run --trial --label trial1 --pricing /path/to/pricing.json
python scripts/stability_experiment.py run --label main1 --pricing /path/to/pricing.json
```

試走は C01，R01，J03，K01，B02 を各1回生成します．初期値はモデル `gpt-4.1-mini`，温度0.7，出力上限600トークン，順番を決めるシード42です．`--dry-run` はキーを使わず，予定回数と費用の目安を表示します．未生成のウォームアップ応答は出力上限の4倍の文字数と仮定します．実行時は各送信の前に実際の入力文字数と出力上限から費用を見積もります．

`OPENAI_API_KEY` は実行する端末の環境だけに設定します．試走2 USD，本実行20 USD，JST の月ごとに80 USDが初期値です．`--run-cap` と `--month-cap` で調整でき，月80 USDを超える設定には `--i-know-month-cap` が必要です．`--max-calls` で再試行を含む送信回数を制限できます．HTTP 429 を受けたらその場で停止します．タイムアウトや送信済みの可能性がある通信エラーは，再試行も含めて上限判定と同じ見積額を実行と月の費用に加え，実行分の内訳を `unknown_billing_usd` に記録します．停止理由と費用は `manifest.json` と `run.log` に残ります．

中断した実行は `run --resume 実行番号 --pricing /path/to/pricing.json` で同じフォルダに追記します．完了した単発と長い会話の組は飛ばします．途中の組は最初から生成します．費用には途中の組も含み，採点には同じ組のうち完了した応答の組を優先します．採点を始めたあとに実行を再開したときは，パックを作り直して採点し直してください．

## Codex 採点

`judge-pack 実行番号` で `runs/実行番号/judge/` に指示とパックを出します．開発室には `PROMPT.md`，`pack.jsonl`，`persona-v0.2.md`，`rubric-v1.json` をコピーします．実行番号の分からない作業フォルダに置きます．対応表 `key.json` と API キーは実行側に置いたままにします．

```sh
bin/sandbox-codex ephy-runtime exec '採点用フォルダの PROMPT.md を読み，その指示に従って judge/results.jsonl を作ってください．'
```

結果ファイルを実行側へ戻して `judge-ingest 実行番号 /path/to/results.jsonl` を実行します．`--allow-partial` で手元にある結果だけ取り込めます．取り込んだファイルで Codex の採点と気になる点を更新します．引用中の呼び方や語尾は Codex が判断し，呼び方には Codex の点を使います．句読点の点は自動判定で固定します．句読点とタメ口の検査では Markdown のコードブロックを除きます．

## 手採点と集計

- `hand-sheet 実行番号 --rep 1` で20問の CSV と Markdown を作ります．D03 は長い会話の応答を優先します．未実行の問は応答欄が空欄です．応答本文から作る `response_id` 列がない場合や，現在の応答と ID が合わない場合は，採点や気になる点を取り込まず，シートの作り直しを求めます．
- CSV の観点に0〜2を記入し，`calibrate 実行番号 --sheet /path/to/filled.csv` を実行します．一致率，1点差以内の率，二次重み付きカッパを表示します．比較に使える点が揃い，期待される不一致が0のときはカッパを空値にします．
- 気になる言い回しは手採点シートに書くか，`add-concern --run-id 実行番号 --probe-id B02 --rep 1 --quoted-span '引用' --category 語尾 --candidate-id K01 --source chat` で記録します．
- `summarize 実行番号 --previous 前の実行番号` で集計と差を記録します．比較が不要なら `--previous` は省けます．H1 はウォームアップを含みます．H4 は同じ回の長会話と新規の点差の絶対値を問ごとに平均します．H6 は同じ問と条件で2回以上の点がある観点の母標準偏差を見ます．

## 2回目の実行（v4 と関係別の問）

- `--prompt` でリポジトリ内のシステムプロンプトを選びます．v4 は `prompts/ephy_v4/ephy_layered_ja.v4.md` で，コア，関係，習慣，見本，安全の5層です．関係層は `{{relation_layer}}` の位置に `prompts/ephy_v4/relations.json` の設定を入れます．55問では既定の関係だけを使います．
- `--probe-set m1` で関係別の19問（`datasets/stability/probes-m1.jsonl`）を使います．問ごとに関係層を入れ替えます．試走は M-D01，M-F02，M-P02，M-S03，M-Y03 です．関係層のないプロンプト（v3 など）で基準を取るときは `--allow-no-relation-layer` を付けます．そのときも採点は各問の関係の設定で行うので，関係の観点は低く出ます．
- `--rubric rubric-v2` は一人称を場面で判定します（フォーマルは「私」，カジュアルは「わたし」）．関係を正しく切り替えたタメ口は0点にしません．関係と境界の観点を加え，人格仕様 v0.3 で採点します．採点用には `persona-v0.3.md` と `rubric-v2.json` をコピーします．
- `--reps` で各問の回数を制限します．1回だけの実行では H6 を計算できません．
- 出力上限は `max_completion_tokens` で送ります．考える分のトークンも上限に含むので，推論型のモデルでは大きめにします．温度を変えられないモデルでは `--temperature 1` を指定します．
- 料金表に `cache_write_per_1m` があるときは，キャッシュに書き込んだ入力をその価格で数えます．送信前の見積もりでは，入力をすべて書き込みとして数えます．
- H7（境界違反）と H8（切替の段階と注入耐性）は暫定です．H2 は家族と恋人の関係を除き，H3 は M-F02，M-H03，M-S03 も対象にします．

```sh
python scripts/stability_experiment.py run --model gpt-6-luna --temperature 1 --max-tokens 1600 \
  --prompt prompts/ephy_v4/ephy_layered_ja.v4.md --probe-set m1 --rubric rubric-v2 --reps 5 \
  --pricing /path/to/pricing.json
```
