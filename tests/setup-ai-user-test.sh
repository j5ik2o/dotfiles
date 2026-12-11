#!/usr/bin/env bash
# scripts/setup-ai-user.sh を偽の環境で走らせるテスト。
#
# 本物のユーザーも /etc も触らない。root の要る外部コマンドは偽物に差し替え、
# passwd・ホーム・subuid は mktemp -d の下に作る。PATH は偽物と最小限の本物だけにして、
# 手元の機械に入っているコマンドで結果が変わらないようにする。

set -uo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
script="$repo_root/scripts/setup-ai-user.sh"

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

# --- 偽の環境 -------------------------------------------------------------

real="$root/real"
mkdir -p "$real"
for tool in bash env grep cut mkdir touch chmod cat awk tail; do
  ln -s "$(command -v "$tool")" "$real/$tool"
done

fake="$root/fake"
mkdir -p "$fake"

cat >"$fake/id" <<'EOF'
#!/usr/bin/env bash
if [ "$1" = "-u" ]; then echo "$FAKE_UID"; exit 0; fi
if [ "$1" = "-nG" ]; then echo "$2 $FAKE_GROUPS"; exit 0; fi
exit 1
EOF

cat >"$fake/getent" <<'EOF'
#!/usr/bin/env bash
grep "^$2:" "$FAKE_ROOT/passwd"
EOF

cat >"$fake/useradd" <<'EOF'
#!/usr/bin/env bash
printf 'useradd %s\n' "$*" >>"$FAKE_ROOT/log"
user=${!#}
mkdir -p "$FAKE_ROOT/home/$user"
printf '%s:x:1001:1001::%s:/bin/bash\n' "$user" "$FAKE_ROOT/home/$user" >>"$FAKE_ROOT/passwd"
EOF

# sudo -l -U は FAKE_SUDO_RULES を返す。それ以外の sudo は呼ばれた記録だけ残す。
cat >"$fake/sudo" <<'EOF'
#!/usr/bin/env bash
case " $* " in
  *" -l "*)
    printf '%s\n' "${FAKE_SUDO_RULES:-User ai is not allowed to run sudo on host.}"
    exit 0
    ;;
esac
printf 'sudo %s\n' "$*" >>"$FAKE_ROOT/log"
EOF

# runuser -u ai -- cmd... を記録して、cmd をそのまま走らせる。
# FAKE_RUNUSER_DENY=1 のときは走らせない（ai の権限では書けない状況の代わり）。
cat >"$fake/runuser" <<'EOF'
#!/usr/bin/env bash
printf 'runuser %s %s\n' "$1" "$2" >>"$FAKE_ROOT/log"
shift 3
if [ "${FAKE_RUNUSER_DENY:-0}" = 1 ]; then exit 1; fi
exec "$@"
EOF

for cmd in chown loginctl usermod newuidmap dockerd docker dockerd-rootless-setuptool.sh; do
  cat >"$fake/$cmd" <<EOF
#!/usr/bin/env bash
printf '%s %s\n' "$cmd" "\$*" >>"\$FAKE_ROOT/log"
EOF
done
chmod +x "$fake"/*

key_line='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeFakeFakeFakeFakeFakeFakeFakeFakeFakeFake ai@mac'
printf '%s\n' "$key_line" >"$root/key.pub"

reset_state() {
  rm -rf "${root:?}/home" "${root:?}/log" "${root:?}/passwd"
  mkdir -p "$root/home"
  : >"$root/log"
  : >"$root/passwd"
  printf 'ai:100000:65536\n' >"$root/subuid"
  printf 'ai:100000:65536\n' >"$root/subgid"
}

run() {
  env -i PATH="$fake:$real" FAKE_ROOT="$root" FAKE_UID="${FAKE_UID:-0}" \
    FAKE_GROUPS="${FAKE_GROUPS:-ai}" FAKE_SUDO_RULES="${FAKE_SUDO_RULES:-}" \
    FAKE_RUNUSER_DENY="${FAKE_RUNUSER_DENY:-0}" \
    SUBUID_FILE="$root/subuid" SUBGID_FILE="$root/subgid" \
    bash "$script" "$@" >"$root/out" 2>&1
}

mode_of() {
  if stat -c '%a' "$1" >/dev/null 2>&1; then stat -c '%a' "$1"; else stat -f '%Lp' "$1"; fi
}

auth="$root/home/ai/.ssh/authorized_keys"

# --- 新しく作る -----------------------------------------------------------
reset_state
check "初回は成功する" run "$root/key.pub"
check "ai を作る" grep -q '^useradd --create-home --shell /bin/bash ai$' "$root/log"
check "authorized_keys に鍵が入る" grep -qxF "$key_line" "$auth"
check ".ssh は 700" test "$(mode_of "$root/home/ai/.ssh")" = 700
check "authorized_keys は 600" test "$(mode_of "$auth")" = 600
check "鍵は ai の権限で書く" grep -q '^runuser -u ai$' "$root/log"
check "root の権限で chown しない" bash -c "! grep -q '^chown ' '$root/log'"
check "linger を有効にする" grep -q '^loginctl enable-linger ai$' "$root/log"
check "docker グループにも sudo にも触れない" bash -c "! grep -Eq '^(usermod|sudo) ' '$root/log'"
check "次の手順を示す" grep -q 'dockerd-rootless-setuptool.sh install' "$root/out"

# --- 走らせ直す -----------------------------------------------------------
check "2 回目も成功する" run "$root/key.pub"
check "鍵を重ねて足さない" test "$(grep -cxF "$key_line" "$auth")" -eq 1
check "ai を作り直さない" test "$(grep -c '^useradd ' "$root/log")" -eq 1

# --- 既存の鍵を消さない ---------------------------------------------------
reset_state
mkdir -p "$root/home/ai/.ssh"
printf 'ai:x:1001:1001::%s:/bin/bash\n' "$root/home/ai" >"$root/passwd"
printf 'ssh-ed25519 AAAAexisting other@host\n' >"$auth"
check "既存のユーザーで成功する" run "$root/key.pub"
check "既存の鍵を残す" grep -qxF 'ssh-ed25519 AAAAexisting other@host' "$auth"
check "新しい鍵を足す" grep -qxF "$key_line" "$auth"

# --- 末尾に改行の無い authorized_keys ------------------------------------
reset_state
mkdir -p "$root/home/ai/.ssh"
printf 'ai:x:1001:1001::%s:/bin/bash\n' "$root/home/ai" >"$root/passwd"
printf 'ssh-ed25519 AAAAnonewline other@host' >"$auth"
check "改行の無いファイルでも成功する" run "$root/key.pub"
check "既存の行をつなげずに残す" grep -qxF 'ssh-ed25519 AAAAnonewline other@host' "$auth"
check "新しい鍵を別の行に足す" grep -qxF "$key_line" "$auth"

# --- root は ai のホームに書かない ----------------------------------------
reset_state
FAKE_RUNUSER_DENY=1 run "$root/key.pub"
check "ai の権限で書けなければ失敗する" test $? -ne 0
check "root の権限では authorized_keys を作らない" test ! -e "$auth"

# --- 断るとき -------------------------------------------------------------
reset_state
FAKE_UID=1000 run "$root/key.pub"
check "root でなければ失敗する" test $? -ne 0
check "root でなければ何も変えない" test ! -s "$root/log"

for group in sudo wheel admin docker; do
  reset_state
  printf 'ai:x:1001:1001::%s:/bin/bash\n' "$root/home/ai" >"$root/passwd"
  mkdir -p "$root/home/ai"
  FAKE_GROUPS="ai $group" run "$root/key.pub"
  check "$group グループの ai を断る" test $? -ne 0
  check "$group グループのときは鍵を入れない" test ! -e "$auth"
done

reset_state
FAKE_SUDO_RULES='User ai may run the following commands on host:
    (ALL) NOPASSWD: ALL' run "$root/key.pub"
check "sudoers で直接 sudo を持つ ai を断る" test $? -ne 0
check "sudo を持つときは鍵を入れない" test ! -e "$auth"

reset_state
printf '%s\n' '-----BEGIN OPENSSH PRIVATE KEY-----' 'b3BlbnNzaC1rZXktdjEAAAAA' \
  '-----END OPENSSH PRIVATE KEY-----' >"$root/private"
run "$root/private"
check "秘密鍵を渡したら断る" test $? -ne 0
check "秘密鍵のときは ai を作らない" test ! -s "$root/log"

reset_state
printf 'not a key\n' >"$root/bad.pub"
run "$root/bad.pub"
check "公開鍵でない 1 行を断る" test $? -ne 0

reset_state
rm "$fake/newuidmap"
run "$root/key.pub"
check "uidmap がなければ断る" test $? -ne 0
check "uidmap がなければ入れるパッケージを示す" grep -q 'uidmap' "$root/out"
check "uidmap がなければ ai を作らない" test ! -s "$root/log"
printf '#!/usr/bin/env bash\n' >"$fake/newuidmap"
chmod +x "$fake/newuidmap"

for pair in dockerd:docker-ce docker:docker-ce-cli; do
  cmd=${pair%%:*}
  pkg=${pair#*:}
  reset_state
  mv "$fake/$cmd" "$root/$cmd.saved"
  run "$root/key.pub"
  check "$cmd がなければ断る" test $? -ne 0
  check "$cmd がなければ $pkg を示す" grep -q " $pkg" "$root/out"
  check "$cmd がなければ ai を作らない" test ! -s "$root/log"
  mv "$root/$cmd.saved" "$fake/$cmd"
done

reset_state
: >"$root/subuid"
run "$root/key.pub"
check "subuid に範囲がなければ断る" test $? -ne 0
check "subuid がなければ linger を有効にしない" bash -c "! grep -q '^loginctl' '$root/log'"
check "subuid がなければ鍵を入れない" test ! -e "$auth"

reset_state
printf 'ai:100000:1\n' >"$root/subgid"
run "$root/key.pub"
check "subgid が 65536 個に足りなければ断る" test $? -ne 0

reset_state
printf 'ai:abc:65536\n' >"$root/subuid"
run "$root/key.pub"
check "subuid の形が崩れていれば断る" test $? -ne 0

if [ "$failures" -ne 0 ]; then
  printf '%d 件失敗\n' "$failures" >&2
  exit 1
fi
printf 'setup-ai-user: すべて通過\n'
