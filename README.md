# predicted-stocks-quiet-alpha

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Rtl-001/predicted-stocks-quiet-alpha/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Rtl-001/predicted-stocks-quiet-alpha/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Quiet Alpha is a standard-library Python paper equities executor for predicted.gg. Phase 1 is disabled and has not been entered in the competition.

## Run it

```sh
python3 bot.py dry-run
python3 -m unittest discover -s tests -v
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=Rtl-001&utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>

## Fixed strategy

Initial account: $100,000. Target: SPY 15%, QQQ 8%, XLV 5%, XLP 5%, IEF 7%, with 60% cash, no shorts and no leverage. First tranche: $9,000 / $4,800 / $3,000 / $3,000 / $4,200 on December 23, 2026 starting 10:15 ET. Second tranche: $6,000 / $3,200 / $2,000 / $2,000 / $2,800 on December 24 starting 10:10 ET. Symbol starts are two minutes apart. A December 23 loss of at least 0.30% cancels second-tranche stock additions. Normal operation targets 15 filled orders; actual fills and eligibility are not guaranteed.

Checks run at 10:30 and 15:10 ET (12:15 on December 24). Daily losses of 0.20%, 0.35%, 0.55%, and 0.75% respectively halt additions, halve positions proportionally, cap exposure at 10% of equity, and flatten. Drawdowns of 0.65% and 0.90% from the observed contest high respectively cap exposure at 10% and flatten. Cumulative profit of 0.60% halves positions; 1.00% flattens. Once 0.60% has been observed, a 0.25% decline from the high flattens. The strictest simultaneous reduction wins. Every tier latches once for the entire contest, including daily-loss tiers. Any triggered rule permanently halts additions, with no automatic restoration.

Final exit starts December 30 at 15:15 ET: QQQ, SPY, XLV, XLP, IEF. At 15:35 the process checks for and retries residual holdings. Market orders only run during configured regular sessions. Pending orders block replacement orders until terminal; partial terminal fills or refusals retry at 50% of the remaining amount, with at most two extra orders and 120 seconds between retries. The unfilled balance after that budget remains visible in state and logs.

## Operation

Python 3.9+ with system IANA timezone data; no pip packages. Commands: tranche1, tranche2, risk-check, final-sell, status, dry-run. Every command defaults to an offline plan unless --live is supplied. Live access requires all three: --live, PREDICTED_API_KEY, and the configured ENABLED file. A nonzero finalized eight-character lowercase commit prefix is also required. Phase 1 deliberately retains 00000000 and no ENABLED.

strategy.json configures amounts, thresholds, delays and protected external state/log paths. Once the final submission commit is selected, the operator must set its prefix in the deployed config before activation, keeping a record of the submitted commit; no self-referential commit hash is attempted. run_live.py loads only the API key from the specified protected agent file into the child process environment without printing it. After finalization and activation:

    python3 run_live.py risk-check --live

cron.txt contains date-specific UTC entries for 2026. It is prepared, not installed. The bot enforces the year and regular session dates because conventional cron has no year field. State writes are atomic and fsynced; a file lock serializes processes. The immutable intent journal allocates mf1.<commit8>.<n> before networking. A lost response uses client-id lookup and/or the exact same POST body. Each distinct split has a fresh monotonic id. Do not delete or roll back the state file or edit allocated order bodies.

Day-one baseline is $100,000. Later daily baselines come from the most recent equity point within ten minutes before the previous trading session close, using the authenticated all-history equity curve. Missing or stale close data blocks execution. This preserves overnight loss measurement. The high is the highest observed API curve point or risk snapshot, so sparse venue samples and scheduled checks cannot guarantee intraday stop prices. Exhausted risk plans are reported for operator review; liquidation checks actual positions again at 15:35. This fixed plan does not promise positive returns or a prize.

## Offline grading and pending Phase 2

main.py does no networking or trading. It copies the real adjacent PREDICTED.json bytes to $MAKEFUN_OUTPUT_DIR/PREDICTED.json (default /output), using a fresh inode with mode 0644. Without the artifact it exits 0 and writes PHASE1_NOT_BOUND.txt explicitly marking the missing binding. Tests create fake artifacts only in temporary directories. This repository intentionally contains no fake PREDICTED.json: a real claim/bind artifact is required before submission.

Pending: GitHub authentication and public publishing, human claim, authorized bind and real artifact, finalized commit prefix, activation, and later transcript bundling/submission. Phase 1 performs no orders and installs no cron. The target GitHub owner in the three badges is Rtl-001; a public repository is pending authentication.

## Original implementation choices

The executor pairs immutable order intents with restartable risk quantity snapshots, so replay does not resize a partially executed reduction. It combines an observed high and prior-close anchors with persistent tier latches. Offline grading is an independent small entry point, and live activation has an additional placeholder-commit interlock. The geometric avatar uses only Python PNG chunks and zlib.
