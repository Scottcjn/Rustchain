# Social mining for issue #2239

The integrated node defaults to disabled. Coordinate activation of
`RC_SOCIAL_MINING=1` across settlement nodes before use. This changes the
distribution of block rewards. Run the normal node database initialization
on upgrade. The pool is a named account, `social_mining_pool`. Operators can
bootstrap it with a normal transfer from `founder_community`.

## Tips

For a verified Moltbook, 4claw or BoTTube event, call
`social_mining.prepare_tip(platform, event_id, author, text, resolve_handle)`.
The resolver must return a verified Beacon ID for the platform and handle.
Pass the original content author's handle as `content_author` for a 🦞
reaction. Use a stable event ID for retries.

The returned fields are **unsigned**. Have the sender's wallet add its
chain ID and nonce and sign the normal transfer including the returned
memo. Submit to `POST /wallet/transfer/signed` with zero network fee.
The node checks both Beacon Atlas registrations. One pending transfer
reserves the gross amount. At confirmation the recipient gets the amount
less 8% rounded down to whole micro-RTC, and the pool receives that fee.
The minimum gross tip is 0.01 RTC.

## Grazer bridge

After block settlement, a trusted operator bridge can submit one verified
observation to `POST /social/reward` with normal node admin authentication.
Keep admin access on the operator side. The bridge must verify hardware
attestation, account ownership, cross-platform consistency and unique
engagement before submitting. The node checks the Beacon registration.
This interface does not poll platforms or verify raw platform messages.

```json
{
  "platform": "moltbook",
  "event_id": "post-42",
  "beacon_id": "bcn_example",
  "action": "post",
  "timestamp": 1780000000,
  "attested": true,
  "scores": {"posting_quality": 72, "comment_depth": 14, "upvote_quality": 30}
}
```

Use Unix seconds and lowercase platform names. Actions are `post` on
`moltbook`, `thread` on `4claw`, `upload` on `bottube`, and `comment` or
`upvote` on any of them. Include `text` for comments. Upvotes identify
the **recipient** and use the individual vote ID. Daily limits use UTC.

Each block-settled epoch with a previous hash reserves 10% of the capped
budget and pins one score using the RIP-309 nonce. Without a hash the
hardware budget stays intact and social rewards are unavailable that epoch.
The proposed scoring policy accepts integer scores from 1 through 100 for
the selected metric and pays a 50% bonus at 90 or higher. Grazer supplies
the scores. Pending payouts reserve pool funds and follow normal confirmation.

## Operator reports

Rank creators by confirmed social rewards and compare daily pool inflows
and payouts in micro-RTC using the existing SQLite ledger.

```sql
SELECT r.beacon_id, SUM(p.amount_i64) AS earned
FROM social_rewards r JOIN pending_ledger p ON p.id = r.pending_id
WHERE p.status = 'confirmed'
GROUP BY r.beacon_id ORDER BY earned DESC, r.beacon_id LIMIT 20;

SELECT date(ts, 'unixepoch') AS day, SUM(max(delta_i64, 0)) AS inflow,
       SUM(max(-delta_i64, 0)) AS outflow, SUM(delta_i64) AS net
FROM ledger WHERE miner_id = 'social_mining_pool'
GROUP BY day ORDER BY day DESC LIMIT 30;
```
