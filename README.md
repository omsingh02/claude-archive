<p align="center">
  <img src=".github/logo.svg" width="64" height="64" alt="claude-archive">
</p>

<h1 align="center">claude-archive</h1>
<p align="center">
  <b>Plain-text, git-friendly local archiver for claude.ai chats and artifacts.</b>
</p>

---

`claude-archive` reads open `claude.ai` browser tabs over Chrome DevTools Protocol (`IndexedDB` cache + server API), writes lossless JSON snapshots plus readable Markdown, and downloads conversation attachments, outputs, and widgets locally.

> **Unofficial.** Not affiliated with Anthropic. Uses Chrome DevTools Protocol against your own signed-in browser session. Keep `--remote-debugging-port` bound to `127.0.0.1` in a dedicated browser profile.

## Install

```sh
pip install .
```

## Usage

Start a dedicated browser profile signed into `claude.ai`:

```sh
google-chrome --remote-debugging-port=9223 --user-data-dir="$HOME/.claude-archive-profile"
```

Run commands:

```sh
claude-archive sync              # archive every open claude.ai account (default)
claude-archive list              # show cache vs archive status
claude-archive show <uuid>       # print one archived chat as Markdown
claude-archive search <regex>    # search across archived Markdown files
claude-archive rebuild           # re-render Markdown from raw/ snapshots
```

Archives default to `$XDG_DATA_HOME/claude-archive` (override via `CLAUDE_ARCHIVE_DIR` or `--archive`). Import official JSON exports offline with `claude-archive sync --from-file export.json --archive ./out`.

## Test

```sh
pytest
ruff check .
```

## License

[MIT](LICENSE)
