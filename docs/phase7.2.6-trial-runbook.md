# 共有開発環境での試験導入と切り戻し

本手順は共有開発環境での次工程用。Phase 7.2.6の作業はローカルのみで実施した。 [運用設計](phase7.2.6-operations.md) · [検証報告](benchmarks/phase7.2.6.md)

## 事前準備

1. 許可済みの検証用作業ツリー、試験用の非特権UID、試験対象のMCPクライアント1つを選ぶ。利用者全体の計画と空き容量を確認し、検索用cgroupと利用者ごとのディスクハードクォータを確保する。約534 MB・1万ファイル級ではメモリ1 GiB、645 MiB・81,920ファイル級では2 GiBから開始する。ページキャッシュと他業務の予約量を含めて実行環境で計上する。
2. 試験UIDのローカルキャッシュ基点を0700で作成する。所有者、祖先パス、ファイルシステム、クォータを確認する。ログの取込み側も容量と保持期限を設定する。標準出力はMCP用に確保し、標準エラーの試験ログを保持する場合は上限を設ける。例として10 MiBを3世代、7日以内。
3. 承認済みの試験コミットを `cargo build --release --locked` でビルドし、現行実行ファイルとは別のパスに配置する。現行MCPの起動設定とバイナリは切り戻し用に記録する。

## 起動と判定

クライアントに以下と同等のコマンドを設定し、作業ディレクトリを対象Gitツリーに設定する。初回は試験セッション1つを使用する。同一UIDで追加の試験セッションを許す場合は同じキャッシュと設定を使い、検索用cgroupの集計上限も共有する。 `--scope` によってMCP本体、検索ワーカー、Git子プロセスを同じcgroupに入れる。 [systemd-run](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html) · [systemdの資源制御](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html)

```bash
env XDG_CACHE_HOME=/absolute/private/cache \
  BM25_DIFF_MODE=disk TOKIO_WORKER_THREADS=2 \
  BM25_SQLITE_TREE_MIB=3072 BM25_SQLITE_USER_MIB=8192 \
  BM25_SQLITE_FREE_MIB=128 BM25_SQLITE_LOCK_MS=2000 BM25_SQLITE_TIMEOUT_MS=120000 \
  systemd-run --user --scope --quiet --collect \
    -p MemoryMax=1G -p MemorySwapMax=0 -p CPUQuota=200% -p TasksMax=64 \
    /absolute/trial/code-bm25-mcp
```

1. Phase 6で固定した代表クエリを比較する。パス、行番号、順位、スコア、抜粋、対象全体の鮮度が一致することを確認する。許可済みの検証ファイルを編集し、削除・追加と再起動後の結果を確認する。
2. 初回、再利用、単一編集、再起動を測る。Phase 7.2.5と検証報告を基準に、初回と再利用を区別して評価する。cgroupのピーク、上限到達、OOM、原本・DBのI/O、DBとジャーナルの容量、ログの保持量を確認する。比較条件とアプリのエラーコードを記録する。
3. 使用中に保守コマンドが `cache_busy` を返すことと、使用終了後に回収・再構築できることを検証用ツリーで確認する。容量不足や期限切れの再試行は原因を確認してから行う。連続失敗時は試験を中断し、同じ上限のまま再構築を連続起動しない。

## 回収と切り戻し

通常の容量回収は、対象ツリーを作業ディレクトリにし、試験UIDと同じキャッシュ設定で実行する。検索中は失敗するので、先行要求の終了後に再実行する。稼働DBと隔離世代は原本から再生成できる。

```bash
env XDG_CACHE_HOME=/absolute/private/cache /absolute/trial/code-bm25-mcp --sqlite-prune
```

検索品質の不一致、期限切れや資源上限到達の反復、他業務への影響、安全な復旧を妨げる権限異常を確認した場合は、試験設定を停止する。MCPクライアントを切断して試験プロセスを終了し、記録した現行バイナリと起動設定に戻す。現行方式を試験バイナリで確認するときは `BM25_DIFF_MODE=stock` を指定する。代表検索と編集後の結果を再確認する。試験キャッシュの回収は必要な障害情報を記録した後、上記コマンドでツリーごとに実施する。試験用上限とログは起動側で解除・回収する。
