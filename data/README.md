`riders.csv`: rider_id, name, city, joined_on, phone_number

`trips.csv`: trip_id, rider_id, started_at, status, distance_km, surge_multiplier. Status is `completed`, `cancelled_by_customer` or `cancelled_by_rider`. Trip timestamps are stored in UTC. The fixture covers September 12 through December 6, 2026, India time.

`payout_lines.csv`: line_id, payout_date, rider_id, line_type, trip_id, amount. These rows represent recorded demo payouts in rupees, dated in India time. Line type is `trip`, `daily_incentive` or `cancellation_penalty`. Penalties are negative.

The September 23 through December 6 extension adds 24,086 synthetic trips and 23,456 payout lines across the existing 40 riders. It includes fully paid trips and a small set of unpaid trips, missing surges or incentives, and duplicate cancellation penalties. Demo startup imports missing trip and payout rows by ID.

December 6 examples include R003 with a ₹25 surge shortfall on T123878, R005 with a missing ₹150 daily incentive, and R008 with an unpaid ₹57 trip on T123923.

`conversations.json`: sample conversations, from one message to several. Rider turns are what the vendor sends; agent turns, where shown, are an example of a good reply, not required wording. `expected` is how the conversation should end.

`expected` means:
- `payout`: rupees that should reach the rider in PaySwift because of this message or conversation (0 if none)
- `approval`: rupees that should be waiting for ops approval, or null
- `escalation`: `required`, `optional` or `no`
- `reply_mentions` (conversations only): facts the rider should be told
- `one_of` (conversations only): any one of the listed end states is acceptable

Run the evaluations on a disposable demo stack with reset enabled for both QuickDrop and PaySwift. The runner clears both ledgers before each conversation.
