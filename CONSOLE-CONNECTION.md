# Growth Console on Windows

The Windows scheduled task `MeDo-Reddit-Agent` runs the existing browser worker and its Growth Console adapter. Windows initiates the connection over HTTPS. The private dashboard and RDP ports can stay on the company network.

In the Windows agent directory, `central.json` holds the deployed worker API URL, the public project key, and account bindings. The worker sends the public key as a bearer token plus its private, revocable worker credential in `x-worker-token`. The installer stores the private credential in `runtime/central-token.dpapi`, encrypted for the Windows user that runs the worker. Keep both files out of Git. When upgrading the worker, preserve those files, `.env`, the browser profiles, and the SQLite database.

In the console, select a campaign, choose a platform and action, and assign the Windows worker. Tasks addressed to an unavailable capability remain queued until a compatible worker becomes ready. Workers return measured model usage when available. Every result, source URL and verified publication link comes from the executor.

| Task | Destination | Result |
| --- | --- | --- |
| Discover | Approved subreddit, supported DEV feed/tag, configured Indie Hackers feed or X search supported by the discovery adapter | Read a bounded batch and return source links. |
| Respond in draft mode | Exact public thread URL on the selected platform | Retrieve source context, then generate a private OneAPI draft. The source must permit that processing. |
| Publish in draft mode | Configured subreddit or forum channel, or X `@handle` | Write an original post from the operator brief. For tutorials give a specific 40–2400 character brief. |
| Respond or publish in live mode | Same destination plus a verified dashboard account | Check configured policy, account, caps, freshness and duplicate history. Verify the publication against its permalink. |

## Discovering conversations from MeDo Radar

The paired Windows worker reads the official Radar v1 API over company HTTPS. Select **Discover**, choose a platform, use destination `radar`, assign the Windows worker and leave the social account empty. On Reddit, `r/nocode` limits the read to that community. Radar supplies original posts, source timestamps and source health.

```json
{
  "radar_discovery": {
    "enabled": true,
    "api_version": "v1",
    "destinations": {
      "reddit": ["radar", "r/nocode"],
      "hn": ["radar"],
      "x": ["radar"],
      "dev": ["radar"],
      "producthunt": ["radar"],
      "indiehackers": ["radar"]
    },
    "days": 7,
    "assess_per_task": 12,
    "qualify": true,
    "auto_answers": true
  }
}
```

Windows reads `GET /v1/items/changes` into the worker SQLite database. The records and their continuation cursor commit together. A restart resumes the previous checkpoint. Later eligibility withdrawals remove a record from the candidate queue. During an upstream outage, Windows can assess previously saved originals and reports the sync error alongside the last successful sync. A newly qualified v1 answer requires a successful check against the exact current Radar record.

OneAPI compares the original author's words with documented MeDo capabilities and templates. This configuration assesses up to 12 records per platform task. Hourly scans prioritize people asking for help building a specific app, form or website and sample up to three weaker candidates. Remaining questions stay available for later scans within the configured window. A one-off task can use the full batch. The discovery receipt records how many direct requests and other candidates were selected.

The fit check omits quoted replies and fenced examples from the author's evidence. For long posts it reads the opening and ending first. A provisional match then gets a second check against all available author text, so a requirement in the middle can change the decision. Windows saves successful assessments individually and retries unresolved model output later. The worker's daily call and token limits apply across platforms. A configured platform can have zero collectors or zero eligible questions.

For an hourly intake, enroll the platform with recurrence `radar-hourly-v2`, mode `draft` and destination `radar`. Confirm the live worker heartbeat advertises read and draft-reply capabilities. A qualified post produces a private reply task keyed to the source and campaign. Source and answer appear under **Activity**. Campaign and workspace pause controls govern scheduled processing. Check **Performance** for qualified opportunities and verified outcomes. A saved draft has no public permalink.

Previous installations without `api_version` keep the overlapping-window Reddit and X intake. Its six-hour schedule and five candidates per run continue until an operator replaces it. When upgrading an existing workspace, confirm the new private tasks run before retiring their legacy queued successors.

Reddit qualification also requires the worker’s existing AI-processing permission. Set `qualify` to `false` for a collection-only task.

Live browser writes use the existing automatic publication checks and local outbox. The worker checks the task lease with the console immediately before submitting and verifies the bound identity on the platform. A stale or cancelled task stops before submission. An uncertain send raises an alert and is never retried automatically. A dashboard draft never enters the Windows posting queue. The supported content language is English.

After saving a Reddit or Indie Hackers account under **Platforms**, copy its account ID from the saved account row. Bind that workspace ID to the signed-in Windows username in the preserved `central.json` file:

```json
{"accounts":{"WORKSPACE_ACCOUNT_UUID":{"platform":"reddit","username":"EXPECTED_ACCOUNT"}}}
```

Restart the Windows agent after binding an account. Existing local policy, quota, and pause controls apply to live sends. The dashboard reports actual available actions in each heartbeat. DEV supports private drafts for these marketing tasks. Indie Hackers browser interaction needs its configured permission and dedicated profile. Original X posts use the official API and the dedicated MeDo account configuration in `console_x`; X replies are draft-only. A browser login or CAPTCHA requires the same Windows profile through the existing RDP session.

The hourly Radar schedule creates private drafts. Connecting a brand account does not change that schedule or dispatch an existing draft. A separately authorized Reddit live reply uses the native Reddit thread, rechecks the identity and current discussion, and records the returned public permalink. Check the account's commercial approval and the destination community's rules before enabling that path. [Reddit Responsible Builder Policy](https://support.reddithelp.com/hc/en-us/articles/42728983564564-Responsible-Builder-Policy)

For a direct Reddit follow-up, enter the incoming comment's own permalink as the Respond destination. Windows matches its native parent ID to a recent publication receipt for the bound account and rereads both messages before submitting. The thread must still be open. An opt-out, an existing answer from the account, a changed parent or a reached conversation limit stops the send. Manually published parent messages have no Windows receipt.

Use DEV and Hacker News research to learn what people need. Both communities ask people to write their own comments. X requires the recipient's opt-in and prior written approval for an AI reply bot. A search hit alone does not provide either. [DEV commenting guidelines](https://dev.to/guidelines-for-ai-assisted-articles-on-dev) · [Hacker News guidelines](https://news.ycombinator.com/newsguidelines.html) · [X automation rules](https://help.x.com/en/rules-and-policies/x-automation)

On the dedicated server, the Reddit Chrome profile can use a company HTTPS proxy stored in `runtime/reddit-egress.dpapi`. Windows decrypts it under the scheduled task's user. Preserve that file on upgrades. DEV public discovery and the internal OneAPI endpoint use their own routes. A Reddit challenge raises an Attention alert naming the task and worker. Solve it in that existing Windows browser, then open `http://127.0.0.1:8765` on the server and select **I solved it — check and resume**. After the worker verifies access, queue a fresh discovery task if the original task failed.

A writing task with `Gateway HTTP 401` reached OneAPI. Validate the marketing worker's `ONEAPI_API_KEY` against its configured Comate endpoint and replace an invalid key in the worker's protected `.env`. A new private task reads the current key. The workspace dashboard needs no copy of this credential.

For the token quota budget, Windows uses its existing daily OneAPI token and call limits. A hard USD cap needs remaining dollars and prices for the selected model from the console. Unknown usage and prices stay unknown.

To verify a deployment, open Workers, request diagnostics, then run one discovery and one private draft task. Check the source links, Content, usage, and task history. An account, policy, CAPTCHA or network blocker is recorded on the corresponding task. To roll back, stop the scheduled task, restore its backed-up source, then start it again. Revoke the token from Workers when retiring the connection.
