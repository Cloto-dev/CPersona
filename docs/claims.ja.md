<!-- i18n-source: docs/claims.md@blob:d5dcec27ebc8fe2407046fa8cf9191bd11912055 -->

# 主張の確認 { #checking-the-claims }

> **対象: CPersona {{ version_line }}**。CPersona が自身について行う各主張を、
> その根拠、ご自身での確認方法、およびその主張が示さないこととあわせて
> ここに列挙します。いずれも信用を前提として受け入れる必要はありません。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

---

## 生成モデルは保存も recall も行わない { #no-generative-model-stores-or-recalls }

**主張:** サーバーは生成モデルを一切呼び出しません。要約、抽出、書き換え、
判断も行いません。これらは呼び出し元のエージェントが行い、その結果を
CPersona に渡します。モデルへの通信は、ベクトル検索のために埋め込みサーバーへ
送るものだけです。

**根拠:**

- [アーキテクチャ: LLM 非依存](architecture.md#zero-llm-dependency) に、
  設計とそのトレードオフが記載されています。
- ソースツリーには共有 MCP ライブラリのスナップショットが含まれており、
  そのスナップショットには LLM クライアントが含まれています。wheel には
  これは含まれておらず、wheel が除外しているモジュールを CPersona のいずれかの
  モジュールがインポートできる状態になっている場合、
  [tests/test_structural_gates.py](https://github.com/Cloto-dev/cpersona/blob/master/tests/test_structural_gates.py)
  内の `test_excluded_vendored_modules_are_unreachable` によって CI が失敗します。

**確認方法:** wheel をダウンロードし (`pip download cpersona --no-deps`)、
含まれるファイルの一覧を表示します (`python -m zipfile -l cpersona-*.whl`)。
その中に `llm_provider.py` は存在しません。

**示されないこと:** 埋め込みモデルもモデルであることに変わりはありません。
ベクトル検索は実行している埋め込みモデルに依存し、recall で見つけられる内容は、
そのモデルの品質によって制限されます。埋め込みサーバーがない場合、recall は
キーワード検索にフォールバックし、毎回の呼び出しでその旨を示します。

## 共通パイプラインにおける LongMemEval-S での 89.60% と LoCoMo での 84.03% { #8960-on-longmemeval-s-and-8403-on-locomo-on-a-shared-pipeline }

**主張:** [OmniMemEval](https://github.com/MemTensor/OmniMemEval) の
共通パイプライン (回答は `gpt-4.1-mini`、判定は `gpt-4o-mini`) において、
`pro` モードの CPersona 2.6.11 は LongMemEval-S の 500 問中 89.60%、
LoCoMo の 84.03% に正答しました。`lite` モードでは LongMemEval-S の
82.20% に正答し、回答モデルに渡したトークン数は 1 問あたり 993 トークンであり、
`pro` の 4,262 トークンの 4 分の 1 未満でした。

**根拠:**

- [OmniMemEval の結果](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/results.md)
  では、同じパイプラインで実行された他のすべてのシステムと並べて `pro` の行が
  コントリビューター実行 (contributor run) として掲載されており、
  [CPersona に関するページ](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/cpersona.md)
  にその来歴が記載されています。`lite` の行は、
  [LongMemEval の表](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/benchmark_results/longmemeval.md)
  の公開参照値 (published-reference) の欄にあります。
- [実行記録](https://github.com/Cloto-dev/cpersona-omnimemeval-2.6.11)
  には、すべての質問に対する検索結果、回答、および判定が保持されています。
- [結果ページ](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/measurements/results-omnimemeval-2_6_11.md)
  には、設定、実行前に登録されたルール、およびクリーンな実行からのすべての
  逸脱が記載されています。

**確認方法:**

- 記録から公開されているすべての数値を再計算する: 実行記録リポジトリで
  `python verify/recompute.py` を実行します。
- 再度実行する: OmniMemEval には CPersona アダプターが含まれているため、
  ご自身の API キーを使って全体の実行を再現できます。

**示されないこと:**

- これらは共通パイプライン上での本プロジェクト自身の実行結果であり、
  独立した再実行ではありません。
- 応答モードは LongMemEval-S 上で開発されました。`pro` の形式は 500 問中
  100 問を用いて選択されており、`pro` はその 100 問では 93.00%、残りの
  400 問では 88.75% に正答しています。すべての質問がいずれかの時点で開発または
  リリース確認に使用されました。LoCoMo の回答は、どの設定の選択にも使用されて
  いません。
- 判定モデルはエイリアスで呼び出されており、その背後にあるモデルは呼び出し
  ごとには記録されていません。
- 1 回の実行における標本誤差は約 ±3 ポイントです。共通パイプラインで再現された
  結果のうち、LongMemEval-S では 1 つのシステム (91.20%)、LoCoMo では
  4 つのシステムがより高い正答率を示しています。表の公開参照値の欄には、
  共通パイプラインで実行されていない、より高いスコアが掲載されています。
- これらは 2.6.11 の数値です。2.6.13 では `pro` が返す内容が変更されました
  ([リリースノート](https://github.com/Cloto-dev/cpersona/releases/tag/v2.6.13))。
  `lite` が返す内容は以前と変わりません。
- ベンダーが独自のパイプラインから公開しているスコアは測定方法が異なり、
  これらの表と比較することはできません。

## recall の改善を目的とした変更は出荷前に判定される { #a-change-meant-to-improve-recall-is-judged-before-it-ships }

**主張:** recall の改善を目的とした変更は、実行前に明文化されたルールに照らして
測定され、向上が見られた場合だけでなく、向上が見られなかった場合もその結果が
公開されます。

**根拠:** [2.6 系の進捗](PROGRESS_2_6.md) には、この系統の各項目がその根拠と
ともに記載されており、測定の結果不採用となった項目もページ上に残されています。
測定記録は [benchmarks/measurements](https://github.com/Cloto-dev/cpersona/tree/master/benchmarks/measurements)
にあります。たとえば、2.6.13 のリリースノートでは、`pro` に対する変更により
LongMemEval-S の 400 問中 347 問に正答したことが報告されており、変更前の
352 問に対して明確に悪化してはいないものの、向上もしていないとされています。

**示されないこと:** ルールと実行はいずれも本プロジェクト自身によるものです。
これらの測定以外に、監査、バグ台帳、構造的 CI ゲート、およびミューテーション証明に
よってリリースがどのようにゲート管理されているかは、[品質保証](quality-assurance.md)
に記載されています。
