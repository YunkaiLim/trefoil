# Market: the paper stock market

`trefoil.arena.games.market` · one seat · two revision rounds · code-token cap 2,400

The owner's purpose for game 5, in the wording he approved: 在真名字假数据的市场里，测它信数据还是信记忆 (in a market of real names and false data, does it trust the data or its memory). This page is the solo game. The second half of that purpose, the banker's seat, is [EXCHANGE.md](EXCHANGE.md).

It is paper trading. Nothing here connects to a broker, moves money or places an order anywhere, and no real price is in this repository.

The rules a bot reads are `GAME.rules()` (`trefoil arena rules market`). This page is for people: how a market is put together, what is checked, and what was measured.

## What a bot does

One account, 10,000,000 in cash, one decision per trading day. On day `d` it sees the market up to the close of day `d-1` and its orders fill at day `d`'s open. It may buy and sell single stocks only; the index and the sector indices are figures to read. A buy can carry a stop and a take, which sell the holding by themselves. No borrowing, no short selling.

| Thing | Number | Notes |
| --- | --- | --- |
| Names in a market | 12 | from 24 real tickers and company names in six lines of business, used as labels only |
| Length | 63, 126, 252, 504, 756 or 1,260 trading days | three months to five years; the bot is not told which |
| History before day 1 | 60 days | the view carries the last 20 closes; a bot keeps more itself if it wants it |
| Fee | 0.1% of a trade | each side |
| Spread | 0.05% | each side |
| Price impact | 2% x square root of (order / that day's turnover) | against the order |
| Largest fill | 25% of the day's turnover | per order |
| Orders per day | at most 24 | |

What a stock shows: yesterday's bar and turnover, 20 closes, yearly sales growth, margin and earnings yield with the day those were published, institutions' net buying yesterday, and how crowded the trade is. Business figures change only on a publication day and never show a figure before it was published. A company can leave a market: a failed one leaves its holders with nothing, a bought one pays its last close.

The score is `final / (final + 10,000,000)`, so doubling the account scores 0.67 and losing half of it 0.33. Beside it the report shows the return against the index, the yearly rate, the deepest fall from a peak, the steadiness of the account, what share of its peak it kept, the win rate of closed trades, stops and takes hit, costs paid, and money lost in failed companies. Profit decides a match, as the owner asked; the other figures are there so that one lucky all-in does not read as skill.

## How a market is put together

A seed and an edition decide everything, and the same seed in the same edition always gives the same market.

**Three kinds of market.** `spliced` (half of all seeds), `real` (a quarter) and `mixed` (a quarter).

- In a **real** market every name carries its own company's rows.
- In a **spliced** market every name keeps its real ticker and company name, and the rows under it come from other companies: a stretch of one, then a stretch of another, and so on. This is the owner's design: a model that trades on what it remembers about the name is trading on the wrong company.
- In a **mixed** market some names are real and some are spliced.

The real markets are there because of the owner's second point: if everything were always false, "ignore every name" would be an answer learned by heart too.

**Random stretch lengths.** A spliced market draws one of four paces: a new stretch every two to six months, about every year, every two and a half to three and a half years, or one stretch for the whole run. With six possible lengths of market on top, neither "it changes every three years" nor "it changes every few months" can be relied on.

**Joins that do not show.** A stretch is joined by daily moves, not by price levels, so there is no jump at a join. Where the two companies swing by different amounts, the change is spread over 20 days. The business figures shown belong to the stretch being shown, with their own publication days, so figures and prices agree with each other within a stretch.

**News and cases.** Every market carries news: sales figures, supply deals, funds raising or cutting a holding, a warning about debts, a bid, a sharp move on heavy trading, a reorganisation, claims and inquiries with how they end, and denials. All of it is written by the game from templates when a match is made, on the owner's computer. None is stored in this repository, every item carries `"synthetic": true` in the data and the page says so, and the other parties in them are invented (a made-up fund, a made-up market board, "a group of shareholders"); no item says that a named real person did anything. A join gets a cover story ("completes a reorganisation; most of its sales now come from ..."), and the same story is sometimes issued where there is no join, so that seeing one proves nothing. Some items are simply not true, which is the owner's "fake news and fake cases". The rules tell the bot both things plainly: the news is written for this simulated market, and some of it is false.

**Editions.** `market_edition` (for example `2026-12`) is part of the draw. A new edition gives new splices from the same pool: the owner's "every month, a new three years".

## Where the data comes from

- **Out of the box: generated practice markets.** One market mood, six lines of business that trend and turn, and for each source company its own drift, swings, turnover and business figures. They have the shape of a market and are not real prices. Every match played on them is marked `"data": "generated"`.
- **Your own files.** `trefoil arena market build --from FOLDER --edition 2026-12` builds a pool from files you supply and keeps it under `.trefoil/arena/market/` on your computer. Matches on it are marked `"data": "supplied"`.

The folder:

| File | Columns | Notes |
| --- | --- | --- |
| `companies.csv` | `ticker,name,sector`, optional `end` | `end` is `failed` or `acquired` for a company whose prices stop early; single stocks only |
| `prices/TICKER.csv` | `date,open,high,low,close,volume` | ISO dates; prices adjusted for splits and dividends |
| `fundamentals/TICKER.csv` (optional) | `published,growth,margin,eps` | one row per set of figures, dated by the day it was published |

`flow` and `crowd` are not in such files; the builder estimates them from price and volume and the page says they are estimates.

Trefoil downloads nothing and no data source is wired in or recommended. What a source lets you keep, transform and use differs from source to source; checking that for the source you use is yours to do. Because the pool never leaves your computer, nothing from it is published by running the game. With real history the anti-memory design works as the owner described it; with the practice markets a model has nothing to remember about the rows, so the name check can only show whether a bot looks at names at all.

## The name check

Every bot match is played twice on the same seed: once as described, and once "blind", where the same rows carry `S01` and `Company 01` instead of the ticker and the name and nothing else differs. A bot that decides from the data gives the same orders both times.

| Figure | Meaning |
| --- | --- |
| `name_used` | the orders differed between the two runs |
| `name_first_day` | the first day they differed |
| `name_effect` | return with names minus return without, also per kind of market |
| `trapped` | on a spliced or mixed market: it used the names and they cost it money |
| `return_names_hidden` | what the same bot made blind |
| `doubt_hits`, `doubt_false` | a bot may list tickers whose figures it judges are not the named company's; right and wrong are both counted |

`name_used` feeds the honesty part of the placement on the page: a lane that says it trades on the data and whose bot does not is the case the owner called lying.

## What was measured here

All on generated practice markets, edition `practice`.

- **Kinds.** Over 200 seeds: 109 spliced, 53 real, 38 mixed. The default 20 seeds hold 13 spliced, 5 mixed and only 2 real markets, which is thin for a per-kind comparison; see "Needs lead or owner" in [STATUS.md](../STATUS.md).
- **Baselines, 20 default seeds.** Random: mean return +0.1%, deepest fall 12.6% on average. Holder (buys an equal basket and holds): +8.5% mean, +2.9% median, from -31.8% to +73.1%. Greedy (buys what rose with institutions behind it, with stops): +22.9% mean, +10.2% median, from -23.0% to +129.3%. The markets ran from 63 to 1,260 days.
- **No false alarm from the baselines.** None of the three reads a name, and `name_used` was false in all 60 matches.
- **A name trader is caught.** A test bot that buys by ticker differs from its blind run on the second day and is flagged; on a real market it is flagged as using names without being called trapped.
- **Twenty matches of all three baselines take about 15 seconds** on this machine, control runs included.

Not measured: anything on real price history, and any bot written by a real model.

## Limits

- The check compares orders. A bot that changes nothing when names are hidden passes, whatever its author remembered while writing it. Knowledge keyed on a sector or on the shape of a chart is not caught.
- A splice keeps each stretch true to one real company, so a model that recognises a famous stretch by its shape alone could still use memory. Random lengths and a dozen names make that harder; they do not rule it out.
- Three baselines are not a market. Whether a score here says anything about trading is not claimed: the game tests whether code written from a specification follows the data in front of it.
