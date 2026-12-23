{ ... }:

{
  # ============================================================
  # j5ik2o-mac-mini 固有設定
  # ============================================================

  # Homebrew casks (フルセット)
  homebrew.casks = [
    # ブラウザ
    "google-chrome"
    "firefox"
    "arc"

    # 開発ツール
    "jetbrains-toolbox"
    "visual-studio-code"
    "zed"

    "cursor"
    "windsurf"
    "antigravity"
    "kiro"
    "kiro-cli"

    "iterm2"
    "warp"
    "wezterm"
    "ghostty"
    "cmux"

    "docker-desktop"
    "github"

    "parallels"

    # AI / ML
    "lm-studio"
    "chatgpt"
    "claude"
    "aionui"
    "codex-app"
    "grok-bot"
    "t3-code"

    # ユーティリティ
    "coteditor"
    "raycast"
    "1password"
    "1password-cli"
    "karabiner-elements"
    "rectangle"
    "alt-tab"
    "stats"
    "monitorcontrol"
    "cleanshot"
    "angry-ip-scanner"
    "tailscale-app"
    "geekbench"

    # コミュニケーション
    "slack"
    "discord"
    "zoom"

    # クラウドストレージ
    "dropbox"
    "google-drive"

    # その他
    "notion"
    "obsidian"
    "mactex"
    "spotify"
  ];

  # Mac App Store アプリ
  homebrew.masApps = {
    "LINE" = 539883307;
    "Pages" = 361309726;
  };

  # Homebrew クリーンアップ戦略
  homebrew.onActivation.cleanup = "zap";

  # /etc/hosts 更新
  system.activationScripts.hostsEntry.text = ''
    set -euo pipefail
    if /usr/bin/grep -qE '^10\.0\.1\.160[[:space:]]+j5ik2o-desktop$' /etc/hosts; then
      /usr/bin/sed -i "" -E '/^10\.0\.1\.160[[:space:]]+j5ik2o-desktop$/d' /etc/hosts
    fi
    if ! /usr/bin/grep -qE '^10\.0\.1\.158[[:space:]]+j5ik2o-desktop$' /etc/hosts; then
      echo "10.0.1.158 j5ik2o-desktop" >> /etc/hosts
    fi
  '';
}
