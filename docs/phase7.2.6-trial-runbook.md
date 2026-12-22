# 共有開発環境での試験導入と切り戻し

Phase 7.2.7 で手順を確定。対象は許可済みの小規模な検証用ツリー1つ、専用UID 1つ、MCP 1セッション。現地の管理者が下記の条件を確認できるまで起動しない。[運用設計](phase7.2.6-operations.md) · [独立レビュー](benchmarks/phase7.2.7.md)

## 事前準備

1. Linux、ext4、`openat2` 使用可、cgroup v2、systemd ユーザーマネージャー、信頼できる Git と設定を確認。非特権の専用UIDが原本を全て読めること。別の利用者が書き込めるツリー、外部ヘルパー、別マウントの混在、権限の異なる原本の共有を避ける。試験中にルートを移動しない。Git用の環境変数で他の作業ツリーや索引を指定しない。
2. ユーザーとホストの両方で既存の使用量・他業務の予約・余裕を差し引き、メモリ1 GiB、CPU 2個分、64タスク、swap 0を確保する。上位のcgroup、原本ページキャッシュ、ログ受信側とビルド時の消費も確認する。空き容量とI/O待ちの中止基準を管理者と記録する。1万ファイルの過去ピークは1 GiBの約98%。初回は十分小さいツリーに限り、大規模入力と負荷試験は別審査とする。
3. 作業ツリー外に所有者専用の空のキャッシュ基点を0700で用意する。専用領域のハードクォータ（上限8 GiB）と実際の残量を管理者のクォータ照会で確認する。`stat -c '%u %a' "$XDG_CACHE_HOME"`、`namei -l "$XDG_CACHE_HOME"`、`findmnt -T "$XDG_CACHE_HOME"`、`df -h "$XDG_CACHE_HOME"` も確認。ログは権限を制限し、例として10 MiBを3世代、7日以内で回収する。成功ログ以外のエラーには原本パスが含まれ得る。
4. 承認コミットを別途 `cargo build --release --locked` し、`sha256sum target/release/code-bm25-mcp scripts/sqlite-trial.sh` を記録。現行バイナリ・起動設定・作業ディレクトリを退避して別パスに配置する。現行版で比較用の代表検索を保存し、現行接続を閉じる。比較用応答は外部へ送らない。

## 起動と判定

クライアントの作業ディレクトリを対象ツリーにし、下記の絶対パスを置き換える。コマンドは [sqlite-trial.sh](../scripts/sqlite-trial.sh)、環境変数は下記の2つ。標準出力はMCP専用。固定名の scope で重複起動を拒否し、実効設定の確認後に本体を起動する。別名の scope を増設すると上限が加算される。将来複数MCPを許す場合は専用の親 slice に総量の上限を設定して全子孫の所属を検証し、改めて承認を受ける。[systemd-run](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html) · [cgroup v2](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html)

```bash
export XDG_CACHE_HOME=/absolute/private/cache
export BM25_TRIAL_BINARY=/absolute/trial/code-bm25-mcp
/absolute/trial/sqlite-trial.sh
```

接続中に同じUIDの別端末から計測し、切断前に保存する。scope は終了後に消える。I/O統計が利用できない場合はホスト側で補う。メモリ・タスク上限到達、OOM、他業務への影響、監視不能時は中断する。

```bash
cg=$(systemctl --user show bm25trial.scope -p ControlGroup --value)
[[ $cg == */bm25trial.scope ]] || exit 1
(cd "/sys/fs/cgroup$cg" && cat memory.max memory.swap.max cpu.max pids.max \
  memory.current memory.peak memory.events pids.events cpu.stat io.stat cgroup.procs)
du -sh "$XDG_CACHE_HOME/code-bm25-mcp-sqlite-v1"
```

1. Phase 6で固定した代表クエリを比較する。パス、行番号、順位、スコア、抜粋、対象全体の鮮度が一致することを確認する。許可済みの検証ファイルを編集し、削除・追加と再起動後の結果を確認する。
2. 初回、再利用、単一編集、再起動を測る。Phase 7.2.5と検証報告を基準に、初回と再利用を区別して評価する。cgroupのピーク、上限到達、OOM、原本・DBのI/O、DBとジャーナルの容量、ログの保持量を確認する。比較条件とアプリのエラーコードを記録する。
3. 使用中は同じ起動スクリプト経由の保守操作もscopeの重複で拒否される。直接起動や別の基点への迂回は行わない。容量不足や期限切れは原因を確認するまで再試行しない。`source_enumeration` では同じUIDとツリーで `git ls-files --cached --others --exclude-standard -z >/dev/null` の警告を確認し、権限やGit設定を修正する。

## 回収と切り戻し

1. 品質差、権限異常、回復できないエラー、資源上限到達や他業務への影響を検出したら自動再起動を無効にする。障害情報と上記のカウンターを保存し、クライアントを切断する。通常終了しない場合は対象を確認して `systemctl --user stop bm25trial.scope` を実行する。`systemctl --user status bm25trial.scope` で停止・消滅を確認するまで再開しない。
2. 退避した現行バイナリ、引数、環境変数、作業ディレクトリに戻す。試験用の環境変数と起動スクリプトを外し、代表検索と編集後の結果を再確認する。試験バイナリによる現行方式の動作確認には `BM25_DIFF_MODE=stock` を使える。
3. 試験データの回収は試験UID、試験用の2変数、元の作業ツリーで実行する。ツリーを移動・廃棄する前に済ませる。権限異常や未知のファイルを検出した場合は自動削除を中止し、管理者が調査する。

```bash
/absolute/trial/sqlite-trial.sh --sqlite-prune
```

終了コード0と稼働・隔離世代の消滅を確認する。空のロックと一時ディレクトリは残す。ログの期限と専用領域の廃止は管理者が確認する。
