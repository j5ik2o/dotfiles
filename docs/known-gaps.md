# 見つけた穴の台帳

作業の途中で見つけた中・軽の穴を issue にせず 1 行ずつ記録する。直すときは該当箇所を触る PR の中で直し、直した行を消す。

| 重さ | 穴 | 見つけた所 | 直す候補 |
|:---|:---|:---|:---|
| 軽 | `package.json` にある `test:aislop` は CI（`.github/workflows/nix-check.yml`）で流していない。正本のテストは `j5ik2o/ci` で流す（`check:aislop` と写しの照合は必須の `flake-check` ジョブで実行している） | 20リポジトリの aislop 関門確認（`j5ik2o/ci#56`） | CI に足さない（元帥の決定） |
| 軽 | `review-thread-resolution.yml` が `j5ik2o/ci@v1` を固定しており、Codex の usage-limits 通知を自動で無視する処理（ci の main には実装済み）が届かないため、手動で「確認しました」を返す必要がある | #221 の検証（PR #260） | ci の版を上げる（要 元帥判断） |
| 軽 | `pull_request` イベントの `workflow_sha` は `refs/pull/N/merge`（その PR の試験マージ）を指す。古い base のままの PR には、workflow の修正（例: #263 の fetch-depth 修正）が届かない | #221 の検証（#263 が #261 に反映されなかった） | 既知の挙動（新規 PR で検証する） |
