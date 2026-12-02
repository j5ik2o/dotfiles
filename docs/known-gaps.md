# 見つけた穴の台帳

作業の途中で見つけた中・軽の穴を issue にせず 1 行ずつ記録する。直すときは該当箇所を触る PR の中で直し、直した行を消す。

| 重さ | 穴 | 見つけた所 | 直す候補 |
|:---|:---|:---|:---|
| 軽 | `package.json` にある `test:aislop` は CI（`.github/workflows/nix-check.yml`）で流していない。正本のテストは `j5ik2o/ci` で流す（`check:aislop` と写しの照合は必須の `flake-check` ジョブで実行している） | 20リポジトリの aislop 関門確認（`j5ik2o/ci#56`） | CI に足さない（元帥の決定） |
