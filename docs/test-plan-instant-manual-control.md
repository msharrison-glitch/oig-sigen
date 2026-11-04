# Test plan: Sigen "Instant Manual Control"

Status: PLAN ONLY. Nothing here has been run. Step 3 onward commands the
Sigen, so it needs the owner's go-ahead on the day.

## The question

Can one cloud call make the Sigen grid-charge for a set time **while Sigen AI
stays the selected mode**, and then stop by itself?

If yes, `--via-cloud` can drop the "OIG Charge" profile swap, the restore
record, the deadman and the 30003 stand-down logic. If no, nothing changes and
we have lost a few pence.

Source of the endpoint: other people's code (`solidfox/sigenergy-cloud`
`client.py`, also `psi70y/Sig-Smart-Port-Control`, `seud0nym/sigenergy2mqtt`).
Never exercised on this plant.

    PUT  device/energy-profile/instant/manunal
         {"enable": true, "stationId": <int>, "mode": "0",
          "duration": "<minutes>", "powerLimitation": "<kW>"}
    PUT  device/energy-profile/instant/manunal                  (cancel)
         {"enable": false, "stationId": <int>, "mode": "",
          "duration": "", "powerLimitation": ""}
    GET  device/energy-profile/instant/manunal/{stationId}      (state)

`mode "0"` is Charging. **Do not try any other mode value**: the others are
not verified and one of them may discharge or export.

## What each step answers

| # | Question | How we know |
|---|---|---|
| 1 | Does the endpoint exist for us at all? | GET returns 200 and a sane body |
| 2 | Is it idle right now? | GET body shows nothing active |
| 3 | Does `enable` take, and does Sigen AI stay selected? | 30003 still 1, cloud `currentMode` still 1 |
| 4 | Does it charge from the GRID? | 30005 jumps by about the limit; 30037 positive |
| 5 | Is `powerLimitation` honoured? | 30037 holds near the limit, not the rated 12.6 kW |
| 6 | Does cancel work early? | 30037 falls back within ~30 s of `enable:false` |
| 7 | Does it EXPIRE on its own? (the whole prize) | 30037 falls back at `duration`, nobody cancelled |
| 8 | What does the app show? | owner looks at the mySigen screen |

Steps 1-2 are read-only and can be done any time. Steps 3-6 are one short run.
Step 7 is a second, longer run and is the one that matters.

## When

**Evening, 19:30-23:00, on a night with no live dispatch and nothing held.**

- Sigen AI is coasting then, battery low (~10%), so a charge is unmistakable
  against a quiet baseline, and well clear of the 95% SOC ceiling.
- The grid CT reads house load only, so a step of about the limit is easy to see.
- Not 17:00-19:00 (Sigen AI is exporting hard), and not inside 23:30-05:30
  (Sigen AI charges anyway, so a grid-charge proves nothing).
- Agent must be idle: no `.cloud-mode.json` on the NAS, `reconcile.py` logging
  `idle`. Check for a live or imminent bonus dispatch first.

**Cost:** 2 kW for 3 minutes is 0.1 kWh at 29.757p, about 3p, and Sigen AI
will export it later. The expiry run (step 7) at the shortest duration the API
accepts is 2 kW for up to 30 minutes, about 1 kWh, 30p at the very worst.

## Setup

1. `ssh nas`, work from `~/oig-sigen`. **The Mac cannot reach the Sigen over
   Modbus**, so every register reading happens on the NAS. The cloud calls can
   run from either.
2. Write a throwaway `probe_instant.py` (not in the repo until it has earned
   it), reusing `sigencloud.SigenCloud` for the three calls above (the class
   already does login, token expiry retry and the required headers; add the two
   methods beside `set_mode`) and `probe_power.read_kw` for the registers. It
   samples every ~2 s:

       30003 (work mode)  30037 (ESS)  30005 (grid)  30014 (SOC)  cloud current_mode
       and the GET manunal body

   and logs to a file. The 1 s Modbus spacing is per client, and a second
   connection is accepted while the agent runs (it has been done before), but
   keep the interval at 2 s or more.
3. Record the baseline for 60 s before touching anything.

## The run

**Step 1-2 (read-only).** `GET .../manunal/{stationId}`. Expect HTTP 200 and an
"off" state. Anything else (404, 500, "no permission", an unexpected active
state): stop and report. HTTP 500 is what this API returns for a wrong path, so
a 500 here means the endpoint name or shape is wrong, not that it is broken.

**Step 3-6 (short run).** Send `enable` with `mode "0"`, `powerLimitation "2"`,
and the **shortest `duration` the API accepts** (try "30" first; if it refuses,
the error will usually state the range). Watch for 3 minutes, then send
`enable:false`.

Expected if it works as hoped:

    30003            stays 1 throughout            <- the point
    cloud mode       stays 1
    30037            rises to about +2.0 kW within 20-40 s and holds
    30005            rises by about the same, grid is the source
    after cancel     30037 returns to the baseline within ~30 s

**Step 7 (expiry run), only if 3-6 passed.** Same command, `duration` at the
API minimum, and **do not cancel**. Watch until it ends, plus five minutes.
Expect 30037 to fall at `duration` without any further call, and 30003 to be 1
the whole time.

## Abort rules

Send the cancel immediately (the second PUT above) if any of these happen:

- 30003 leaves 1, or cloud mode changes. The override is supposed to sit on
  top of the profile; if it is not, stop and restore with
  `sigencloud.py` (`set_mode_verified(1)`), then confirm 30003 reads 1.
- 30037 goes **negative** (the battery is discharging or exporting) or is far
  above the limit: 5 kW or more against a 2 kW request means the limit is not
  honoured.
- 30005 shows export when it should show import.
- An API error, a timeout, or anything unexpected after the `enable` call. A
  failed GET after the `enable` is not evidence that nothing is happening.

If the cancel call also fails: switch the mode through the app (the owner can
do this from the phone) and rerun `sigencloud.py --deadman`. The worst case is
a 2 kW charge until `duration` runs out, at roughly 30p an hour of peak
import. There is no rated-power exposure here, which is why the limit is 2 kW
and not the default.

Leave the `probe_instant.py` log running until 30037 is back to the baseline.
Do not trust the API's success response: read 30003 and 30037.

## Reading the result

| Outcome | Meaning | Next |
|---|---|---|
| 3-7 all pass | The Sigen can be charged for a bounded time without leaving Sigen AI | Write a proposal (below) |
| Charges, but 30003 leaves 1 | It is a mode switch in disguise, no better than the profile | Drop it, note it in CLAUDE.md |
| Charges from solar only, no grid import | "Charging" is not "grid charging" | Look for a priority parameter in the other projects' source; otherwise drop it |
| Limit ignored | Usable only for rated-power charging | Check against the 8 kW profile; likely drop |
| Does not expire | The fail-safe is gone and the idea has no advantage | Drop it |
| Endpoint refused or 500 | Wrong shape or not offered on this account | Compare the other two projects' payloads before giving up |

Whatever the result, record it in the "one genuinely open question" paragraph
of CLAUDE.md. A negative is worth writing down: this question has been
re-asked from reading three times.

## If it passes: what a proposal would need to answer

Not for now, but so the test collects the evidence:

- **Duration is a ceiling, not the slot.** The slot length is known from the
  dispatch, so set `duration` to the remaining slot and cancel on withdrawal.
  Record the minimum duration the API accepts, because a 30 minute minimum
  cannot be used for a 10 minute remainder without a cancel.
- **Rate.** A per-command `powerLimitation` removes the fixed 8 kW of the
  profile, which is a gain over the current design. Record the maximum accepted.
- **Cloud outage.** If the cloud is unreachable, can we still stop it? The
  expiry is the answer: a command that was already sent still ends on time.
  That needs step 7 to have passed.
- **The stand-down logic.** Its job was to notice the owner taking the plant
  back. With an override on top of Sigen AI, the owner changing the mode would
  not cancel it. What stops an owner's override being fought is a different
  question; capture what the app shows in step 8.
- **Sibling commands.** Does enabling it twice stack, replace, or error? The
  `--via-cloud` code assumes idempotence.
