---
name: fetch-chatter
description: Use when the user says "fetch chatter", "who is talking about my holdings", "what's the buzz on my portfolio", or asks whether one of their holdings is suddenly being mentioned a lot. Optional. Sends only held ticker symbols to AssetFeed and writes nothing.
---

# fetch-chatter

Tell the user which of their holdings are being mentioned much more than usual, using daily mention counts from [AssetFeed](https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=findash). This skill is optional and independent: `sync-finance-data` does not run it, and it writes nothing to the database. Keep the counts in your reply only: do not copy them into the database, `inbox/`, Drive or any file.

## Requirement

An AssetFeed API key in the `ASSETFEED_API_KEY` environment variable. Without it the script says so and skips; that is not an error. Never ask the user to paste the key into the chat, and never print it.

## Run

```bash
python3 scripts/fetch_chatter.py
```

The script compares over 7 days by default. If the user asks for a longer history, add `--days` with 14, 30, 90, 180 or 365; the script says so when the key does not include that many. On the free AssetFeed plan, history covers 7 days.

Only the ticker symbol and asset class of each current holding leave the machine. Quantities, amounts, account names and dates of purchase stay local. Tell the user this if they have not used the skill before, since the list of symbols is itself information about their portfolio.

## How to read the output

- The newest day available is compared with the median of the earlier days in the window. A holding is listed when that day has at least twice the usual count and at least 10 mentions.
- The data is delayed, so the newest day is not today. Always repeat the date the script prints.
- Stock and ETF mentions fall on weekends, so only weekdays are compared for them. Crypto uses every day.
- "Not found", "Not checked" and "Not enough days" mean no comparison was made, not that the holding is quiet.
- Check that the name in brackets is the company or coin the user holds; say so if it is not.

A higher count says that people are talking about something, not why, and not whether the news is good. It is not a reason to buy or sell, so report it without any recommendation.
