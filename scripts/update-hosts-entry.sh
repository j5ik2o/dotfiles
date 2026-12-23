#!/usr/bin/env bash
# hosts ファイルの対象ホストエントリを冪等に更新する。
# 使い方: update-hosts-entry.sh <hosts_file> <hostname> <ip> [old_ip ...]

set -euo pipefail

if (($# < 3)); then
  echo "使い方: $0 <hosts_file> <hostname> <ip> [old_ip ...]" >&2
  exit 2
fi

hosts_file=$1
hostname=$2
ip=$3
shift 3
old_ips=("$@")

if [[ ! -f $hosts_file ]]; then
  echo "エラー: hosts ファイルが見つかりません: $hosts_file" >&2
  exit 1
fi

is_old_entry() {
  local line=$1
  local old_ip
  if ((${#old_ips[@]} == 0)); then
    return 1
  fi
  for old_ip in "${old_ips[@]}"; do
    if [[ $line =~ ^[[:space:]]*${old_ip//./\\.}[[:space:]]+${hostname//./\\.}[[:space:]]*$ ]]; then
      return 0
    fi
  done
  return 1
}

is_target_entry() {
  local line=$1
  [[ $line =~ ^[[:space:]]*${ip//./\\.}[[:space:]]+${hostname//./\\.}[[:space:]]*$ ]]
}

has_target=0
needs_rewrite=0
kept_lines=()

while IFS= read -r line || [[ -n $line ]]; do
  if is_old_entry "$line"; then
    needs_rewrite=1
    continue
  fi
  if is_target_entry "$line"; then
    if ((has_target == 1)); then
      needs_rewrite=1
      continue
    fi
    has_target=1
  fi
  kept_lines+=("$line")
done <"$hosts_file"

if ((has_target == 1 && needs_rewrite == 0)); then
  exit 0
fi

tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT

if ((${#kept_lines[@]} > 0)); then
  for line in "${kept_lines[@]}"; do
    printf '%s\n' "$line" >>"$tmp"
  done
fi

if ((has_target == 0)); then
  printf '%s %s\n' "$ip" "$hostname" >>"$tmp"
fi

cat "$tmp" >"$hosts_file"
