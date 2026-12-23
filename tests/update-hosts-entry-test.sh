#!/usr/bin/env bash
# scripts/update-hosts-entry.sh の振る舞いを一時ファイルで検証するテスト。

set -uo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
script="$repo_root/scripts/update-hosts-entry.sh"

root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT

failures=0

check() {
  local name=$1
  shift
  if "$@"; then
    printf 'ok - %s\n' "$name"
  else
    printf 'not ok - %s\n' "$name" >&2
    failures=$((failures + 1))
  fi
}

# 1. 未登録なら追記する
hosts1="$root/hosts1"
printf '127.0.0.1 localhost\n' >"$hosts1"
check "未登録: 正常終了する" bash "$script" "$hosts1" j5ik2o-desktop 10.0.1.158 10.0.1.160
expected1=$'127.0.0.1 localhost\n10.0.1.158 j5ik2o-desktop'
check "未登録: 新 IP を追記し既存行を保つ" test "$(cat "$hosts1")" = "$expected1"

# 2. 旧 IP があれば置換し、似た別ホスト名は残す
hosts2="$root/hosts2"
cat >"$hosts2" <<'EOF'
127.0.0.1 localhost
10.0.1.160 j5ik2o-desktop
10.0.1.160 j5ik2o-desktop-backup
EOF
check "移行: 正常終了する" bash "$script" "$hosts2" j5ik2o-desktop 10.0.1.158 10.0.1.160
expected2=$'127.0.0.1 localhost\n10.0.1.160 j5ik2o-desktop-backup\n10.0.1.158 j5ik2o-desktop'
check "移行: 旧 IP を除き新 IP を追加し別ホストを残す" test "$(cat "$hosts2")" = "$expected2"

# 3. 再実行しても重複しない（冪等性）
check "再実行: 正常終了する" bash "$script" "$hosts2" j5ik2o-desktop 10.0.1.158 10.0.1.160
check "再実行: 内容が変わらない" test "$(cat "$hosts2")" = "$expected2"

# 4. 旧 IP と新 IP が混在していても旧 IP だけ除く
hosts3="$root/hosts3"
cat >"$hosts3" <<'EOF'
127.0.0.1 localhost
10.0.1.160 j5ik2o-desktop
10.0.1.158 j5ik2o-desktop
EOF
check "混在: 正常終了する" bash "$script" "$hosts3" j5ik2o-desktop 10.0.1.158 10.0.1.160
expected3=$'127.0.0.1 localhost\n10.0.1.158 j5ik2o-desktop'
check "混在: 旧 IP のみ削除し新 IP を 1 行保つ" test "$(cat "$hosts3")" = "$expected3"

# 5. 引数不足はエラーで止まる
check "引数不足: 非ゼロで終了する" bash -c "! bash \"$script\" \"$hosts1\" j5ik2o-desktop 2>/dev/null"

if ((failures > 0)); then
  printf '%d 件の失敗\n' "$failures" >&2
  exit 1
fi
printf 'すべて成功\n'
