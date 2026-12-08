# Agent instructions

Do not commit, push, or merge to `main`.

When you finish a change:

1. Create a branch if you are not already on one.
2. Commit with a message that explains why the change exists and use angular commit messages.
3. Push a PR.  If there is an issue being solved, remember to include that in the PR.
4. Add a comment to the issue explaining the results of debugging the issue.

Do this even when the user did not explicitly ask for a commit or PR. A change is not done until the commands to open the PR have been given.

## Do not push from the Cursor sandbox

`git push` and `gh` do not work from this environment (Cursor sandbox proxy). Never attempt them. Never retry with extra permissions, `required_permissions`, or a cloud agent.

Give the user the exact commands for **fish** (this clone’s remote is `eyal0`; `push.autosetupremote=true` so `git push` needs no `-u`). Do not print bash heredocs or `$(…)`. Use a fish multiline quoted `--body`:

```fish
git push
gh pr create --repo eyal0/subzero-ble-homeassistant --title "…" --body '
## Summary
- …

## Test plan
- [ ] …
'
```

Use a cloud agent only when the user asks for one, or the work cannot run in this checkout.

## Branch names

The local branch name and the GitHub PR branch must be the **same string** (the default once the user runs `git push` from this branch).

Do not publish a second remote branch (`cursor/…` or otherwise) for the same change.

## Cursor Cloud specific instructions

Cloud Agent bootstrap runs `.cursor/cloud-agent-install.sh` (Python 3.14 venv + test deps) and `.cursor/cloud-agent-start.sh` (Docker daemon for hassfest). Add `export PATH="${HOME}/.local/bin:${PATH}"` before calling tools from `.venv/bin`.

Canonical checks (same as **Validate** CI):

```bash
.venv/bin/pytest tests \
  --cov=custom_components.subzero_ble.config_flow \
  --cov-report=term-missing \
  --cov-fail-under=100

sudo docker run --rm -v "$(pwd):/github/workspace" ghcr.io/home-assistant/hassfest
```

There is no runnable Home Assistant instance in this environment; BLE hardware is not available. Development is unit tests plus hassfest/HACS validation in CI.
