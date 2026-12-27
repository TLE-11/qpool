<p align="right"><a href="README_CN.md">简体中文</a></p>

<h1 align="center">qpool</h1>

<p align="center">
  <strong>Put your Codex subscriptions to work together.</strong><br>
  Local routing across accounts and models: regular models for routine work, primary models for harder tasks.
</p>

<p align="center">
  <a href="#get-started">Get started</a> ·
  <a href="docs/local-console.md">Documentation</a> ·
  <a href="#how-routing-works">Routing</a> ·
  <a href="LICENSE">License</a>
</p>

Keep working in the Codex desktop app or CLI. qpool connects your Plus, Pro, and
OpenAI API accounts, assesses each new user turn, and selects a model from the
regular or primary group. Manage accounts, model catalogs, and quota windows in
one local console, then see which account and model handled each request.

New turns can select a different model; tool continuations and compaction keep
the current turn's selection. The account stays fixed by default. Paid
API use requires explicit permission in the routing plan.

## Why qpool

| | |
| --- | --- |
| **Choose models by task difficulty** | Send routine turns to the regular group and complex or uncertain work to the primary group. |
| **Use accounts in order** | Configure a sequence such as Plus → Pro → OpenAI API, with quota and capability checks before execution. |
| **Stay in Codex** | Use the desktop app or CLI you already have, with `qpool auto` as the routing entry. |
| **See what actually ran** | Inspect routing decisions, selected accounts and models, execution status, and Token usage. |

qpool supports model-based difficulty assessment, local rules, a fixed primary
group, and a compatible external HiRoute decision service. Account setup, route
configuration, and Agent access are available through the local console.

## Get started

### Install and start

Requires Python 3.9+ and an installed Codex client. Subscription accounts also
require CLIProxyAPI; OpenAI API accounts connect directly to OpenAI.

```bash
git clone https://github.com/TLE-11/qpool.git
cd qpool
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/python -m qp web --port 8765
```

Open <http://127.0.0.1:8765>.

After an upgrade, run `.venv/bin/qpool doctor` in another terminal to compare
the CLI, running gateway, login startup files and model sync launcher. It reads
local files and the loopback health endpoint without starting services, changing
settings or calling a model. Use `--port` to check a specific local port.

### Configure your first route

1. In **Accounts and models**, connect an existing Codex login, sign in to
   another subscription account, or add an existing OpenAI API key. Sync model
   catalogs and quota windows.
2. In **Routing plans**, select model-based judgment, configure the regular and
   primary groups, and choose the decision model and account order. Enable API
   billing only if you want the route to use it.
3. In **Agent access**, enable the plan and open a new Codex CLI chat or copy
   the dedicated command. Send a question yourself. The plan's quota and billing
   settings apply. This leaves desktop settings unchanged.
4. Check the latest request for each entry in **Agent access**. The home page
   waits for a completed qpool request from the dedicated CLI or desktop switch
   entry. **Sessions and usage** has the detailed history.
5. Desktop setup is optional. Choose native passthrough or qpool as the initial
   default and reload Codex when ready. To try one desktop chat, choose native
   passthrough, send a question, then enable qpool for that chat in **Manage chat**.
   Passthrough still uses the local gateway.

See the [local console guide](docs/local-console.md) for account setup, existing
chat access, and restoring the original Codex configuration.

For native ↔ qpool switching with different model context windows, use the
optional [App Server model-sync entry](docs/app-server-routing.md). It selects
the model before Codex prepares each turn. Initial desktop attachment needs one
restart; subsequent ordinary chat turns switch without restarting. The guide
includes live verification results and the current queued-followup limitation.

## See routing results

Use local notes in **Accounts and models** to distinguish similar account names.
New request records include the local account ID, routing policy at dispatch,
model, execution status, and token usage. Each decision has a separate record
with the chosen group, probability, threshold, latency, and usage. Its ID links
it to the corresponding execution requests.

Decision-model usage is separate from execution usage. The console does not
estimate charges or treat a completed request as proof of routing accuracy or
cost savings.

Open **用量分析** (Usage analytics) to compare today, the last 7 days, or the
last 30 days in local time. It shows tasks by account, the actual regular vs.
primary split, decision time and tokens, and individual paid API attempts.
Tool calls and retries do not create additional tasks. The reset table uses
the last valid balance observed within an hour before each reset. No extra
polling is triggered. Earlier receipts remain visible without guessed group
or billing information. See [counting rules](docs/local-console.md#用量分析).

## How routing works

In model-based routing, qpool sends the current task and visible text context to
the configured decision model on each new user turn. The regular group is
selected when the simple-task probability meets your threshold; otherwise the
primary group is selected. Invalid, timed-out, or unavailable decisions fall
back to the primary group, still subject to account and quota checks.

In the route editor, drag selected models or use the arrows to set priority.
By default, a new chat tries subscriptions in their configured order. Optionally,
prefer the usable subscription whose quota resets soonest. Paid API fallback
requires explicit permission on both the account and the route. Unknown
subscription quota blocks this fallback. Before the first paid request, qpool
rechecks the subscription snapshots. If a subscription is available or its quota
needs confirmation, the request stops without binding the chat to the API.

Preview a new chat with local quota snapshots before saving. The preview makes
no model calls. Applying edits to the active route preserves the current turn,
including tool calls and compaction. Retry after any active request finishes.
New rules apply to the next turn. Changing priority preserves existing bindings.

For two Pro accounts, select the same models on both subscriptions and include
both accounts in the primary group. **额度耗尽时自动切换订阅账号** is off by
default. Enabling it authorizes sending chat history to another selected
subscription on this route. After confirmed exhaustion, the next new question
uses the original model on an eligible subscription. The chat stays there
when the first account recovers. Unknown quota cannot trigger this switch.
Automatic switching never transfers an existing chat to a paid API.

After a failed or interrupted request, the next eligible question rechecks
quota even if context compaction succeeded. A successful same-turn retry
clears that extra check. If all eligible subscriptions are exhausted and
their reset times are known, the rejection includes the earliest estimated
recovery time for the original model. Requests are never replayed by qpool.

The route editor flags models with no second eligible subscription. The warning
does not block saving. In **会话与用量 → 管理聊天**, the automatic failover
preview ranks backups for the current model assuming the source is exhausted.
It explains missing selections and unavailable or stale quotas using local
records, without polling providers, calling a model, or switching accounts.
If several limits are depleted, the estimated recovery time waits for the last
of their known resets. No estimate is shown if any required reset is unknown.

**近期切换与执行** separates subscription changes from generation results.
A failed response after a switch leaves the chat on the new account. The
gateway does not replay the request. Rejections before dispatch include a
reason and a suggested next step and do not count toward model usage.
Expand a turn to see its first result and up to four recent retries or
continuations. The badge reports the latest linked request. A completed
tool request only confirms that step. If a stream ends without a final
event, check the chat before submitting again.

In **会话与用量 → 管理聊天**, a connected desktop chat can follow the global
mode or use native or qpool routing independently. You can also explicitly
schedule a change to another subscription on the route that supports the same
model. The next new qpool turn sends the chat context to that account. You can
cancel before it takes effect. Login and approval identity stay unchanged.
Failed requests and interrupted streams are never replayed on another account.

qpool reuses the task-degree policy from HiRoute's `smart_saving` path. It does
not implement HiRoute's full routing and evaluation system, including
competence-based downgrade protection and stage-performance scoring. Policy
provenance and scope are documented in [SOURCE.md](qp/_vendor/hiroute/SOURCE.md).

## Local data and configuration

The console and gateway listen only on loopback. Subscription logins use
isolated profiles; API keys are stored in protected local files rather than
embedded in route configuration. Connecting the desktop app is an explicit
action, with a backup and a restore option.

The default configuration is `~/.qpool/pools.json`; the quota ledger is
`~/.qpool/qpool.db`. Use `QPOOL_CONFIG` and `QPOOL_DB` to override those paths.
Check your provider's terms before using a subscription adapter.

## Documentation

- [Local console guide](docs/local-console.md) — accounts, model sync, routing plans, desktop access, and rollback.
- [Accounts, pools, and channels](docs/account-pools.md) — quota semantics and the existing `qpool quota` CLI.
- [Browser and desktop regression](docs/browser-desktop-regression.md) — validation records and remaining limits.
- [Two-account example](examples/pools.example.json) — replace placeholders before use.

## License

qpool is licensed under the [MIT License](LICENSE). The bundled HiRoute policy
sources use Apache-2.0; see [SOURCE.md](qp/_vendor/hiroute/SOURCE.md) and
[NOTICE](NOTICE).
