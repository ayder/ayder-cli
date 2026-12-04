# Installing plugins from GitHub

How ayder (2.5.12 and later) finds, installs and updates a plugin hosted on GitHub. It covers what a plugin repository must look like and how its branches and tags should be named.

## 1. Plugin layout

- A plugin is a directory containing `plugin.toml`. It can be the repository root or any subdirectory.
- `[plugin] name` is the installed name, and `version` is what update checks compare. Use dotted non-negative integers such as `1.2.0`. A version that doesn't parse is skipped by the update check.
- Raise `version` on every change you want installed copies to see. The update check compares versions, not commits.
- **No links.** A plugin holds only regular files and folders: no symbolic or hard links. An install leaves out any link it finds, so a plugin that keeps a file behind a link (a shared `LICENSE`, shared helper code) installs without it. Put a copy in the plugin's folder instead.

## 2. Source forms accepted by `ayder plugin install <source>`

| Form | Example | Installs |
|---|---|---|
| Repo path | `https://github.com/<o>/<r>/<path>` | `<path>` on the default branch |
| Tree URL | `https://github.com/<o>/<r>/tree/<ref>/<path>` | `<path>` at `<ref>` |
| Blob URL | `https://github.com/<o>/<r>/blob/<ref>/<path>` | the same as a tree URL |
| Official name | `browser-tools` | `https://github.com/ayder/ayder-plugins/browser-tools`, default branch |
| Official name at a ref | `browser-tools@dev`, `zendriver-tools@feat/x` | `https://github.com/ayder/ayder-plugins/tree/<ref>/<name>` |
| Official name at a release | `zendriver-tools@v1.2.0` | tag `zendriver-tools-v1.2.0`, else `v1.2.0`; version-checked (R4) |
| Local path | `./browser-tools`, `/abs/dir`, `some/dir` | that folder, copied |

- **Local folders:** a bare name that is also an existing folder in the current directory installs that local folder. `name@ref` always installs from GitHub. When a folder `name` exists, `ayder plugin install` says so: "Installing name from GitHub at ref; ./name is not used."
- **Encoding:** a URL may percent-encode a ref or a path (`fix/%2312` for `fix/#12`). It is decoded once, and the install records the real name.

## 3. How a ref in a URL is resolved

The part after `tree/` or `blob/` is a ref followed by a path. A ref may itself contain `/`, so ayder asks GitHub instead of guessing.

1. **Candidates:** the tail is split at each `/`, and the prefixes are tried shortest first: `feat`, then `feat/x`, then `feat/x/plugin`, and so on.
2. **Lookup:** each candidate goes to `GET /repos/<o>/<r>/commits/<candidate>`, with every `/` sent as `%2F`.
   - GitHub accepts a branch, a tag, a full commit SHA, or an abbreviated SHA of 4 or more hex characters.
   - A 422 means "not a ref", so ayder tries the next candidate.
3. **Result:** the first candidate that resolves is the ref, and the rest of the tail is the path. The plugin comes from one archive of that resolved commit (`GET /repos/<o>/<r>/tarball/<sha>`), so a branch moving mid-download can't mix versions, and an install costs the ref lookups plus one request whatever the plugin's file count.
4. **No match:** if no candidate resolves, the install fails with "No branch, tag or commit in <URL> matches a ref of <o>/<r>".

### Naming rules for plugin repositories

Shortest-first resolution is exact for normal names. Follow these rules so it always picks the ref you mean.

- **R1. Don't start a slash branch name with 4 or more hex characters.** Examples are `2026/release`, `cafe/x`, `dead/beef`, and `1234/fix`. The first segment may match an abbreviated commit SHA, and the install then reads the rest of the name as the path and fails. Use a non-hex prefix such as `release/2026`, `feat/…` or `fix/…`. ayder leaves this case as is; it is a naming rule, not something ayder works around.
- **R2. Don't let a tag's name sit on top of a branch's, or the other way round.** For example, don't have a tag `v1` and a branch `v1/fix`. The shorter name wins. (Git already forbids branches `a` and `a/b` existing together.)
- **R3. Don't put plugins under a top-level directory named `tree` or `blob`.** In `https://github.com/<o>/<r>/tree/<x>`, ayder reads `<x>` as a ref, so such a plugin can't be given as a repo path. A tree URL (`/tree/<ref>/tree/<x>`) still reaches it. (A plugin directory named like a branch or tag is harmless. Candidates grow from the start of the tail, so every one tried before the true ref is a prefix of that ref. Only R1 or R2 can make a wrong prefix resolve.)
- **R4. Release tags.** A repository that holds one plugin tags releases `v<version>` (`v1.2.0`). A repository that holds several plugins tags each one `<plugin>-v<version>` (`zendriver-tools-v1.2.0`), because a repo-wide `v1.2.0` would collide between plugins.
  - Install a tagged release with `zendriver-tools@zendriver-tools-v1.2.0`, or with `/tree/zendriver-tools-v1.2.0/zendriver-tools`.
  - The tag has no `/`, so it is the first candidate tried and resolves in one call.
  - Don't use a slash form such as `zendriver-tools/v1.2.0`; it would clash with a branch named `zendriver-tools` (R2).
  - **Shorthand:** `zendriver-tools@v1.2.0` tries `zendriver-tools-v1.2.0` first and then `v1.2.0`. It accepts the result only if that commit's `plugin.toml` says version 1.2.0, and otherwise refuses with both versions named. It applies only to `v` followed by dotted digits. The resolved tag is what gets recorded.

## 4. What an install leaves out

Only the plugin's folder is extracted from the archive, with Python's `tarfile` `data` filter: a member with an absolute path, a `..` path or a device fails the install. Every install, from GitHub or a local folder, leaves out:

- links, symbolic or hard (§1);
- `tests/` in the plugin's own folder (a `tests` folder deeper down, such as a skill or a package named `tests`, is kept);
- at any depth: `.git/`, `.venv/`, `__pycache__/`, `*.pyc`, `.pytest_cache/` and `.ruff_cache/`.

The copy is made beside the installed plugin first (`.installing/<name>` in the plugins folder) and replaces it only once complete, so a copy that fails leaves the installed version and its record as they were.

## 5. What an install records

`plugins.json` (global `~/.ayder/plugins/`, or project `.ayder/plugins/`) keeps these fields for a GitHub install:

| Field | Value |
|---|---|
| `source` | the URL installed from, with official names expanded |
| `source_type` | `github` |
| `ref` | the resolved ref, or `null` for the default branch |
| `commit_sha` | the commit installed |
| `version`, `api_version`, `installed_at` | from `plugin.toml`, and the time of the install |

## 6. Updates

- **Startup check:** at most once a day per source, the TUI reads `https://raw.githubusercontent.com/<o>/<r>/<ref>/<path>/plugin.toml`. It reads `HEAD` when there is no `ref`. If the version there is higher, the TUI suggests `ayder plugin update <name>`.
- **`ayder plugin update`:** re-installs from the recorded `source`, so it follows the same branch or tag.
- **Pinned installs:** an install at a tag or a commit, such as `name@v1.2.0` or `/tree/<sha>/…`, is pinned. Its update check reads that tag or commit, so it never reports a newer version, and `ayder plugin update` re-installs the same release. Install the newer release by its own tag.
- **Older records:** a record written before 2.5.12 has no `ref`. Its update check reads `HEAD`. Its next `ayder plugin update` installs from the branch its URL names, where older ayder installed the default branch.

## 7. Releasing a plugin

The update check compares the `version` at the ref an install follows with the installed one (§6). Release so that this comparison tells users what you mean.

- **V1. Keep the default branch at the released version.** Installs by bare name, by a plain repo URL, and every install from before 2.5.12 follow the default branch. Raising `version` there is what notifies them. Merge a release to the default branch with its new `version`.
- **V2. Bump a development branch only for its own followers.** A `version` raised on `dev/…` or `feat/…` notifies only installs of that branch (`name@dev/…`, or `/tree/dev/…/name`). Bump there when testers should pick a build up, not on every commit.
- **V3. Use dotted numbers only.** `1.2.0` is compared; `1.2.0-rc1`, `1.2.0+build` or `v1.2.0` in `plugin.toml` don't parse, and the update check skips that plugin without a notice. Number a build between releases after the release it follows: `1.1.2.1`, `1.1.2.2` are builds towards the next release and sort below it, so the release `1.2.0` still notifies their testers. Don't use `1.2.0.x` before `1.2.0` is released: it sorts above `1.2.0`, and those testers would never be told about the release.
- **V4. Tag a release on the commit whose `plugin.toml` has that version** (R4). `name@v<version>` refuses a tag whose `plugin.toml` says otherwise.
- **V5. A release-tag install doesn't hear about newer releases** (§6, pinned installs). Point users who want update notices at the bare name, and users who want a fixed release at the tag.

## 8. Access and limits

- **Unauthenticated:** requests are unauthenticated unless `GITHUB_TOKEN` is set, so GitHub's limit of 60 API calls an hour applies.
- **Cost of an install:** each ref candidate is one call (a one-segment ref costs one), a URL without a ref adds one call for the default branch, and the archive is one more, whatever the plugin's file count.
- **Private repositories:** these need `GITHUB_TOKEN`.
