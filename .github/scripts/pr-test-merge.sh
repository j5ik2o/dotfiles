#!/usr/bin/env bash
# PR CI が検査するコミット（現在の base ブランチの先端と現在の PR head の試験マージ）を決める。
#
# イベントのペイロードは古い base SHA を持ち、refs/pull/N/merge は base が進んだ後も
# 数分古いままで残ることがある。そこで両方を現在の PR と照合し、GitHub の試験マージが
# 古いままならローカルで試験マージを作り、bundle にして製品ジョブへ渡す。
#
# 完全な clone の中で動かす。入力（環境変数）: PR_NUMBER, EVENT_HEAD_SHA,
# GH_TOKEN, GITHUB_API_URL, GITHUB_REPOSITORY, GITHUB_OUTPUT, RUNNER_TEMP。
# 出力: sha, checkout_ref, test_merge ("sha base head"), bundle_name。
set -euo pipefail

attempts=${PR_TEST_MERGE_ATTEMPTS:-6}
sha40='^[0-9a-f]{40}$'
if [[ ! "$PR_NUMBER" =~ ^[1-9][0-9]*$ || ! "$EVENT_HEAD_SHA" =~ $sha40 ]]; then
  echo '::error::Missing or invalid PR number or head SHA in the event'
  exit 1
fi

for (( attempt = 1; attempt <= attempts; attempt++ )); do
  if (( attempt > 1 )); then sleep 5; fi
  # PR を読むことで refs/pull/N/merge の再計算も促す。
  current=$(gh api "$GITHUB_API_URL/repos/$GITHUB_REPOSITORY/pulls/$PR_NUMBER" \
    --jq '[.state, .base.ref, .head.sha] | @tsv')
  IFS=$'\t' read -r state base_ref head_sha <<< "$current"
  if [[ "$state" != open || "$head_sha" != "$EVENT_HEAD_SHA" ]]; then
    printf '::error::This event is for head %s, but the PR is %s with head %s\n' \
      "$EVENT_HEAD_SHA" "$state" "$head_sha"
    exit 1
  fi
  # API の base SHA は base ブランチへの push より遅れることがある。先端そのものを読む。
  tip=$(git ls-remote --exit-code origin "refs/heads/$base_ref")
  IFS=$'\t' read -r base_sha tip_ref <<< "$tip"
  if [[ ! "$base_sha" =~ $sha40 || "$tip_ref" != "refs/heads/$base_ref" ]]; then
    printf '::error::Cannot read the tip of base branch %s\n' "$base_ref"
    exit 1
  fi
  expected="$base_sha $head_sha"
  parents=
  if git fetch --quiet --no-tags origin "+refs/pull/$PR_NUMBER/merge:refs/pr-ci/candidate"; then
    candidate=$(git rev-parse --verify 'refs/pr-ci/candidate^{commit}')
    parents=$(git show -s --format=%P "$candidate")
  fi
  printf 'Attempt %s: current parents (%s) %s, GitHub merge parents %s\n' \
    "$attempt" "$base_ref" "$expected" "${parents:-none}"
  if [[ "$parents" == "$expected" ]]; then
    printf 'Using GitHub test merge %s\n' "$candidate"
    printf 'sha=%s\ncheckout_ref=%s\ntest_merge=%s %s\n' \
      "$candidate" "$candidate" "$candidate" "$expected" >> "$GITHUB_OUTPUT"
    exit 0
  fi
done

# 最後の試行で読んだ両親から試験マージを作る。枝が再び動いても
# すべての製品ジョブが同じコミットを検査できる。
git fetch --quiet --no-tags origin "$base_sha" "$head_sha"
if ! tree=$(git merge-tree --write-tree "$base_sha" "$head_sha"); then
  printf '::error::Cannot create a conflict-free test merge of %s\n' "$expected"
  exit 1
fi
merge=$(GIT_AUTHOR_NAME='PR CI' GIT_AUTHOR_EMAIL='noreply@github.com' \
  GIT_COMMITTER_NAME='PR CI' GIT_COMMITTER_EMAIL='noreply@github.com' \
  git commit-tree "$tree" -p "$base_sha" -p "$head_sha" -m "Test merge of $head_sha into $base_ref")
git update-ref refs/pr-ci/merge "$merge"
git bundle create --quiet "$RUNNER_TEMP/pr-test-merge.bundle" refs/pr-ci/merge "^$base_sha"
printf 'GitHub merge stayed outdated; built test merge %s\n' "$merge"
printf 'sha=%s\ncheckout_ref=%s\ntest_merge=%s %s\nbundle_name=pr-test-merge-%s\n' \
  "$merge" "$base_sha" "$merge" "$expected" "${GITHUB_RUN_ATTEMPT:-1}" >> "$GITHUB_OUTPUT"
