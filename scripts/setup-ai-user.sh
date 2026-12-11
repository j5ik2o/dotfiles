#!/usr/bin/env bash
# setup-ai-user.sh - 検証専用ユーザー ai を Linux 機に用意する（root で一度だけ走らせる）
#
#   sudo bash scripts/setup-ai-user.sh <公開鍵ファイル>
#
# ai は sudo を持たない。docker グループにも入れない（入れると root と同じ力を持つ）。
# Docker は ai の rootless デーモンで使う。このスクリプトは root が要る準備だけをする。
# rootless デーモンの導入は、ai として ssh で入ってから dockerd-rootless-setuptool.sh を走らせる。
# sudo -u や su ではユーザーの systemd が見えず、導入が systemd なしの形に落ちるため。
#
# 何度走らせても同じ状態に落ち着く。鍵は authorized_keys に無いときだけ足す。

set -euo pipefail

readonly AI_USER=ai
readonly SUBUID_FILE="${SUBUID_FILE:-/etc/subuid}"
readonly SUBGID_FILE="${SUBGID_FILE:-/etc/subgid}"

die() {
  printf 'setup-ai-user: %s\n' "$*" >&2
  exit 1
}

[[ $# -eq 1 ]] || die "使い方: setup-ai-user.sh <公開鍵ファイル>"
key_file=$1

[[ "$(id -u)" -eq 0 ]] || die "root で走らせる（sudo bash scripts/setup-ai-user.sh ...）"

# --- 公開鍵 ---------------------------------------------------------------
[[ -f "$key_file" ]] || die "公開鍵ファイルがない: $key_file"
[[ "$(grep -c . "$key_file")" -eq 1 ]] || die "公開鍵ファイルは 1 行だけにする: $key_file"
key=$(grep . "$key_file")
key_pattern='^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com) [A-Za-z0-9+/]+=*( .*)?$'
[[ "$key" =~ $key_pattern ]] || die "公開鍵の 1 行に見えない（秘密鍵を渡していないか確かめる）: $key_file"

# --- rootless Docker の前提（何も変える前に確かめる） -----------------------
# docker-ce-rootless-extras は dockerd と docker の CLI を含まないので、別に確かめる
missing=()
command -v dockerd >/dev/null 2>&1 || missing+=(docker-ce)
command -v docker >/dev/null 2>&1 || missing+=(docker-ce-cli)
command -v newuidmap >/dev/null 2>&1 || missing+=(uidmap)
command -v dockerd-rootless-setuptool.sh >/dev/null 2>&1 || missing+=(docker-ce-rootless-extras)
if [[ ${#missing[@]} -gt 0 ]]; then
  die "rootless Docker に要るパッケージがない。先に入れる: apt-get install -y ${missing[*]} dbus-user-session"
fi

# --- ユーザー -------------------------------------------------------------
if ! getent passwd "$AI_USER" >/dev/null; then
  useradd --create-home --shell /bin/bash "$AI_USER"
fi

# --- 特権を持たないこと（鍵を入れる前に確かめる） --------------------------
for group in $(id -nG "$AI_USER"); do
  case "$group" in
    sudo | wheel | admin | docker)
      die "$AI_USER が $group グループにいる。検証用ユーザーに特権を持たせないので、外してから走らせ直す"
      ;;
  esac
done

# グループを通さず sudoers に直接書かれた権限も見る
if command -v sudo >/dev/null 2>&1; then
  sudo_rules=$(LC_ALL=C sudo -n -l -U "$AI_USER" 2>&1) || true
  if [[ "$sudo_rules" != *"is not allowed to run sudo"* ]]; then
    die "$AI_USER が sudo を使える（sudo -l -U $AI_USER の結果を見て、sudoers から外してから走らせ直す）"
  fi
fi

# --- subuid / subgid ------------------------------------------------------
# rootless Docker はユーザーごとに 65536 個以上の subordinate ID を要る
for file in "$SUBUID_FILE" "$SUBGID_FILE"; do
  if ! awk -F: -v u="$AI_USER" '$1 == u && $2 ~ /^[0-9]+$/ && $3 ~ /^[0-9]+$/ && $3 >= 65536 { ok = 1 } END { exit !ok }' "$file" 2>/dev/null; then
    die "$file に $AI_USER の 65536 個以上の範囲がない。usermod --add-subuids / --add-subgids で割り当てる"
  fi
done

home=$(getent passwd "$AI_USER" | cut -d: -f6)
[[ -n "$home" && -d "$home" ]] || die "$AI_USER のホームディレクトリがない: $home"

# --- authorized_keys ------------------------------------------------------
# ai の権限で書く。ai は自分のホームの中身を差し替えられる（例: authorized_keys を
# /etc/passwd へのシンボリックリンクにする）ので、root がそこをたどってはいけない。
install_key() {
  local ssh_dir="$1/.ssh" key=$2
  local auth_keys="$ssh_dir/authorized_keys"
  umask 077
  mkdir -p "$ssh_dir"
  chmod 700 "$ssh_dir"
  touch "$auth_keys"
  chmod 600 "$auth_keys"
  if ! grep -qxF -- "$key" "$auth_keys"; then
    # 末尾に改行の無いファイルへ足すと、既存の行とつながって鍵が効かない
    if [[ -s "$auth_keys" && -n "$(tail -c 1 "$auth_keys")" ]]; then
      printf '\n' >>"$auth_keys"
    fi
    printf '%s\n' "$key" >>"$auth_keys"
  fi
}
runuser -u "$AI_USER" -- bash -c "set -euo pipefail; $(declare -f install_key); install_key \"\$@\"" _ "$home" "$key"

# ログアウト中も ai の systemd を動かし、rootless デーモンを起動時から上げる
loginctl enable-linger "$AI_USER"

cat <<EOF
$AI_USER の用意ができた。次は $AI_USER として ssh で入り、rootless Docker を入れる:
  dockerd-rootless-setuptool.sh install
システムの dockerd が動いているときは --force を付ける。
EOF
