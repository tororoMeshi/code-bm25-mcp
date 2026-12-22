# Phase 7.2.6 ローカル検証報告

Linux向けの明示有効化方式で試験版を開発ブランチに統合できると判断した。SQLite検索でPhase 6と同じ検索結果・品質指標を確認し、容量不足や処理中断から復旧できた。測定した2形状ともPhase 7.2.5で推奨したメモリ枠で完走した。共有開発環境での試験導入とGitHubへのpushは実施していない。 [運用設計](../phase7.2.6-operations.md) · [試験導入と切り戻し](../phase7.2.6-trial-runbook.md)

## 検証条件

- WSL2上のLinux 6.18.58.1、ext4、Rust 1.100.0、同梱SQLite 3.46.0。検索は一時作業ツリーと専用キャッシュを使用。ディスク枯渇は専用のマウント名前空間に上限64 MiBのtmpfsを作成して検証した。
- Phase 6の固定リビジョン `ba820706e9efaff0bc6c804874ca7a099989525f` と、既存のPhase 2評価器・検索品質判定データを使用した。品質の本体比較は実際のMCP応答を用い、SQLiteのテーブルを直接読んで全体統計とTFを照合した。
- 性能はPhase 7.2.5の準備済み入力を複製し、同じクエリ、同サイズ・同mtimeの編集、2 CPU、swapなしで再演した。同じcgroupにMCP、検索ワーカー、Git子プロセスを配置した。試行ごとに初回1件、無変更4件、単一編集3件、再起動1件を測った。試行前に原本のキャッシュを落とし、標本ページの常駐が両形状で0だったことを確認した。比較対象は [Phase 7.2.5 報告](phase7.2.5.md)。

## 結果

| 項目 | ローカル結果 |
| --- | --- |
| Rustテストと静的検査 | 11件通過。Clippyの警告なし。整形と差分の空白検査も通過 |
| 品質 | Phase 6比較301件で差分0。SQLite側の内部・API検証296件を通過。固定コーパスの関連度指標も一致 |
| 鮮度と境界 | 追加検証101件。追加・改名・削除、同サイズ・同mtime編集、ignore・Git checkout、バイナリと不正UTF-8への遷移、再起動、TF 255超と24ビット超の語IDを確認 |
| パス・権限 | 危険なキャッシュ基点と所有者、公開されたDB・ロック・ディレクトリ、DB・キャッシュ・ロック・ジャーナルのシンボリックリンク、DBのハードリンクを拒否 |
| 同時実行と回収 | 同じMCPで実行1件と待ち1件、同一・別ツリーにまたがる別MCPからの競合、ロック待機期限、使用中の削除拒否を確認。終了後は同じロックinodeのまま削除・再構築 |
| 容量 | ページ上限、利用者総量、空き容量予約で拒否。隔離世代の期限と容量不足時の回収、孤立したSQLite一時ファイルの回収を確認 |
| 実ディスク枯渇 | 入場後、64 MiB tmpfsの空きを128 KiBに減らし、初回構築と既存DB更新を容量エラーで終了。空き容量回復後に検索一致。コミット済みDBは更新失敗前とバイト単位で一致。 `integrity_check` は `ok` |
| 期限と親の終了 | Git列挙中に検索期限切れを起こし、ワーカーとGitの停止、後続要求の成功を確認。MCP本体へのSIGKILLでも子プロセスが終了し、別セッションで検索を再開 |
| 強制終了と破損 | ジャーナル書き出し後・コミット前にワーカーをSIGKILL。MCP再起動と原本復元後にコミット済みDBのSHA-256と結果が一致。破損DBは隔離し、次回に再構築。 `integrity_check` は `ok` |

### Phase 7.2.5との性能・資源比較

時間は秒。反復した操作は中央値。Phase 7.2.5の1 GiB欄は2試行の各中央値の範囲。Phase 7.2.6は形状ごとに1試行。

| 入力と上限 | 版 | 初回 | 無変更 | 単一編集 | 再起動 | cgroupピーク MiB | 稼働DB MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1万ファイル・約534 MB、1 GiB | 7.2.5 | 15.50–15.66 | 0.27–0.28 | 0.28–0.33 | 0.27–0.28 | 1007.8 | 約440.5 |
| 同上 | 7.2.6 | 14.32 | 0.263 | 0.276 | 0.257 | 1001.2 | 440.49 |
| 81,920ファイル・645 MiB、2 GiB | 7.2.5 | 33.96 | 0.97 | 0.98 | 0.97 | 1549.7 | 536.8 |
| 同上 | 7.2.6 | 27.94 | 0.905 | 0.924 | 0.915 | 1521.1 | 536.80 |

成功した計18応答はPhase 7.2.5の参照ハッシュと完全一致。両試行でcgroupの上限到達・OOM・OOM killは0件。試行中のジャーナルの標本最大は1万ファイルで74,312バイト、81,920ファイルで82,512バイトだった。大規模削除の容量設定には、今回の単一編集の値とPhase 7.2.5の大規模削除で確認した約10.5〜21.2 MiBの両方を考慮する。

今回の単体試行で性能や資源消費の悪化は観測しなかった。1 GiBのピークは枠の約97.8%で、共有環境での余裕は別途確認が必要。検索ワーカーが短命のためプロセス本体のI/Oは全体値の代用に使わず、cgroupの `io.stat` は今回の委譲環境で取得できなかった。I/O量の比較と測定差の要因分析は残っている。

## 再実行

```bash
cargo build --release --locked
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
cargo fmt -- --check
for suite in quality faults crash; do
  python3 -B scripts/bench-phase726/verify.py \
    --binary target/release/code-bm25-mcp --suite "$suite"
done
unshare -Ur -m --propagation private bash -c '
  set -e
  mount -t tmpfs -o size=64m,mode=0700,nosuid,nodev bm25-726-only /tmp
  exec python3 -B scripts/bench-phase726/verify.py \
    --binary target/release/code-bm25-mcp --suite disk-full --scratch /tmp
'
```

性能測定ではPhase 7.2.5のスクリプト・報告データと、同工程の `--prepare-only` で作成した各入力ディレクトリを使う。 `input-10000` と `input-81920` は `large`、 `original`、 `fixture.json` を含む。 `measure.py` は入力を一時ディレクトリに複製して編集する。

```bash
input_base=/path/to/phase725-prepared-inputs
output=$(mktemp -d)
for shape in 10000-1024 81920-2048; do
  systemd-run --user --scope --quiet -p Delegate=yes \
    python3 -B scripts/bench-phase726/measure.py \
    --input "$input_base/input-${shape%-*}" \
    --baseline docs/benchmarks/phase7.2.5-data/"$shape"-sqlite-single-1*.json \
    --binary target/release/code-bm25-mcp --output "$output"
done
```

計測バイナリのSHA-256は `810b66feff1d78437d09cc7069f5a7678f24697b3bedf080cad4d2164f899a76`。今回のローカルの測定結果は `/tmp/bm25-726-final-results/` の `phase726-10000-1024.json` と `phase726-81920-2048.json`。前者のSHA-256は `58a3e6a96461495818177dfc159d44166d489d99492428519f7f265ae98e6e0e`、後者は `4a89e24e787a19d39b002483f2ea658d25cd8dff7493ea1601a1cb2a0c551db8`。

## 残存課題

1. 許可済みの共有環境データで、原本・索引・GitのI/Oとページキャッシュの課金先、他業務とのストレージ競合、応答時間の分布を確認する。1枠で継続試験し、枠の追加は別途評価する。
2. 長期の語彙増加、DBの空きページ、再構築頻度、ジャーナルのピーク、ログ保持量を計測し、再構築と再試行の基準を決める。共有環境の実クォータ、ログローテーションと監視通知は試験導入時に確認する。
3. 最終版での意図的なcgroup OOM、電源断相当、カーネルの割込み不能I/Oは未試験。XFSとBtrfsはローカルFSの許可対象で、今回の実測はext4とtmpfs。環境やファイルシステムを変える際は復旧と容量上限を再検証する。
