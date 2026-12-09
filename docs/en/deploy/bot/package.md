# Script Deployment

LKMBot provides an installation script for Linux. The script installs `uv`, LKMBot, and Python 3.12.

## Linux

Interactive installation:

```bash
curl -fsSL https://docs.astrbot.app/install.sh | bash
```

Unattended installation:

```bash
curl -fsSL https://docs.astrbot.app/install.sh -o install.sh
bash install.sh --language en-US --download-source official --non-interactive
```

`--download-source` accepts `china`, `official`, or `custom`. The default language is English. If the source is omitted, Chinese uses the mainland China mirrors; English and Japanese use official sources.

The mainland China option also configures the USTC mirror for Python 3.12 and retries with the official Python source on failure. Existing Python mirror environment variables or explicit options take priority.

## After Installation

The installer runs `uv tool update-shell`. Reload the environment for your shell:

```bash
# Bash
source ~/.bashrc
# Zsh
source ~/.zshrc
# Fish
source ~/.config/fish/config.fish
```

Then run these commands manually:

```bash
bot init
bot run
```

> LKMBot installed by the script is managed by uv. See [Update LKMBot](../update.md#package) for the upgrade steps.
