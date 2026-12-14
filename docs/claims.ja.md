<!-- i18n-source: docs/claims.md@blob:d5dcec27ebc8fe2407046fa8cf9191bd11912055 -->

# 主張の確認 { #checking-the-claims }

> **対象: CPersona {{ version_line }}**。CPersona が自身について行う各主張を、
> その根拠、自身で確認する方法、およびそれが示さないこととともに記載しています。
> いずれも信用を前提とする必要はありません。
>
> **翻訳について**: 原文は英語版です。記述が食い違う場合は英語版が優先です
> (右上の言語切替から参照できます)。

---

## 生成モデルは store も recall も行いません { #no-generative-model-stores-or-recalls }

**主張**。サーバーは生成モデルを一切呼び出しません。要約、抽出、書き換え、判定は行いません。それらは呼び出し元のエージェントが行い、結果を CPersona に渡します。モデルへの通信は、ベクトル検索のための埋め込みサーバーに対するものだけです。

**根拠**。

- [アーキテクチャ: LLM 非依存](architecture.md#zero-llm-dependency)に、この設計とそのトレードオフが記載されています。
- ソースツリーには共通の MCP ライブラリのスナップショットが含まれており、そのスナップショットには LLM クライアントが含まれています。wheel からはそれが除外されており、[tests/test_structural_gates.py](https://github.com/Cloto-dev/cpersona/blob/master/tests/test_structural_gates.py) の `test_excluded_vendored_modules_are_unreachable` は、CPersona のいずれかのモジュールが wheel から除外されたモジュールをインポートし得る場合、CI を失敗させます。

**自身での確認方法**。wheel をダウンロードし (`pip download cpersona --no-deps`)、中のファイル一覧を表示してください (`python -m zipfile -l cpersona-*.whl`)。中に `llm_provider.py` は含まれていません。

**この主張が示さないこと**。埋め込みモデルもモデルであることに変わりはありません。ベクトル検索は実行する埋め込みモデルに依存し、その品質が recall で見つけられる範囲を制限します。埋め込みサーバーがない場合、recall はキーワード検索にフォールバックし、呼び出しごとにその旨を示します。

## 共通パイプラインで LongMemEval-S 89.60%、LoCoMo 84.03% { #8960-on-longmemeval-s-and-8403-on-locomo-on-a-shared-pipeline }

**主張**。[OmniMemEval](https://github.com/MemTensor/OmniMemEval) の共通パイプライン (回答は `gpt-4.1-mini`、判定は `gpt-4o-mini`) において、`pro` モードの CPersona 2.6.11 は LongMemEval-S の 500 問中 89.60%、LoCoMo で 84.03% に正答しました。`lite` モードでは LongMemEval-S で 82.20% に正答し、回答モデルに渡したトークン数は 1 問あたり 993 トークンで、`pro` の 4,262 トークンの 4 分の 1 未満でした。

**根拠**。

- [OmniMemEval の結果](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/results.md)には、同じパイプラインで実行された他のすべてのシステムと並べて、`pro` の行がコントリビュータ実行として掲載されており、[CPersona に関するページ](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/cpersona.md)にその来歴が記載されています。`lite` の行は、[LongMemEval の表](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/benchmark_results/longmemeval.md)の公開参照の部分にあります。
- [実行レコード](https://github.com/Cloto-dev/cpersona-omnimemeval-2.6.11)には、すべての設問の検索結果、回答、判定が収められています。
- [結果ページ](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/measurements/results-omnimemeval-2_6_11.md)には、設定、実行前に登録されたルール、およびクリーンな実行からの逸脱がすべて記載されています。

**自身での確認方法**。

- レコードからすべての公開数値を再計算できます。実行レコードのリポジトリで `python verify/recompute.py` を実行してください。
- 再度実行することも可能です。OmniMemEval には CPersona アダプタが含まれているため、自身の API キーを用いて実行全体を再実行できます。

**この主張が示さないこと**。

- これらは共通パイプライン上での本プロジェクト自身の実行結果であり、独立した再実行ではありません。
- 応答モードは LongMemEval-S 上で開発されました。`pro` の形式は 500 問のうち 100 問を用いて選定されており、`pro` はその 100 問で 93.00%、残りの 400 問で 88.75% に正答しています。すべての設問がいずれかの時点で開発またはリリース確認に使用されています。LoCoMo の回答は、いかなる設定の選定にも使用されていません。
- 判定モデルはエイリアスで呼び出されており、各呼び出しで背後にあったモデルは記録されていません。
- 1 回の実行における標本誤差は約 ±3 ポイントです。共通パイプラインで再現された結果の中で、LongMemEval-S でより多く正答しているシステムが 1 つ (91.20%)、LoCoMo でより多く正答しているシステムが 4 つあります。表の公開参照の部分には、共通パイプラインで実行されていないより高いスコアが掲載されています。
- これらは 2.6.11 の数値です。2.6.13 では `pro` が返す内容が変更されました ([リリースノート](https://github.com/Cloto-dev/cpersona/releases/tag/v2.6.13))。`lite` は以前と同じ内容を返します。
- ベンダが独自のパイプラインで公開しているスコアは計測方法が異なるため、これらの表とは比較できません。

## recall の改善を意図した変更は出荷前に判定されます { #a-change-meant-to-improve-recall-is-judged-before-it-ships }

**主張**。recall の改善を意図した変更は、実行前に明文化されたルールに照らして計測され、改善が見られた場合だけでなく、改善が見られなかった場合も結果が公開されます。

**根拠**。[2.6 系の進捗](PROGRESS_2_6.md)には、この系の各項目が根拠とともに記載されており、計測のうえ不採用となった項目もページに残されています。計測レコードは [benchmarks/measurements](https://github.com/Cloto-dev/cpersona/tree/master/benchmarks/measurements) にあります。例えば、2.6.13 のリリースノートでは、`pro` に対する変更後の結果が LongMemEval-S の 400 問中 347 問の正答 (変更前は 352 問) であったことが報告されています。明確な悪化ではありませんが、改善でもありません。

**この主張が示さないこと**。ルールも実行も本プロジェクト自身のものです。これらの計測以外に、監査、バグ台帳、構造 CI ゲート、およびミューテーション証明によってリリースにどのようなゲートが設けられているかは、[品質保証](quality-assurance.md)に記載されています。
